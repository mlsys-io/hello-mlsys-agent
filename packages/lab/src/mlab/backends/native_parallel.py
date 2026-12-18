"""Local, versioned bridge to the simulator's native single-node experiment API.

Only this opt-in profile can select the in-tree W7900D experiment. Student inputs
select logical GPU IDs and strategy parameters, never paths or hardware costs.
"""

import hashlib
import json
from dataclasses import replace
from typing import Literal

from pydantic import Field, model_validator

from ..contracts import NativeStrategy
from ..contracts.simulator import (
    EffectiveConfig,
    RunRequest,
    RunResponse,
    check_exchange,
)
from ..core.io import ROOT, hashed, require
from .simulator_http import SimulatorAPIError, SimulatorProtocolError, adapt_records

PROFILE = "native-w7900d-v1"
SCHEMA = "mlab.native-w7900d.v1"
CATALOG = "w7900d-main-world-size-v1"
ASSET = ROOT.parent / "simulator/examples/w7900d-parameters-20261128/tp8-experiment.json"
TASKS = {"9.2": ("open_loop", {"qwen3-4b"}), "9.3": ("dag", {"qwen3-4b", "qwen3-0.6b"})}
NOTICE = (
    "Single node with eight W7900D GPUs. Analytical simulation using the simulator's world-size "
    "communication fits. End-to-end performance is unverified. Task 9.3 extrapolates to Qwen3-0.6B. "
    "Choose exclusive GPUs in replica, pipeline stage, then tensor rank order. KV budget is per GPU."
)


def experiment():
    from importlib.util import find_spec

    require(
        find_spec("mlsys_sim") is not None and ASSET.is_file(),
        "E_SCHEMA",
        f"{PROFILE} requires the monorepo with the simulator installed and its W7900D examples",
        2,
    )
    from mlsys_sim import load_experiment

    base = load_experiment(ASSET)
    require(
        base.calibration.profile_version == CATALOG and len(base.infra.devices) == 8,
        "E_FROZEN_CHANGED",
        "Unexpected W7900D experiment version or device count",
    )
    return base


def fingerprint(base):
    from mlsys_sim.serialization import experiment_dict

    return hashed(experiment_dict(base))


class NativeRequest(RunRequest):
    schema_: Literal[SCHEMA] = Field(alias="schema")
    catalog_version: Literal[CATALOG]
    experiment_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    strategy: NativeStrategy

    @model_validator(mode="after")
    def native_limits(self):
        devices = [d for node in self.infra.nodes for d in node.devices]
        if (
            len(self.infra.nodes) != 1
            or [d.id for d in devices] != [f"gpu{i}" for i in range(8)]
            or any(d.hardware != "w7900d" for d in devices)
        ):
            raise ValueError("Expected one node with W7900D devices gpu0 through gpu7")
        strategy = self.strategy
        if TASKS.get(self.task) != (self.workload.mode, {d.model for d in strategy.deployments}):
            raise ValueError("Use the native task's workload mode and Qwen3 model pools")
        for d in strategy.deployments:
            if d.weight_precision != "BF16" or d.kv_precision != "BF16" or d.parallel.tp not in (1, 2, 4, 8):
                raise ValueError("Native simulation requires BF16 and TP in 1, 2, 4, 8")
        if (
            strategy.cache.get("prefix_cache")
            or strategy.speculative
            or strategy.scheduling.get("priority", "fifo") != "fifo"
            or strategy.scheduling.get("preemption", "none") != "none"
        ):
            raise ValueError("Unsupported native scheduling or cache option")
        if strategy.serving.kv_budget_gib is None:
            raise ValueError("Provide an explicit per-GPU KV budget in GiB")
        if not strategy.serving.continuous_batching and strategy.serving.max_concurrency != 1:
            raise ValueError("FIFO execution requires max_concurrency=1")
        return self


class NativeConfig(EffectiveConfig):
    strategy: NativeStrategy


class NativeResponse(RunResponse):
    schema_: Literal[SCHEMA] = Field(alias="schema")
    effective_config: NativeConfig


def make_plan(request):
    """Represent open-loop arrivals as independent roots on the same native event clock."""
    from mlsys_sim import validate_experiment
    from mlsys_sim.agent_catalog import resolve_agent_model
    from mlsys_sim.serialization import experiment_dict

    base = experiment()
    require(fingerprint(base) == request.experiment_sha256, "E_FROZEN_CHANGED", "W7900D experiment changed")
    devices = {f"gpu{i}": replace(d, id=f"gpu{i}") for i, d in enumerate(base.infra.devices)}
    serving = request.strategy.serving
    execution = replace(
        base.execution,
        seed=request.execution.seed,
        detailed_events=False,
        max_simulated_ms=request.execution.max_simulated_ms,
    )
    pools = []
    for deployment in request.strategy.deployments:
        model = (
            base.strategy.model
            if deployment.model == "qwen3-4b"
            else resolve_agent_model(deployment.model, "BF16", "BF16", deployment.context_tokens)
        )
        parallel = deployment.parallel
        # The largest permitted context must fit even when a prefill is not chunked.
        strategy = replace(
            base.strategy,
            model=model,
            tensor_parallel_size=parallel.tp,
            pipeline_parallel_size=parallel.pp,
            replicas=deployment.replicas,
            pipeline_p2p=parallel.pp > 1,
            pipeline_transport="vllm_native" if parallel.pp > 1 else "full_hidden",
            pipeline_microbatch_size=min(8, serving.max_concurrency),
            max_active_requests=serving.max_concurrency,
            max_batch_size=serving.max_concurrency,
            max_batch_tokens=40960,
            pipeline_transport_max_tokens=40960,
            scheduler="continuous_batching" if serving.continuous_batching else "fifo",
            chunked_prefill=serving.chunked_prefill_tokens is not None,
            prefill_chunk_tokens=serving.chunked_prefill_tokens or 512,
            memory=replace(
                base.strategy.memory,
                kv_pool_bytes=int(serving.kv_budget_gib * 2**30),
                gpu_memory_utilization=serving.gpu_memory_utilization,
            ),
        )
        infra = replace(base.infra, devices=tuple(devices[name] for name in deployment.devices))
        pool = replace(base, workload=(), strategy=strategy, infra=infra, execution=execution)
        validate_experiment(pool)
        pools.append({"model_id": deployment.model, "experiment": experiment_dict(pool)})
    nodes = [
        {
            "node_id": r.request_id,
            "model_id": r.target_model or pools[0]["model_id"],
            "input_tokens": r.input_tokens,
            "output_tokens": r.output_tokens_target,
            "release_ms": r.arrival_ms or 0,
            "dependencies": r.depends_on,
            "gap_after_deps_ms": r.gap_after_deps_ms,
        }
        for r in request.workload.requests
    ]
    return {
        "schema_version": 1,
        "pools": pools,
        "nodes": nodes,
        "execution": pools[0]["experiment"]["execution"],
        "trace_source": request.workload.source_sha256,
    }


def _record(source, node, deployment, reason, elapsed):
    row = {
        "request_id": source.request_id,
        "output_tokens_target": source.output_tokens_target,
        "deployment_model": deployment.model,
        "status": "not_started",
        "failure_code": reason or "NOT_ADMITTED",
        "ready_ms": None,
        "first_token_ms": None,
        "finished_ms": None,
        "output_tokens": 0,
    }
    if node and node["status"] == "BLOCKED_DEPENDENCY":
        row.update(status="blocked", failure_code="DEPENDENCY_FAILED", blocked_by=node["blocked_by"])
    elif node and node["arrival_ms"] is not None and node["status"] != "NOT_ADMITTED":
        owner = node.get("replica_index", 0 if deployment.replicas == 1 else None)
        width = deployment.parallel.width
        devices = [] if owner is None else deployment.devices[owner * width : (owner + 1) * width]
        code = node.get("error_code") or reason or "INCOMPLETE_EXECUTION"
        status = {"COMPLETED": "completed", "TIMED_OUT": "timed_out", "FAILED": "failed"}.get(node["status"])
        if not status:
            status = (
                "timed_out"
                if "TIME_LIMIT" in code
                else "truncated"
                if node["output_tokens_actual"]
                else "failed"
            )
        row.update(
            status=status,
            failure_code=None if status == "completed" else code,
            ready_ms=node["arrival_ms"],
            started_ms=node.get("first_compute_start_ms"),
            first_token_ms=node["first_token_ms"],
            output_tokens=node["output_tokens_actual"],
            finished_ms=node["completion_ms"] if node["completion_ms"] is not None else elapsed,
            replica_index=owner,
            device_ids=devices,
        )
    return row


def _check_layout(request, result):
    """Check actual rank ownership before reconstructing the ordered device list for each request."""
    expected = {}
    for deployment in request.strategy.deployments:
        for i, device in enumerate(deployment.devices):
            replica, rank = divmod(i, deployment.parallel.width)
            stage, tensor_rank = divmod(rank, deployment.parallel.tp)
            expected[device] = (deployment.model, replica, stage, tensor_rank)
    observed = {
        d["device_id"]: (d["model_id"], d["replica_index"], d["stage_index"], d["tp_rank"])
        for d in result["devices"]
    }
    if observed != expected or len(observed) != len(result["devices"]):
        raise SimulatorProtocolError(
            "Simulator rank placement differs from the requested layout", json.dumps(result["devices"]).encode()
        )


def _response(raw, request, plan, result):
    import mlsys_sim

    reason = result["error_code"]
    deployments = {d.model: d for d in request.strategy.deployments}
    nodes = {node["node_id"]: node for node in result["nodes"]}
    rows = [
        _record(
            r,
            nodes.get(r.request_id),
            deployments[r.target_model or next(iter(deployments))],
            reason,
            result["elapsed_ms"],
        )
        for r in request.workload.requests
    ]
    devices = [
        {
            "device_id": d["device_id"],
            "capacity_bytes": d["device_memory_bytes"],
            "kv_pool_reserved_bytes": d["kv_pool_reserved_bytes"],
            "kv_peak_bytes": d["peak_kv_used_bytes"],
            "physical_peak_bytes": d["physical_peak_bytes"],
        }
        for d in result["devices"]
    ]
    unsupported = {"requests.service_ms": "The native ledger does not isolate service time from queueing."}
    if not devices:
        unsupported["per_device"] = "Static memory admission failed before rank measurements."
    success = result["status"] == "COMPLETED" and all(row["status"] == "completed" for row in rows)
    timeout = reason == "SIMULATION_TIME_LIMIT" or any(row["status"] == "timed_out" for row in rows)
    failure = (
        "modeled_oom"
        if reason == "STATIC_MEMORY_INFEASIBLE"
        else "simulation_limit"
        if timeout or reason == "SIMULATION_EVENT_LIMIT"
        else "request_failure"
    )
    revisions = {p["model_id"]: p["experiment"]["strategy"]["model"]["revision"] for p in plan["pools"]}
    extrapolated = request.task == "9.3"
    return NativeResponse(
        schema_=SCHEMA,
        client_request_id=request.client_request_id,
        input_sha256="sha256:" + hashlib.sha256(raw).hexdigest(),
        status="succeeded" if success else "timed_out" if timeout else "failed",
        failure_class=None if success else failure,
        error=None
        if success
        else {"code": reason or "INCOMPLETE_EXECUTION", "message": "Native run incomplete"},
        evidence_level="simulated",
        backend={"name": "mlsys-simulator", "version": mlsys_sim.__version__},
        catalog_version=request.catalog_version,
        model_revisions=revisions,
        calibration={
            "version": CATALOG,
            "kind": "extrapolated" if extrapolated else "uncalibrated",
            "in_domain": False if extrapolated else None,
            "assumptions": [NOTICE],
        },
        effective_config=NativeConfig(infra=request.infra, strategy=request.strategy),
        requests=rows,
        per_device=devices,
        unsupported_fields=unsupported,
        logs=[
            f"Native {PROFILE} experiment {request.experiment_sha256}",
            f"Configuration {result['configuration_sha256']}"
            if "configuration_sha256" in result
            else "Admission failed",
            reason or result["status"],
        ],
    )


class NativeClient:
    def simulate(self, request_bytes):
        from mlsys_sim import SimulationError
        from mlsys_sim.dag import simulate_dag

        request = NativeRequest.model_validate_json(request_bytes, strict=True)
        plan = make_plan(request)
        try:
            result = simulate_dag(plan)
            _check_layout(request, result)
        except SimulationError as error:
            if error.code != "STATIC_MEMORY_INFEASIBLE":
                body = {"code": error.code, "message": str(error)}
                raise SimulatorAPIError(422, body, json.dumps(body).encode(), {}) from error
            result = {"status": "FAILED", "error_code": error.code, "nodes": [], "devices": [], "elapsed_ms": 0}
        response = _response(request_bytes, request, plan, result)
        raw = response.model_dump_json(by_alias=True).encode()
        try:
            adapted = adapt_records(request, check_exchange(request_bytes, request, response))
        except ValueError as error:
            raise SimulatorProtocolError(str(error), raw) from error
        return {"result": adapted, "response_bytes": raw, "headers": {}}
