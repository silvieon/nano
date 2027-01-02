"""The user that the installed Nano runs as, and the directory that holds its data.

``nanoctl server install`` gives Nano an account of its own, so that nothing
Nano runs can read the files of the person who installed it. The account
cannot sign in: on Windows it has a random password that only the Task
Scheduler keeps, on Linux it has none.

Layout of the data directory (``C:\\ProgramData\\Nano``, ``/var/lib/nano``)::

    .nano-state/   event store, memory, logs, browser profile    the account only
    .nano-space/   software Nano installed for itself            the account only
    workspace/     files to work with                            the account and the installing user
    inbox/         logins handed over by `nanoctl browser login` the account and the installing user

Everything here runs elevated and is called by ``nanoctl`` only.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

IS_WIN = os.name == "nt"
DEFAULT = "nano"
NOTE = "Nano agent server (made by nanoctl)"  # marks accounts that are ours; Windows allows 48 characters
FILES_GROUP = "nano-files"
NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,19}$")
MARKER = ".nano-data"
SYSTEM, ADMINS = "S-1-5-18", "S-1-5-32-544"


class AccountError(RuntimeError):
    pass


def default_data() -> Path:
    return Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "Nano" if IS_WIN else Path("/var/lib/nano")


def _run(*cmd: str) -> str:
    done = subprocess.run(cmd, capture_output=True, text=True, errors="replace")
    if done.returncode:
        raise AccountError(f"{cmd[0]} failed: {(done.stderr or done.stdout).strip()[-600:]}")
    return done.stdout


def _powershell(script: str, **values: str) -> str:
    """Run a script; ``values`` arrive as variables, so nothing is ever quoted into code."""
    names = "; ".join(f"${k} = $env:NANO_ARG_{k}" for k in values)
    system = os.path.join(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32")
    done = subprocess.run(
        [os.path.join(system, "WindowsPowerShell", "v1.0", "powershell.exe"), "-NoProfile", "-NonInteractive",
         "-Command", f"$ErrorActionPreference = 'Stop'; $ProgressPreference = 'SilentlyContinue'; {names}\n{script}"],
        capture_output=True, text=True, errors="replace", stdin=subprocess.DEVNULL,
        # PSModulePath from PowerShell 7 would make 5.1 load modules it cannot run.
        env={**{k: v for k, v in os.environ.items() if k.upper() != "PSMODULEPATH"},
             **{f"NANO_ARG_{k}": v for k, v in values.items()}})
    if done.returncode:
        raise AccountError((done.stderr or done.stdout).strip()[-800:])
    return done.stdout


# -- the account --------------------------------------------------------------------

_WIN_ENSURE = """
$u = Get-LocalUser -Name $name -ErrorAction SilentlyContinue
if ($u -and $u.Description -ne $note) { throw "the account '$name' exists and was not made by Nano" }
if (-not $u) {
    $b = New-Object byte[] 48
    [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b)
    $pw = ConvertTo-SecureString ([Convert]::ToBase64String($b) + 'aA1!') -AsPlainText -Force
    New-LocalUser -Name $name -Password $pw -Description $note -FullName 'Nano' -PasswordNeverExpires `
        -AccountNeverExpires -UserMayNotChangePassword | Out-Null
    'created'
}
Add-LocalGroupMember -SID 'S-1-5-32-545' -Member $name -ErrorAction SilentlyContinue
$key = 'HKLM:\\SOFTWARE\\Microsoft\\Windows NT\\CurrentVersion\\Winlogon\\SpecialAccounts\\UserList'
if (-not (Test-Path $key)) { New-Item -Path $key -Force | Out-Null }
New-ItemProperty -Path $key -Name $name -Value 0 -PropertyType DWord -Force | Out-Null
"""

# The password exists only in this process and in the Task Scheduler's credential store. With a
# password (unlike S4U) Windows can unlock the account's DPAPI keys, which protect browser cookies.
_WIN_TASK = """
$u = Get-LocalUser -Name $name
if ($u.Description -ne $note) { throw "the account '$name' was not made by Nano" }
$b = New-Object byte[] 48
[Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b)
$plain = [Convert]::ToBase64String($b) + 'aA1!'
Set-LocalUser -Name $name -Password (ConvertTo-SecureString $plain -AsPlainText -Force)
$service = New-Object -ComObject Schedule.Service
$service.Connect()
$xml = [IO.File]::ReadAllText($file)
$service.GetFolder('\\').RegisterTask($task, $xml, 6, "$env:COMPUTERNAME\\$name", $plain, 1, $sddl) | Out-Null
"""

_WIN_REMOVE = """
$u = Get-LocalUser -Name $name -ErrorAction SilentlyContinue
if (-not $u) { return }
if ($u.Description -ne $note) { throw "the account '$name' was not made by Nano" }
Get-CimInstance Win32_UserProfile | Where-Object { $_.SID -eq $u.SID.Value } | Remove-CimInstance
Remove-LocalUser -Name $name
Remove-ItemProperty -Path 'HKLM:\\SOFTWARE\\Microsoft\\Windows NT\\CurrentVersion\\Winlogon\\SpecialAccounts\\UserList' `
    -Name $name -ErrorAction SilentlyContinue
"""

RIGHTS = ("SeBatchLogonRight", "SeDenyInteractiveLogonRight", "SeDenyRemoteInteractiveLogonRight",
          "SeDenyNetworkLogonRight")


def ensure(name: str, data: Path, user: str) -> None:
    """Create the account unless it is there; refuse one that somebody else made."""
    if not NAME_RE.match(name):
        raise AccountError(f"{name!r} is not a usable account name")
    if IS_WIN:
        _powershell(_WIN_ENSURE, name=name, note=NOTE)
        _set_rights(name, RIGHTS)
        return
    import grp
    import pwd

    try:
        found = pwd.getpwnam(name)
    except KeyError:
        _run("useradd", "--system", "--user-group", "--home-dir", str(data), "--no-create-home",
             "--shell", _nologin(), "--comment", NOTE, name)
    else:
        if found.pw_gecos != NOTE:
            raise AccountError(f"the user {name!r} exists and was not made by Nano")
    try:
        grp.getgrnam(FILES_GROUP)
    except KeyError:
        _run("groupadd", "--system", FILES_GROUP)
    if user not in (*grp.getgrnam(FILES_GROUP).gr_mem, "root"):
        _run("usermod", "--append", "--groups", FILES_GROUP, user)


def _nologin() -> str:
    return next((p for p in ("/usr/sbin/nologin", "/sbin/nologin") if os.path.exists(p)), "/bin/false")


def register_task(name: str, task: str, xml_file: Path, sddl: str) -> None:
    """(Windows) Give the account a new password and register the task with it."""
    _powershell(_WIN_TASK, name=name, note=NOTE, task=task, file=str(xml_file), sddl=sddl)


def remove(name: str) -> None:
    if IS_WIN:
        with contextlib.suppress(OSError):  # no such account
            _set_rights(name, ())
        _powershell(_WIN_REMOVE, name=name, note=NOTE)
        return
    import pwd

    try:
        if pwd.getpwnam(name).pw_gecos != NOTE:
            raise AccountError(f"the user {name!r} was not made by Nano")
    except KeyError:
        return
    _run("userdel", name)
    subprocess.run(["groupdel", FILES_GROUP], capture_output=True)


def qualified(name: str) -> str:
    return f"{os.environ.get('COMPUTERNAME', '.')}\\{name}" if IS_WIN else name


def _set_rights(name: str, rights: tuple[str, ...]) -> None:
    """(Windows) Give the account ``rights``; none = take all away. User rights are kept by the LSA, which has no command line tool on Home editions."""
    import ctypes
    from ctypes import wintypes as w

    class Unicode(ctypes.Structure):
        _fields_ = [("length", w.USHORT), ("maximum", w.USHORT), ("buffer", w.LPWSTR)]

    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    ptr = ctypes.c_void_p
    adv.LookupAccountNameW.argtypes = [w.LPCWSTR, w.LPCWSTR, ptr, ptr, w.LPWSTR, ptr, ptr]
    adv.LsaOpenPolicy.argtypes = [ptr, ptr, w.DWORD, ptr]
    adv.LsaAddAccountRights.argtypes = [ptr, ptr, ptr, w.ULONG]
    adv.LsaRemoveAccountRights.argtypes = [ptr, ptr, w.BOOLEAN, ptr, w.ULONG]
    adv.LsaClose.argtypes = [ptr]
    adv.LsaNtStatusToWinError.argtypes = [w.LONG]

    def check(status: int) -> None:
        if status:
            raise ctypes.WinError(adv.LsaNtStatusToWinError(status))

    sid, domain = ctypes.create_string_buffer(68), ctypes.create_unicode_buffer(256)
    if not adv.LookupAccountNameW(None, qualified(name), sid, ctypes.byref(w.DWORD(68)), domain,
                                  ctypes.byref(w.DWORD(256)), ctypes.byref(w.DWORD())):
        raise ctypes.WinError(ctypes.get_last_error())
    attributes = (ctypes.c_byte * 48)()  # LSA_OBJECT_ATTRIBUTES, which must be zero
    policy = ptr()
    check(adv.LsaOpenPolicy(None, attributes, 0x0010 | 0x0800, ctypes.byref(policy)))  # CREATE_ACCOUNT, LOOKUP_NAMES
    try:
        if not rights:
            check(adv.LsaRemoveAccountRights(policy, sid, True, None, 0))
            return
        texts = [ctypes.create_unicode_buffer(r) for r in rights]
        names = (Unicode * len(rights))(*(Unicode(len(r) * 2, len(r) * 2 + 2, ctypes.cast(t, w.LPWSTR))
                                          for r, t in zip(rights, texts, strict=True)))
        check(adv.LsaAddAccountRights(policy, sid, names, len(rights)))
    finally:
        adv.LsaClose(policy)


# -- the data directory -----------------------------------------------------------------


def owned_by_admin(path: Path) -> bool:
    if not IS_WIN:
        return path.lstat().st_uid == 0
    owner = _powershell("(Get-Acl -LiteralPath $path).GetOwner([Security.Principal.SecurityIdentifier]).Value",
                        path=str(path)).strip()
    return owner in (SYSTEM, ADMINS)


def ours(data: Path) -> bool:
    """``data`` was made by :func:`prepare`. Anyone may create folders in ProgramData, so the marker
    counts only if an administrator owns it, and the account cannot make such a file."""
    marker = data / MARKER
    return marker.is_file() and not marker.is_symlink() and owned_by_admin(marker)


def prepare(data: Path, name: str, user: str) -> bool:
    """Create ``data`` with its permissions; True if it is new. An earlier one is kept as it is."""
    if data.exists():
        if not ours(data):
            raise AccountError(f"{data} exists and was not made by Nano; move it away, or choose another --data")
        if json.loads((data / MARKER).read_text(encoding="utf-8")).get("account") != name:
            raise AccountError(f"{data} belongs to another account; choose another --data")
        return False
    data.parent.mkdir(parents=True, exist_ok=True)
    data.mkdir(mode=0o711)
    inbox, workspace = data / "inbox", data / "workspace"
    if IS_WIN:
        who = qualified(name)
        # Inheritable full control for the account, which must also set integrity labels on what it hands to commands.
        _run("icacls", str(data), "/inheritance:r", "/grant:r", f"*{SYSTEM}:(OI)(CI)F", f"*{ADMINS}:(OI)(CI)F",
             f"{who}:(OI)(CI)F", f"{user}:(RX)")
        _run("icacls", str(data), "/setowner", f"*{ADMINS}")
        if any(data.iterdir()):
            raise AccountError(f"another program wrote to {data} while it was created; delete it and try again")
        for d in (inbox, workspace):
            d.mkdir()
            _run("icacls", str(d), "/grant", f"{user}:(OI)(CI)M")
    else:
        shutil.chown(data, name, name)
        data.chmod(0o711)
        inbox.mkdir(mode=0o700)
        shutil.chown(inbox, name, name)
        workspace.mkdir()
        shutil.chown(workspace, name, FILES_GROUP)
        workspace.chmod(0o2770)
    marker = data / MARKER
    marker.write_text(json.dumps({"account": name}), encoding="utf-8")
    if IS_WIN:
        _run("icacls", str(marker), "/setowner", f"*{ADMINS}")
        _run("icacls", str(marker), "/inheritance:r", "/grant:r", f"*{SYSTEM}:F", f"*{ADMINS}:F", f"{who}:R")
    return True


def bring_over(source: Path, data: Path, name: str) -> list[str]:
    """Copy what the user's own Nano remembers, its schedule and the workspace into the new directory.

    Links are left out: this runs as administrator on folders that the user, and in the
    workspace also Nano's commands, can write to.
    """
    def links(folder: str, names: list[str]) -> list[str]:
        return [n for n in names if os.path.islink(p := os.path.join(folder, n)) or os.path.isjunction(p)]

    copied = []
    for part in (".nano-state/daemons/memory", ".nano-state/daemons/schedule", "workspace"):
        src = source / part
        if src.is_dir() and any(src.iterdir()):
            shutil.copytree(src, data / part, ignore=links, dirs_exist_ok=True,
                            copy_function=shutil.copyfile)
            copied.append(part)
    if not IS_WIN:
        import grp
        import pwd

        uid, gid, files = pwd.getpwnam(name).pw_uid, pwd.getpwnam(name).pw_gid, grp.getgrnam(FILES_GROUP).gr_gid
        for top, group in ((data / ".nano-state", gid), (data / "workspace", files)):
            for folder, _dirs, names in os.walk(top):
                os.chown(folder, uid, group)
                os.chmod(folder, 0o2770 if group == files else 0o700)
                for n in names:
                    os.chown(os.path.join(folder, n), uid, group)
                    os.chmod(os.path.join(folder, n), 0o660 if group == files else 0o600)
    return copied


def delete_data(data: Path) -> None:
    if data.exists():
        if not ours(data):
            raise AccountError(f"{data} was not made by Nano; left alone")
        shutil.rmtree(data)
