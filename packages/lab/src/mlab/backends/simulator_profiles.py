"""Explicit public configurations for isolated simulator integration exercises."""
from copy import deepcopy
import json

from ..contracts import Candidate
from ..core.io import ROOT, LabError, atomic, dump, hashed, load, require
from . import native_parallel as native

PROFILE = "protocol-v1.20"  # the default exercise profile; others are chosen explicitly
ALIASES = {"llm-0.6b": "qwen3-0.6b", "llm-1.7b": "qwen3-1.7b", "llm-4b": "qwen3-4b"}
NOTICE = ("Integration exercise: Qwen3 BF16 models on RX9070XT. These configurations differ from the original "
          "course baselines. Simulation is uncalibrated; sandbox measurements use demonstration data.")

# One exercise profile per target GPU. `catalog_version` is the simulator catalog that publishes the device: a profile
# never moves to a newer catalog than the one that introduced its hardware, so v1.20 numbers stay byte-identical.
PROFILES = {
    native.PROFILE: {"hardware": "w7900d", "label": "W7900D", "catalog_version": native.CATALOG,
                     "notice": native.NOTICE},
    "protocol-v1.20": {"hardware": "rx9070xt", "label": "RX9070XT", "catalog_version": "mlsys-agent-catalog-v1",
                       "notice": NOTICE},
    "protocol-v1.21": {"hardware": "rtx5080", "label": "RTX5080", "catalog_version": "mlsys-agent-catalog-v2",
                       "notice": ("Integration exercise: Qwen3 BF16 models on an NVIDIA RTX 5080 (16 GB, 960 GB/s, "
                                  "112.6 dense BF16 TFLOPS, from NVIDIA's published specifications). These configurations "
                                  "differ from the original course baselines. Simulation is uncalibrated: it predicts "
                                  "and ranks designs; the same card is available as a real GPU sandbox to measure the "
                                  "ones that matter.")},
    "protocol-v1.22": {"hardware": "ryzen-ai-max-395", "label": "Ryzen395", "catalog_version": "mlsys-agent-catalog-v3",
                       "notice": ("Integration exercise: Qwen3 BF16 models on an AMD Ryzen AI MAX+ 395 (Radeon 8060S, gfx1151) "
                                  "with 117 GiB of unified LPDDR5X shared with the CPU, 210 GB/s and 24 TFLOPS sustained FP16 "
                                  "(measured 2026-12-02 with HIP microbenchmarks, not vendor nominals). Board power was not "
                                  "measured, so the simulator reports no energy for this profile. These configurations differ "
                                  "from the original course baselines. Simulation is uncalibrated: it predicts and ranks "
                                  "designs; the same machine is available as a real GPU sandbox (site amd) to measure the "
                                  "ones that matter.")},
}


# The simulator release an external HTTP service must report. The in-process
# transport always uses the installed in-tree release instead.
HTTP_VERSION = "1.24.0"


def parallel_catalog(base_url=None):
    """Discover the v2 capability before creating a workspace. Never fall back to v1 on a miss."""
    from .simulator_http import SimulatorHTTPClient, SimulatorInProcessClient, inprocess_available
    if base_url is None:
        require(inprocess_available(), "E_BACKEND_UNAVAILABLE",
                f"{native.PROFILE} requires the updated simulator or --simulator-url for a v2 service", 4)
        client = SimulatorInProcessClient(protocol=native.SCHEMA)
    else:
        client = SimulatorHTTPClient(base_url, timeout_s=10, protocol=native.SCHEMA)
    try:
        catalog = client.catalog()
    except (RuntimeError, ValueError, TypeError) as error:
        raise LabError("E_BACKEND_UNAVAILABLE",
                       f"{native.PROFILE} requires /v2/catalog on an updated simulator. {error}", 4) from error
    native.check_catalog(catalog)
    return client.base_url, catalog


def service_settings(base_url=None, profile=None):
    """No URL: the in-tree simulator in-process when installed, else the loopback service."""
    from .simulator_http import INPROCESS, SimulatorHTTPClient, SimulatorInProcessClient, inprocess_available
    if profile == native.PROFILE:
        endpoint, catalog = parallel_catalog(base_url)
        return {"base_url": endpoint, "catalog_version": native.CATALOG, "version": catalog["simulator_version"],
                "experiment_sha256": catalog["experiment_sha256"], "model_aliases": dict(ALIASES)}
    if base_url is None and inprocess_available():
        endpoint, version = INPROCESS, SimulatorInProcessClient.version()
    else:
        endpoint, version = SimulatorHTTPClient(base_url or "http://127.0.0.1:8877").base_url, HTTP_VERSION
    return {"base_url": endpoint, "catalog_version": PROFILES[profile or PROFILE]["catalog_version"], "version": version,
            "model_aliases": dict(ALIASES)}


def native_candidates(baseline):
    """Preserve each pool's replica count while varying the first pool's rank layout."""
    yield baseline
    for name, tp, pp in [("tp2", 2, 1), ("pp2", 1, 2), ("tp2_pp2", 2, 2), ("tp8", 8, 1)]:
        candidate = deepcopy(baseline)
        deployments = candidate["strategy"]["deployments"]
        if tp * pp + sum(d["replicas"] for d in deployments[1:]) > 8:
            continue
        candidate.update(id=name, rationale=f"Qwen3-4B with TP={tp} and PP={pp}")
        deployments[0]["parallel"] = {"tp": tp, "pp": pp}
        offset = 0
        for d in deployments:
            size = d["replicas"] * d["parallel"]["tp"] * d["parallel"]["pp"]
            d["devices"] = [f"gpu{i}" for i in range(offset, offset + size)]
            offset += size
        yield candidate


def prepare(root, task, catalog, profile):
    """Create a disclosed session-local task variant; never edit source tasks."""
    require(profile in PROFILES, "E_SCHEMA", "Unknown simulator exercise profile", 2)
    hardware, notice = PROFILES[profile]["hardware"], PROFILES[profile]["notice"]
    task_id = task["id"]
    original = deepcopy(task["frozen"])
    models = ["llm-4b", "llm-0.6b"] if task_id == "9.3" else ["llm-0.6b", "llm-1.7b", "llm-4b"]
    parallel_profile = profile == native.PROFILE
    if parallel_profile and task_id == "9.2":
        models = ["llm-4b"]
    count = 8 if parallel_profile else 4 if task_id == "9.3" else 1
    infra_id = f"{hardware}_x{count}"
    catalog["models"].update({"llm-0.6b": 0.6, "llm-1.7b": 1.7, "llm-4b": 4.0})
    catalog["infra"][infra_id] = {"id": infra_id, "nodes": [{"id": "node0", "devices": [
        {"id": f"gpu{i}", "hardware": hardware} for i in range(count)]}]}
    task.update(status="integration_exercise", source=task["source"] + "; explicit " + profile,
                infra_options=[infra_id])
    enum = lambda values: {"type": "enum", "values": values}
    span = lambda low, high: {"type": "range", "min": low, "max": high}
    task["decision_space"] = {
        "deployments.model": enum(models), "deployments.weight_precision": enum(["BF16"]),
        "deployments.kv_precision": enum(["BF16"]), "deployments.context_tokens": span(512, 40960),
        "deployments.replicas": span(1, 3 if task_id == "9.3" else 1),
        "deployments.parallel.kind": enum(["none"]), "deployments.parallel.degree": enum([1]),
        "serving.max_concurrency": span(1, 1 if task_id == "9.1" else 64),
        "serving.gpu_memory_utilization": span(0.5, 0.95), "serving.kv_fraction": span(0.1, 0.9),
        "serving.kv_budget_gib": span(0.001, 48), "serving.chunked_prefill_tokens": span(64, 4096),
        "serving.continuous_batching": enum([False] if task_id == "9.1" else [False, True]),
        "cache.prefix_cache": enum([False]), "scheduling.priority": enum(["fifo"]),
        "scheduling.preemption": enum(["none"]), "speculative": enum([False]),
    }
    if parallel_profile:
        task["budget"]["hardware"]["runs_total"] = 0
        rules = task["decision_space"]
        del rules["deployments.parallel.kind"], rules["deployments.parallel.degree"], rules["serving.kv_fraction"]
        rules["deployments.parallel.tp"] = enum([1, 2, 4, 8])
        rules["deployments.parallel.pp"] = span(1, 8)
        rules["deployments.replicas"] = span(1, 8)
    path = root / "task" / task["frozen"]["workload_requests"]["path"]
    rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    if task_id == "9.3":
        mapping = {"llm-32b": "llm-4b", "llm-7b": "llm-0.6b"}
        for row in rows:
            row["target_model"] = mapping[row["target_model"]]
        atomic(path, "".join(json.dumps(row) + "\n" for row in rows), text=True)
        task["frozen"]["workload_requests"]["sha256"] = hashed(path)
    meta = root / "task" / task["frozen"]["workload_meta"]["path"]
    atomic(meta, {"schema": "mlab.v1", "task": task_id, "profile": profile, "notice": notice,
                  "original_source": original, "requests": len(rows), "mode": task["workload_mode"]})
    task["frozen"]["workload_meta"]["sha256"] = hashed(meta)
    atomic(root / "task/profile.json", {"id": profile, "notice": notice, "original_source": original,
                                        "model_aliases": {model: ALIASES[model] for model in models}})
    atomic(root / "task/quality_table.yaml", {"schema": "mlab.v1", "task": task_id, "status": "not_evaluated",
        "source": "No measured quality evidence for this integration exercise", "entries": []})
    atomic(root / "task/GUIDE.md", "# Integration exercise\n\n" + notice + "\n\n"
        "Keep request IDs, lengths, arrivals and dependency gaps unchanged. Choose configurations from this session's examples. "
        "Explore the original task question, compare runs and explain the evidence limits. "
        "Quality is not evaluated. Repeatability of a deterministic simulation does not establish hardware stability.\n", text=True)
    baseline = load(root / "task/baselines/baseline.yaml")
    baseline.update(id="baseline", infra=infra_id, rationale="Explicit Qwen3/BF16 simulator integration configuration")
    strategy = baseline["strategy"]
    for deployment in strategy["deployments"]:
        deployment.update(model={"llm-32b": "llm-4b", "llm-7b": "llm-0.6b"}.get(deployment["model"], "llm-1.7b"),
                          weight_precision="BF16", kv_precision="BF16")
        if parallel_profile:
            deployment.update(parallel={"tp": 1, "pp": 1})
            if task_id == "9.2":
                deployment["model"] = "llm-4b"
    if parallel_profile:
        strategy["serving"]["kv_budget_gib"] = 8
    baseline = dump(Candidate.model_validate(baseline))
    atomic(root / "task/baselines/baseline.yaml", baseline)
    if parallel_profile:
        candidates = list(native_candidates(baseline))
    else:
        candidates = protocol_candidates(task_id, baseline)
    for candidate in candidates:
        atomic(root / "task/examples/candidates" / (candidate["id"] + ".yaml"), candidate)
    task_name = {"9.1": "9.1-edge", "9.2": "9.2-sla", "9.3": "9.3-dag"}[task_id]
    plan = load(ROOT / "examples" / task_name / "plan.yaml")
    if parallel_profile:
        plan.update(seeds=[42], question="How does Qwen3-4B parallelism affect the task objective?",
                    derived_requirements=[{"name": "Placement", "value": "At most eight exclusive ranks",
                                           "derivation": "Each replica needs TP × PP devices."}])
    plan.update(simulator="mlsys", candidates=["candidates/" + item["id"] + ".yaml" for item in candidates])
    atomic(root / "task/examples/plan.yaml", plan)
    return rows


def protocol_candidates(task_id, baseline):
    first, second = deepcopy(baseline), deepcopy(baseline)
    if task_id == "9.1":
        first.update(id="bf16_0_6b", rationale="Smaller model with the same BF16 precision")
        first["strategy"]["deployments"][0]["model"] = "llm-0.6b"
        second.update(id="bf16_1_7b", rationale="Larger model with the same BF16 precision")
    elif task_id == "9.2":
        second.update(id="c16", rationale="Concurrency 16 with all other choices unchanged")
        second["strategy"]["serving"]["max_concurrency"] = 16
    else:
        first.update(id="replica_1", rationale="One worker replica with the same available four-device infrastructure")
        first["strategy"]["deployments"][1].update(replicas=1, devices=["gpu1"])
        second.update(id="replica_3", rationale="Three worker replicas for independent branches")
    candidates = [first, second]
    if task_id == "9.3":
        third = deepcopy(second)
        third.update(id="concurrency_1", rationale="One active request per replica")
        third["strategy"]["serving"]["max_concurrency"] = 1
        candidates.append(third)
    return candidates
