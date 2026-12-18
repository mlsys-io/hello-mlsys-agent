"""One-shot services for lum.id compute modules (mlab.service.v1).

A lum.id module runs ONE command line on ONE JSON object from stdin and reads ONE
JSON object back from stdout; its top-level numbers become the run's metrics,
and ``measured_on`` names what measured them. ``mlab.jobs`` answers in an
envelope with nested per-workload rows, so its numbers never reach a run's
metrics. This module answers flat.

    python -m mlab.service design [--profile protocol-v1.21]   # {task, base, overrides, workload, seed, profile?} -> flat metrics
    python -m mlab.service workload                            # {task, workload} -> what the trace looks like
    python -m mlab.service hardware [--profile protocol-v1.21]  # {task, profile?} -> the GPU(s) the simulator models
    python -m mlab.service compose [--profile protocol-v1.21]   # {task, base, overrides, profile?} -> the design + memory fit

``workload``, ``hardware`` and ``compose`` are the steps before ``design`` in a workflow that
shows what it measures on (2026-12-07): each answers flat, passes its inputs on (``task``,
``workload``, ``profile``) so the next step can read them, and never runs the simulator.

``--profile`` is the default exercise profile when the input names none — a module's one
command line can pin the target GPU its owner measures on.

``design`` evaluates ONE serving design on the simulator: a task template
(``base``, default ``baseline``) with ``overrides`` such as
``{"serving.max_concurrency": 16, "deployments.model": "llm-0.6b"}`` on ``profile`` (the target GPU,
default as ``mlab.jobs``) — the same
rules as the MLSys Research app (a path must be a decision variable of the task;
``deployments.<field>`` sets every deployment, ``deployments[i].<field>`` one).
Metric names use ``_`` for nesting (``ttft_ms_p99``), as a page column reads a
dot as nesting. A rejected design exits 2 with the reason on stderr, so the
measurement fails in words instead of recording empty metrics.

Every metric above is measured on the workload as it is (load 1x). A trace's fixed
work over the task's fixed window makes goodput the same for every design that meets
the SLA, so ``design`` also searches **capacity** (``mlab.capacity``): the highest load
multiple k -- k interleaved copies of the trace, k times its output tokens per window --
at which the design still meets the task's constraints. It adds ``capacity_x``,
``capacity_tok_s`` (goodput at k), ``capacity_req_s`` (requests per second of the window
at k), ``capacity_limit`` (in words, what broke first just above k) and ``capacity_runs``
(simulator runs, the 1x run included). Input ``capacity``: absent = on for goodput or
throughput objectives on open-loop traces without dependencies (9.2), off otherwise;
``false`` = off (the answer is exactly the one without the search); ``true`` = on
(a DAG or sequential trace fails in words); ``{"max_x": 32}`` = on, capped at 32x (<= 64).
"""

import copy
import json
import re
import sys

from .backends import native_parallel as native
from .core.io import LabError

SCHEMA = "mlab.service.v1"
DEPLOYMENT_RE = re.compile(r"^deployments\[(\d+)\]\.")


class ServiceError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _set_path(target, dotted, value):
    keys = dotted.split(".")
    for key in keys[:-1]:
        target = target.setdefault(key, {})
    target[keys[-1]] = value


def apply_overrides(candidate, overrides, decision_space):
    """Set each ``section.field`` on the candidate's strategy; paths must be decision variables."""
    candidate = copy.deepcopy(candidate)
    strategy = candidate["strategy"]
    allowed = set(decision_space) | {"deployments.devices"}
    for path, value in overrides.items():
        index = DEPLOYMENT_RE.match(path)
        generic = DEPLOYMENT_RE.sub("deployments.", path)
        if generic not in allowed:
            close = sorted(p for p in allowed if p.split(".")[-1] == path.split(".")[-1])
            hint = f" Did you mean {close[0]}?" if close else ""
            raise ServiceError("bad_overrides", f"{path} is not a decision variable of this task.{hint}")
        section, _, rest = generic.partition(".")
        if section == "deployments":
            deployments = strategy["deployments"]
            if index and int(index.group(1)) >= len(deployments):
                raise ServiceError("bad_overrides",
                                   f"{path}: this design has {len(deployments)} deployment(s), numbered from 0")
            for deployment in [deployments[int(index.group(1))]] if index else deployments:
                _set_path(deployment, rest, value)
        else:
            strategy.setdefault(section, {})
            _set_path(strategy[section], rest, value)
    return candidate


def design_id(base, overrides):
    if not overrides:
        return base
    parts = [f"{path.split('.')[-1]}-{value}" for path, value in sorted(overrides.items())]
    slug = re.sub(r"[^A-Za-z0-9_-]+", "_", "_".join([base] + parts)).strip("_-")
    return slug[:48].rstrip("_-") or base


def design(payload):
    from . import jobs
    if not isinstance(payload, dict):
        raise ServiceError("E_SCHEMA", "design takes one JSON object")
    task = str(payload.get("task") or "9.2")
    base = str(payload.get("base") or "baseline")
    overrides = payload.get("overrides") or {}
    if isinstance(overrides, str):
        try:
            overrides = json.loads(overrides) if overrides.strip() else {}
        except ValueError as error:
            raise ServiceError("bad_overrides", f"overrides is not a JSON object: {error}") from None
    if not isinstance(overrides, dict):
        raise ServiceError("bad_overrides", "overrides is an object of path -> value")
    workload = str(payload.get("workload") or "development")
    # The exercise profile is the target GPU (e.g. protocol-v1.21 = the RTX 5080); default as mlab.jobs.
    profile_payload = {"profile": payload["profile"]} if payload.get("profile") else {}
    seed = payload.get("seed", 42)
    if type(seed) is not int:
        raise ServiceError("E_SCHEMA", "seed is an integer")
    switch, max_x = _capacity_switch(payload.get("capacity"))
    spec = jobs.templates({"task": task, **profile_payload})
    templates = {t["id"]: t for t in spec["templates"]}
    if base not in templates:
        raise ServiceError("bad_base", f"task {task} has no template {base!r}; templates: {', '.join(templates)}")
    candidate = apply_overrides(templates[base], overrides, spec["task"]["decision_space"])
    candidate["id"] = design_id(base, overrides)
    out = jobs.evaluate({"task": task, "candidates": [candidate], "seeds": [seed], "workloads": [workload],
                         **profile_payload})
    row = out["results"][0]
    if row.get("status") == "rejected":
        error = row.get("error") or {}
        raise ServiceError(error.get("code") or "rejected", error.get("message") or "the simulator rejected the design")
    flat = {name.replace(".", "_"): value for name, value in (row.get("metrics") or {}).items()}
    objective = row.get("objective") or {}
    flat["meets_constraints"] = 1 if row.get("meets_constraints") else 0
    if isinstance(objective.get("value"), (int, float)) and not isinstance(objective.get("value"), bool):
        flat["objective_value"] = objective["value"]
    profile = spec.get("profile", {}).get("id", "")
    answer = {
        **flat,
        "schema": SCHEMA, "task": task, "design": candidate["id"], "base": base, "overrides": overrides,
        "workload": workload, "status": row.get("status"),
        "objective": {k: objective.get(k) for k in ("metric", "goal") if k in objective},
        "constraints": row.get("constraints", []),
        "measured_on": f"MLSys simulator {out.get('simulator_version', '?')} · {profile} · task {task}, "
                       f"{workload} workload, seed {seed}",
    }
    if profile == native.PROFILE:
        answer.update(deployments=row["deployments"], per_device=row["per_device"], calibration=row["calibration"])
    if switch != "off":
        found = _capacity(task, candidate, seed, workload, profile_payload, row, switch, max_x)
        if found:
            answer.update(found)
            answer["measured_on"] += (f"; capacity: highest load meeting the SLA, {found['capacity_runs']} "
                                      "simulator runs (k copies of the trace interleaved in its arrival cycle)")
    return answer


def _capacity_switch(value):
    """``capacity`` from the input: ("auto" | "on" | "off", max_x). Default auto: on for goodput/throughput tasks."""
    from .capacity import MAX_X
    if isinstance(value, str):
        try:
            value = json.loads(value) if value.strip() else None
        except ValueError:
            raise ServiceError("bad_capacity", 'capacity is true, false or {"max_x": <1..64>}') from None
    if value is None:
        return "auto", MAX_X
    if isinstance(value, bool):
        return ("on" if value else "off"), MAX_X
    if isinstance(value, dict) and set(value) <= {"max_x"}:
        max_x = value.get("max_x", MAX_X)
        if isinstance(max_x, (int, float)) and not isinstance(max_x, bool) and 1 <= max_x <= MAX_X:
            return "on", max_x
    raise ServiceError("bad_capacity", f'capacity is true, false or {{"max_x": <1..{MAX_X}>}}')


def _capacity(task, candidate, seed, workload, profile_payload, base_row, switch, max_x):
    """The capacity search (mlab.capacity) for one design; None when the default is off for this task."""
    from . import capacity, jobs
    from .backends.simulator_http import client_for
    with jobs._exercise(task, jobs._profile(profile_payload)) as lab:
        if switch == "auto" and lab.task["objective"].get("metric") not in capacity.CAPACITY_OBJECTIVES:
            return None
        validated = lab.validate_candidate(candidate, seed)
        holdout = None if workload == "development" else workload
        try:
            client = client_for(lab.config["simulator_service"], lab.config["run_timeout_s"])
            result = jobs.search_capacity(lab, client, validated, seed, workload, holdout,
                                          None, base_row, max_x)
        except jobs.JobError as error:
            raise ServiceError("bad_capacity", f"task {task} has no capacity search: {error}") from error
        return result


def _task(payload):
    task = str(payload.get("task") or "9.2")
    from . import jobs
    if task not in jobs.TASK_IDS:
        raise ServiceError("E_SCHEMA", f"task is one of {', '.join(jobs.TASK_IDS)}")
    return task


def _quantile(values, q):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))] if ordered else None


def workload(payload):
    """What a workload looks like: how many requests, how fast they arrive, how long prompts and answers are."""
    from . import jobs
    from .core.io import inside
    if not isinstance(payload, dict):
        raise ServiceError("E_SCHEMA", "workload takes one JSON object")
    task = _task(payload)
    name = str(payload.get("workload") or "development")
    with jobs._exercise(task, jobs._profile(payload)) as lab:
        frozen = lab.task["frozen"]
        key = "workload_requests" if name == "development" else f"holdout_{name}"
        if key not in frozen:
            raise ServiceError("bad_workload", f"task {task} has no workload {name!r}; use development or "
                                               + ", ".join(lab.task["holdouts"]))
        path = inside(lab.root / "task", frozen[key]["path"])
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        mode = lab.task.get("workload_mode", "")
    prompts = [int(r.get("input_tokens") or 0) for r in rows]
    answers = [int(r.get("output_tokens_target") or 0) for r in rows]
    arrivals = [float(r["arrival_ms"]) for r in rows if isinstance(r.get("arrival_ms"), (int, float))]
    span_s = (max(arrivals) - min(arrivals)) / 1000 if len(arrivals) > 1 else 0.0
    models = sorted({str(r["target_model"]) for r in rows if r.get("target_model")})
    out = {
        "schema": SCHEMA, "task": task, "workload": name, "requests": len(rows),
        "arrival_span_s": round(span_s, 3),
        "input_tokens_p50": _quantile(prompts, .5), "input_tokens_p99": _quantile(prompts, .99),
        "input_tokens_max": max(prompts) if prompts else None,
        "output_tokens_p50": _quantile(answers, .5), "output_tokens_p99": _quantile(answers, .99),
        "short_share": round(sum(p <= 1024 for p in prompts) / len(prompts), 3) if prompts else None,
        "dependent_requests": sum(1 for r in rows if r.get("depends_on")),
        "measured_on": f"exercise {task} · {name} trace ({len(rows)} requests, {mode or 'open loop'})",
    }
    if span_s > 0:
        out["arrival_rate_rps"] = round(len(rows) / span_s, 3)
    if models:
        out["models"] = ", ".join(models)
    return out


def hardware(payload):
    """The GPU(s) the simulator models for a profile: name, count, memory, compute, bandwidth, power."""
    from .backends.simulator_profiles import PROFILE, PROFILES
    if not isinstance(payload, dict):
        raise ServiceError("E_SCHEMA", "hardware takes one JSON object")
    task = _task(payload)
    profile = str(payload.get("profile") or PROFILE)
    if profile not in PROFILES:
        raise ServiceError("bad_profile", f"unknown profile {profile!r}; use one of {', '.join(sorted(PROFILES))}")
    hw = PROFILES[profile]["hardware"]
    if profile == native.PROFILE:
        from .backends.simulator_profiles import parallel_catalog
        if task not in native.TASKS:
            raise ServiceError("bad_profile", f"{profile} supports 9.2 and 9.3 only")
        _, catalog = parallel_catalog()
        gpu = catalog["hardware"][0]
        count = len(gpu["device_ids"])
        size = gpu["capacity_bytes"] / 2**30
        return {"schema": SCHEMA, "task": task, "profile": profile, "hardware": hw, "gpus": count,
                "gpu": gpu["name"], "gpu_memory_gib": round(size, 2), "total_memory_gib": round(size * count, 2),
                "compute_tflops": gpu["compute_tflops"], "memory_bandwidth_gbs": gpu["memory_bandwidth_gbps"],
                "measured_on": native.NOTICE}
    try:
        from mlsys_sim.agent_catalog import resolve_agent_device
        device = resolve_agent_device(hw, "gpu0", PROFILES[profile]["catalog_version"])
    except ImportError:  # the loopback HTTP simulator: the lab's own catalog has the memory only
        device = None
    gpus = 4 if task == "9.3" else 1
    out = {"schema": SCHEMA, "task": task, "profile": profile, "hardware": hw, "gpus": gpus,
           "gpu": PROFILES[profile]["label"],
           "measured_on": f"published specifications ({profile}); the simulator models these, it does not measure them"}
    if device is not None:
        out.update(gpu=device.name.split(" · ")[0], gpu_memory_gib=round(device.memory_bytes / 1024**3, 2),
                   compute_tflops=device.compute_tflops, memory_bandwidth_gbs=device.memory_bandwidth_gbps)
        if device.power_w:
            out["power_w"] = device.power_w
        out["total_memory_gib"] = round(out["gpu_memory_gib"] * gpus, 2)
    return out


def _tokens(value):
    """A token count from a step's result (a number, or text of one); anything else counts as none."""
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return max(0, int(value))
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return 0


def compose(payload):
    """A design from a template and changes, checked against the task's rules, with a memory estimate.

    The estimate is the model's BF16 weights plus a KV cache for every running request
    (max_concurrency x the tokens one request holds) against the share of GPU memory the server
    may use. One request holds ``input_tokens_p99 + output_tokens_p99`` — the workload step's
    numbers of the same names, so a workflow wires them by name (``prompt_tokens`` /
    ``answer_tokens`` are the older spellings) — else the design's whole context. It is a first
    check from the published geometry, not the simulator's own memory model."""
    from . import jobs
    if not isinstance(payload, dict):
        raise ServiceError("E_SCHEMA", "compose takes one JSON object")
    task = _task(payload)
    base = str(payload.get("base") or "baseline")
    overrides = payload.get("overrides") or {}
    if isinstance(overrides, str):
        try:
            overrides = json.loads(overrides) if overrides.strip() else {}
        except ValueError as error:
            raise ServiceError("bad_overrides", f"overrides is not a JSON object: {error}") from None
    if not isinstance(overrides, dict):
        raise ServiceError("bad_overrides", "overrides is an object of path -> value")
    profile_payload = {"profile": payload["profile"]} if payload.get("profile") else {}
    spec = jobs.templates({"task": task, **profile_payload})
    templates = {t["id"]: t for t in spec["templates"]}
    if base not in templates:
        raise ServiceError("bad_base", f"task {task} has no template {base!r}; templates: {', '.join(templates)}")
    candidate = apply_overrides(templates[base], overrides, spec["task"]["decision_space"])
    with jobs._exercise(task, jobs._profile(profile_payload)) as lab:
        try:
            candidate = lab.validate_candidate(candidate)
        except (LabError, ValueError) as error:
            raise ServiceError(getattr(error, "code", "E_SCHEMA"), str(error)) from error
    strategy = candidate["strategy"]
    serving = strategy.get("serving") or {}
    deployments = strategy.get("deployments") or []
    first = deployments[0] if deployments else {}
    out = {"schema": SCHEMA, "task": task, "design": design_id(base, overrides), "base": base, "overrides": overrides,
           "profile": spec.get("profile", {}).get("id", ""),
           "model": ", ".join(sorted({str(d.get("model")) for d in deployments})),
           "deployments": len(deployments), "context_tokens": first.get("context_tokens"),
           "max_concurrency": serving.get("max_concurrency"),
           "gpu_memory_utilization": serving.get("gpu_memory_utilization"),
           "chunked_prefill_tokens": serving.get("chunked_prefill_tokens"),
           "continuous_batching": serving.get("continuous_batching")}
    if out["profile"] == native.PROFILE:
        out.update(placement=deployments, gpus_used=sum(len(d["devices"]) for d in deployments),
                   kv_budget_gib_per_gpu=serving["kv_budget_gib"],
                   measured_on="Placement checked. Run design for per-GPU memory peaks and admission failures.")
        return out
    try:
        from mlsys_sim.agent_catalog import _model, resolve_agent_device
        from mlsys_sim.schema import SimulationError

        from .backends.simulator_profiles import ALIASES, PROFILES
        hw = PROFILES[out["profile"]]["hardware"]
        device = resolve_agent_device(hw, "gpu0", PROFILES[out["profile"]]["catalog_version"])
        model_id = str(first.get("model"))
        model = _model(ALIASES.get(model_id, model_id))
        sizes = {"llm-0.6b": 0.6, "llm-1.7b": 1.7, "llm-4b": 4.0}
        params = sizes.get(str(first.get("model")))
        kv_per_token = 2 * model.num_layers * model.num_kv_heads * model.head_dim * model.kv_bytes
        concurrency = int(serving.get("max_concurrency") or 1)
        context = int(first.get("context_tokens") or 0)
        usable = device.memory_bytes / 1024**3 * float(serving.get("gpu_memory_utilization") or 0.9)
        held = (_tokens(payload.get("input_tokens_p99", payload.get("prompt_tokens")))
                + _tokens(payload.get("output_tokens_p99", payload.get("answer_tokens"))))
        per_request = min(held, context) if held and context else held or context
        if params and per_request:
            weights = params * 1e9 * model.weight_bytes / 1024**3
            kv = kv_per_token * concurrency * per_request / 1024**3
            fit_tokens = max(0, int((usable - weights) * 1024**3 // kv_per_token))
            out.update(weights_gib=round(weights, 2), kv_needed_gib=round(kv, 2), usable_gib=round(usable, 2),
                       tokens_per_request=per_request, fits_memory=1 if weights + kv <= usable else 0,
                       kv_tokens_that_fit=fit_tokens, requests_that_fit=fit_tokens // per_request)
    except (ImportError, KeyError, SimulationError):
        pass
    fit = (f"{out['max_concurrency']} requests of {out['tokens_per_request']} tokens fit in memory"
           if out.get("fits_memory") == 1 else
           f"only {out['requests_that_fit']} of {out['max_concurrency']} requests of {out['tokens_per_request']} "
           "tokens fit in memory at once; the rest wait" if out.get("fits_memory") == 0
           else "no memory estimate (simulator catalog not installed)")
    out["measured_on"] = f"template {base} with your changes, checked against task {task}'s rules; {fit}"
    return out


SERVICES = {"design": design, "workload": workload, "hardware": hardware, "compose": compose}


def main(argv=None):
    from .jobs import JobError
    argv = list(sys.argv[1:] if argv is None else argv)
    default_profile = None
    if len(argv) == 3 and argv[1] == "--profile":
        default_profile = argv.pop(2)
        argv.pop(1)
    if len(argv) != 1 or argv[0] not in SERVICES:
        sys.stderr.write(f"usage: python -m mlab.service {{{','.join(SERVICES)}}} [--profile <id>] < input.json\n")
        return 2
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        if default_profile and isinstance(payload, dict) and not payload.get("profile"):
            payload["profile"] = default_profile
        result = SERVICES[argv[0]](payload)
    except (ServiceError, LabError, JobError) as error:
        sys.stderr.write(f"{error.code}: {error}\n")
        return 2
    except ValueError as error:
        sys.stderr.write(f"E_SCHEMA: the input is not one JSON object ({error})\n")
        return 2
    sys.stdout.write(json.dumps(result, allow_nan=False) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
