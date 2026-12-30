# Network daemon (`nano_network`)

Finds out what is on the network, so Nano can use devices it has never been
told about.

- `interfaces` lists this host's addresses and the networks it may scan.
- `discover(targets?, ports?, ssdp?)` scans the network: live hosts with host name,
  hardware address (MAC) and open ports. It uses TCP connect probes on common device
  ports, the system's neighbour table (finds hosts whose ports are all closed) and
  UPnP/SSDP, and needs no root privileges. Names come from DNS, mDNS and NetBIOS; a
  host that answers none of them has no name, and `names` lists them if they disagree.
- `identify(hosts | addresses)` works out what each host is by talking to it,
  and returns entries ready for `memory.remember_many(category="devices")`:

  | Probe | Identifies |
  |---|---|
  | IPP Get-Printer-Attributes | printers (name, make/model, state, formats, `ipp://` URI) |
  | PJL `INFO ID` on 9100 | raw/JetDirect printers (`socket://` URI) |
  | Moonraker `/printer/info`, OctoPrint `/api/version` | 3D printers |
  | HTTP title / Server header keywords | routers, NAS, cameras, media devices |
  | SSH banner, RTSP, SMB, MQTT ports | computers, cameras, brokers |
  | UPnP device description | device type, friendly name, manufacturer |

- `query(protocol, address, ...)` runs one read-only query: `http`/`https`
  GET, `tcp` banner, `dns` forward/reverse, `ipp` attributes, `pjl` INFO, or
  `ssdp` search.

**Safety.** Every target must be inside `NANO_NET_ALLOWED`. The default
`auto` is loopback plus the private /24 this host is on. Public addresses are
refused unless listed explicitly. Probes are read-only and rate-limited
(`NANO_NET_CONCURRENCY`, `NANO_NET_TIMEOUT`, `NANO_NET_MAX_HOSTS`).

| Variable | Default |
|---|---|
| `NANO_NET_ALLOWED` | `auto` |
| `NANO_NET_PORTS` / `NANO_NET_EXTRA_PORTS` | 22, 80, 443, 445, 515, 554, 631, 1883, 5000, 7125, 8080, 8443, 9100 |
| `NANO_NET_IPP_PORTS` | 631 |
| `NANO_NET_RAW_PRINT_PORTS` | 9100-9102 |

In containers, TCP probes reach the LAN through NAT, but SSDP, mDNS and hardware addresses need
host networking (`hostNetwork: true` on Kubernetes, `network_mode: host` with
Docker on Linux).
