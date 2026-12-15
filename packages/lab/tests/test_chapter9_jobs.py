import copy
import json

import pytest
from mlab import capacity, jobs
from mlab.backends import native_dag as dag

NATIVE = {"task": "9.3", "profile": dag.PROFILE}


@pytest.mark.parametrize("split,count", [("large", 613), ("small", 292)])
def test_full_trace(split, count, tmp_path):
    candidate = jobs.templates(NATIVE)["templates"][0]
    plan = dag.make_plan(split, candidate["pools"])
    assert len(plan["nodes"]) == count
    assert max(n["input_tokens"] + n["output_tokens"] for n in plan["nodes"]) > 40960
    assert any(n["gap_after_deps_ms"] for n in plan["nodes"])
    assert plan["trace_source"] == dag.TRACES[split]
    (tmp_path / "workloads").mkdir()
    (tmp_path / f"workloads/deep_research_{split}.requests.jsonl").write_bytes(b"")
    with pytest.raises(ValueError, match="trace changed"):
        dag.make_plan(split, candidate["pools"], tmp_path)


def test_native_job(monkeypatch):
    # Keep the simulator real. Only the test substitutes a short fork/join for the full trace.
    build = dag.make_plan

    def tiny(*args):
        plan = build(*args)
        plan["nodes"] = [
            {
                "node_id": name,
                "model_id": model,
                "dependencies": parents,
                "input_tokens": 64,
                "output_tokens": 2,
                "gap_after_deps_ms": 10 if parents else 0,
            }
            for name, model, parents in [
                ("a", "32B", []),
                ("b", "7B", ["a"]),
                ("c", "7B", ["a"]),
                ("d", "32B", ["b", "c"]),
            ]
        ]
        return plan

    monkeypatch.setattr(dag, "make_plan", tiny)
    candidates = jobs.templates(NATIVE)["templates"]
    candidates[0]["pools"]["7B"]["devices"][0] = "gpu1"
    candidates[1]["pools"]["7B"]["chunked_prefill_tokens"] = 32
    rows = json.loads(jobs.run("evaluate", json.dumps(dict(NATIVE, candidates=candidates, ledger=True))))[
        "results"
    ]
    assert rows[0]["status"] == "rejected" and "rank" not in rows[0]
    assert sorted(r["rank"] for r in rows[1:]) == [1, 2]
    assert rows[1]["trace_sha256"] == rows[2]["trace_sha256"]
    assert rows[1]["metrics"]["prefill_chunks"] > rows[2]["metrics"]["prefill_chunks"]
    for row in rows[1:]:
        metrics = row["metrics"]
        assert metrics["critical_path_s"] is None
        assert metrics["chain_release_wait_s"] == pytest.approx(0.02)
        assert metrics["makespan_s"] == pytest.approx(
            sum(metrics[k] for k in ("chain_release_wait_s", "chain_queue_wait_s", "chain_execution_s"))
        )
        assert metrics["observed_completion_chain"][-1]["node"] == "d"
        assert len(row["nodes"]) == 4


def test_native_config():
    config = jobs.templates(NATIVE)["templates"][2]["pools"]
    config["32B"].update(
        devices=["gpu0", "gpu1", "gpu2"], max_concurrency=6, kv_precision="FP8", kv_budget_gib=28
    )
    config["7B"].update(devices=["gpu3"], weight_precision="INT4", chunked_prefill_tokens=64)
    big, small = [p["experiment"]["strategy"] for p in dag.make_plan("large", config)["pools"]]
    assert (big["replicas"], big["max_active_requests"], big["memory"]["kv_pool_bytes"]) == (3, 6, 28 * 2**30)
    assert big["model"]["kv_bytes"] == 1 and small["model"]["kv_bytes"] == 2
    assert small["model"]["weight_bytes"] == 0.515625
    assert small["prefill_chunk_tokens"] == 64 and big["prefill_chunk_tokens"] == 512
    for invalid in ({"tp": 2}, {"max_concurrency": True}, {"replicas": 2}):
        with pytest.raises(ValueError):
            dag.make_plan("small", dict(config, **{"32B": dict(config["32B"], **invalid)}))


def test_capacity_rank():
    rows = [
        {"workload": w, "seed": s, "capacity_x": x, "meets_constraints": x > 0}
        for w, s, x in [
            ("dev", 42, 2),
            ("dev", 42, 4),
            ("dev", 42, 4),
            ("other", 42, 1),
            ("dev", 43, 1),
            ("dev", 42, 0),
        ]
    ]
    rows.append({"status": "rejected"})
    capacity.rank(rows)
    assert [r["capacity_rank"] for r in rows] == [3, 1, 1, 1, 1, None, None]


def test_capacity_job():
    payload = {"task": "9.2", "profile": "protocol-v1.21"}
    base = jobs.templates(payload)["templates"][0]
    candidates = []
    for n in [1, 4, 32]:
        candidate = copy.deepcopy(base)
        candidate["id"] = f"c{n}"
        candidate["strategy"]["deployments"][0]["model"] = "llm-0.6b"
        candidate["strategy"]["serving"]["max_concurrency"] = n
        candidates.append(candidate)
    failed, one, two = jobs.evaluate(dict(payload, candidates=candidates, capacity={"max_x": 2}))["results"]
    assert one["metrics"]["throughput_tok_s"] == two["metrics"]["throughput_tok_s"]
    assert one["metrics"]["goodput_tok_s"] == two["metrics"]["goodput_tok_s"]
    assert failed["capacity_rank"] is None and failed["capacity_x"] == 0
    assert two["capacity_capped"] and two["capacity_rank"] == 1
    assert two["capacity_x"] > 0 and two["capacity_tok_s"] > 0
    assert one["capacity_rank"] == 2 and one["capacity_x"] < two["capacity_x"]
