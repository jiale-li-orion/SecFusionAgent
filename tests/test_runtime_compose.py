from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_long_lived_runtime_owns_task_event_plane_processes() -> None:
    compose = (ROOT / "deploy/docker-compose.yml").read_text(encoding="utf-8")
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")

    assert "task-event-dispatcher:" in compose
    assert 'command: ["python", "-m", "apps.worker.task_event_dispatcher"]' in compose
    assert "task-event-scheduler:" in compose
    assert 'command: ["python", "-m", "apps.worker.task_event_scheduler"]' in compose

    runtime_up = makefile.split("dev-runtime-up:", 1)[1].split("# Long-lived", 1)[0]
    assert "task-event-dispatcher" in runtime_up
    assert "task-event-scheduler" in runtime_up

    runtime_status = makefile.split("data-plane-status:", 1)[1].split(
        "data-plane-metrics:", 1
    )[0]
    assert "task-event-dispatcher" in runtime_status
    assert "task-event-scheduler" in runtime_status


def test_production_interactive_workers_are_isolated_from_indexing():
    compose = (ROOT / "deploy/docker-compose.production.yml").read_text(encoding="utf-8")
    indexing = compose.split("  worker:\n", 1)[1].split("\n  worker-investigation:", 1)[0]
    interactive = compose.split("  worker-investigation:\n", 1)[1].split("\n  product-web:", 1)[0]
    assert '"-Q", "indexing"' in indexing
    assert '"-Q", "investigation,enrichment"' in interactive
    assert 'SECFUSION_INVESTIGATION_WORKER_RANGE:-4,1' in interactive
    assert 'SECFUSION_INDEX_WORKER_RANGE:-8,2' in indexing
    assert 'SECFUSION_COLLECTION_WORKER_RANGE:-4,1' in compose


def test_production_bootstraps_candidate_skills_separately_from_database_and_api():
    compose = (ROOT / "deploy/docker-compose.production.yml").read_text(encoding="utf-8")
    init = compose.split("  skill-registry-init:\n", 1)[1].split("\n  api:", 1)[0]
    api = compose.split("  api:\n", 1)[1].split("\n  scheduler:", 1)[0]
    interactive = compose.split("  worker-investigation:\n", 1)[1].split("\n  product-web:", 1)[0]
    assert '"scripts.sync_skills"' in init and 'service_completed_successfully' in init
    assert "skill-registry-init:" not in api
    assert "skill-registry-init:" in interactive and "required: false" in interactive
