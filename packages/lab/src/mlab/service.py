"""One-shot services for lum.id compute modules (mlab.service.v1).

A lum.id module runs ONE command line on ONE JSON object from stdin and reads ONE
JSON object back from stdout; its top-level numbers become the run's metrics,
and ``measured_on`` names what measured them. ``mlab.jobs`` answers in an
envelope with nested per-workload rows, so its numbers never reach a run's
metrics. This module answers flat.

    python -m mlab.service design [--profile protocol-v1.21]   # {task, base, overrides, workload, seed, profile?} -> flat metrics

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
"""

import copy
import json
import re
import sys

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
    return {
        **flat,
        "schema": SCHEMA, "task": task, "design": candidate["id"], "base": base, "overrides": overrides,
        "workload": workload, "status": row.get("status"),
        "objective": {k: objective.get(k) for k in ("metric", "goal") if k in objective},
        "constraints": row.get("constraints", []),
        "measured_on": f"MLSys simulator {out.get('simulator_version', '?')} · {profile} · task {task}, "
                       f"{workload} workload, seed {seed}",
    }


SERVICES = {"design": design}


def main(argv=None):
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
