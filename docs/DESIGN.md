# Nano Design Principles

This document explains the design decisions behind Nano rather than describing every implementation detail.

## 1. The LLM is a semantic compiler, not the runtime

A conventional agent loop often looks like:

```text
LLM -> tool -> LLM -> tool -> LLM
```

Nano instead treats the model as a producer of structured intent:

```text
natural language
      |
      v
     LLM
      |
      v
ExecutionGraph
      |
      v
deterministic runtime
```

The distinction matters because scheduling, retrying, cancellation, transport, and state management do not inherently require semantic reasoning.

Keeping those operations outside the model loop makes them explicit runtime mechanisms.

## 2. Strict intermediary representations

Nano intentionally uses more than one representation.

```text
Natural language
       |
       v
ExecutionGraph
       |
       v
RuntimePlan
       |
       v
Call
```

Each representation has a narrower purpose.

### ExecutionGraph

Represents semantic intent.

### RuntimePlan

Represents executable work.

### Call

Represents a concrete invocation against an execution service.

This is more verbose than passing one generic object through the system, but it makes architectural boundaries visible and testable.

## 3. Why not let the scheduler execute tools directly?

Embedding tool implementations into the scheduler would create a growing dependency graph:

```text
scheduler
 ├── filesystem
 ├── printer
 ├── search
 ├── HTTP
 ├── database
 └── ...
```

A call plane instead gives the scheduler one stable interface:

```text
scheduler
    |
    v
call plane
    |
    +--> filesystem
    +--> printer
    +--> search
    +--> ...
```

This makes tool implementation a separate concern.

## 4. Why gRPC?

The call plane needs:

- typed contracts
- language independence
- explicit request/response schemas
- service boundaries
- streaming/lifecycle support as the design develops

gRPC and protobuf provide a practical transport and schema mechanism for those requirements.

The architectural concept is the service boundary itself; gRPC is an implementation choice for that boundary.

## 5. Why Rust for the scheduler?

The scheduler is infrastructure rather than semantic application logic.

It benefits from:

- explicit state modeling
- predictable concurrency
- strong type guarantees
- low runtime overhead
- controlled ownership of execution state

The Python layer remains useful for orchestration and model integration, while the runtime core can enforce stricter execution semantics.

## 6. Why separate execution identity from RPC identity?

A request/response connection is a transport mechanism.

A runtime task is an execution object.

Those should not necessarily have the same lifetime.

For example:

```text
RPC connection
     |
     +---- disconnect
     |
     v
runtime task continues
```

This is particularly important for physical devices, long computations, remote services, and other operations whose lifetimes exceed a normal request.

## 7. Heartbeats are not leases

A future long-running execution protocol should distinguish between:

- transport health
- execution liveness
- task ownership
- cancellation

A missed heartbeat may eventually become evidence that a task needs intervention, but a heartbeat should not simply be treated as the task's entire existence.

The runtime needs explicit lifecycle semantics.

## 8. Failure should remain structured

A tool error should not immediately become a natural-language prompt.

Instead:

```text
tool failure
     |
     v
structured call result
     |
     v
scheduler state transition
     |
     +--> retry
     +--> dependency failure
     +--> cancellation
     +--> escalation
```

Only when deterministic runtime semantics are insufficient should semantic reasoning be required.

## 9. Replanning is an escalation mechanism

The LLM should not be called for every runtime event.

Instead:

```text
ordinary runtime event
        |
        v
deterministic handling
```

and:

```text
unexpected semantic condition
        |
        v
orchestrator
        |
        v
LLM replanning
```

This makes the model an adaptive component rather than a mandatory scheduler.

## 10. Event sourcing / durable state

Execution state should eventually be recoverable independently of conversational context.

The runtime therefore needs explicit records of:

- task identity
- state transitions
- call identity
- results
- failures
- retries
- cancellation
- artifacts
- timestamps
- dependencies

The exact persistence technology can change without changing the conceptual requirement.

## 11. Resource-aware scheduling

A distributed runtime should not assume that every worker is interchangeable.

Eventually, tasks may require:

```text
GPU
specific hardware
large memory
network access
exclusive device
specific daemon capability
```

A resource-aware scheduler can treat these as constraints while leaving the semantic plan independent of machine placement.

## 12. Artifact flow as a first-class concept

Agentic workflows often manipulate data rather than merely issuing commands.

Nano therefore intends to represent:

```text
task A output
      |
      v
artifact
      |
      v
task B input
```

explicitly.

This allows data dependencies to become runtime dependencies instead of hidden conventions between tools.

## 13. Deterministic infrastructure around probabilistic reasoning

Nano does not attempt to eliminate probabilistic behavior.

Instead, it confines it.

```text
probabilistic
     |
     v
semantic interpretation
     |
 strict representation boundary
     |
     v
deterministic
     |
     v
scheduling / transport / lifecycle
```

The purpose is to make the part of the system that must be predictable as large and explicit as practical.

## 14. Why heterogeneous hardware matters

Nano is intended to run across real systems rather than assuming a homogeneous cloud environment.

The target environment may contain:

- old PCs
- repurposed servers
- hardware-specific daemons
- local GPUs
- physical devices
- network services
- mixed operating systems

The call plane and capability model are therefore intended to abstract resource differences without pretending those differences do not exist.

## 15. What Nano deliberately does not assume

Nano does not require:

- one particular LLM provider
- one model architecture
- one programming language for tools
- Kubernetes
- cloud infrastructure
- every tool to run in the scheduler process
- the LLM to remain active for the lifetime of a task

The runtime should remain useful as those implementation choices change.
