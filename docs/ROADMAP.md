# Nano Roadmap

Nano is being developed as a layered runtime. Work is organized around strengthening the execution substrate before expanding the semantic agent layer.

## Status legend

- **Implemented** — functioning in the current repository
- **In progress** — partially implemented or actively being integrated
- **Planned** — architectural target, not yet implemented

---

## Phase 1 — Semantic planning

### Implemented

- LLM provider abstraction
- natural-language input
- `ExecutionGraph`
- graph validation
- deterministic fixtures
- provider-independent orchestration interface

### Planned

- richer semantic schemas
- stronger plan validation
- explicit semantic preconditions/postconditions
- improved artifact declarations
- plan-version compatibility

---

## Phase 2 — Runtime compilation

### Implemented

- `ExecutionGraph` → runtime representation
- deterministic compilation boundary
- scheduler-facing runtime plans

### Planned

- richer compile-time validation
- resource requirement compilation
- artifact dependency compilation
- capability-aware plan validation
- partial-plan compilation

---

## Phase 3 — Deterministic scheduler

### Implemented

- Rust scheduler
- sequential execution
- dependency resolution
- parallel execution
- fan-out/fan-in
- conditional execution
- retries
- failure propagation
- cancellation semantics under development
- scheduler test corpus

### In progress

- richer runtime status
- stronger failure taxonomy
- execution event integration
- resource-aware scheduling

### Planned

- distributed workers
- worker registration
- task placement
- resource constraints
- worker health
- scheduling recovery
- priority and fairness policies

---

## Phase 4 — Call plane

### Implemented

- protobuf contracts
- gRPC service boundary
- scheduler-to-call-plane integration
- structured call results
- service-oriented tool execution model

### In progress

- broader concrete I/O services
- lifecycle status
- failure classification
- end-to-end call tests

### Planned

- persistent execution identity
- reconnectable calls
- cancellation propagation
- progress reporting
- heartbeat/keepalive protocol
- daemon registration
- capability discovery
- capability negotiation
- remote execution

---

## Phase 5 — Tool and daemon ecosystem

### Implemented / prototyped

- filesystem-oriented execution
- 3D printer-oriented execution
- daemonized service architecture

### Planned

- richer filesystem operations
- printer control and monitoring
- internet/search services
- HTTP/API integrations
- code execution
- document generation
- hardware services
- user-defined tool SDK
- tool capability advertisement

---

## Phase 6 — Durable execution

### In progress

- event-store architecture
- runtime event representation

### Planned

- durable task state
- execution history
- replay
- crash recovery
- scheduler restart recovery
- daemon restart recovery
- idempotent call handling
- execution reconciliation

The goal is for execution state to survive failures of individual runtime processes.

---

## Phase 7 — Long-running execution

### In progress

- execution lifecycle design
- heartbeat/keepalive semantics

### Planned

- persistent execution IDs
- status streaming
- progress updates
- reconnect support
- heartbeat monitoring
- graceful cancellation
- orphan detection
- daemon-side recovery
- long-running physical operations

A heartbeat is intended as a liveness signal, not simply as a lease representing the existence of the execution.

---

## Phase 8 — Artifact and dataflow system

### Planned

Introduce explicit artifacts as first-class runtime objects.

```text
Task A
  |
  v
Artifact
  |
  v
Task B
```

Planned capabilities include:

- artifact identities
- schemas
- references
- serialization
- ownership
- lifecycle
- persistence
- transfer between workers
- artifact-aware dependency resolution

---

## Phase 9 — Semantic replanning

### Planned

Connect execution results back to the orchestrator.

```text
Execution
    |
    v
Result / discovery / failure
    |
    v
Orchestrator
    |
    v
LLM
    |
    v
new ExecutionGraph
```

The goal is selective replanning rather than an LLM call for every runtime event.

---

## Phase 10 — Distributed execution

### Planned

Support execution across heterogeneous workers.

```text
                 Scheduler
                /    |    \
               v     v     v
            Worker Worker Worker
               |     |     |
             tools tools tools
```

Planned capabilities:

- worker registration
- worker capabilities
- resource advertisements
- task placement
- remote call routing
- worker failure detection
- task migration/recovery
- distributed artifact movement

Kubernetes may eventually be used as a deployment substrate, but Nano should not require Kubernetes for its core execution semantics.

---

## Phase 11 — Resource-aware scheduling

### Planned

Represent and schedule requirements involving:

- CPU
- memory
- GPU
- network
- exclusive hardware
- physical devices
- software capabilities
- service availability

The scheduler should place work based on requirements rather than hard-coded machine identities.

---

## Phase 12 — Observability

### In progress

- structured runtime status
- execution events

### Planned

- execution traces
- task timelines
- call-plane metrics
- daemon health
- latency measurements
- retry statistics
- failure classification
- resource utilization
- execution graph visualization
- runtime debugging tools

---

## Phase 13 — Formalization and evaluation

### Planned

Evaluate the architectural hypotheses behind Nano.

Potential experiments include:

### Semantic intervention

Measure how often execution can proceed without another LLM call.

### Runtime determinism

Measure whether identical runtime plans produce equivalent state transitions.

### Failure recovery

Measure recovery across:

- tool failures
- daemon failures
- transport failures
- scheduler restarts
- worker failures

### Concurrency

Compare graph-exposed parallelism with sequential agent execution.

### Integration cost

Measure the work required to integrate tools implemented in different languages or running on different machines.

### Distributed execution

Measure scheduling and recovery behavior across heterogeneous workers.

---

# Long-term architecture

The intended mature architecture is:

```text
                         ┌──────────────┐
                         │ Human / API  │
                         └──────┬───────┘
                                │
                                v
                         ┌──────────────┐
                         │     LLM      │
                         │   semantic   │
                         │   planning   │
                         └──────┬───────┘
                                │
                         ExecutionGraph
                                │
                         strict IR boundary
                                │
                                v
                         ┌──────────────┐
                         │   Compiler   │
                         └──────┬───────┘
                                │
                          RuntimePlan
                                │
                                v
                    ┌──────────────────────┐
                    │      Scheduler       │
                    │                      │
                    │ dependencies        │
                    │ concurrency         │
                    │ retries              │
                    │ resources            │
                    │ recovery             │
                    └──────────┬───────────┘
                               │
                          typed call
                               │
                               v
                    ┌──────────────────────┐
                    │      Call Plane      │
                    └──────────┬───────────┘
                               │
             ┌─────────────────┼─────────────────┐
             v                 v                 v
        filesystem         hardware          services
          daemon             daemon            daemon
             │                 │                 │
             └─────────────────┼─────────────────┘
                               │
                               v
                        results / events
                               │
                               v
                       ┌──────────────┐
                       │ Event Store  │
                       └──────┬───────┘
                              │
                              v
                       ┌──────────────┐
                       │ Orchestrator │
                       └──────┬───────┘
                              │
                         replan when
                         semantically
                           required
                              │
                              v
                             LLM
```

The long-term objective is not to make the LLM responsible for more of the runtime.

It is to make the boundary between **reasoning and execution** strong enough that each side can become more capable independently.
