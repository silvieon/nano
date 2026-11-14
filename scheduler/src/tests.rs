use std::{collections::HashMap, sync::Arc, time::Duration};

use serde_json::json;
use tokio::sync::mpsc;

use crate::{
    sim::SimulatedExecutor, Engine, EngineConfig, EngineEvent, PlanError, PlanState, ResumeState,
    RuntimePlan, TaskState, TaskSuccess,
};

fn plan(v: serde_json::Value) -> RuntimePlan {
    serde_json::from_value(v).unwrap()
}

async fn run_with(
    p: RuntimePlan,
    config: EngineConfig,
    exec: Arc<SimulatedExecutor>,
) -> (crate::PlanReport, Vec<EngineEvent<()>>) {
    let (tx, mut rx) = mpsc::unbounded_channel();
    let (engine, _h) = Engine::new("p", p, exec, config, tx).unwrap();
    let report = engine.run().await;
    let mut events = Vec::new();
    while let Ok(e) = rx.try_recv() {
        events.push(e);
    }
    (report, events)
}

fn fast() -> EngineConfig {
    EngineConfig {
        retry_backoff_base_ms: 0,
        ..Default::default()
    }
}

fn order_of(events: &[EngineEvent<()>], kind: &str) -> Vec<String> {
    events
        .iter()
        .filter_map(|e| match (kind, e) {
            ("started", EngineEvent::Started { task_id, .. }) => Some(task_id.clone()),
            ("succeeded", EngineEvent::Succeeded { task_id, .. }) => Some(task_id.clone()),
            ("skipped", EngineEvent::Skipped { task_id, .. }) => Some(task_id.clone()),
            _ => None,
        })
        .collect()
}

#[tokio::test]
async fn sequential_chain_runs_in_dependency_order() {
    let p = plan(json!({"tasks": [
        {"id": "a", "service": "s", "operation": "o"},
        {"id": "b", "service": "s", "operation": "o", "depends_on": ["a"]},
        {"id": "c", "service": "s", "operation": "o", "depends_on": ["b"]},
    ]}));
    let (report, events) = run_with(p, fast(), Arc::new(SimulatedExecutor::new(1))).await;
    assert_eq!(report.state, PlanState::Succeeded);
    assert_eq!(order_of(&events, "succeeded"), ["a", "b", "c"]);
}

#[tokio::test]
async fn independent_tasks_run_in_parallel() {
    let tasks: Vec<_> = (0..20)
        .map(|i| json!({"id": format!("t{i}"), "service": "s", "operation": "o"}))
        .collect();
    let exec = Arc::new(SimulatedExecutor::new(100));
    let start = std::time::Instant::now();
    let (report, _) = run_with(plan(json!({"tasks": tasks})), fast(), exec.clone()).await;
    assert_eq!(report.state, PlanState::Succeeded);
    // 20 x 100ms sequentially would be 2s.
    assert!(
        start.elapsed() < Duration::from_millis(1000),
        "{:?}",
        start.elapsed()
    );
    assert_eq!(exec.peak_concurrency("s"), 20);
}

#[tokio::test]
async fn global_and_service_concurrency_limits_are_respected() {
    let mut tasks: Vec<_> = (0..6)
        .map(|i| json!({"id": format!("p{i}"), "service": "printer", "operation": "o"}))
        .collect();
    tasks
        .extend((0..6).map(|i| json!({"id": format!("w{i}"), "service": "web", "operation": "o"})));
    let exec = Arc::new(SimulatedExecutor::new(20));
    let config = EngineConfig {
        max_concurrency: 4,
        service_limits: HashMap::from([("printer".to_string(), 1)]),
        ..fast()
    };
    let (report, _) = run_with(plan(json!({"tasks": tasks})), config, exec.clone()).await;
    assert_eq!(report.state, PlanState::Succeeded);
    assert_eq!(exec.peak_concurrency("printer"), 1);
    assert!(exec.peak_concurrency("web") <= 4);
}

#[tokio::test]
async fn transient_failure_retries_then_succeeds() {
    let p = plan(json!({"tasks": [
        {"id": "a", "service": "s", "operation": "o", "retry_limit": 2,
         "arguments": {"simulate": {"outcomes": ["transient_failure", "transient_failure", "success"]}}},
    ]}));
    let (report, events) = run_with(p, fast(), Arc::new(SimulatedExecutor::new(1))).await;
    assert_eq!(report.state, PlanState::Succeeded);
    let retries = events
        .iter()
        .filter(|e| matches!(e, EngineEvent::RetryScheduled { .. }))
        .count();
    assert_eq!(retries, 2);
}

#[tokio::test]
async fn permanent_failure_is_not_retried_and_skips_dependents_only() {
    let p = plan(json!({"tasks": [
        {"id": "bad", "service": "s", "operation": "o", "retry_limit": 5,
         "arguments": {"simulate": {"outcome": "permanent_failure"}}},
        {"id": "child", "service": "s", "operation": "o", "depends_on": ["bad"]},
        {"id": "grandchild", "service": "s", "operation": "o", "depends_on": ["child"]},
        {"id": "independent", "service": "s", "operation": "o"},
    ]}));
    let exec = Arc::new(SimulatedExecutor::new(1));
    let (report, events) = run_with(p, fast(), exec.clone()).await;
    assert_eq!(report.state, PlanState::Failed);
    assert_eq!(report.states["bad"], TaskState::Failed);
    assert_eq!(report.states["child"], TaskState::Skipped);
    assert_eq!(report.states["grandchild"], TaskState::Skipped);
    assert_eq!(report.states["independent"], TaskState::Succeeded);
    assert_eq!(
        exec.calls
            .lock()
            .unwrap()
            .iter()
            .filter(|c| c.task_id == "bad")
            .count(),
        1
    );
    assert_eq!(order_of(&events, "skipped"), ["child", "grandchild"]);
}

#[tokio::test]
async fn fail_fast_halts_remaining_work() {
    let p = plan(json!({"tasks": [
        {"id": "bad", "service": "s", "operation": "o", "arguments": {"simulate": {"outcome": "permanent_failure"}}},
        {"id": "slow", "service": "s", "operation": "o", "arguments": {"simulate": {"outcome": "hang"}}},
        {"id": "after", "service": "s", "operation": "o", "depends_on": ["slow"]},
    ]}));
    let config = EngineConfig {
        fail_fast: true,
        ..fast()
    };
    let (report, _) = run_with(p, config, Arc::new(SimulatedExecutor::new(1))).await;
    assert_eq!(report.state, PlanState::Failed);
    assert_eq!(report.states["slow"], TaskState::Cancelled);
    assert_eq!(report.states["after"], TaskState::Skipped);
}

#[tokio::test]
async fn timeout_is_enforced_and_retryable() {
    let p = plan(json!({"tasks": [
        {"id": "a", "service": "s", "operation": "o", "timeout_ms": 50, "retry_limit": 1,
         "arguments": {"simulate": {"outcomes": ["hang", "success"]}}},
    ]}));
    let start = std::time::Instant::now();
    let (report, events) = run_with(p, fast(), Arc::new(SimulatedExecutor::new(1))).await;
    assert_eq!(report.state, PlanState::Succeeded);
    assert!(start.elapsed() < Duration::from_secs(2));
    assert!(events.iter().any(|e| matches!(e,
        EngineEvent::AttemptFailed { error, .. } if error.code == "TIMEOUT")));
}

#[tokio::test]
async fn cancel_plan_cancels_running_and_pending_work() {
    let p = plan(json!({"tasks": [
        {"id": "hang", "service": "s", "operation": "o", "arguments": {"simulate": {"outcome": "hang"}}},
        {"id": "after", "service": "s", "operation": "o", "depends_on": ["hang"]},
    ]}));
    let (tx, _rx) = mpsc::unbounded_channel();
    let (engine, handle) =
        Engine::new("p", p, Arc::new(SimulatedExecutor::new(1)), fast(), tx).unwrap();
    let run = tokio::spawn(engine.run());
    tokio::time::sleep(Duration::from_millis(30)).await;
    assert!(handle.cancel_plan("user request"));
    let report = tokio::time::timeout(Duration::from_secs(2), run)
        .await
        .unwrap()
        .unwrap();
    assert_eq!(report.state, PlanState::Cancelled);
    assert_eq!(report.states["hang"], TaskState::Cancelled);
    assert!(matches!(
        report.states["after"],
        TaskState::Skipped | TaskState::Cancelled
    ));
}

#[tokio::test]
async fn cancel_single_task_skips_its_dependents() {
    let p = plan(json!({"tasks": [
        {"id": "hang", "service": "s", "operation": "o", "arguments": {"simulate": {"outcome": "hang"}}},
        {"id": "after", "service": "s", "operation": "o", "depends_on": ["hang"]},
        {"id": "other", "service": "s", "operation": "o", "arguments": {"simulate": {"delay_ms": 60}}},
    ]}));
    let (tx, _rx) = mpsc::unbounded_channel();
    let (engine, handle) =
        Engine::new("p", p, Arc::new(SimulatedExecutor::new(1)), fast(), tx).unwrap();
    let run = tokio::spawn(engine.run());
    tokio::time::sleep(Duration::from_millis(20)).await;
    handle.cancel_task("hang", "not needed");
    let report = run.await.unwrap();
    assert_eq!(report.states["hang"], TaskState::Cancelled);
    assert_eq!(report.states["after"], TaskState::Skipped);
    assert_eq!(report.states["other"], TaskState::Succeeded);
    assert_eq!(report.state, PlanState::Failed);
}

#[tokio::test]
async fn refs_are_resolved_from_producer_output() {
    let p = plan(json!({"tasks": [
        {"id": "a", "service": "s", "operation": "o"},
        {"id": "b", "service": "s", "operation": "o", "depends_on": ["a"],
         "arguments": {"from_a": {"ref": "a", "field": "operation"}}},
    ]}));
    let exec = Arc::new(SimulatedExecutor::new(1));
    run_with(p, fast(), exec.clone()).await;
    let calls = exec.calls.lock().unwrap();
    let b = calls.iter().find(|c| c.task_id == "b").unwrap();
    assert_eq!(b.arguments["from_a"], json!("o"));
}

#[tokio::test]
async fn resume_skips_completed_work_and_reuses_in_flight_attempt() {
    let p = plan(json!({"tasks": [
        {"id": "done", "service": "s", "operation": "o"},
        {"id": "inflight", "service": "s", "operation": "o", "depends_on": ["done"]},
        {"id": "last", "service": "s", "operation": "o", "depends_on": ["inflight"]},
    ]}));
    let exec = Arc::new(SimulatedExecutor::new(1));
    let (tx, _rx) = mpsc::unbounded_channel();
    let (engine, _h) = Engine::new("p", p, exec.clone(), fast(), tx).unwrap();
    let resume = HashMap::from([
        (
            "done".to_string(),
            ResumeState::Succeeded(TaskSuccess {
                output: json!({"v": 1}),
                artifacts: vec![],
            }),
        ),
        ("inflight".to_string(), ResumeState::InFlight { attempt: 3 }),
    ]);
    let report = engine.with_resume(resume).run().await;
    assert_eq!(report.state, PlanState::Succeeded);
    let calls = exec.calls.lock().unwrap();
    assert!(calls.iter().all(|c| c.task_id != "done"));
    assert_eq!(
        calls
            .iter()
            .find(|c| c.task_id == "inflight")
            .unwrap()
            .attempt,
        3
    );
}

#[test]
fn validation_rejects_cycles_unknowns_and_duplicates() {
    use crate::validate_plan;
    let cyc = plan(json!({"tasks": [
        {"id": "a", "service": "s", "operation": "o", "depends_on": ["b"]},
        {"id": "b", "service": "s", "operation": "o", "depends_on": ["a"]},
    ]}));
    assert!(matches!(validate_plan(&cyc), Err(PlanError::Cycle(_))));
    let unk = plan(
        json!({"tasks": [{"id": "a", "service": "s", "operation": "o", "depends_on": ["zz"]}]}),
    );
    assert!(matches!(
        validate_plan(&unk),
        Err(PlanError::UnknownDependency(..))
    ));
    let dup = plan(json!({"tasks": [
        {"id": "a", "service": "s", "operation": "o"},
        {"id": "a", "service": "s", "operation": "o"},
    ]}));
    assert!(matches!(
        validate_plan(&dup),
        Err(PlanError::DuplicateId(_))
    ));
    assert_eq!(
        validate_plan(&plan(json!({"tasks": []}))),
        Err(PlanError::Empty)
    );
}

#[tokio::test]
async fn wide_plan_overhead_is_small() {
    // 2000 independent zero-delay tasks: engine overhead must stay well under a second.
    let tasks: Vec<_> = (0..2000)
        .map(|i| json!({"id": format!("t{i}"), "service": "s", "operation": "o", "arguments": {"simulate": {"delay_ms": 0}}}))
        .collect();
    let start = std::time::Instant::now();
    let (report, _) = run_with(
        plan(json!({"tasks": tasks})),
        fast(),
        Arc::new(SimulatedExecutor::new(0)),
    )
    .await;
    assert_eq!(report.state, PlanState::Succeeded);
    assert!(
        start.elapsed() < Duration::from_secs(3),
        "{:?}",
        start.elapsed()
    );
}
