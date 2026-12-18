"""Agent v2 catalog and mapping to existing single-node W7900D experiments.

Only the service selects input assets. The wire format exposes identities, rank
order and serving parameters, never file paths or arbitrary calibration data.
"""

from dataclasses import asdict, replace
from functools import lru_cache
import hashlib
import json
from pathlib import Path

from .agent_catalog import MAX_CONTEXT_TOKENS, resolve_agent_model
from .agent_contract import PARALLEL_SCHEMA, replica_width
from .config import load_experiment, validate_experiment
from .schema import DeviceSpec, Experiment, ModelSpec, SimulationError
from .serialization import experiment_dict

CATALOG = "w7900d-main-world-size-v1"
TP_DEGREES = (1, 2, 4, 8)
MODEL_IDS = ("qwen3-4b", "qwen3-0.6b")
GPU_COUNT = 8


@lru_cache(maxsize=1)
def experiment() -> Experiment:
    """The wheel packages the same three input files as the source checkout."""
    package = Path(__file__).resolve().parent
    path = package / "agent_w7900d/tp8-experiment.json"
    if not path.is_file() and (package.parent / "pyproject.toml").is_file():
        path = package.parent / "examples/w7900d-parameters-20261128/tp8-experiment.json"
    try:
        base = load_experiment(path)
    except (OSError, ValueError) as exc:
        raise SimulationError("AGENT_CATALOG_UNAVAILABLE", "W7900D experiment unavailable") from exc
    if base.calibration.profile_version != CATALOG or len(base.infra.devices) != GPU_COUNT:
        raise SimulationError("AGENT_CATALOG_UNAVAILABLE", "Unexpected W7900D experiment")
    return base


def fingerprint() -> str:
    data = json.dumps(experiment_dict(experiment()), ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)
    return "sha256:" + hashlib.sha256(data.encode()).hexdigest()


def devices() -> dict[str, DeviceSpec]:
    return {f"gpu{i}": replace(d, id=f"gpu{i}") for i, d in enumerate(experiment().infra.devices)}


def model(model_id: str) -> ModelSpec:
    if model_id == "qwen3-4b":
        return experiment().strategy.model
    return resolve_agent_model(model_id, "BF16", "BF16", MAX_CONTEXT_TOKENS)


def calibration(extrapolated: bool) -> dict:
    assumptions = ["Analytical W7900D simulation with world-size communication fits. "
                   "End-to-end speed and model quality are unverified."]
    if extrapolated:
        assumptions.append("Qwen3-0.6B uses course geometry with the W7900D coefficients for Qwen3-4B.")
    return {"kind": "extrapolated" if extrapolated else "uncalibrated", "version": CATALOG,
            "in_domain": False if extrapolated else None, "assumptions": assumptions}


def get_parallel_catalog() -> dict:
    from . import __version__
    base = experiment()
    device = base.infra.devices[0]
    return {
        "schema": "mlsys.agent.catalog.v2", "protocol": PARALLEL_SCHEMA, "catalog_version": CATALOG,
        "simulator_version": __version__, "experiment_sha256": fingerprint(),
        "hardware_validated": False, "evidence_level": "simulated", "calibration": calibration(False),
        "hardware": [{"id": "w7900d", "name": device.name, "capacity_bytes": device.memory_bytes,
                      "compute_tflops": device.compute_tflops, "memory_bandwidth_gbps": device.memory_bandwidth_gbps,
                      "device_ids": list(devices())}],
        "models": [{"id": name, "revision": model(name).revision, "max_context_tokens": MAX_CONTEXT_TOKENS,
                    "supported_weight_precisions": ["BF16"], "supported_kv_precisions": ["BF16"],
                    "extrapolated": name == "qwen3-0.6b"} for name in MODEL_IDS],
        "communication": [asdict(cost) for cost in base.infra.communication_costs],
        "support": {"tp_degrees": list(TP_DEGREES), "pp_degrees": list(range(1, GPU_COUNT + 1)),
                    "max_replicas_per_deployment": GPU_COUNT, "workload_modes": ["open_loop", "dag"],
                    "nodes": 1, "max_devices": GPU_COUNT, "kv_budget_gib_per_rank_required": True,
                    "device_order": ["replica", "pipeline_stage", "tensor_rank"]},
    }


def validate_support(request: dict, serving: dict) -> None:
    if request["catalog_version"] != CATALOG or request["experiment_sha256"] != fingerprint():
        raise SimulationError("CATALOG_VERSION_MISMATCH", "catalog_version: W7900D experiment changed")
    nodes = request["infra"]["nodes"]
    available = devices()
    if len(nodes) != 1 or any(d["hardware"] != "w7900d" or d["id"] not in available for d in nodes[0]["devices"]):
        raise SimulationError("UNCONFIRMED_TOPOLOGY", "infra: use a single node of W7900D GPUs gpu0 through gpu7")
    if request["workload"]["mode"] not in {"open_loop", "dag"}:
        raise SimulationError("UNSUPPORTED_AGENT_CONFIGURATION", "workload.mode: expected open_loop or dag")
    if serving["kv_budget_gib"] is None or not 1 / 2**30 <= serving["kv_budget_gib"] <= 48:
        raise SimulationError("UNSUPPORTED_AGENT_CONFIGURATION",
                              "strategy.serving.kv_budget_gib: supply 1 byte through 48 GiB per rank")
    if (serving["chunked_prefill_tokens"] or 0) > MAX_CONTEXT_TOKENS:
        raise SimulationError("UNSUPPORTED_AGENT_CONFIGURATION",
                              "strategy.serving.chunked_prefill_tokens: exceeds the v2 token budget")
    for d in request["strategy"]["deployments"]:
        if d["model"] not in MODEL_IDS:
            raise SimulationError("UNKNOWN_MODEL_ID", "strategy.deployments[].model: unsupported W7900D model")
        if d["parallel"]["tp"] not in TP_DEGREES:
            raise SimulationError("UNSUPPORTED_AGENT_CONFIGURATION",
                                  "strategy.deployments[].parallel.tp: expected 1, 2, 4 or 8")


def make_pool(request: dict, deployment: dict, serving: dict, max_events: int) -> Experiment:
    """Translate the checked wire options. The existing simulator owns all cost and scheduling logic."""
    base = experiment()
    ranks = devices()
    infra = replace(base.infra, devices=tuple(ranks[name] for name in deployment["devices"]))
    parallel = deployment["parallel"]
    memory = replace(base.strategy.memory, kv_pool_bytes=int(serving["kv_budget_gib"] * 2**30),
                     gpu_memory_utilization=serving["gpu_memory_utilization"])
    strategy = replace(
        base.strategy, model=model(deployment["model"]), memory=memory,
        tensor_parallel_size=parallel["tp"], pipeline_parallel_size=parallel["pp"],
        replicas=deployment.get("replicas", 1), pipeline_p2p=parallel["pp"] > 1,
        pipeline_transport="vllm_native" if parallel["pp"] > 1 else "full_hidden",
        pipeline_microbatch_size=min(8, serving["max_concurrency"]),
        max_active_requests=serving["max_concurrency"], max_batch_size=serving["max_concurrency"],
        max_batch_tokens=MAX_CONTEXT_TOKENS, pipeline_transport_max_tokens=MAX_CONTEXT_TOKENS,
        scheduler="continuous_batching" if serving["continuous_batching"] else "fifo",
        chunked_prefill=serving["chunked_prefill_tokens"] is not None,
        prefill_chunk_tokens=serving["chunked_prefill_tokens"] or 512)
    execution = replace(base.execution, seed=request["execution"]["seed"], detailed_events=False,
                        max_simulated_ms=request["execution"]["max_simulated_ms"], max_events=max_events)
    pool = replace(base, workload=(), strategy=strategy, infra=infra, execution=execution)
    validate_experiment(pool)
    return pool


def check_layout(request: dict, observed: list[dict]) -> None:
    """Verify actual rank ownership before reporting each request's replica group."""
    expected = {}
    for deployment in request["strategy"]["deployments"]:
        for i, device in enumerate(deployment["devices"]):
            replica, rank = divmod(i, replica_width(deployment))
            stage, tensor_rank = divmod(rank, deployment["parallel"]["tp"])
            expected[device] = (deployment["model"], replica, stage, tensor_rank)
    actual = {d["device_id"]: (d["model_id"], d["replica_index"], d["stage_index"], d["tp_rank"])
              for d in observed}
    if actual != expected or len(actual) != len(observed):
        raise SimulationError("INVALID_AGENT_RESPONSE", "Simulator rank placement differs from the request")
