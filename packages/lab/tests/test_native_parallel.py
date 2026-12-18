"""Agent placement, native simulator parity, and the boundaries of the HTTP and hardware paths."""

import json
import threading
from dataclasses import replace

import pytest
from mlab import jobs, service, service_gpu
from mlab.backends import local, native_dag
from mlab.backends import native_parallel as native
from mlab.backends.simulator_backend import request_bytes
from mlab.backends.simulator_http import (
    SimulatorAPIError,
    SimulatorHTTPClient,
    SimulatorInProcessClient,
)
from mlab.backends.simulator_profiles import service_settings
from mlab.contracts import Candidate
from mlab.contracts.simulator import RunRequest, check_exchange
from mlab.core.io import LabError, hashed, load
from mlab.core.workspace import Lab, initialize
from mlab.web import exploration, lab_tools, views
from mlab.web.course import Course
from mlab.worker import work

PROFILE = {"profile": native.PROFILE, "task": "9.2"}
ORDER = ["gpu3", "gpu1", "gpu4", "gpu5", "gpu2", "gpu7", "gpu0", "gpu6"]


def example(lab, name="tp2_pp2"):
    return load(lab.root / f"task/examples/candidates/{name}.yaml")


def payload(lab, candidate):
    spec = lab.make_spec(lab.validate_candidate(candidate), 42, 0, "development")
    return request_bytes(lab.root, spec, "test", lab.config["simulator_service"])


@pytest.fixture(scope="module")
def endpoint():
    from mlsys_sim.agent_service import create_agent_server

    with create_agent_server(0) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join(timeout=5)


@pytest.mark.parametrize("task,name", [("9.2", "tp8"), ("9.2", "tp2_pp2"), ("9.3", "tp2_pp2")])
def test_http_inprocess_and_raw_job_agree(endpoint, task, name):
    with jobs._exercise(task, native.PROFILE) as lab:
        raw = payload(lab, example(lab, name))
    local_client = SimulatorInProcessClient(protocol=native.SCHEMA)
    http_client = SimulatorHTTPClient(endpoint, protocol=native.SCHEMA)
    assert http_client.catalog() == local_client.catalog()
    actual = http_client.simulate(raw)
    assert actual["result"]["status"] == "succeeded"
    assert actual["result"] == local_client.simulate(raw)["result"]
    job = jobs.simulate({"requests": [raw.decode()]})["results"][0]
    assert job["status"] == 200
    assert json.loads(job["response"]) == json.loads(actual["response_bytes"])


@pytest.mark.parametrize("http", [False, True])
def test_agent_draft_to_worker_preserves_replica_stage_and_rank_order(tmp_path, monkeypatch, endpoint, http):
    if http:
        monkeypatch.setattr("mlab.backends.simulator_http.inprocess_available", lambda: False)
    course = Course(tmp_path)
    course.ensure(
        "mlsys",
        simulator_profile=native.PROFILE,
        simulator_url=endpoint if http else None,
    )
    assert [task["task"] for task in course.tasks()] == ["9.2", "9.3"]
    root = tmp_path / course.create("9.2")
    draft = lab_tools.example_draft(
        root,
        {
            "variants": [
                {
                    "id": "two_replicas",
                    "template_id": "baseline",
                    "changes": [
                        {"field": "deployments.0." + key, "value": json.dumps(value)}
                        for key, value in [
                            ("parallel.tp", 2),
                            ("parallel.pp", 2),
                            ("replicas", 2),
                            ("devices", ORDER),
                        ]
                    ],
                }
            ]
        },
    )
    experiment = exploration.action(root, "create", draft)
    monkeypatch.setattr(local, "launch", lambda *args: 123456789)
    exploration.action(
        root,
        "simulate",
        {
            "workflow": experiment["id"],
            "revision": experiment["revision"],
            "confirm": True,
        },
    )
    work(root, "sim_0001")
    lab = Lab(root)
    try:
        result, spec = lab.result("sim_0001")
        assert result["status"] == "succeeded"
        assert result["backend"]["service_source"] == ("http" if http else "inprocess")
        assert result["evidence_level"] == "simulated"
        assert result["metrics"]["critical_path_s"] is None
        assert {d["device_id"] for d in result["metrics"]["per_device"]} == set(ORDER)
        assert all(d["kv_pool_reserved_bytes"] == 8 * 2**30 for d in result["metrics"]["per_device"])
        folder = root / lab.store.get("run", "sim_0001")["folder"]
        manifest = load(folder / "manifest.json")
        assert manifest["effective_config"] == spec["strategy"]
        assert manifest["provenance"]["protocol"] == native.SCHEMA
        assert manifest["provenance"]["experiment_sha256"] == native.EXPERIMENT_SHA256
        assert manifest["provenance"]["input_sha256"] == hashed(folder / "simulator-request.json")
        rows = views.run_requests(lab, "sim_0001")["rows"]
        assert {r["replica_index"] for r in rows} == {0, 1}
        for r in rows:
            start = 4 * r["replica_index"]
            assert r["device_ids"] == ORDER[start : start + 4]
        assert lab.hardware_budget()["remaining"] == 0
        with pytest.raises(LabError, match="simulation only"):
            lab.measure_new(exploratory=True)
    finally:
        lab.close()


@pytest.mark.parametrize(
    "name,tp,pp",
    [
        ("baseline", 1, 1),
        ("tp2", 2, 1),
        ("pp2", 1, 2),
        ("tp2_pp2", 2, 2),
        ("tp8", 8, 1),
    ],
)
def test_open_loop_matches_native_simulate(name, tp, pp):
    import mlsys_sim as sim
    from mlsys_sim import agent_parallel

    with jobs._exercise("9.2", native.PROFILE) as lab:
        raw = payload(lab, example(lab, name))
    request = native.NativeRequest.model_validate_json(raw)
    data = json.loads(raw)
    pool = agent_parallel.make_pool(
        data, data["strategy"]["deployments"][0], data["strategy"]["serving"], 1_000_000
    )
    assert (
        pool.strategy.tensor_parallel_size,
        pool.strategy.pipeline_parallel_size,
    ) == (tp, pp)
    assert pool.strategy.pipeline_p2p == (pp > 1)
    assert len(pool.infra.devices) == tp * pp
    assert pool.infra.communication_costs == agent_parallel.experiment().infra.communication_costs
    assert {cost.world_size for cost in pool.infra.communication_costs if cost.primitive == "allreduce"} == {
        2,
        4,
        8,
    }
    workload = tuple(
        sim.RequestSpec(
            request_id=r.request_id,
            arrival_ms=r.arrival_ms,
            input_tokens=r.input_tokens,
            output_tokens=r.output_tokens_target,
        )
        for r in request.workload.requests
    )
    expected = sim.simulate(replace(pool, workload=workload))
    actual = SimulatorInProcessClient(protocol=native.SCHEMA).simulate(raw)
    assert actual["result"]["status"] == "succeeded"
    observations = {r["request_id"]: r for r in actual["result"]["observations"]}
    for r in expected.requests:
        row = observations[r["request_id"]]
        assert row["first_token_ms"] == pytest.approx(r["first_token_ms"])
        assert row["finished_ms"] == pytest.approx(r["completion_ms"])
    if tp * pp > 1:
        response = native.NativeResponse.model_validate_json(actual["response_bytes"])
        response.requests[0].device_ids.pop()
        with pytest.raises(ValueError, match="placement"):
            check_exchange(raw, request, response)


def test_dag_dependencies_separate_pools_and_disclosed_extrapolation():
    with jobs._exercise("9.3", native.PROFILE) as lab:
        candidate = example(lab)
        raw = payload(lab, candidate)
        candidate["strategy"]["deployments"][1]["devices"][0] = "gpu0"
        with pytest.raises(ValueError, match="exclusive"):
            lab.validate_candidate(candidate)
    result = SimulatorInProcessClient(protocol=native.SCHEMA).simulate(raw)["result"]
    assert result["status"] == "succeeded"
    assert result["calibration"]["kind"] == "extrapolated"
    rows = {row["request_id"]: row for row in result["observations"]}
    assert rows["plan"]["device_ids"] == ["gpu0", "gpu1", "gpu2", "gpu3"]
    for node in rows.values():
        if node["depends_on"]:
            ready = (
                max(rows[parent]["finished_ms"] for parent in node["depends_on"]) + node["gap_after_deps_ms"]
            )
            assert node["ready_ms"] == pytest.approx(ready)
        if node["deployment_model"] == "qwen3-0.6b":
            assert node["device_ids"] == [f"gpu{4 + node['replica_index']}"]


def test_time_limit_static_oom_and_changed_experiment_are_distinct():
    with jobs._exercise("9.2", native.PROFILE) as lab:
        raw = payload(lab, example(lab))
    client = SimulatorInProcessClient(protocol=native.SCHEMA)
    data = json.loads(raw)
    data["execution"]["max_simulated_ms"] = 0.1
    limited = client.simulate(json.dumps(data).encode())["result"]
    assert limited["status"] == "timed_out" and limited["failure_class"] == "timeout"
    assert limited["observations"][1]["status"] == "not_started"
    assert limited["observations"][1]["ready_ms"] is None
    data = json.loads(raw)
    data["strategy"]["serving"]["kv_budget_gib"] = 48
    failed = client.simulate(json.dumps(data).encode())["result"]
    assert failed["status"] == "failed" and failed["failure_class"] == "oom"
    assert (
        failed["metrics"]["vram_peak_gib"] is None
        and "per_device.physical_peak_bytes" in failed["unsupported_fields"]
    )
    assert len(failed["observations"]) == 12
    data["experiment_sha256"] = "sha256:" + "0" * 64
    with pytest.raises(SimulatorAPIError, match="experiment changed"):
        client.simulate(json.dumps(data).encode())


def test_profile_requires_v2_and_never_goes_to_a_gpu(tmp_path, monkeypatch):
    monkeypatch.setattr(
        SimulatorHTTPClient,
        "catalog",
        lambda self: {"schema": "mlsys.agent.catalog.v1"},
    )
    with pytest.raises(LabError, match="/v2/catalog"):
        service_settings("http://127.0.0.1:8877", native.PROFILE)
    with pytest.raises(LabError, match="9.2 and 9.3"):
        initialize(tmp_path / "unsupported", "9.1", simulator_profile=native.PROFILE)
    assert not (tmp_path / "unsupported").exists()
    with pytest.raises(service_gpu.NotMeasurable):
        service_gpu.prepare(PROFILE)
    with jobs._exercise("9.2", native.PROFILE) as lab:
        baseline = example(lab, "baseline")
        candidate = example(lab)
        data = json.loads(payload(lab, candidate))
        data["schema"] = "mlab.simulator.v1"
        del data["experiment_sha256"]
        with pytest.raises(ValueError):
            RunRequest.model_validate(data)
        for parallel in (
            {"tp": True, "pp": 2},
            {"tp": 1},
            {"tp": 2, "pp": 1, "degree": 2},
        ):
            candidate["strategy"]["deployments"][0]["parallel"] = parallel
            with pytest.raises(ValueError):
                Candidate.model_validate(candidate)
    with jobs._exercise("9.2") as lab:
        assert "tensor_parallel" not in local.LocalBackend(lab.root, "mlsys").capabilities(None).mechanisms
        with pytest.raises(LabError, match=native.PROFILE):
            lab.validate_candidate(baseline)
    monkeypatch.setattr("mlab.backends.simulator_http.inprocess_available", lambda: False)
    with pytest.raises(LabError, match="updated simulator"):
        service_settings(profile=native.PROFILE)


def test_changed_holdout_is_validated_again_before_execution():
    settings = {**PROFILE, "task": "9.3"}
    candidate = jobs.templates(settings)["templates"][0]
    candidate["strategy"]["serving"].update(continuous_batching=False, max_concurrency=1)
    row = jobs.evaluate({**settings, "candidates": [candidate], "workloads": ["one_dimension_change"]})[
        "results"
    ][0]
    assert row["status"] == "rejected" and "FIFO" in row["error"]["message"]


@pytest.mark.parametrize(
    "overrides",
    [
        {"deployments.parallel.tp": 2},
        {"deployments.parallel.tp": 3, "deployments.devices": ORDER[:3]},
        {"deployments.parallel.pp": 2, "deployments.devices": ["gpu0", "gpu0"]},
        {"deployments.parallel.pp": 2, "deployments.devices": ["gpu0", "gpu8"]},
        {"deployments.parallel.pp": 2, "deployments.devices": ORDER[:4]},
        {
            "deployments.replicas": 2,
            "deployments.parallel.tp": 2,
            "deployments.devices": ORDER[:2],
        },
        {"serving.continuous_batching": False},
    ],
)
def test_compose_rejects_invalid_placement_before_reporting_memory(overrides):
    with pytest.raises(service.ServiceError):
        service.compose({**PROFILE, "overrides": overrides})


def test_service_design_compose_capacity_and_legacy_preflight():
    settings = {
        **PROFILE,
        "overrides": {
            "deployments[0].parallel.tp": 2,
            "deployments[0].parallel.pp": 2,
            "deployments[0].devices": ORDER[:4],
        },
    }
    assert service.hardware(PROFILE)["gpus"] == 8
    compose = service.compose(settings)
    assert compose["gpus_used"] == 4 and "fits_memory" not in compose
    design = service.design({**settings, "capacity": {"max_x": 2}})
    assert design["status"] == "succeeded"
    assert "capacity_x" in design
    assert design["deployments"] == compose["placement"]
    assert [d["device_id"] for d in design["per_device"]] == ORDER[:4]
    with pytest.raises(service.ServiceError, match="tensor_parallel"):
        service.compose(
            {
                "task": "9.2",
                "overrides": {
                    "deployments.parallel.kind": "tp",
                    "deployments.parallel.degree": 2,
                },
            }
        )


def test_chapter_dag_pp_is_optional_and_uses_complete_replica_groups():
    from mlsys_sim.dag import simulate_dag

    pools = native_dag.templates()["templates"][0]["pools"]
    pools["32B"].update(tp=1, pp=2)
    plan = native_dag.make_plan("small", pools)
    first, second = [p["experiment"]["strategy"] for p in plan["pools"]]
    assert (first["pipeline_parallel_size"], first["replicas"]) == (2, 1)
    assert (second["pipeline_parallel_size"], second["replicas"]) == (1, 2)
    plan["nodes"] = [
        {
            "node_id": m,
            "model_id": m,
            "input_tokens": 60,
            "output_tokens": 2,
            "dependencies": [],
        }
        for m in ["32B", "7B"]
    ]
    assert simulate_dag(plan)["status"] == "COMPLETED"
    pools["32B"]["tp"] = 2
    with pytest.raises(ValueError, match="complete"):
        native_dag.make_plan("small", pools)
