# Kubernetes deployment

`./nanoctl up --target k8s` does all of this. By hand:

```bash
docker build -f deploy/docker/runtime.Dockerfile -t nano/runtime:0.2.0 .
docker build -f deploy/docker/daemons.Dockerfile -t nano/daemons:0.2.0 .
docker build -f deploy/docker/api.Dockerfile     -t nano/api:0.2.0 .
docker build -f deploy/docker/browser.Dockerfile -t nano/browser:0.2.0 .
docker build -f deploy/docker/shell.Dockerfile   -t nano/shell:0.2.0 .
# Push the images to a registry your cluster can pull from, or load them into
# a local cluster (kind load docker-image …, minikube image load …).

kubectl apply -f deploy/kubernetes/base/namespace.yaml
kubectl -n nano create secret generic nano-api --from-literal=token="$(openssl rand -hex 24)"
kubectl -n nano create secret generic nano-llm   --from-literal=base-url=https://api.example.com/v1 --from-literal=model=<model> --from-literal=api-key=<key>
kubectl label node <printer-host> nano.dev/printer-host=true   # only if you run the pronsole adapter
kubectl apply -k deploy/kubernetes/base
kubectl -n nano rollout status statefulset/nano-runtime deploy/nano-api

# Frontend / HTTP clients
kubectl -n nano port-forward svc/nano-api 8080:8080
curl -H "Authorization: Bearer <token>" http://127.0.0.1:8080/v1/services

# CLI (gRPC)
kubectl -n nano port-forward svc/nano-runtime 50050:50050
nano services
```

`nano-api` is required: the API pods wait until it exists. `nanoctl` creates it
and prints the token if the cluster has none. `nano-llm` is optional. Without `nano-llm`,
`POST /v1/requests` returns 503, but submitting graphs still works. To serve a
frontend from outside the cluster, start from `ingress.example.yaml` (it
turns off proxy buffering for SSE) and set `NANO_API_CORS_ORIGINS` on the
`nano-api` Deployment.

Every component also runs without Kubernetes (`deploy/docker/compose.yaml` or
plain processes). Kubernetes is a substrate, not a dependency.

## Layout: one durable object shard per pod

```text
            frontend ──► Ingress (optional) ──► Service nano-api (ClusterIP :8080)
                                                 Deployment nano-api (2+ replicas, stateless)
                                                         │ gRPC
                         Service nano-runtime (ClusterIP :50050)
                                     │
                     StatefulSet nano-runtime (1 replica, PVC: event store)
                                     │  rendezvous(object_key) → pod
        ┌───────────────┬────────────┴────────┬──────────────────┐
nano-web-search-0  nano-web-search-1   nano-filesystem-0   nano-pronsole-0 (printer host)
   PVC: journal       PVC: journal      PVC: journal + shared  PVC: journal, hostPath socket
        └── headless Service nano-web-search ──┘
```

| Resource | Why |
|---|---|
| **StatefulSet per daemon** | Stable pod identity (`nano-<svc>-<n>`). A durable object's owner is the same pod across restarts and rescheduling. |
| **Headless Service** | Per-pod DNS: `nano-<svc>-<n>.nano-<svc>.nano.svc.cluster.local`. The runtime addresses shards directly instead of load-balancing. |
| **volumeClaimTemplate `state`** | Each pod's journal (executions, events) and durable object storage. A restarted pod replays results, resumes `resumable` work, and keeps `ctx.storage`. |
| **PVC `nano-workspace`** | One workspace that the filesystem, shell, browser and document (read-only) pods all mount at `/data/workspace`. See below. |
| **nano-api Deployment** | Stateless HTTP/JSON + SSE gateway for frontends, scaled horizontally. All state lives in the runtime. Readiness tracks the runtime's reachability. |
| **Runtime StatefulSet, 1 replica** | Single writer of the SQLite event store. In-flight plans resume after a restart. |
| **gRPC probes** | Runtime and daemons serve `grpc.health.v1`. |
| **NetworkPolicy** | Daemons accept traffic only from the runtime. The runtime accepts traffic only from pods in the namespace (`nano-api`, debug pods). The codegen pod's egress is limited to DNS and HTTPS. |
| **securityContext** | Non-root, read-only root filesystem, all capabilities dropped. |

## The shared workspace

A file that one tool writes is there for the next: the browser downloads a PDF,
the shell converts it, the filesystem tools read the result.

The claim is `ReadWriteOnce`, which every cluster offers and which means one
*node*. The pods that mount it therefore have an affinity to each other and run on
the same node. If that node is lost, all of them wait until the volume can be attached
elsewhere. With storage that several nodes can mount (NFS, CephFS, EFS, ...), change
the claim to `ReadWriteMany` in an overlay and drop the affinity.

## Scheduled tasks

`nano-schedule` keeps the time. Leave it at one replica: two would run every task
twice. Times are in the `TZ` of its pod, `Etc/UTC` in the base; set yours in an overlay.

## Routing configuration

`runtime.yaml` holds the runtime ConfigMap. Each service is described by its
StatefulSet:

```toml
[services.web-search]
statefulset = { name = "nano-web-search", service = "nano-web-search", namespace = "nano", replicas = 2, port = 50061 }
```

The runtime expands this to the pod DNS names and routes each `object_key` to
one of them with rendezvous hashing. Check the expansion with:

```bash
kubectl -n nano exec nano-runtime-0 -- nano-runtime --check-config
```

### Scaling a daemon

Change the StatefulSet `replicas` **and** the matching `replicas` in the
runtime ConfigMap, then restart the runtime. `tests/k8s` fails if the two
disagree. Rendezvous hashing moves only about 1/N of object keys when scaling
from N-1 to N shards.

A moved key starts with empty `ctx.storage` on its new shard. For daemons
whose per-object state matters (e.g. pronsole), keep one replica per physical
resource and pin it with a nodeSelector.

## Secrets

Secrets are referenced by name, never stored in ConfigMaps. All but the first are optional:

- `nano-api` / `token`: bearer token for the HTTP API
- `nano-llm` / `provider`, `base-url`, `model`, `api-key`: planner (nano-api) and codegen
- `nano-web-search` / `brave-api-key`
- filesystem remotes: mount credentials and reference them from
  `filesystem.toml` (`key_file`, `token_env`).

A model served inside the cluster is planned for one step at a time if its host is a
bare service name or ends in `.svc` or `.cluster.local`. For any other name, set
`NANO_LLM_PLANNING=steps` on the api and agents pods in an overlay.

## Local ↔ remote file transfer

Disabled in the default ConfigMap (`[transfer] allow_push/allow_pull = false`).
Enable it in an overlay, together with the remotes you want to allow.
