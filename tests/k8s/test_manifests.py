"""Kubernetes deployment model tests.

These enforce the README's deployment architecture without needing a live
cluster:

* every tool daemon is a durable-object shard set: StatefulSet + headless
  Service + per-pod PVC for its journal/object storage;
* the runtime's service registry expands to exactly the pod DNS names the
  StatefulSets will create, so routing and Kubernetes can never disagree;
* every daemon module referenced by a manifest actually exists and declares
  the same service name the runtime routes to;
* probes, security context and network isolation are in place.

A live-cluster smoke test runs only when ``kubectl`` is available.
"""

from __future__ import annotations

import importlib
import shutil
import subprocess
import tomllib

import pytest
import yaml

from support import ROOT

BASE = ROOT / "deploy" / "kubernetes" / "base"
COMPOSE = ROOT / "deploy" / "docker"


def load_all() -> list[dict]:
    kustomization = yaml.safe_load((BASE / "kustomization.yaml").read_text())
    docs = []
    for res in kustomization["resources"]:
        for doc in yaml.safe_load_all((BASE / res).read_text()):
            if doc:
                doc["_file"] = res
                docs.append(doc)
    return docs


DOCS = load_all()


def of_kind(kind: str) -> dict[str, dict]:
    return {d["metadata"]["name"]: d for d in DOCS if d["kind"] == kind}


STATEFULSETS = of_kind("StatefulSet")
SERVICES = of_kind("Service")
CONFIGMAPS = of_kind("ConfigMap")
DAEMON_SETS = {
    name: sts
    for name, sts in STATEFULSETS.items()
    if sts["spec"]["template"]["metadata"]["labels"].get("nano.dev/daemon") == "true"
}
RUNTIME_TOML = tomllib.loads(CONFIGMAPS["nano-runtime-config"]["data"]["runtime.toml"])


def container(sts: dict) -> dict:
    return sts["spec"]["template"]["spec"]["containers"][0]


def env(sts: dict) -> dict[str, str]:
    return {e["name"]: e.get("value") for e in container(sts).get("env", [])}


def grpc_port(sts: dict) -> int:
    return next(p["containerPort"] for p in container(sts)["ports"] if p["name"] == "grpc")


def test_kustomization_covers_every_manifest():
    listed = set(yaml.safe_load((BASE / "kustomization.yaml").read_text())["resources"])
    on_disk = {p.name for p in BASE.glob("*.yaml")} - {"kustomization.yaml"}
    assert listed == on_disk


def test_all_tool_daemons_are_deployed():
    assert set(DAEMON_SETS) == {
        "nano-filesystem", "nano-web-search", "nano-document", "nano-codegen", "nano-pronsole",
        "nano-memory", "nano-network", "nano-printing", "nano-browser", "nano-shell", "nano-agents",
        "nano-schedule", "nano-servers",
    }


def test_memory_is_a_single_system_of_record():
    assert DAEMON_SETS["nano-memory"]["spec"]["replicas"] == 1
    assert RUNTIME_TOML["services"]["memory"]["statefulset"]["replicas"] == 1


@pytest.mark.parametrize("name", sorted(DAEMON_SETS))
def test_daemon_is_a_durable_object_shard_set(name):
    sts = DAEMON_SETS[name]
    svc = SERVICES[sts["spec"]["serviceName"]]
    labels = sts["spec"]["template"]["metadata"]["labels"]

    # Headless service => stable per-pod DNS identity.
    assert svc["spec"]["clusterIP"] == "None"
    assert all(labels.get(k) == v for k, v in svc["spec"]["selector"].items())
    assert sts["spec"]["selector"]["matchLabels"].items() <= labels.items()
    assert svc["spec"]["ports"][0]["port"] == grpc_port(sts)

    # Per-pod persistent volume holding the journal + object storage.
    claims = {c["metadata"]["name"] for c in sts["spec"]["volumeClaimTemplates"]}
    assert "state" in claims
    mounts = {m["name"]: m["mountPath"] for m in container(sts)["volumeMounts"]}
    state_dir = env(sts)["NANO_DAEMON_STATE_DIR"]
    assert state_dir.startswith(mounts["state"] + "/")

    # Listens on the advertised port on all interfaces.
    assert env(sts)["NANO_DAEMON_ADDR"] == f"0.0.0.0:{grpc_port(sts)}"


@pytest.mark.parametrize("name", sorted(DAEMON_SETS))
def test_runtime_registry_matches_statefulset(name):
    sts = DAEMON_SETS[name]
    service = name.removeprefix("nano-")
    ref = RUNTIME_TOML["services"][service]["statefulset"]
    assert ref["name"] == sts["metadata"]["name"]
    assert ref["service"] == sts["spec"]["serviceName"]
    assert ref["namespace"] == "nano"
    assert ref["replicas"] == sts["spec"]["replicas"], "registry shard count must match replicas"
    assert ref["port"] == grpc_port(sts)


def test_registry_has_no_services_without_deployments():
    deployed = {n.removeprefix("nano-") for n in DAEMON_SETS}
    assert set(RUNTIME_TOML["services"]) == deployed


def expand(ref: dict, domain: str) -> list[str]:
    """Python mirror of call-plane StatefulSetRef::endpoints (Rust-tested)."""
    return [
        f"http://{ref['name']}-{i}.{ref['service']}.{ref['namespace']}.svc.{domain}:{ref['port']}"
        for i in range(ref["replicas"])
    ]


def test_registry_endpoints_equal_pod_dns_names():
    domain = RUNTIME_TOML["runtime"]["cluster_domain"]
    for cfg in RUNTIME_TOML["services"].values():
        sts = STATEFULSETS[cfg["statefulset"]["name"]]
        pods = [f"{sts['metadata']['name']}-{i}" for i in range(sts["spec"]["replicas"])]
        expected = [
            f"http://{pod}.{sts['spec']['serviceName']}.nano.svc.{domain}:{grpc_port(sts)}" for pod in pods
        ]
        assert expand(cfg["statefulset"], domain) == expected


@pytest.mark.parametrize("name", sorted(DAEMON_SETS))
def test_daemon_module_exists_and_declares_matching_service(name):
    module = container(DAEMON_SETS[name])["args"][-1]
    mod = importlib.import_module(f"{module}.daemon")
    service = name.removeprefix("nano-")
    if module == "nano_fs":
        from nano_fs.config import FsConfig

        d = mod.build_daemon(FsConfig.load({}, env={"NANO_FS_ROOTS": f"w={ROOT / '.pytest_tmp_ws'}"}))
        shutil.rmtree(ROOT / ".pytest_tmp_ws", ignore_errors=True)
    elif module == "nano_websearch":
        d = mod.build_daemon(mod.Settings({}, env={}))
    elif module == "nano_pronsole":
        d = mod.build_daemon(mod.Settings({}, env={}))
    elif module == "nano_codegen":
        d = mod.build_daemon(mod.Settings(env={}))
    elif module == "nano_network":
        d = mod.build_daemon(mod.Settings.from_env({"NANO_NET_ALLOWED": "127.0.0.0/8"}))
    else:
        d = mod.build_daemon()
    assert d.service == service
    assert d.describe().durable


@pytest.mark.parametrize("name", sorted(STATEFULSETS))
def test_pods_have_probes_limits_and_hardening(name):
    sts = STATEFULSETS[name]
    pod = sts["spec"]["template"]["spec"]
    c = container(sts)
    port = grpc_port(sts)
    assert c["readinessProbe"]["grpc"]["port"] == port
    assert c["livenessProbe"]["grpc"]["port"] == port
    assert {"requests", "limits"} <= set(c["resources"])
    assert pod["securityContext"]["runAsNonRoot"] is True
    assert c["securityContext"]["allowPrivilegeEscalation"] is False
    assert c["securityContext"]["readOnlyRootFilesystem"] is True
    # Read-only root FS: every writable path must be a mounted volume.
    writable = {m["mountPath"] for m in c["volumeMounts"] if not m.get("readOnly")}
    if name != "nano-runtime":
        assert "/tmp" in writable


def test_runtime_is_single_writer_with_persistent_state():
    rt = STATEFULSETS["nano-runtime"]
    assert rt["spec"]["replicas"] == 1
    assert {c["metadata"]["name"] for c in rt["spec"]["volumeClaimTemplates"]} == {"state"}
    assert RUNTIME_TOML["runtime"]["state_dir"] == "/var/lib/nano"
    mounts = {m["name"]: m["mountPath"] for m in container(rt)["volumeMounts"]}
    assert mounts["state"] == "/var/lib/nano"
    assert RUNTIME_TOML["runtime"]["listen"].endswith(f":{grpc_port(rt)}")
    assert SERVICES["nano-runtime"]["spec"]["ports"][0]["port"] == grpc_port(rt)


def test_pronsole_is_pinned_to_the_printer_host():
    sts = DAEMON_SETS["nano-pronsole"]
    pod = sts["spec"]["template"]["spec"]
    assert pod["nodeSelector"] == {"nano.dev/printer-host": "true"}
    host = {v["name"]: v for v in pod["volumes"]}["pronsoled"]["hostPath"]["path"]
    sock = env(sts)["PRONSOLED_SOCKET"]
    assert sock.startswith(host + "/")
    assert sts["spec"]["replicas"] == 1


def test_filesystem_transfers_are_disabled_by_default():
    cfg = tomllib.loads(CONFIGMAPS["nano-filesystem-config"]["data"]["filesystem.toml"])
    assert cfg["transfer"] == {"allow_push": False, "allow_pull": False, "allow_url_pull": False}
    sts = DAEMON_SETS["nano-filesystem"]
    mounts = {m["name"]: m["mountPath"] for m in container(sts)["volumeMounts"]}
    assert cfg["filesystem"]["roots"]["workspace"] == mounts["workspace"]


def test_codegen_execution_is_off_and_isolated():
    sts = DAEMON_SETS["nano-codegen"]
    assert env(sts)["NANO_CODEGEN_ALLOW_RUN"] == "false"
    assert sts["spec"]["template"]["spec"]["automountServiceAccountToken"] is False
    policies = of_kind("NetworkPolicy")
    assert policies["nano-codegen-egress"]["spec"]["podSelector"]["matchLabels"] == {
        "app.kubernetes.io/name": "nano-codegen"
    }


def test_commands_are_confined_to_their_pod():
    sts = DAEMON_SETS["nano-shell"]
    pod = sts["spec"]["template"]["spec"]
    assert pod["automountServiceAccountToken"] is False
    assert env(sts)["NANO_SHELL_SANDBOX"] == "container"
    assert not any("valueFrom" in e for e in container(sts)["env"]), "no secrets where commands run"
    policy = of_kind("NetworkPolicy")["nano-shell-egress"]["spec"]
    assert policy["podSelector"]["matchLabels"] == {"app.kubernetes.io/name": "nano-shell"}
    blocks = [t["ipBlock"] for rule in policy["egress"] for t in rule["to"] if "ipBlock" in t]
    assert blocks and all({"10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16"} <= set(b["except"])
                          for b in blocks)


WORKSPACE_PODS = {"nano-filesystem": False, "nano-shell": False, "nano-browser": False, "nano-document": True}


def test_file_tools_share_one_workspace():
    """What one tool writes is there for the next: one volume, one path, one node."""
    claim = next(d for d in DOCS if d["kind"] == "PersistentVolumeClaim")
    assert claim["metadata"]["name"] == "nano-workspace"
    users = {name for name, sts in DAEMON_SETS.items()
             if any(v.get("persistentVolumeClaim", {}).get("claimName") == "nano-workspace"
                    for v in sts["spec"]["template"]["spec"].get("volumes", []))}
    assert users == set(WORKSPACE_PODS)
    for name, read_only in WORKSPACE_PODS.items():
        template = DAEMON_SETS[name]["spec"]["template"]
        mount = next(m for m in container(DAEMON_SETS[name])["volumeMounts"] if m["name"] == "workspace")
        assert mount["mountPath"] == "/data/workspace" and mount.get("readOnly", False) is read_only
        assert template["metadata"]["labels"]["nano.dev/workspace"] == "true"
        rule = template["spec"]["affinity"]["podAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"][0]
        assert rule["topologyKey"] == "kubernetes.io/hostname"
        assert rule["labelSelector"]["matchLabels"] == {"nano.dev/workspace": "true"}
        assert template["spec"]["securityContext"]["fsGroup"] == 10001
    compose = yaml.safe_load((ROOT / "deploy" / "docker" / "compose.yaml").read_text(encoding="utf-8"))["services"]
    shared = {n for n, s in compose.items() if any(str(v).startswith("workspace:") for v in s.get("volumes", []))}
    assert {f"nano-{n}" for n in shared} == set(WORKSPACE_PODS)


def test_compose_keeps_commands_away_from_the_api():
    services = yaml.safe_load((COMPOSE / "compose.yaml").read_text())["services"]
    assert services["shell"]["networks"] == ["commands"]
    assert [n for n, s in services.items() if "commands" in s.get("networks", [])] == ["runtime", "shell"]
    assert services["shell"]["read_only"] is True and "env_file" not in services["shell"]
    for name, service in services.items():
        assert service["environment"]["NANO_INTERNAL_TOKEN"].startswith("${NANO_INTERNAL_TOKEN:?"), name


def test_daemons_only_accept_traffic_from_runtime():
    pol = of_kind("NetworkPolicy")["nano-daemons-ingress"]
    assert pol["spec"]["podSelector"]["matchLabels"] == {"nano.dev/daemon": "true"}
    sources = pol["spec"]["ingress"][0]["from"]
    assert sources == [{"podSelector": {"matchLabels": {"app.kubernetes.io/name": "nano-runtime"}}}]
    runtime_labels = STATEFULSETS["nano-runtime"]["spec"]["template"]["metadata"]["labels"]
    assert runtime_labels["app.kubernetes.io/name"] == "nano-runtime"
    assert "nano.dev/daemon" not in runtime_labels


def test_rust_runtime_resolves_configmap_to_pod_dns_names(tmp_path):
    """Load the production ConfigMap with the real nano-runtime binary and
    check its resolved registry equals the pods the StatefulSets create."""
    import json
    import os

    import support

    if support.cargo() is None:
        pytest.skip("cargo not installed")
    cfg = tmp_path / "runtime.toml"
    cfg.write_text(CONFIGMAPS["nano-runtime-config"]["data"]["runtime.toml"], encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("NANO_")}
    env["NANO_RUNTIME_CONFIG"] = str(cfg)
    result = subprocess.run(
        [str(support.build_binary("nano-runtime")), "--check-config"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    resolved = json.loads(result.stdout)
    assert resolved["listen"] == "0.0.0.0:50050"
    domain = RUNTIME_TOML["runtime"]["cluster_domain"]
    for service, cfg_entry in RUNTIME_TOML["services"].items():
        sts = STATEFULSETS[cfg_entry["statefulset"]["name"]]
        pods = [
            f"http://{sts['metadata']['name']}-{i}.{sts['spec']['serviceName']}.nano.svc.{domain}:{grpc_port(sts)}"
            for i in range(sts["spec"]["replicas"])
        ]
        assert resolved["services"][service]["endpoints"] == pods
        assert resolved["services"][service]["source"] == "kubernetes"


def test_compose_mirrors_registry_without_kubernetes():
    compose = yaml.safe_load((COMPOSE / "compose.yaml").read_text())
    cfg = tomllib.loads((COMPOSE / "runtime.compose.toml").read_text())
    for service, entry in cfg["services"].items():
        assert service in compose["services"], service
        host, port = entry["endpoints"][0].removeprefix("http://").split(":")
        assert host == service
        daemon_env = compose["services"][service]["environment"]
        assert daemon_env["NANO_DAEMON_ADDR"] == f"0.0.0.0:{port}"
        k8s_port = grpc_port(DAEMON_SETS[f"nano-{service}"])
        assert int(port) == k8s_port, "compose and Kubernetes ports should agree"


@pytest.mark.kubernetes
@pytest.mark.skipif(shutil.which("kubectl") is None, reason="kubectl not installed")
def test_kubectl_accepts_manifests():
    result = subprocess.run(
        ["kubectl", "kustomize", str(BASE)], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    dry = subprocess.run(
        ["kubectl", "apply", "--dry-run=client", "-f", "-"],
        input=result.stdout, capture_output=True, text=True,
    )
    assert dry.returncode == 0, dry.stderr


# -- frontend gateway (nano-api) ----------------------------------------------

API = of_kind("Deployment")["nano-api"]


def test_api_gateway_is_stateless_and_targets_the_runtime_service():
    c = container(API)
    assert c["image"] == "nano/api"
    assert API["spec"]["replicas"] >= 2, "stateless gateway should survive a pod loss"
    assert "volumeClaimTemplates" not in API["spec"]
    e = env(API)
    host, port = e["NANO_RUNTIME_ADDR"].split(":")
    rt = STATEFULSETS["nano-runtime"]
    assert host == "nano-runtime" and host in SERVICES
    assert int(port) == grpc_port(rt) == SERVICES["nano-runtime"]["spec"]["ports"][0]["port"]
    http_port = next(p["containerPort"] for p in c["ports"] if p["name"] == "http")
    assert e["NANO_API_ADDR"] == f"0.0.0.0:{http_port}"
    svc = SERVICES["nano-api"]
    assert svc["spec"]["selector"] == API["spec"]["selector"]["matchLabels"]
    assert svc["spec"].get("clusterIP") != "None"
    secrets = {
        v["valueFrom"]["secretKeyRef"]["name"]
        for v in c["env"] if "valueFrom" in v
    }
    assert secrets == {"nano-api", "nano-llm"}
    optional = {v["name"]: v["valueFrom"]["secretKeyRef"].get("optional", False) for v in c["env"] if "valueFrom" in v}
    assert optional.pop("NANO_API_TOKEN") is False, "without the token the pod must not start"
    assert all(optional.values()) and "NANO_API_ALLOW_INSECURE" not in e


def test_api_gateway_probes_and_hardening():
    c = container(API)
    pod = API["spec"]["template"]["spec"]
    assert c["readinessProbe"]["httpGet"]["path"] == "/readyz"
    assert c["livenessProbe"]["httpGet"]["path"] == "/healthz"
    assert pod["securityContext"]["runAsNonRoot"] is True
    assert pod["automountServiceAccountToken"] is False
    assert c["securityContext"]["readOnlyRootFilesystem"] is True
    assert c["securityContext"]["capabilities"]["drop"] == ["ALL"]
    assert "/tmp" in {m["mountPath"] for m in c["volumeMounts"]}


def test_runtime_only_reachable_from_inside_the_namespace():
    pol = of_kind("NetworkPolicy")["nano-runtime-ingress"]
    assert pol["spec"]["podSelector"]["matchLabels"] == {"app.kubernetes.io/name": "nano-runtime"}
    rule = pol["spec"]["ingress"][0]
    assert rule["from"] == [{"podSelector": {}}]  # same namespace only, no namespaceSelector
    assert rule["ports"] == [{"protocol": "TCP", "port": grpc_port(STATEFULSETS["nano-runtime"])}]


def test_api_image_entrypoint_matches_console_script():
    dockerfile = (COMPOSE / "api.Dockerfile").read_text()
    assert 'ENTRYPOINT ["nano-api"]' in dockerfile
    pyproject = tomllib.loads((ROOT / "orchestrator" / "pyproject.toml").read_text())
    assert pyproject["project"]["scripts"]["nano-api"] == "nano_orchestrator.api:main"
    assert "api" in pyproject["project"]["optional-dependencies"]


def test_compose_runs_the_whole_stack_headless_with_api_on_loopback():
    compose = yaml.safe_load((COMPOSE / "compose.yaml").read_text())
    services = compose["services"]
    assert {"runtime", "api", "filesystem", "web-search", "document", "codegen", "pronsole"} <= set(services)
    for name, svc in services.items():
        assert svc.get("restart") == "unless-stopped" or svc.get("<<"), name
        assert "tty" not in svc and "stdin_open" not in svc, f"{name} must run headless"
    api = services["api"]
    assert api["environment"]["NANO_RUNTIME_ADDR"] == "runtime:50050"
    # Values in `environment` override env_file: setting these here (even to an
    # interpolated empty default) would silently disable the token from .env.
    assert "NANO_API_TOKEN" not in api["environment"]
    assert "NANO_API_CORS_ORIGINS" not in api["environment"]
    assert any(str(f.get("path", f)).endswith(".env") for f in api["env_file"])
    assert api["ports"] == ["${NANO_API_BIND:-127.0.0.1}:8080:8080"]
    assert services["runtime"]["ports"] == ["127.0.0.1:50050:50050"]
    # Daemons are never published to the host: only the runtime calls them.
    for name in ("filesystem", "web-search", "document", "codegen", "pronsole"):
        assert "ports" not in services[name], name
