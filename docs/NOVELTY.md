# Nano: Novelty and Research Position

## Purpose

This document describes the architectural ideas Nano is exploring and identifies where those ideas may differ from existing agentic systems, workflow engines, and distributed runtimes.

It is **not a claim that every component of Nano is individually novel**.

Many individual mechanisms used by Nano are established technologies or ideas:

- DAG scheduling
- workflow execution
- RPC
- gRPC
- protobuf
- retries
- durable execution
- event logs
- tool calling
- agent planning
- distributed workers

The potentially interesting contribution is the **particular separation and composition of these mechanisms around an LLM-to-runtime boundary**.

Any stronger claim of research novelty should be made only after a current literature and systems survey.

## 1. Central research hypothesis

Nano investigates whether an agentic system can become more predictable, observable, concurrent, and recoverable by treating the LLM primarily as a **semantic compiler** rather than as the execution runtime.

The architecture is:

```text
LLM
 |
 | semantic representation
 v
ExecutionGraph
 |
 | deterministic compilation
 v
RuntimePlan
 |
 v
Scheduler
 |
 | typed call boundary
 v
Call Plane
 |
 v
Tools / Daemons
```

The research question is not whether any one of these components exists.

The question is what guarantees and engineering properties become possible when the boundaries between them are made explicit.

## 2. Potential contribution: strict semantic/runtime IR boundary

A central Nano design is the separation:

```text
ExecutionGraph
      |
      v
RuntimePlan
```

The semantic representation describes intended work.

The runtime representation describes executable work.

This creates an explicit compilation boundary between probabilistic semantic reasoning and deterministic execution.

### Why this may matter

Without such a boundary, agent frameworks can allow model-generated decisions to remain intertwined with runtime state.

Nano instead asks:

> How much of an agentic workflow can be compiled into a deterministic execution representation before the model needs to participate again?

This is an architectural hypothesis rather than a claim that intermediate representations themselves are new.

## 3. Potential contribution: agent-independent execution

Nano aims to allow the model to finish its initial planning turn while execution continues independently.

```text
LLM
 |
 v
ExecutionGraph
 |
 v
Runtime
 |
 +--> task
 +--> task
 +--> task
```

The model does not need to remain the process coordinating every operation.

This creates a distinction between:

```text
semantic lifetime
```

and:

```text
execution lifetime
```

That separation is especially relevant for long-running or physical operations.

## 4. Potential contribution: first-class call plane

Nano treats the boundary between scheduling and tools as a distinct runtime subsystem.

```text
Scheduler
    |
    v
Call Plane
    |
    +--> tool
    +--> daemon
    +--> remote service
```

The potentially interesting aspect is not RPC itself.

It is treating the call boundary as part of the runtime's execution semantics, including:

- execution identity
- status
- result
- failure
- lifecycle
- eventual heartbeat/keepalive behavior
- cancellation

This allows tool implementations to vary without requiring the scheduler to understand their internals.

## 5. Potential contribution: structured failure across layers

Nano is designed so that failures can remain structured across:

```text
tool
 |
 v
call plane
 |
 v
scheduler
 |
 v
orchestrator
```

This enables a distinction between:

```text
runtime failure
```

and:

```text
semantic uncertainty caused by runtime failure
```

A retryable network error should not necessarily trigger an LLM call.

A discovered condition that invalidates the plan may.

The architectural question is whether this separation can reduce unnecessary semantic intervention while preserving agent adaptability.

## 6. Potential contribution: execution identity independent of transport

Nano treats an execution as a durable conceptual object rather than simply as an RPC.

```text
execution identity
       |
       +--> RPC connection
       +--> daemon
       +--> scheduler state
       +--> event history
```

This is intended to support operations whose lifetime exceeds an individual request.

The concept overlaps with established durable workflow and distributed job systems; Nano's question is how to apply this model to LLM-directed execution while preserving the semantic/runtime boundary.

## 7. Potential contribution: replanning as runtime escalation

Nano distinguishes ordinary execution from semantic replanning:

```text
normal event
    |
    v
deterministic runtime handling
```

versus:

```text
semantic surprise
    |
    v
orchestrator
    |
    v
LLM
    |
    v
new plan
```

This treats the LLM as an escalation mechanism rather than the universal controller.

Again, this should be compared against existing planner/executor and agent-runtime architectures before making a stronger novelty claim.

## 8. Potential contribution: heterogeneous local execution

Nano is designed around a heterogeneous environment containing real services, repurposed hardware, physical devices, and different implementation languages.

The call plane provides a common execution abstraction without requiring those resources to be homogeneous.

The research question is whether strict runtime interfaces can provide useful agentic abstraction without hiding the resource constraints that matter for real execution.

## 9. Potential contribution: composition

The strongest potential contribution may be the combination:

```text
LLM semantic planning
        +
strict intermediary representations
        +
deterministic scheduling
        +
typed call plane
        +
persistent execution identity
        +
structured failure propagation
        +
selective semantic replanning
```

Each mechanism has substantial precedent.

The interesting claim, if supported by comparison and experimentation, would concern the behavior of the composition.

## 10. What Nano does not claim

Nano does not claim to have invented:

- agent planning
- tool calling
- DAG execution
- workflow engines
- distributed scheduling
- RPC
- gRPC
- protobuf
- retries
- heartbeats
- event stores
- durable execution
- model-provider abstraction

It also does not currently claim that its overall architecture is unprecedented.

Those conclusions require a broader and current comparison against related systems.

## 11. Questions that can be experimentally evaluated

The architecture suggests several measurable questions.

### Runtime determinism

Given the same `RuntimePlan`, does the scheduler produce the same state transitions under controlled conditions?

### Failure isolation

How often can failures be handled below the semantic layer without requiring model intervention?

### Replanning frequency

How frequently does execution actually require semantic replanning?

### Overhead

What latency and resource overhead is introduced by the intermediary representations and call plane?

### Recovery

How much execution can be recovered after worker, daemon, transport, or scheduler failure?

### Concurrency

How effectively does explicit graph structure expose parallelism compared with sequential agent loops?

### Tool portability

How easily can an existing tool be integrated when its implementation language and execution environment differ from the scheduler?

These questions can turn architectural claims into measurable engineering results.

## 12. Positioning language

For research or recruiting contexts, a defensible short description is:

> Nano explores an agent runtime architecture in which an LLM produces a strict semantic execution graph, that graph is compiled into a deterministic runtime plan, and execution proceeds through a typed call plane to independent tools and daemons. Runtime failures remain structured and can be handled deterministically before being escalated to the semantic layer for replanning.

This describes the architecture without claiming an unsupported priority or novelty result.

## 13. Future research directions

Potential future work includes:

- formalizing the guarantees provided by the IR boundary
- comparing Nano against existing agent runtimes
- measuring semantic-call reduction
- measuring recovery behavior
- evaluating distributed scheduling
- studying long-running physical tasks
- defining capability negotiation
- evaluating artifact/dataflow semantics
- testing heterogeneous hardware deployments
- investigating whether execution plans can be partially verified before dispatch

## 14. Standard for stronger novelty claims

Before describing a Nano mechanism as novel in a paper, talk, or publication, compare it against:

1. academic literature
2. established workflow systems
3. durable execution systems
4. distributed schedulers
5. agent frameworks
6. tool-use runtimes
7. planner/executor architectures
8. contemporary agent infrastructure

The comparison should distinguish:

- technically identical mechanisms
- similar mechanisms with different boundaries
- similar compositions
- genuinely different execution semantics

Nano's novelty should ultimately be established through that comparison and, where possible, experiments rather than assertion.
