//! `nano-scheduler` CLI: run a RuntimePlan from stdin against the simulated
//! executor and print a human-readable trace (or JSON lines with `--json`).
//!
//! Real tool execution goes through `nano-runtime`, which embeds the same
//! engine with the gRPC call plane.

use std::{
    collections::HashMap,
    io::{self, Read},
    sync::Arc,
};

use nano_scheduler::{
    sim::SimulatedExecutor, Engine, EngineConfig, EngineEvent, PlanState, RuntimePlan,
};
use tokio::sync::mpsc;

struct Args {
    json: bool,
    config: EngineConfig,
    sim_delay_ms: u64,
}

fn parse_args() -> Result<Args, String> {
    let mut args = Args {
        json: false,
        config: EngineConfig {
            retry_backoff_base_ms: 0,
            ..Default::default()
        },
        sim_delay_ms: std::env::var("NANO_SIM_DELAY_MS")
            .ok()
            .and_then(|v| v.parse().ok())
            .unwrap_or(50),
    };
    let mut it = std::env::args().skip(1);
    while let Some(arg) = it.next() {
        let mut value = |name: &str| it.next().ok_or(format!("{name} requires a value"));
        match arg.as_str() {
            "--json" => args.json = true,
            "--fail-fast" => args.config.fail_fast = true,
            "--max-concurrency" => {
                args.config.max_concurrency = value("--max-concurrency")?
                    .parse()
                    .map_err(|e| format!("{e}"))?
            }
            "--service-limit" => {
                // --service-limit printer=1
                let v = value("--service-limit")?;
                let (svc, n) = v.split_once('=').ok_or("expected SERVICE=N")?;
                args.config
                    .service_limits
                    .insert(svc.to_string(), n.parse().map_err(|e| format!("{e}"))?);
            }
            "--retry-backoff-ms" => {
                args.config.retry_backoff_base_ms = value("--retry-backoff-ms")?
                    .parse()
                    .map_err(|e| format!("{e}"))?
            }
            "--sim-delay-ms" => {
                args.sim_delay_ms = value("--sim-delay-ms")?
                    .parse()
                    .map_err(|e| format!("{e}"))?
            }
            "-h" | "--help" => {
                println!(
                    "usage: nano-scheduler [--json] [--fail-fast] [--max-concurrency N] \
                     [--service-limit SVC=N] [--retry-backoff-ms MS] [--sim-delay-ms MS] < plan.json"
                );
                std::process::exit(0);
            }
            other => return Err(format!("unknown argument: {other}")),
        }
    }
    Ok(args)
}

#[tokio::main]
async fn main() {
    let args = match parse_args() {
        Ok(a) => a,
        Err(e) => {
            eprintln!("nano-scheduler: {e}");
            std::process::exit(2);
        }
    };

    let mut input = String::new();
    if io::stdin().read_to_string(&mut input).is_err() || input.trim().is_empty() {
        eprintln!("usage: cat runtime-plan.json | nano-scheduler");
        std::process::exit(2);
    }

    let plan: RuntimePlan = match serde_json::from_str(&input) {
        Ok(p) => p,
        Err(e) => {
            eprintln!("nano-scheduler: invalid plan JSON: {e}");
            std::process::exit(2);
        }
    };

    let tasks: HashMap<String, nano_scheduler::RuntimeTask> = plan
        .tasks
        .iter()
        .map(|t| (t.id.clone(), t.clone()))
        .collect();

    let (tx, mut rx) = mpsc::unbounded_channel();
    let executor = Arc::new(SimulatedExecutor::new(args.sim_delay_ms));
    let (engine, _handle) = match Engine::new("cli", plan.clone(), executor, args.config, tx) {
        Ok(e) => e,
        Err(e) => {
            eprintln!("nano-scheduler: invalid plan: {e}");
            std::process::exit(2);
        }
    };

    if !args.json {
        println!("=== nano scheduler ===");
        println!("plan version: {}", plan.version);
        println!("tasks: {}", plan.tasks.len());
        println!();
    }

    let runner = tokio::spawn(engine.run());

    let mut failed = Vec::new();
    let mut skipped = Vec::new();
    while let Some(event) = rx.recv().await {
        if args.json {
            println!("{}", serde_json::to_string(&event).unwrap_or_default());
        } else {
            print_trace(&event, &tasks);
        }
        match &event {
            EngineEvent::Failed { task_id, .. } => failed.push(task_id.clone()),
            EngineEvent::Skipped { task_id, .. } | EngineEvent::Cancelled { task_id, .. } => {
                skipped.push(task_id.clone())
            }
            EngineEvent::PlanFinished { .. } => break,
            _ => {}
        }
    }

    let report = runner.await.expect("engine task panicked");

    if !args.json {
        println!();
        match report.state {
            PlanState::Succeeded => println!("scheduler: plan complete"),
            PlanState::Failed => {
                println!("scheduler: plan failed; failed: {failed:?} not run: {skipped:?}")
            }
            PlanState::Cancelled => println!("scheduler: plan cancelled"),
        }
    }

    std::process::exit(match report.state {
        PlanState::Succeeded => 0,
        _ => 1,
    });
}

fn print_trace(event: &EngineEvent<()>, tasks: &HashMap<String, nano_scheduler::RuntimeTask>) {
    match event {
        EngineEvent::Ready { task_id } => println!("READY    {task_id}"),
        EngineEvent::Started {
            task_id, attempt, ..
        } => {
            if *attempt == 1 {
                let task = &tasks[task_id];
                println!(
                    "START    {}  [{}:{}]",
                    task_id, task.service, task.operation
                );
                if !task.depends_on.is_empty() {
                    println!("         depends_on: {:?}", task.depends_on);
                }
                if !task.arguments.is_null() && task.arguments != serde_json::json!({}) {
                    println!("         args: {}", task.arguments);
                }
            }
            println!("ATTEMPT  {task_id}  #{attempt}");
        }
        EngineEvent::AttemptFailed {
            task_id,
            attempt,
            error,
        } => println!(
            "FAIL     {task_id}  attempt={attempt} class={}",
            error.class.as_str()
        ),
        EngineEvent::RetryScheduled {
            task_id,
            next_attempt,
            remaining,
            ..
        } => println!("RETRY    {task_id}  next_attempt={next_attempt} remaining={remaining}"),
        EngineEvent::Succeeded { task_id, .. } => println!("DONE     {task_id}"),
        EngineEvent::Failed { task_id, .. } => println!("FAILED   {task_id}"),
        EngineEvent::Skipped { task_id, cause } => println!("SKIPPED  {task_id}  ({cause})"),
        EngineEvent::Cancelled { task_id, reason } => println!("CANCEL   {task_id}  ({reason})"),
        EngineEvent::Tool { .. } | EngineEvent::PlanFinished { .. } => {}
    }
}
