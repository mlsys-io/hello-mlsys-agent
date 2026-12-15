"""A design measured on ONE real GPU, as a lum.id service (mlab.service_gpu.v1).

lum.id's ``mlsys-sandbox`` executor runs ``job: design`` as a three-stage FlowMesh graph it builds itself:

    prepare  (this image, CPU)         python -m mlab.service_gpu prepare   design -> vLLM engine + the trace to replay
    measure  (the sandbox image, GPU)  vllm_harness.measure_many          one vLLM server, each trace replayed once
    score    (this image, CPU)         python -m mlab.service_gpu score     records -> ONE flat answer

``prepare`` takes the inputs ``mlab.service design`` takes (``task``, ``base``, ``overrides``, ``workload``,
``seed``, ``profile``) plus ``capacity`` and what lum.id says about where it runs (``site``, ``gpu``, ``sandbox``).
It builds the design exactly as ``design`` does (same templates, same override rules, same design id), checks it
against the task, and asks the harness's own ``plan`` whether vLLM can reproduce it. A design the GPU cannot run
raises ``NotMeasurable`` (lum.id answers ``not_measured`` with the words, and no GPU is ever taken). Otherwise it
returns the RunSpec, the exact text of the trace file with its sha256 (the harness hashes the text again and refuses
a mismatch, so the bytes the simulator scores are the bytes replayed), and the inputs ``score`` needs.

``score`` turns the harness's per-request observations into the SAME flat names ``mlab.service design`` answers
with, through the same code: ``mlab.core.metrics.calculate``, ``verdict`` and ``mlab.jobs._flat_metrics``, ``.``
nesting written ``_`` (``ttft_ms_p99``, ``goodput_tok_s``, ``completion_rate``, ``meets_constraints``,
``objective_value``, ``vram_peak_gib`` ...). On top, what only a card can say: the energy the harness read
(``energy_j``, ``energy_j_per_req``, ``power_w_avg``, ``power_w_idle`` ...), ``energy_j_per_tok`` (energy over the
output tokens the card generated, failed requests' partial output included) and ``energy_j_per_tok_net`` (above
idle), ``gpu`` (the card's name), ``vllm`` and ``engine_args``. A number came from the GPU or is absent; never 0 for
"not read".

``status`` is ``succeeded``, or ``not_measured`` / ``failed`` with ``reason`` in words (the 1x replay did not happen,
or did not finish). lum.id settles the measurement with that status and reason.

CAPACITY (``capacity: true`` or ``{"max_x": 1..16}``; default off: every extra load is another replay on the card).
The definitions are ``mlab.capacity``'s (the simulator's ``capacity_*``): load k is the trace tiled by
``capacity.tile`` (k copies interleaved in the trace's arrival cycle, copy j's request IDs suffixed ``~j``), offered
multiple ``capacity.offered_x``, pass/fail is the task's verdict, ``capacity_tok_s`` the goodput at the highest
passing load, ``capacity_req_s`` its requests over the task's window, ``capacity_limit`` why the next load failed. The
GPU cannot bisect inside one model load, so it measures a fixed LADDER instead of the simulator's search: 1x, 2x, 4x
... up to ``max_x`` (default 8), every load on the same vLLM server (``measure_many`` starts one server per engine
configuration and replays each trace on it). ``capacity_x`` is the highest load of the ladder that passed with every
lighter one passing too, so it is a lower bound within one ladder step (2x), not the simulator's 5%.
``capacity_runs`` counts the loads replayed. Open-loop traces without dependencies only (9.2), as on the simulator.

    python -m mlab.service_gpu prepare < design.json > prepared.json
    python -m mlab.service_gpu score < measured.json > answer.json
"""

import hashlib
import json
import math
import sys

from .service import ServiceError, apply_overrides, design_id

SCHEMA = "mlab.service_gpu.v1"
GPU_MAX_X = 16
GPU_DEFAULT_MAX_X = 8
# The harness's energy fields (vllm_harness.energy_fields), passed through with the same names.
ENERGY_KEYS = ("energy_j", "energy_window_s", "energy_j_per_req", "energy_j_per_req_net", "power_w_avg",
               "power_w_idle")
MEASURED_ENERGY = ("nvml_counter", "nvml_power", "nvidia_smi", "amdsmi_power", "rocm_hwmon")


class NotMeasurable(ServiceError):
    """The design cannot be measured on the GPU sandbox (lum.id: not_measured, with this message).

    Raised by ``prepare`` before any GPU is asked for; FlowMesh reports it as
    ``python task failed: NotMeasurable: <message>``, which is what lum.id looks for."""

    def __init__(self, message):
        super().__init__("not_measurable", message)


# ── Inputs ──

def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _overrides(value):
    if isinstance(value, str):
        try:
            value = json.loads(value) if value.strip() else {}
        except ValueError as error:
            raise ServiceError("bad_overrides", f"overrides is not a JSON object: {error}") from None
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise ServiceError("bad_overrides", "overrides is an object of path -> value")
    return value


def capacity_max_x(value):
    """``capacity`` -> the ladder's top load (0 = off). true / "true" -> 8; {"max_x": 1..16}; false / "" -> off."""
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("", "false", "off", "no", "0"):
            return 0
        if text in ("true", "on", "yes", "1"):
            return GPU_DEFAULT_MAX_X
        try:
            value = json.loads(value)
        except ValueError:
            raise ServiceError("bad_capacity", f'capacity is true, false or {{"max_x": <1..{GPU_MAX_X}>}}') from None
    if value is None or value is False:
        return 0
    if value is True:
        return GPU_DEFAULT_MAX_X
    if isinstance(value, dict) and set(value) <= {"max_x"}:
        max_x = value.get("max_x", GPU_DEFAULT_MAX_X)
        if _number(max_x) and 1 <= max_x <= GPU_MAX_X:
            return max_x
    raise ServiceError("bad_capacity", f'capacity is true, false or {{"max_x": <1..{GPU_MAX_X}>}} (at most '
                                       f"{GPU_MAX_X}x on a GPU: every load is another replay on the card)")


def ladder(max_x):
    """The loads a GPU capacity run replays: 1, 2, 4, ... below ``max_x``, then ``max_x`` itself."""
    loads, k = [1], 2
    while k < max_x:
        loads.append(k)
        k *= 2
    if max_x > 1:
        loads.append(max_x)
    return loads


def _capacity_module():
    try:
        from . import capacity
    except ImportError:  # an image from before mlab.capacity
        return None
    return capacity


def _design(payload):
    """The design ``mlab.service design`` would build from the same inputs: (fields, candidate, task spec)."""
    from . import jobs
    if not isinstance(payload, dict):
        raise ServiceError("E_SCHEMA", "prepare takes one JSON object")
    task = str(payload.get("task") or "9.2")
    if task not in jobs.TASK_IDS:
        raise ServiceError("E_SCHEMA", f"task is one of {', '.join(jobs.TASK_IDS)}")
    base = str(payload.get("base") or "baseline")
    overrides = _overrides(payload.get("overrides"))
    workload = str(payload.get("workload") or "development")
    seed = payload.get("seed", 42)
    if type(seed) is not int:
        raise ServiceError("E_SCHEMA", "seed is an integer")
    profile_payload = {"profile": payload["profile"]} if payload.get("profile") else {}
    try:
        spec = jobs.templates({"task": task, **profile_payload})
    except jobs.JobError as error:
        raise ServiceError(error.code, str(error)) from None
    templates = {t["id"]: t for t in spec["templates"]}
    if base not in templates:
        raise ServiceError("bad_base", f"task {task} has no template {base!r}; templates: {', '.join(templates)}")
    candidate = apply_overrides(templates[base], overrides, spec["task"]["decision_space"])
    candidate["id"] = design_id(base, overrides)
    fields = {"task": task, "design": candidate["id"], "base": base, "overrides": overrides, "workload": workload,
              "seed": seed, "profile": spec.get("profile", {}).get("id", "")}
    return fields, candidate, profile_payload


def _jsonl(rows):
    return "".join(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n" for row in rows)


def _sha256(text):
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def _request_inputs(rows):
    return [{k: row[k] for k in ("request_id", "depends_on", "gap_after_deps_ms") if k in row} for row in rows]


# ── prepare ──

def prepare(payload):
    """Design -> {runs: {load id: {spec, trace}}, engine, sequential, label, score: <what score needs>}."""
    from . import jobs
    from .core.io import LabError, inside
    from .sandbox import vllm_harness as harness
    fields, candidate, profile_payload = _design(payload)
    max_x = capacity_max_x(payload.get("capacity"))
    task, workload, seed = fields["task"], fields["workload"], fields["seed"]
    with jobs._exercise(task, jobs._profile(profile_payload)) as lab:
        if workload != "development" and workload not in lab.task["holdouts"]:
            raise ServiceError("bad_workload", f"task {task} has no workload {workload!r}; use development or "
                                               + ", ".join(lab.task["holdouts"]))
        try:
            validated = lab.validate_candidate(candidate, seed)
        except (LabError, ValueError) as error:
            raise ServiceError(getattr(error, "code", None) or "rejected", str(error)[:400]) from None
        holdout = None if workload == "development" else workload
        spec = lab.make_spec(validated, seed, 0, "holdout" if holdout else "development", holdout)
        reference = spec["workload"]["requests"]
        text = inside(lab.root / "task", reference["path"]).read_bytes().decode("utf-8")
        if _sha256(text) != reference["sha256"]:
            raise ServiceError("E_FROZEN_CHANGED", f"{reference['path']} does not hash to its frozen sha256")
        mode = lab.task.get("workload_mode") or ""
        objective = {k: lab.task["objective"][k] for k in ("metric", "goal", "direction") if k in lab.task["objective"]}
    rows = [json.loads(line) for line in text.splitlines() if line.strip()]
    capacity = _capacity_module() if max_x else None
    if max_x:
        why = capacity.unsupported(mode, rows) if capacity else \
            "this tool image has no capacity search (mlab.capacity); leave capacity off"
        if why:
            raise ServiceError("bad_capacity", f"task {task} has no capacity search: {why}")
    try:
        engine = harness.plan(spec)  # the worker plans again with this same code, so a refusal never takes a GPU
    except harness.Unsupported as error:
        raise NotMeasurable(f"the GPU sandbox cannot reproduce this design: {error}") from None
    n = len(rows)
    loads = [{"id": f"load-{n}", "count": n, "x": 1.0}]
    traces = {loads[0]["id"]: {"text": text, "sha256": reference["sha256"]}}
    requests = {loads[0]["id"]: _request_inputs(rows)}
    if max_x:
        for k in ladder(max_x)[1:]:
            count = max(n, math.floor(k * n + 1e-9))
            if any(load["count"] == count for load in loads):
                continue
            tiled = capacity.tile(rows, count)
            load_id = f"load-{count}"
            traces[load_id] = {"text": _jsonl(tiled), "sha256": None}
            traces[load_id]["sha256"] = _sha256(traces[load_id]["text"])
            requests[load_id] = _request_inputs(tiled)
            loads.append({"id": load_id, "count": count, "x": round(capacity.offered_x(rows, count), 3)})
    about = {k: payload.get(k) for k in ("site", "gpu", "sandbox") if isinstance(payload.get(k), str) and payload[k]}
    return {
        "schema": SCHEMA, "label": candidate["id"], "sequential": mode == "sequential",
        "engine": {"model": engine["model"], "revision": engine["revision"], "args": engine["args"]},
        # Every load runs the same RunSpec, so the harness serves them all from one vLLM server.
        "runs": {load["id"]: {"spec": spec, "trace": traces[load["id"]]} for load in loads},
        "score": {**fields, **about, "schema": SCHEMA, "objective": objective, "evaluation": spec["evaluation"],
                  "mode": mode, "loads": loads, "requests": requests, "max_x": max_x,
                  "engine_args": " ".join(engine["args"]), "model": engine["model"]},
    }


# ── score ──

def _observations(record, inputs):
    from .contracts import RequestObservation
    by_id = {row["request_id"]: row for row in inputs}
    return [RequestObservation(**{**o, "depends_on": by_id.get(o["request_id"], {}).get("depends_on", []),
                                  "gap_after_deps_ms": by_id.get(o["request_id"], {}).get("gap_after_deps_ms", 0)}
                               ).model_dump() for o in record["observations"]]


def judge(p, load, record):
    """One replay through the simulator's own path: calculate -> verdict. Returns its row (as mlab.jobs.evaluate's)."""
    from . import jobs
    from .core.metrics import calculate, get_metric, verdict
    rows = _observations(record, p["requests"][load["id"]])
    metrics, counts, assumptions = calculate(rows, p["evaluation"])
    metrics.update(vram_peak_gib=record.get("vram_peak_gib"), kv_peak_gib=record.get("kv_peak_gib"))
    task = {"constraints": p["evaluation"]["constraints"]}
    judged, constraints = verdict(metrics, task, {"passes_floor": True}, "succeeded", None)
    metric = (p.get("objective") or {}).get("metric")
    return {"status": "succeeded", "meets_constraints": judged == "constraints_met",
            "metrics": jobs._flat_metrics(metrics), "counts": counts, "assumptions": assumptions,
            "constraints": [{k: c.get(k) for k in ("metric", "op", "value", "observed", "met")}
                            for c in constraints if c.get("value") is not None],
            "objective_value": get_metric(metrics, metric) if metric else None,
            "output_tokens": sum(int(o.get("output_tokens") or 0) for o in record["observations"])}


def energy(record, output_tokens):
    """The harness's energy fields (numbers only when the card was read) and per output token, whole card and above
    idle. Absent, never 0, when the worker gave no reading or the card generated no tokens."""
    source = record.get("energy_source")
    out = {"energy_source": source if source in MEASURED_ENERGY else "unavailable"}
    if out["energy_source"] == "unavailable":
        return out
    out.update({k: record[k] for k in ENERGY_KEYS if _number(record.get(k))})
    if _number(out.get("energy_j")) and output_tokens > 0:
        out["energy_j_per_tok"] = round(out["energy_j"] / output_tokens, 5)
        if _number(out.get("power_w_idle")) and _number(out.get("energy_window_s")):
            out["energy_j_per_tok_net"] = round(
                (out["energy_j"] - out["power_w_idle"] * out["energy_window_s"]) / output_tokens, 5)
    return out


def _unit(base):
    return {"ttft_ms": "ms", "tpot_ms": "ms", "e2e_ms": "ms", "makespan_s": "s"}.get(base, "")


def _why(row):
    """Why a load missed the task's limits, in words (mlab.capacity.describe's wording when it is there)."""
    capacity = _capacity_module()
    broken = [c for c in row.get("constraints") or [] if c.get("met") is False]
    if broken:
        if capacity is not None:
            return "; ".join(capacity.describe(c) for c in broken)
        return "; ".join(f"{c['metric']} {c.get('observed')} (needs {c['op']} {c['value']})" for c in broken)
    return "the task's limits could not be judged (" + ", ".join(
        c["metric"] for c in row.get("constraints") or [] if c.get("met") is None) + ")"


def gpu_capacity(p, results, judged_first):
    """capacity_* over the ladder: the highest load passing with every lighter one passing too."""
    loads = p["loads"]
    duration = float(p["evaluation"]["duration_s"])
    passed = None  # (load, row) of the highest passing load
    runs, limit = 0, None
    for i, load in enumerate(loads):
        result = results.get(load["id"]) or {"status": "not_measured", "reason": "the GPU stage returned nothing"}
        if result.get("status") != "measured":
            why = (result.get("error") or {}).get("message") or result.get("reason") or result.get("status")
            limit = f"{load['x']:.3g}x was not measured ({why})"
            break
        row = judged_first if i == 0 else judge(p, load, result["record"])
        runs += 1
        if not row["meets_constraints"]:
            limit = f"{'fails at 1x: ' if i == 0 else ''}{_why(row)}" + ("" if i == 0 else f" at {load['x']:.3g}x")
            break
        passed = (load, row)
    if passed is None:
        return {"capacity_x": 0, "capacity_tok_s": 0, "capacity_req_s": 0, "capacity_limit": limit,
                "capacity_runs": runs}
    load, row = passed
    if limit is None:
        limit = f"not reached by {load['x']:.3g}x (the GPU ladder stops there)"
    served = row["metrics"].get("goodput_tok_s")
    if served is None:
        served = row["metrics"].get("throughput_tok_s", 0)
    return {"capacity_x": load["x"], "capacity_tok_s": served, "capacity_req_s": round(load["count"] / duration, 4),
            "capacity_limit": limit, "capacity_runs": runs}


def _where(p, card=None):
    gpu = card or p.get("gpu") or "a GPU"
    where = f" at {p['site']}" if p.get("site") else ""
    sandbox = f" ({p['sandbox']})" if p.get("sandbox") else ""
    return f"vLLM on {gpu}{where}{sandbox} · task {p['task']}, {p['workload']} workload, seed {p['seed']}"


def score(measure):
    """The measure stage's output (with prepare's ``score`` inputs) -> one flat answer. Its numbers are metrics, so
    the seed is in ``measured_on`` only (as in ``mlab.service design``)."""
    if not isinstance(measure, dict) or not isinstance(measure.get("score"), dict):
        raise ServiceError("E_SCHEMA", "score takes the measure stage's output, with prepare's 'score' inputs")
    p = measure["score"]
    answer = {"schema": SCHEMA, "task": p["task"], "design": p["design"], "base": p["base"],
              "overrides": p["overrides"], "workload": p["workload"],
              "objective": {k: v for k, v in (p.get("objective") or {}).items() if k in ("metric", "goal")},
              "model": p.get("model"), "engine_args": p.get("engine_args"), "gpu_measured": 0}

    def not_done(status, reason):
        return {**answer, "status": status, "reason": reason, "measured_on": _where(p)}

    if not measure.get("ok"):
        error = measure.get("error") or {}
        if error.get("code") == "E_UNSUPPORTED":
            return not_done("not_measured", f"the GPU sandbox cannot reproduce this design: {error.get('message')}")
        return not_done("failed", f"the GPU session did not run: {error.get('message') or 'no error text'}")
    results = {r.get("id"): r for r in measure.get("results") or [] if isinstance(r, dict)}
    first = p["loads"][0]
    result = results.get(first["id"]) or {"status": "not_measured", "reason": "the GPU stage returned nothing for it"}
    message = (result.get("error") or {}).get("message") or result.get("reason") or "no error text"
    if result.get("status") == "unsupported":
        return not_done("not_measured", f"the GPU sandbox cannot reproduce this design: {message}")
    if result.get("status") == "not_measured":
        return not_done("not_measured", f"the design was not replayed: {message}")
    if result.get("status") != "measured":
        return not_done("failed", f"the GPU run failed: {message}")
    record = result["record"]
    row = judge(p, first, record)
    identity = record.get("identity") or {}
    card = (identity.get("devices") or [None])[0]
    flat = {name.replace(".", "_"): value for name, value in row["metrics"].items()}
    flat["meets_constraints"] = 1 if row["meets_constraints"] else 0
    if _number(row["objective_value"]):
        flat["objective_value"] = row["objective_value"]
    flat.update(energy(record, row["output_tokens"]))
    flat.update(output_tokens=row["output_tokens"], requests=row["counts"]["total"],
                requests_completed=row["counts"]["completed"], duration_s=p["evaluation"]["duration_s"])
    measured_on = _where(p, card)
    if p.get("max_x"):
        flat.update(gpu_capacity(p, results, row))
        loads = ", ".join(f"{load['x']:.3g}x" for load in p["loads"])
        measured_on += f"; capacity: highest load meeting the SLA on the ladder {loads}, one vLLM server"
    return {**flat, **answer, "status": "succeeded", "gpu_measured": 1, "gpu": card,
            "vllm": (identity.get("runtime") or {}).get("version"), "constraints": row["constraints"],
            "assumptions": row["assumptions"], "measured_on": measured_on}


SERVICES = {"prepare": prepare, "score": score}


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) != 1 or argv[0] not in SERVICES:
        sys.stderr.write(f"usage: python -m mlab.service_gpu {{{','.join(SERVICES)}}} < input.json\n")
        return 2
    try:
        result = SERVICES[argv[0]](json.loads(sys.stdin.read() or "{}"))
    except ServiceError as error:
        sys.stderr.write(f"{error.code}: {error}\n")
        return 2
    except ValueError as error:
        sys.stderr.write(f"E_SCHEMA: the input is not one JSON object ({error})\n")
        return 2
    sys.stdout.write(json.dumps(result, allow_nan=False) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
