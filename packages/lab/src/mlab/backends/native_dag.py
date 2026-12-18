"""Chapter 9.3: immutable course workload and independently configured model pools."""

import hashlib
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from ..contracts.simulator import Workload
from ..core.io import ROOT

TASK = ROOT / "tasks/9.3-dag"
TRACES = {
    "large": "f5a20ecdb114ed909fd1cc5b41ced14b36252f296dddc9d2c0d5160ddb84edf4",
    "small": "6700a1cc9948a0833153fe0ff2b7eebf84f35ffbd27386fbdb557aaf6c45b547",
}
MODELS = {"llm-32b": "32B", "llm-7b": "7B"}
WEIGHTS = {
    "BF16": (2, "bfloat16", "none"),
    "FP8": (1, "float8_e4m3", "fused"),
    "INT4": (0.515625, "auto", "fused"),
}


class Pool(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    devices: list[Literal["gpu0", "gpu1", "gpu2", "gpu3"]] = Field(min_length=1, max_length=4)
    tp: int = Field(ge=1, le=4)
    pp: int = Field(default=1, ge=1, le=4)
    weight_precision: Literal["BF16", "FP8", "INT4"]
    kv_precision: Literal["BF16", "FP8"]
    kv_budget_gib: int = Field(ge=1, le=48)
    max_concurrency: int = Field(ge=1, le=64)
    chunked_prefill_tokens: int = Field(ge=1, le=4096)


def make_plan(split, config, task=TASK):
    raw = (task / f"workloads/deep_research_{split}.requests.jsonl").read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    if sha != TRACES[split]:
        raise ValueError("Frozen DAG trace changed")
    workload = Workload(
        mode="dag",
        requests=[json.loads(line) for line in raw.splitlines()],
        source_sha256="sha256:" + sha,
    )
    nodes = [
        {
            "node_id": r.request_id,
            "model_id": MODELS[r.target_model],
            "input_tokens": r.input_tokens,
            "output_tokens": r.output_tokens_target,
            "release_ms": r.arrival_ms or 0,
            "dependencies": r.depends_on,
            "gap_after_deps_ms": r.gap_after_deps_ms,
        }
        for r in workload.requests
    ]
    if set(config) != set(MODELS.values()):
        raise ValueError("Expected exactly 32B and 7B pools")
    pools = json.loads((task / "native/pools.json").read_text())
    used = set()
    for pool in pools:
        settings = Pool.model_validate(config[pool["model_id"]])
        devices = settings.devices
        width = settings.tp * settings.pp
        if len(set(devices) - used) != len(devices) or len(devices) % width:
            raise ValueError("Each replica needs a complete, exclusive TP × PP group")
        used.update(devices)
        exp = pool["experiment"]
        infra = exp["infra"]
        infra["devices"] = [dict(infra["devices"][0], id=device) for device in devices]
        strategy = exp["strategy"]
        strategy.update(
            tensor_parallel_size=settings.tp,
            pipeline_parallel_size=settings.pp,
            replicas=len(devices) // width,
            max_active_requests=settings.max_concurrency,
            max_batch_size=max(8, settings.max_concurrency),
            prefill_chunk_tokens=settings.chunked_prefill_tokens,
        )
        strategy["memory"]["kv_pool_bytes"] = settings.kv_budget_gib * 2**30
        size, dtype, dequant = WEIGHTS[settings.weight_precision]
        kv = settings.kv_precision == "FP8"
        strategy["model"].update(
            weight_bytes=size,
            weight_dtype=dtype,
            weight_dequant=dequant,
            kv_bytes=1 if kv else 2.0,
            kv_dtype="float8_e4m3" if kv else "bfloat16",
        )
    return {
        "schema_version": 1,
        "trace_source": sha,
        "nodes": nodes,
        "pools": pools,
        "execution": pools[0]["experiment"]["execution"],
    }


PROFILE = "native-dag-v1"
SPLITS = {"development": "large", "second_trace": "small"}


def templates():
    return {
        "task": {
            "id": "9.3",
            "objective": {"metric": "makespan_s", "direction": "min"},
            "constraints": [{"metric": "completion_rate", "op": ">=", "value": 1}],
            "holdouts": ["second_trace"],
            "workload_mode": "dag",
            "decision_space": Pool.model_json_schema(),
        },
        "profile": {
            "id": PROFILE,
            "notice": "Four assumed 48 GiB GPUs, uncalibrated. Quality not evaluated.",
        },
        "templates": json.loads((TASK / "native/candidates.json").read_text()),
    }


def summarize(result):
    import math
    import statistics

    nodes = result["nodes"]
    completed = sum(n["status"] == "COMPLETED" for n in nodes)
    metrics = {
        "critical_path_s": None,
        "completion_rate": completed / len(nodes),
        "preemption_count": sum(n.get("preemption_count", 0) for n in nodes),
        "recomputed_tokens": sum(n["recomputed_tokens"] for n in nodes),
        "prefill_chunks": sum(n["prefill_chunks"] for n in nodes),
    }
    for model in MODELS.values():
        group = [n for n in nodes if n["model_id"] == model]
        waits = [n["queue_wait_ms"] for n in group if n["queue_wait_ms"] is not None]
        devices = [d for d in result["devices"] if d["model_id"] == model]
        metrics[model] = {
            "requests": len(group),
            "median_queue_s": statistics.median(waits) / 1000 if waits else None,
            "utilization_pct": {
                d["device_id"]: 100 * d["utilization"] if d["utilization"] is not None else None
                for d in devices
            },
            "peak_kv_gib": {d["device_id"]: d["peak_kv_used_bytes"] / 2**30 for d in devices},
        }
    if result["status"] != "COMPLETED":
        return metrics
    by_id = {n["node_id"]: n for n in nodes}
    chain = [by_id[i] for i in result["critical_path"]["nodes"]]
    release = sum(result["critical_path"]["release_wait_ms"])
    queue = sum(n["queue_wait_ms"] for n in chain)
    execution = sum(n["completion_ms"] - n["first_compute_start_ms"] for n in chain)
    if (
        completed != len(nodes)
        or not result["resources_drained"]
        or not math.isclose(release + queue + execution, result["makespan_ms"], abs_tol=1e-6)
    ):
        raise ValueError("Incomplete native DAG ledger or inconsistent completion chain")
    metrics.update(
        makespan_s=result["makespan_ms"] / 1000,
        chain_release_wait_s=release / 1000,
        chain_queue_wait_s=queue / 1000,
        chain_execution_s=execution / 1000,
        observed_completion_chain=[
            {"node": n["node_id"], "pool": n["model_id"], "queue_s": n["queue_wait_ms"] / 1000} for n in chain
        ],
    )
    return metrics


def evaluate(payload):
    import mlsys_sim
    from mlsys_sim.dag import simulate_dag

    from ..jobs import MAX_EVALUATIONS, JobError

    candidates = payload.get("candidates")
    workloads = payload.get("workloads", ["development"])
    if (
        payload.get("task") != "9.3"
        or payload.get("seeds", [42]) != [42]
        or set(payload) - {"profile", "task", "candidates", "seeds", "workloads", "ledger"}
        or type(payload.get("ledger", False)) is not bool
        or not isinstance(workloads, list)
        or not workloads
        or not all(isinstance(w, str) and w in SPLITS for w in workloads)
        or len(set(workloads)) != len(workloads)
        or not isinstance(candidates, list)
        or not candidates
    ):
        raise JobError(
            "E_SCHEMA",
            "native-dag-v1 needs task 9.3, seed 42, candidates and development or second_trace",
        )
    if len(candidates) * len(workloads) > MAX_EVALUATIONS:
        raise JobError("E_BUDGET", f"At most {MAX_EVALUATIONS} native DAG runs per job")
    rows = []
    ids = set()
    for candidate in candidates:
        if (
            not isinstance(candidate, dict)
            or set(candidate) != {"id", "pools"}
            or not isinstance(candidate["id"], str)
            or not candidate["id"]
            or candidate["id"] in ids
            or not isinstance(candidate["pools"], dict)
        ):
            raise JobError("E_SCHEMA", "Each native candidate needs a unique id and pools")
        ids.add(candidate["id"])
        for workload in workloads:
            row = {"candidate_id": candidate["id"], "workload": workload, "seed": 42}
            rows.append(row)
            try:
                plan = make_plan(SPLITS[workload], candidate["pools"])
                result = simulate_dag(plan)
            except ValueError as error:
                row.update(
                    status="rejected",
                    error={
                        "code": getattr(error, "code", "E_SCHEMA"),
                        "message": str(error)[:400],
                    },
                )
                continue
            metrics = summarize(result)
            success = result["status"] == "COMPLETED"
            row.update(
                status="succeeded" if success else "failed",
                meets_constraints=success,
                metrics=metrics,
                objective={
                    "metric": "makespan_s",
                    "direction": "min",
                    "value": metrics.get("makespan_s"),
                },
                **{
                    k: result[k]
                    for k in (
                        "configuration_sha256",
                        "trace_sha256",
                        "trace_source",
                        "error_code",
                        "events_processed",
                    )
                },
            )
            if payload.get("ledger"):
                row.update(nodes=result["nodes"], devices=result["devices"])
    for workload in workloads:
        eligible = [r for r in rows if r["workload"] == workload and r.get("meets_constraints")]
        for rank, row in enumerate(
            sorted(eligible, key=lambda r: (r["metrics"]["makespan_s"], r["candidate_id"])),
            1,
        ):
            row["rank"] = rank
    return {
        "results": rows,
        "profile": PROFILE,
        "simulator_version": mlsys_sim.__version__,
        "hardware_validated": False,
        "quality": "not_evaluated",
    }
