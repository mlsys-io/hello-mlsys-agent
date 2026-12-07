"""Explicit public configurations for isolated simulator integration exercises."""
from copy import deepcopy
import json

from ..contracts import Candidate
from ..core.io import ROOT, atomic, dump, hashed, load, require

PROFILE = "protocol-v1.20"  # the default exercise profile; others are chosen explicitly
ALIASES = {"llm-0.6b": "qwen3-0.6b", "llm-1.7b": "qwen3-1.7b", "llm-4b": "qwen3-4b"}
NOTICE = ("Integration exercise: Qwen3 BF16 models on RX9070XT. These configurations differ from the original "
          "course baselines. Simulation is uncalibrated; sandbox measurements use demonstration data.")

# One exercise profile per target GPU. `catalog_version` is the simulator catalog that publishes the device: a profile
# never moves to a newer catalog than the one that introduced its hardware, so v1.20 numbers stay byte-identical.
PROFILES = {
    "protocol-v1.20": {"hardware": "rx9070xt", "label": "RX9070XT", "catalog_version": "mlsys-agent-catalog-v1",
                       "notice": NOTICE},
    "protocol-v1.21": {"hardware": "rtx5080", "label": "RTX5080", "catalog_version": "mlsys-agent-catalog-v2",
                       "notice": ("Integration exercise: Qwen3 BF16 models on an NVIDIA RTX 5080 (16 GB, 960 GB/s, "
                                  "112.6 dense BF16 TFLOPS, from NVIDIA's published specifications). These configurations "
                                  "differ from the original course baselines. Simulation is uncalibrated: it predicts "
                                  "and ranks designs; the same card is available as a real GPU sandbox to measure the "
                                  "ones that matter.")},
}


# The simulator release an external HTTP service must report. The in-process
# transport always uses the installed in-tree release instead.
HTTP_VERSION = "1.24.0"


def service_settings(base_url=None, profile=None):
    """No URL: the in-tree simulator in-process when installed, else the loopback service."""
    from .simulator_http import INPROCESS, SimulatorHTTPClient, SimulatorInProcessClient, inprocess_available
    if base_url is None and inprocess_available():
        endpoint, version = INPROCESS, SimulatorInProcessClient.version()
    else:
        endpoint, version = SimulatorHTTPClient(base_url or "http://127.0.0.1:8877").base_url, HTTP_VERSION
    return {"base_url": endpoint, "catalog_version": PROFILES[profile or PROFILE]["catalog_version"], "version": version,
            "model_aliases": dict(ALIASES)}


def prepare(root, task, catalog, profile):
    """Create a disclosed session-local task variant; never edit source tasks."""
    require(profile in PROFILES, "E_SCHEMA", "Unknown simulator exercise profile", 2)
    hardware, notice = PROFILES[profile]["hardware"], PROFILES[profile]["notice"]
    task_id = task["id"]
    original = deepcopy(task["frozen"])
    models = ["llm-4b", "llm-0.6b"] if task_id == "9.3" else ["llm-0.6b", "llm-1.7b", "llm-4b"]
    infra_id = f"{hardware}_x4" if task_id == "9.3" else f"{hardware}_x1"
    catalog["models"].update({"llm-0.6b": 0.6, "llm-1.7b": 1.7, "llm-4b": 4.0})
    catalog["infra"][infra_id] = {"id": infra_id, "nodes": [{"id": "node0", "devices": [
        {"id": f"gpu{i}", "hardware": hardware} for i in range(4 if task_id == "9.3" else 1)]}]}
    task.update(status="integration_exercise", source=task["source"] + "; explicit " + PROFILE,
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
    path = root / "task" / task["frozen"]["workload_requests"]["path"]
    rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    adaptation = None
    if task_id == "9.3":
        # The frozen trace is real; the source copy, task hashes and the simulator
        # contract stay untouched. The exercise catalog is a 16 GB-class envelope:
        # the partner agent_contract caps output_tokens_target at 8192 and the
        # catalog caps context_tokens at 40960, while the trace's largest request
        # needs 52,977. Adapt this SESSION-LOCAL copy only: clamp over-cap outputs
        # to the contract cap, then drop rows whose input + clamped output still
        # exceeds the catalog cap. Verified a closed set: no surviving row depends
        # on a dropped one, so no edge rewiring is needed and the DAG stays valid.
        mapping = {"llm-32b": "llm-4b", "llm-7b": "llm-0.6b"}
        adaptation = {"output_cap": 8192, "catalog_context_cap": 40960,
                      "development": {"dropped": 0, "clamped": 0}, "holdout": {"dropped": 0, "clamped": 0}}

        def adapt(source_rows, section):
            kept = []
            for row in source_rows:
                output = min(row["output_tokens_target"], 8192)
                if row["input_tokens"] + output > 40960:
                    adaptation[section]["dropped"] += 1
                    continue
                if output != row["output_tokens_target"]:
                    adaptation[section]["clamped"] += 1
                    row["output_tokens_target"] = output
                row["target_model"] = mapping[row["target_model"]]
                kept.append(row)
            return kept

        rows = adapt(rows, "development")
        atomic(path, "".join(json.dumps(row) + "\n" for row in rows), text=True)
        task["frozen"]["workload_requests"]["sha256"] = hashed(path)
        # The shipped second-DAG holdout runs against the same catalog, so it gets
        # the same adaptation (one over-capacity row in the small trace).
        holdout = task["frozen"].get("holdout_second_dag_same_distribution")
        if holdout:
            hpath = root / "task" / holdout["path"]
            hrows = adapt([json.loads(line) for line in hpath.read_text().splitlines() if line.strip()], "holdout")
            atomic(hpath, "".join(json.dumps(row) + "\n" for row in hrows), text=True)
            holdout["sha256"] = hashed(hpath)
    meta = root / "task" / task["frozen"]["workload_meta"]["path"]
    exercise_meta = {"schema": "mlab.v1", "task": task_id, "profile": profile, "notice": notice,
                     "original_source": original, "requests": len(rows), "mode": task["workload_mode"]}
    if adaptation:
        exercise_meta["catalog_adaptation"] = adaptation
    atomic(meta, exercise_meta)
    task["frozen"]["workload_meta"]["sha256"] = hashed(meta)
    atomic(root / "task/profile.json", {"id": profile, "notice": notice, "original_source": original,
                                        "model_aliases": {model: ALIASES[model] for model in models}})
    atomic(root / "task/quality_table.yaml", {"schema": "mlab.v1", "task": task_id, "status": "not_evaluated",
        "source": "No measured quality evidence for this integration exercise", "entries": []})
    if adaptation:
        dev, hold = adaptation["development"], adaptation["holdout"]
        workload_note = (
            f"Request IDs, arrivals and dependency gaps are unchanged. This session-local copy adapts the frozen 9.3 trace "
            f"to the exercise catalog envelope: {dev['clamped']} output lengths above the contract's {adaptation['output_cap']}-token "
            f"cap are clamped, {dev['dropped']} requests whose input plus clamped output exceeds the catalog's "
            f"{adaptation['catalog_context_cap']}-token context limit are dropped (a closed set -- no surviving request "
            f"depends on a dropped one), and the holdout second DAG receives the same adaptation "
            f"({hold['dropped']} dropped, {hold['clamped']} clamped). The source frozen trace, its hashes and the "
            f"simulator contract are unchanged; counts are disclosed in task/workloads meta.")
    else:
        workload_note = "Keep request IDs, lengths, arrivals and dependency gaps unchanged."
    atomic(root / "task/GUIDE.md", "# Integration exercise\n\n" + notice + "\n\n"
        + workload_note + " Choose configurations from this session's examples. "
        "Explore the original task question, compare runs and explain the evidence limits. "
        "Quality is not evaluated. Repeatability of a deterministic simulation does not establish hardware stability.\n", text=True)
    baseline = load(root / "task/baselines/baseline.yaml")
    baseline.update(id="baseline", infra=infra_id, rationale="Explicit Qwen3/BF16 simulator integration configuration")
    strategy = baseline["strategy"]
    for deployment in strategy["deployments"]:
        deployment.update(model={"llm-32b": "llm-4b", "llm-7b": "llm-0.6b"}.get(deployment["model"], "llm-1.7b"),
                          weight_precision="BF16", kv_precision="BF16")
        # The source 9.3 baseline raised contexts to cover the raw trace (65536);
        # the exercise decision space and catalog cap at 40960, and the adapted
        # trace's largest request needs 40,898 -- clamp into range for everyone.
        deployment["context_tokens"] = min(deployment.get("context_tokens", 40960), 40960)
    baseline = dump(Candidate.model_validate(baseline))
    atomic(root / "task/baselines/baseline.yaml", baseline)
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
    for candidate in candidates:
        atomic(root / "task/examples/candidates" / (candidate["id"] + ".yaml"), candidate)
    task_name = {"9.1": "9.1-edge", "9.2": "9.2-sla", "9.3": "9.3-dag"}[task_id]
    plan = load(ROOT / "examples" / task_name / "plan.yaml")
    plan.update(simulator="mlsys", candidates=["candidates/" + item["id"] + ".yaml" for item in candidates])
    atomic(root / "task/examples/plan.yaml", plan)
    return rows
