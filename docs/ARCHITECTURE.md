# Nano Architecture

Nano is an agentic execution runtime built around a strict separation between semantic reasoning and deterministic execution.

The central architectural pipeline is:

```text
Human request
      |
      v
     LLM
      |
      | ExecutionGraph
      v
Plan Compiler
      |
      | RuntimePlan
      v
Rust Scheduler
      |
      | typed call
      v
Call Plane
      |
      v
Tools / Daemons / Services
      |
      | result / status / failure
      v
Scheduler / Event Store
      |
      v
Orchestrator
      |
      | replan when necessary
      v
     LLM
```

The important boundary is between the semantic representation produced by the model and the deterministic representation consumed by the runtime.

## 1. Semantic layer

The semantic layer interprets natural-language intent and produces an `ExecutionGraph`.

The LLM is responsible for:

- interpreting user intent
- decomposing work
- selecting semantic operations
- expressing dependencies
- expressing conditionals
- identifying data dependencies
- describing recovery or retry intent
- requesting replanning when execution produces information that changes the task

The LLM is not responsible for:

- thread or process scheduling
- dependency bookkeeping
- transport management
- retry timers
- tool implementation
- routine failure propagation
- maintaining durable execution state

The semantic layer terminates at a validated `ExecutionGraph`.

## 2. ExecutionGraph

`ExecutionGraph` is Nano's semantic intermediate representation.

It describes what should happen without requiring the model to know how the work will be scheduled or transported.

For example:

```text
check printer
     |
     v
printer available?
   /       \
 yes       no
 |          |
 v          v
print      fail
 |
 v
save result
```

The graph provides a stable boundary between model-specific reasoning and the rest of the runtime.

## 3. Plan compiler

The plan compiler converts an `ExecutionGraph` into a runtime-oriented `RuntimePlan`.

```text
ExecutionGraph
      |
      | compile
      v
 RuntimePlan
```

This is intentionally a separate representation.

The semantic graph can contain information useful to an agent while the runtime plan can contain only the information needed for deterministic execution.

This prevents the scheduler from becoming coupled to the details of the LLM's reasoning representation.

## 4. Rust scheduler

The scheduler owns deterministic execution.

Responsibilities include:

- task state
- dependency resolution
- readiness
- concurrency
- lifecycle transitions
- retries
- cancellation
- failure propagation
- runtime events
- dispatching calls

The scheduler should not need to ask an LLM how to perform routine runtime operations.

A failed task can therefore be handled according to explicit runtime semantics:

```text
task
 |
 +-- success -----------------> dependent tasks may run
 |
 +-- retryable failure -------> retry policy
 |
 +-- terminal failure --------> dependency failure propagation
 |
 +-- cancellation -----------> cancellation propagation
```

## 5. Call plane

The call plane is the boundary between the scheduler and concrete I/O.

Instead of embedding tool-specific implementations in the scheduler, Nano routes execution through typed service contracts.

```text
Scheduler
    |
    v
Call Plane
  / | \
 /  |  \
v   v   v
FS  printer  external service
```

The scheduler therefore operates on an execution contract containing concepts such as:

- service identity
- operation
- input
- execution identity
- status
- result
- failure

The target service owns implementation details.

This allows services to be written in different languages and run as separate processes or machines without changing the scheduler's execution model.

## 6. Tool and daemon layer

Concrete I/O lives behind services and daemons.

Examples include:

- filesystem operations
- 3D printer control
- internet/search services
- external APIs
- hardware resources
- local processes
- remote services

A service turns an abstract runtime call into actual I/O and returns structured execution information.

```text
Runtime call
    |
    v
Call Plane
    |
    v
Daemon
    |
    v
Resource
    |
    v
result / status / failure
```

## 7. Execution lifecycle

Nano treats execution as a lifecycle rather than merely an RPC request.

The intended lifecycle is:

```text
created
   |
   v
dispatched
   |
   v
running
   |
   +----> status / progress
   |
   +----> heartbeat / keepalive
   |
   +----> completed
   |
   +----> failed
   |
   +----> cancelled
```

A long-running operation should eventually be able to remain a meaningful runtime object even if the transport connection changes.

## 8. Event and execution state

Nano separates conversational state from execution state.

```text
LLM conversation != runtime execution state
```

A model conversation can end while execution continues.

A model provider can change while the execution identity remains stable.

A process can restart while durable runtime state remains available for recovery.

The event-store layer is intended to provide the persistence boundary required for this model.

## 9. Failure propagation

Failures are structured events rather than opaque exceptions.

The intended flow is:

```text
Tool
 |
 v
Daemon
 |
 v
Call Plane
 |
 v
Scheduler
 |
 +--> retry
 |
 +--> propagate dependency failure
 |
 +--> cancel dependent work
 |
 +--> emit runtime event
 |
 v
Orchestrator
```

Semantic replanning should happen only when the result cannot be handled by deterministic runtime semantics.

## 10. Replanning

The complete architecture eventually closes the loop:

```text
Human
  |
  v
LLM
  |
  v
ExecutionGraph
  |
  v
Compiler
  |
  v
RuntimePlan
  |
  v
Scheduler
  |
  v
Call Plane
  |
  v
Tool
  |
  v
Result / Failure / Discovery
  |
  v
Runtime
  |
  v
Orchestrator
  |
  v
LLM
```

The LLM is therefore not the scheduler.

It is the semantic component that can be invoked again when execution changes the information available to the system.

## 11. Distributed direction

The architecture is intended to support distributed workers:

```text
                 Scheduler
                /    |    \
               v     v     v
            Worker Worker Worker
               |     |     |
               v     v     v
             tools tools tools
```

The scheduler should eventually be able to place work based on availability, capabilities, and resource requirements without changing the semantic plan.

## 12. Resource-aware execution

Future scheduling is expected to account for resources such as:

- CPU
- memory
- GPU
- network
- exclusive hardware
- physical devices
- service availability

The purpose is to let a plan describe requirements without hard-coding a particular machine.

## 13. Artifact and data flow

Future versions will treat task outputs as explicit runtime artifacts rather than merely status messages.

```text
download
   |
   v
parse
   |
   v
transform
  / \
 v   v
doc  upload
```

This requires explicit representations for artifacts, references, schemas, ownership, and lifecycle.

## 14. Design principle

Nano's architecture can be summarized as:

> Let the model decide what should happen. Let deterministic infrastructure decide how that work executes.

The project is built around making the boundary between those responsibilities explicit, typed, observable, and eventually recoverable.
