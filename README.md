# Nano

Nano is a distributed, agentic execution runtime designed to turn human-readable requests into **executable, observable, and recoverable work**.

The central design principle is a strict separation between **semantic reasoning** and **deterministic execution**. An LLM decides what work should be done; structured intermediary representations translate that intent into an execution plan; a deterministic runtime schedules the work; and concrete tools execute behind a typed service boundary.

```text
Human request
      │
      ▼
┌───────────────────┐
│       LLM         │
│ semantic reasoning│
└─────────┬─────────┘
          │
          │ ExecutionGraph
          ▼
┌───────────────────┐
│  Plan Compiler    │
│ semantic → runtime│
└─────────┬─────────┘
          │
          │ RuntimePlan
          ▼
┌───────────────────┐
│  Rust Scheduler   │
│ deterministic     │
│ execution         │
└─────────┬─────────┘
          │
          │ typed calls
          ▼
┌───────────────────┐
│    Call Plane     │
│ gRPC service      │
│ boundary          │
└─────────┬─────────┘
          │
          ▼
┌────────────────────────────┐
│ Tools / Daemons             │
│ filesystem · printer · ...  │
└────────────┬────────────────┘
             │
             │ result / status / failure
             ▼
        Runtime / Orchestrator
```

## Why Nano?

Most agentic systems place tool execution directly inside an agent loop:

```text
LLM → tool → LLM → tool → LLM → ...
```

Nano instead treats agentic reasoning and execution as separate systems:

```text
                 semantic layer
                       │
                       ▼
              ┌────────────────┐
              │ ExecutionGraph │
              └───────┬────────┘
                      │
                strict IR boundary
                      │
                      ▼
               ┌─────────────┐
               │ RuntimePlan │
               └──────┬──────┘
                      │
             deterministic layer
                      │
                      ▼
               ┌─────────────┐
               │  Scheduler  │
               └──────┬──────┘
                      │
                 call boundary
                      │
                      ▼
               ┌─────────────┐
               │  Call Plane │
               └──────┬──────┘
                      │
                      ▼
                 real systems
```

This separation provides the foundation for:

* **LLM-provider independence**
* **strict intermediary representations**
* **deterministic execution**
* **typed tool boundaries**
* **concurrent execution**
* **structured failure propagation**
* **observable execution**
* **long-running work**
* **runtime recovery**
* **distributed tool execution**
* **model-driven replanning only when semantic intervention is necessary**

---

# Architecture

Nano is divided into several layers with deliberately narrow interfaces.

## 1. Semantic layer

The semantic layer is responsible for understanding what the user wants.

```text
Natural language
       │
       ▼
      LLM
       │
       ▼
ExecutionGraph
```

The LLM is responsible for semantic decisions such as:

* interpreting the request
* decomposing work
* selecting operations
* determining semantic dependencies
* expressing conditionals
* describing retries or recovery behavior
* identifying data dependencies
* requesting replanning

The model is **not** responsible for:

* thread/process scheduling
* dependency bookkeeping
* retry timers
* transport management
* tool-specific execution
* failure propagation
* maintaining runtime state

The boundary is an explicit `ExecutionGraph`.

---

## 2. ExecutionGraph

`ExecutionGraph` is Nano's semantic intermediate representation.

It represents **what should happen**, rather than how the runtime should execute it.

For example:

```text
Check printer
     │
     ▼
Is printer available?
     │
     ├── yes ──► print file
     │              │
     │              ▼
     │          save result
     │
     └── no ───► report failure
```

The graph is validated before it enters the deterministic runtime.

This is one of Nano's central architectural boundaries:

```text
natural language
      │
      ▼
ExecutionGraph
```

The runtime does not need to understand arbitrary natural-language reasoning once this boundary has been crossed.

---

## 3. Plan compiler

The plan compiler converts the semantic graph into a runtime-oriented representation:

```text
ExecutionGraph
      │
      │ compile
      ▼
 RuntimePlan
```

The compiler is the boundary between **semantic intent** and **executable runtime behavior**.

This prevents the scheduler from needing to understand the complete semantic representation produced by the LLM.

The scheduler receives a representation designed specifically for deterministic execution.

---

## 4. Rust scheduler

The Rust scheduler owns deterministic runtime behavior.

It is responsible for:

* task state
* dependency resolution
* readiness
* concurrent execution
* task lifecycle transitions
* retries
* failure propagation
* cancellation
* runtime events
* dispatching concrete calls

Conceptually:

```text
RuntimePlan
     │
     ▼
┌─────────────────────┐
│       Scheduler     │
├─────────────────────┤
│ dependency tracking │
│ readiness           │
│ concurrency         │
│ retries             │
│ failure propagation │
│ cancellation        │
│ task state          │
└──────────┬──────────┘
           │
           ▼
       Call Plane
```

The scheduler does not become an LLM agent.

Routine runtime decisions remain deterministic.

---

# The Call Plane

The call plane is the service boundary between Nano's deterministic runtime and concrete tool implementations.

Instead of embedding tool-specific logic into the scheduler:

```text
Scheduler
 ├── filesystem code
 ├── printer code
 ├── HTTP code
 ├── search code
 └── ...
```

Nano uses a common invocation boundary:

```text
                 Scheduler
                     │
                     ▼
              ┌────────────┐
              │ Call Plane │
              └─────┬──────┘
                    /|\
                   / | \
                  ▼  ▼  ▼
             filesystem printer search
                daemon   daemon service
```

The call plane uses typed service contracts defined through protobuf/gRPC.

The scheduler therefore needs to understand only the execution contract:

```text
service
operation
input
execution identity
status
result
failure
```

rather than the implementation details of the target tool.

This allows a filesystem service written in Python and a hardware daemon written in another language to participate in the same runtime.

---

# Tools and daemons

Concrete I/O lives behind daemonized services.

The architecture is intended to support resources such as:

* filesystem operations
* 3D printers
* internet/search services
* external APIs
* hardware resources
* local processes
* remote services
* future user-defined tools

A daemon owns the implementation details of its resource.

For example:

```text
Nano Scheduler
      │
      │ ExecuteCall
      ▼
 Call Plane
      │
      │ gRPC
      ▼
Printer Daemon
      │
      ▼
Physical printer
```

Results travel back through the same typed boundary:

```text
Physical resource
      │
      ▼
Daemon
      │
      │ result / status / failure
      ▼
Call Plane
      │
      ▼
Scheduler
```

This makes concrete I/O part of the runtime's observable execution model rather than an opaque side effect of an agent loop.

---

# Failure propagation

Nano treats failure as part of the execution model.

A tool failure should not disappear inside an agent loop:

```text
tool returned an exception
```

Instead:

```text
Tool
 │
 │ failure
 ▼
Daemon
 │
 │ structured result
 ▼
Call Plane
 │
 │ execution status
 ▼
Scheduler
 │
 ├── mark task failed
 ├── prevent invalid dependents
 ├── retry if policy permits
 └── propagate failure
       │
       ▼
   Orchestrator
```

The runtime distinguishes between states such as:

* success
* retryable failure
* terminal failure
* dependency failure
* cancellation
* unavailable service
* malformed call
* execution-time error

The eventual goal is for these events to become inputs to the higher-level orchestrator, allowing the LLM to replan when semantic intervention is actually required.

---

# Long-running execution

Nano is designed around the possibility that a task may outlive an individual RPC request or process.

The call-plane protocol therefore treats execution as a lifecycle rather than a single request/response exchange:

```text
dispatch
   │
   ▼
running
   │
   ├── status updates
   ├── heartbeat / keepalive
   ├── result
   ├── failure
   └── cancellation
```

This is particularly important for:

* physical device control
* long-running computation
* file transfers
* remote services
* hardware operations

A lost transport connection should not necessarily mean that the underlying work ceased to exist.

---

# Event and runtime state

Nano separates conversational state from execution state:

```text
LLM conversation
       ≠
runtime execution state
```

A conversation may disappear, a model may be replaced, or a process may restart.

A runtime task should still have an explicit identity and lifecycle.

The event-store layer is intended to provide the durable foundation for this separation.

---

# Replanning

Agentic behavior belongs at the orchestrator boundary.

The intended complete flow is:

```text
Human request
      │
      ▼
     LLM
      │
      ▼
ExecutionGraph
      │
      ▼
   Compiler
      │
      ▼
 RuntimePlan
      │
      ▼
 Scheduler
      │
      ▼
 Call Plane
      │
      ▼
    Tool
      │
      │ result / failure / discovered fact
      ▼
 Scheduler / Event Store
      │
      ▼
 Orchestrator
      │
      ▼
     LLM
      │
      │ replan
      ▼
ExecutionGraph
```

Not every event requires an LLM call.

Routine execution remains deterministic. The model is reintroduced when execution produces information that changes what the system should do.

---

# Current status

Nano is being developed incrementally. The repository intentionally contains both implemented infrastructure and planned architecture.

### Implemented

The current implementation includes:

* Python orchestration layer
* LLM abstraction
* `ExecutionGraph` representation
* runtime-plan compilation
* Rust execution scheduler
* dependency-aware execution
* sequential execution
* parallel execution
* fan-out/fan-in
* conditionals
* retry behavior
* structured task failures
* failure propagation
* protobuf/gRPC call-plane contracts
* scheduler-to-call-plane integration
* concrete I/O service/daemon architecture
* execution status reporting
* deterministic scheduler test corpus
* end-to-end execution testing infrastructure
* configurable LLM providers
* local/OpenAI-compatible model support

These components form the current vertical slice of the runtime.

### In progress

The following pieces are actively being developed:

* richer real I/O tool implementations
* broader end-to-end failure corpus
* execution event persistence
* stronger call lifecycle semantics
* heartbeat/keepalive handling for long-running calls
* cancellation propagation
* artifact/data flow between tasks
* richer runtime observability
* orchestrator feedback from execution results
* semantic replanning after runtime failures or discoveries

### Planned

The longer-term architecture includes:

#### Durable execution

Persist task and execution state so that runtime work can survive process failures.

```text
Scheduler
    │
    ├──────────────► Event Store
    │
    ▼
Call Plane
```

This will eventually support recovery rather than requiring an entire execution graph to restart from scratch.

#### Distributed scheduling

Move from a single scheduler process toward schedulable execution across multiple runtime workers.

```text
                 Scheduler
                 /   |   \
                ▼    ▼    ▼
             worker worker worker
                │     │     │
                ▼     ▼     ▼
              calls calls calls
```

The scheduler should remain independent of where a particular task executes.

#### Tool discovery

Allow runtime services to advertise their capabilities rather than requiring every tool to be statically known.

Potentially:

```text
service
  ├── identity
  ├── capabilities
  ├── supported operations
  ├── schemas
  └── lifecycle information
```

This would allow the semantic layer to select tools based on declared capabilities while keeping actual invocation deterministic.

#### Capability negotiation

Extend tool contracts so the runtime can determine whether a particular service can satisfy an operation before dispatching it.

This becomes particularly useful once tools may exist on different machines or have different hardware/software capabilities.

#### Durable long-running calls

Strengthen the call-plane lifecycle around:

* persistent execution identity
* heartbeats
* keepalives
* progress reporting
* cancellation
* reconnecting clients
* daemon restarts
* execution recovery

The goal is to make a call a durable runtime object rather than merely an RPC request.

#### Artifact and dataflow system

Expand task outputs beyond simple status/result messages.

Future execution graphs should be able to express flows such as:

```text
download file
      │
      ▼
parse file
      │
      ▼
transform data
      │
      ├───────────────┐
      ▼               ▼
generate document   upload result
```

This requires explicit representation of artifacts, references, schemas, and ownership/lifecycle semantics.

#### Orchestrator-driven replanning

Connect runtime events back to the semantic layer so that the LLM can react to meaningful execution outcomes.

For example:

```text
planned operation
      │
      ▼
execution
      │
      ▼
unexpected result
      │
      ▼
semantic intervention
      │
      ▼
new ExecutionGraph
```

The intent is to avoid putting the LLM in the critical path for ordinary execution while still allowing it to react to genuinely novel situations.

#### Resource-aware scheduling

Eventually the scheduler should be able to reason about resource constraints such as:

* CPU
* memory
* GPU
* network
* exclusive hardware
* physical devices
* service availability

This would allow execution plans to express requirements independently of the particular machine that satisfies them.

#### Distributed deployment

Nano is intended to be deployable across heterogeneous machines and environments.

The eventual deployment model may include:

```text
                  Orchestrator
                       │
                  Scheduler
                       │
              ┌────────┼────────┐
              ▼        ▼        ▼
           Worker    Worker    Worker
              │        │        │
           tools     tools     tools
              │        │        │
           hardware hardware  services
```

Kubernetes is a possible deployment substrate, but it is not intended to be a prerequisite for the runtime architecture itself.

#### Runtime recovery

The longer-term goal is recovery at multiple levels:

```text
tool failure
     │
     ▼
retry / alternate tool
     │
     ▼
task failure
     │
     ▼
dependency recovery
     │
     ▼
plan-level recovery
     │
     ▼
LLM replanning
```

Each layer should handle failures at the lowest appropriate level before escalating to semantic reasoning.

---

# Testing

Nano's testing strategy mirrors the runtime architecture.

## Deterministic scheduler tests

The scheduler corpus exercises:

* sequential execution
* dependency resolution
* parallel execution
* fan-out/fan-in
* conditionals
* retries
* failure propagation
* recovery
* resource behavior
* artifact flow
* agentic execution patterns

These tests use deterministic representations so scheduler correctness does not depend on model nondeterminism.

## End-to-end corpus

The higher-level corpus begins with natural-language input and follows execution through the runtime:

```text
human request
     ↓
LLM
     ↓
ExecutionGraph
     ↓
compiler
     ↓
RuntimePlan
     ↓
Rust Scheduler
     ↓
Call Plane
     ↓
Tool / Daemon
     ↓
result / failure
     ↓
runtime state
```

The purpose is to test semantic preservation across the entire stack rather than testing each component in isolation.

In particular, the corpus is being expanded to verify that failures originating in concrete I/O correctly propagate through:

```text
tool
 ↓
call plane
 ↓
scheduler
 ↓
execution graph
 ↓
orchestrator
```

when the architecture requires that propagation.

---

# Running Nano

Install the Python orchestrator:

```bash
python3 -m pip install -e orchestrator
```

Run the test suite:

```bash
pytest -q -s tests
```

List deterministic execution scenarios:

```bash
python tests/run_case.py --list
```

Run a single scenario:

```bash
python tests/run_case.py <scenario>
```

With an LLM provider configured, arbitrary human input can be passed through the orchestration layer.

---

# LLM providers

Nano is intentionally provider-independent.

The model layer terminates at the `ExecutionGraph` contract:

```text
                 Nano
                   │
                   ▼
              LLMClient
             /    |    \
            /     |     \
           ▼      ▼      ▼
        hosted  local   custom
         model  model   adapter
```

Adding a new model should not require changes to:

* the Rust scheduler
* the plan compiler
* the call plane
* daemon implementations
* runtime task semantics
* event storage
* resource integrations

The adapter's responsibility ends when it produces a valid `ExecutionGraph`.

---

# Repository layout

```text
nano/
├── orchestrator/
│   └── ...
│
├── scheduler/
│   ├── Cargo.toml
│   └── ...
│
├── call-plane/
│   └── ...
│
├── daemons/
│   └── ...
│
├── event-store/
│   └── ...
│
├── proto/
│   └── ...
│
├── deploy/
│   └── ...
│
├── config/
│   └── ...
│
├── tests/
│   ├── run_case.py
│   ├── ...
│   └── fixtures/
│
└── README.md
```

---

# Design direction

Nano is being developed toward a distributed execution runtime with a strict separation between semantic reasoning, deterministic runtime behavior, and concrete I/O.

```text
┌──────────────────────────────────────────┐
│              Semantic Layer              │
│                                          │
│                 LLM                      │
│                  │                       │
│            ExecutionGraph                │
└────────────────────┬─────────────────────┘
                     │
              strict IR boundary
                     │
┌────────────────────▼─────────────────────┐
│              Runtime Layer                │
│                                           │
│              RuntimePlan                  │
│                    │                      │
│              Rust Scheduler               │
└────────────────────┬──────────────────────┘
                     │
                call boundary
                     │
┌────────────────────▼──────────────────────┐
│               I/O Layer                   │
│                                            │
│                Call Plane                  │
│                    │                       │
│          ┌─────────┼─────────┐             │
│          ▼         ▼         ▼             │
│      filesystem printer   external APIs     │
│       daemon    daemon       service        │
└────────────────────────────────────────────┘
```

The project is particularly concerned with making these boundaries explicit.

The goal is not simply to build another agent loop.

The goal is to investigate whether agentic systems can be made more **predictable, observable, concurrent, and recoverable** by separating semantic interpretation from execution and forcing each layer to communicate through strict intermediate representations.

Nano is currently a working testbed for these ideas, with the core planning, compilation, scheduling, call-plane, and execution foundations implemented and a larger distributed/recovery architecture under active development.
