"""Power / energy model and calibration (hello_mlsys_ch2_power_model_v1).

First-order roofline power model. Each macro of a step is charged to its
binding resource; the package idle floor is charged over the whole step.

    compute-bound (compute_ms >= memory_ms):  E_active = flops_per_rank * e_flop_j
    memory-bound  (memory_ms  > compute_ms):  E_active = hbm_bytes_per_rank * e_byte_j
    idle floor over the whole step:           E_idle   = idle_power_w * step_duration

Communication and framework time only carry the idle floor (link power is not
modelled; see ``LIMITATIONS``). The model is linear in ``(e_flop_j, e_byte_j)``,
so a power calibration is a closed-form two-parameter fit against net (idle-
subtracted) measured joules::

    J_net = e_flop_j * F_compute + e_byte_j * B_memory

where ``F_compute`` is the sum of FLOPs over compute-bound macros and
``B_memory`` the sum of bytes over memory-bound macros for one request (times
the rank count).

Three states, matching the codebase "unknown stays unknown" stance:

    UNAVAILABLE   device declares no ``power_w`` / ``idle_power_w``
    PEAK_RATE     power declared, uncalibrated:
                    e_flop_j = (power_w - idle_w) / (compute_tflops * 1e12)
                    e_byte_j = (power_w - idle_w) / (memory_bandwidth_gbps * 1e9)
                  the per-work energy if the step ran at peak work rate under
                  sustained TDP draw. It is a LOWER bound: real achieved rate is
                  at most peak, so per-work energy is at least this (and higher
                  for unsaturated workloads, e.g. small models).
    CALIBRATED    a power calibration supplies ``e_flop_j`` / ``e_byte_j``.

No GPU dependency at import; this is pure arithmetic over the analytical
breakdown that ``performance.AnalyticalModel`` already produces.
"""

from dataclasses import dataclass, field
import json
import math
from pathlib import Path
from typing import Any, NoReturn

from .performance import AnalyticalModel
from .schema import SimulationError

PROTOCOL = "hello_mlsys_ch2_power_model_v1"

# Macros that carry per-rank work in the analytical breakdown. Everything else
# (communication, framework, dequant bookkeeping without work fields) only
# contributes the idle floor.
_WORK_MACRO_KEYS = ("linear", "attention", "misc", "embedding_and_output", "dequant")

LIMITATIONS = (
    "first-order roofline power model: each macro is charged to its binding "
    "resource at a single J/FLOP or J/byte rate; sub-binding-resource draw is "
    "folded into the idle floor.",
    "communication and framework time only carry the idle floor; PCIe/xGMI link "
    "power is not modelled.",
    "decode KV growth within a request is approximated at the input context; "
    "long outputs understate memory-bound bytes.",
    "PEAK_RATE rates assume the step ran at peak work rate under sustained TDP "
    "draw; that is the minimum per-work energy, so the estimate is a LOWER "
    "bound. Unsaturated workloads (small models, memory-bound decode) achieve "
    "well below peak rate and spend several times more energy per unit of work, "
    "so PEAK_RATE under-predicts unless the device is saturated; calibrate.",
    "calibration transfers e_flop_j / e_byte_j across configurations; moving to "
    "another device, precision, or TP degree is an out-of-domain assumption.",
    "not a whole-package or grid-level energy statement; it is the GPU package "
    "draw under the serving workload.",
)


def _fail(message: str) -> NoReturn:
    raise SimulationError("INVALID_POWER_CALIBRATION", message)


@dataclass(frozen=True)
class PowerWork:
    """Per-rank work split of one step, ready for the power model."""

    flops_compute_bound: float = 0.0
    bytes_memory_bound: float = 0.0
    active_ms: float = 0.0
    idle_ms: float = 0.0


@dataclass(frozen=True)
class PowerParams:
    """The two fitted rates (J per FLOP / J per byte) with provenance."""

    e_flop_j: float
    e_byte_j: float
    source: str = "uncalibrated_peak_rate"
    protocol: str = PROTOCOL
    fitted_from: tuple[dict, ...] = ()
    fit: dict = field(default_factory=dict)


def _finite(value: Any, label: str, positive: bool = False) -> float:
    if type(value) not in (int, float):
        _fail(f"{label} must be a finite number")
    result = float(value)
    if not math.isfinite(result) or result < 0 or (positive and result <= 0):
        _fail(f"{label} must be {'positive' if positive else 'nonnegative'} and finite")
    return result


def step_power_work(breakdown: dict) -> PowerWork:
    """Split one step's macro breakdown into binding-resource work + idle time.

    ``breakdown`` is the ``StepEstimate.breakdown`` dict produced by
    ``performance.AnalyticalModel.estimate_step``. Macros with both work and
    duration fields are classified by their binding side; the residual step
    time (communication, framework, launch overhead) is the idle floor.
    """
    if not isinstance(breakdown, dict):
        _fail("breakdown must be a dict")
    flops_compute_bound = 0.0
    bytes_memory_bound = 0.0
    active_ms = 0.0
    for key in _WORK_MACRO_KEYS:
        macro = breakdown.get(key)
        if not isinstance(macro, dict):
            continue
        if "flops_per_rank" not in macro or "hbm_bytes_per_rank" not in macro:
            continue
        flops = _finite(macro["flops_per_rank"], f"{key}.flops_per_rank")
        nbytes = _finite(macro["hbm_bytes_per_rank"], f"{key}.hbm_bytes_per_rank")
        compute_ms = _finite(macro.get("compute_ms", 0.0), f"{key}.compute_ms")
        memory_ms = _finite(macro.get("memory_ms", 0.0), f"{key}.memory_ms")
        active_ms += _finite(macro.get("duration_ms", 0.0), f"{key}.duration_ms")
        if compute_ms >= memory_ms:
            flops_compute_bound += flops
        else:
            bytes_memory_bound += nbytes
    # Idle floor = total step time minus the macro-bound execution time.
    total_ms = _finite(breakdown.get("_duration_ms", 0.0), "step duration")
    idle_ms = max(total_ms - active_ms, 0.0)
    return PowerWork(flops_compute_bound=flops_compute_bound,
                     bytes_memory_bound=bytes_memory_bound,
                     active_ms=active_ms, idle_ms=idle_ms)


def _work_with_duration(breakdown: dict, duration_ms: float) -> dict:
    return dict(breakdown, _duration_ms=duration_ms)


def request_power_work(prefill_breakdown: dict, prefill_ms: float,
                       decode_breakdown: dict, decode_ms: float,
                       output_tokens: int) -> PowerWork:
    """Per-rank work for one request: prefill step + ``output_tokens`` decode steps.

    The batch-1 basis matches a sequential (non-batched) serving measurement.
    """
    prefill = step_power_work(_work_with_duration(prefill_breakdown, prefill_ms))
    decode = step_power_work(_work_with_duration(decode_breakdown, decode_ms))
    tokens = int(output_tokens)
    if tokens < 0:
        _fail("output_tokens must be nonnegative")
    return PowerWork(
        flops_compute_bound=prefill.flops_compute_bound + tokens * decode.flops_compute_bound,
        bytes_memory_bound=prefill.bytes_memory_bound + tokens * decode.bytes_memory_bound,
        active_ms=prefill.active_ms + tokens * decode.active_ms,
        idle_ms=prefill.idle_ms + tokens * decode.idle_ms,
    )


def uncalibrated_params(device) -> PowerParams:
    """TDP-derived peak-rate rates for a device that declares power.

    ``device`` needs ``power_w``, ``idle_power_w``, ``compute_tflops`` and
    ``memory_bandwidth_gbps``. Returns the per-work energy if the step ran at
    peak work rate under sustained TDP draw. That is the minimum per-work
    energy, so the rates are a LOWER bound: a real step achieves at most peak
    rate and therefore spends at least this energy per unit of work (more for
    unsaturated workloads).
    """
    power_w = _finite(device.power_w, "power_w", positive=True)
    idle_w = _finite(device.idle_power_w, "idle_power_w")
    if idle_w >= power_w:
        _fail("idle_power_w must be below power_w")
    headroom = power_w - idle_w
    tflops = _finite(device.compute_tflops, "compute_tflops", positive=True)
    gbps = _finite(device.memory_bandwidth_gbps, "memory_bandwidth_gbps", positive=True)
    return PowerParams(e_flop_j=headroom / (tflops * 1e12),
                       e_byte_j=headroom / (gbps * 1e9),
                       source="uncalibrated_peak_rate")


def energy_j(work: PowerWork, params: PowerParams, device, ranks: int = 1) -> dict:
    """GPU-package energy for one request from its work split.

    Returns a dict with net (active-only) and gross (idle-inclusive) joules,
    per-rank and total. ``ranks`` is the number of devices sharing the request
    (tensor-parallel degree for a single-stage device group).
    """
    if int(ranks) <= 0:
        _fail("ranks must be positive")
    idle_w = _finite(device.idle_power_w, "idle_power_w")
    active_j = (work.flops_compute_bound * params.e_flop_j
                + work.bytes_memory_bound * params.e_byte_j)
    idle_j = idle_w * (work.idle_ms / 1000.0)
    per_rank_net = active_j
    per_rank_gross = active_j + idle_j
    return {
        "per_rank": {"net_j": per_rank_net, "gross_j": per_rank_gross,
                     "active_j": active_j, "idle_j": idle_j},
        "total": {"net_j": per_rank_net * ranks, "gross_j": per_rank_gross * ranks,
                  "active_j": active_j * ranks, "idle_j": idle_j * ranks},
        "work": {"flops_compute_bound": work.flops_compute_bound,
                 "bytes_memory_bound": work.bytes_memory_bound,
                 "active_ms": work.active_ms, "idle_ms": work.idle_ms},
        "params": {"e_flop_j": params.e_flop_j, "e_byte_j": params.e_byte_j,
                   "source": params.source, "protocol": params.protocol},
        "ranks": ranks,
    }


def fit_power_calibration(points: list[dict]) -> PowerParams:
    """Closed-form two-parameter least-squares fit of the power rates.

    Each ``point`` needs ``flops_compute_bound``, ``bytes_memory_bound`` (both
    nonnegative; a purely compute- or memory-bound config legitimately has one
    of them zero) and ``measured_net_j`` (positive). Requires >= 2 points whose
    design matrix is rank 2 (i.e. the configurations differ in their compute vs
    memory mix) and a positive-definite solution; otherwise the fit is
    degenerate and fails.
    """
    rows = []
    for i, point in enumerate(points):
        if not isinstance(point, dict):
            _fail(f"point {i} must be a dict")
        flops = _finite(point.get("flops_compute_bound"), f"point {i}.flops_compute_bound")
        nbytes = _finite(point.get("bytes_memory_bound"), f"point {i}.bytes_memory_bound")
        if flops == 0.0 and nbytes == 0.0:
            _fail(f"point {i} carries no work: flops and bytes cannot both be zero")
        joules = _finite(point.get("measured_net_j"), f"point {i}.measured_net_j", positive=True)
        rows.append((flops, nbytes, joules))
    if len(rows) < 2:
        _fail("fit requires at least two configurations")
    # Normal equations for J = a*F + b*B.
    sff = sum(r[0] ** 2 for r in rows)
    sfb = sum(r[0] * r[1] for r in rows)
    sbb = sum(r[1] ** 2 for r in rows)
    sfj = sum(r[0] * r[2] for r in rows)
    sbj = sum(r[1] * r[2] for r in rows)
    det = sff * sbb - sfb * sfb
    if det <= 0 or not math.isfinite(det):
        _fail("fit is degenerate: configurations do not span the compute/memory mix")
    e_flop = (sfj * sbb - sbj * sfb) / det
    e_byte = (sff * sbj - sfb * sfj) / det
    if e_flop <= 0 or e_byte <= 0 or not (math.isfinite(e_flop) and math.isfinite(e_byte)):
        _fail("fit produced non-positive or non-finite rates")
    residual = max(abs(e_flop * r[0] + e_byte * r[1] - r[2]) for r in rows)
    fit = {"n_points": len(rows), "residual_j_max": residual,
           "residual_rel_max": residual / min(r[2] for r in rows)}
    fitted_from = tuple(
        {"config_id": point.get("config_id", f"point-{i}"),
         "flops_compute_bound": r[0], "bytes_memory_bound": r[1],
         "measured_net_j": r[2]}
        for i, (point, r) in enumerate(zip(points, rows))
    )
    return PowerParams(e_flop_j=e_flop, e_byte_j=e_byte, source="calibrated",
                       fitted_from=fitted_from, fit=fit)


def predict_request_energy(experiment, input_tokens: int, output_tokens: int,
                           power_calibration: PowerParams | None = None,
                           ranks: int | None = None) -> dict:
    """Per-request GPU-package energy on the batch-1 basis.

    Builds the analytical prefill/decode breakdown for a single request of the
    given shape, resolves the power parameters (calibrated, else the TDP upper
    bound, else unavailable), and returns the energy report. ``ranks`` defaults
    to the tensor-parallel degree of the first device group.
    """
    isl = int(input_tokens)
    if isl <= 0:
        _fail("input_tokens must be positive")
    device = experiment.infra.devices[0]
    if device.power_w <= 0 or device.idle_power_w < 0:
        return {"status": "UNAVAILABLE",
                "reason": "device declares no power_w / idle_power_w",
                "limitations": LIMITATIONS}
    tp = experiment.strategy.tensor_parallel_size
    if ranks is None:
        ranks = tp
    model = AnalyticalModel(experiment)
    prefill = model.estimate_step("prefill", [isl], [0])
    decode = model.estimate_step("decode", [1], [isl])
    work = request_power_work(prefill.breakdown, prefill.duration_ms,
                              decode.breakdown, decode.duration_ms, output_tokens)
    params = power_calibration or uncalibrated_params(device)
    report = energy_j(work, params, device, ranks)
    report["status"] = "CALIBRATED" if power_calibration is not None else "PEAK_RATE"
    report["shape"] = {"input_tokens": isl, "output_tokens": int(output_tokens),
                       "tensor_parallel_size": tp}
    report["limitations"] = LIMITATIONS
    return report


def power_report(experiment, power_calibration: PowerParams | None = None) -> dict:
    """Workload-level energy report for ``predict_experiment`` wiring.

    Reports per-request energy on the average request shape and the workload
    total (sum over requests), so the figure scales with the batch being
    served rather than assuming batch-1 for the whole workload.
    """
    requests = experiment.workload
    if not requests:
        return {"status": "UNAVAILABLE", "reason": "empty workload",
                "limitations": LIMITATIONS}
    device = experiment.infra.devices[0]
    if device.power_w <= 0 or device.idle_power_w < 0:
        return {"status": "UNAVAILABLE",
                "reason": "device declares no power_w / idle_power_w",
                "limitations": LIMITATIONS}
    tp = experiment.strategy.tensor_parallel_size
    params = power_calibration or uncalibrated_params(device)
    status = "CALIBRATED" if power_calibration is not None else "PEAK_RATE"
    model = AnalyticalModel(experiment)
    total_net = 0.0
    total_gross = 0.0
    total_flops = 0.0
    total_bytes = 0.0
    total_idle_ms = 0.0
    total_active_ms = 0.0
    for req in requests:
        prefill = model.estimate_step("prefill", [req.input_tokens], [0])
        decode = model.estimate_step("decode", [1], [req.input_tokens])
        work = request_power_work(prefill.breakdown, prefill.duration_ms,
                                  decode.breakdown, decode.duration_ms,
                                  req.output_tokens)
        active_j = (work.flops_compute_bound * params.e_flop_j
                    + work.bytes_memory_bound * params.e_byte_j)
        idle_j = device.idle_power_w * (work.idle_ms / 1000.0)
        total_net += active_j * tp
        total_gross += (active_j + idle_j) * tp
        total_flops += work.flops_compute_bound * tp
        total_bytes += work.bytes_memory_bound * tp
        total_idle_ms += work.idle_ms
        total_active_ms += work.active_ms
    n = len(requests)
    return {
        "status": status,
        "protocol": PROTOCOL,
        "per_rank": {
            "net_j_per_request": total_net / tp / n,
            "gross_j_per_request": total_gross / tp / n,
        },
        "total": {
            "net_j": total_net,
            "gross_j": total_gross,
            "flops_compute_bound": total_flops,
            "bytes_memory_bound": total_bytes,
            "active_ms": total_active_ms,
            "idle_ms": total_idle_ms,
        },
        "params": {"e_flop_j": params.e_flop_j, "e_byte_j": params.e_byte_j,
                   "source": params.source},
        "tensor_parallel_size": tp,
        "request_count": n,
        "limitations": LIMITATIONS,
    }


# ---------------------------------------------------------------------------
# Power calibration persistence
#
# A power calibration artifact is the serialised ``PowerParams`` produced by
# ``fit_power_calibration`` (or, for the uncalibrated upper bound, by
# ``uncalibrated_params``). It is the bridge between the measurement half of
# the loop (ch2 meter, PR #11) and the prediction half: fit on measured net
# joules, persist, then load into ``predict_request_energy`` / ``power_report``.
#
# The artifact is immutable and self-describing: it names this protocol, the
# two fitted rates, and their provenance (``fitted_from`` / ``fit``). Unknown
# fields are rejected, so an artifact written by another model or protocol
# cannot silently masquerade as a power calibration.
# ---------------------------------------------------------------------------

_KNOWN_KEYS = frozenset({"protocol", "e_flop_j", "e_byte_j", "source",
                         "fitted_from", "fit", "provenance"})


def power_calibration_payload(params: PowerParams, device=None) -> dict:
    """Serialise one power calibration to a JSON-ready dict.

    ``device`` (optional) is the device the rates were fit against; when given
    it is recorded under ``provenance`` so the artifact states which hardware /
    precision / TP degree the rates belong to (see ``LIMITATIONS``: rates do not
    transfer across device, precision, or TP degree).
    """
    payload: dict[str, Any] = {
        "protocol": params.protocol,
        "e_flop_j": params.e_flop_j,
        "e_byte_j": params.e_byte_j,
        "source": params.source,
        "fitted_from": list(params.fitted_from),
        "fit": dict(params.fit),
    }
    if device is not None:
        payload["provenance"] = {
            "device_id": getattr(device, "id", None),
            "device_name": getattr(device, "name", None),
            "power_w": getattr(device, "power_w", None),
            "idle_power_w": getattr(device, "idle_power_w", None),
            "compute_tflops": getattr(device, "compute_tflops", None),
            "memory_bandwidth_gbps": getattr(device, "memory_bandwidth_gbps", None),
        }
    return payload


def power_calibration_from_dict(value: Any) -> PowerParams:
    """Validate one power calibration JSON object into ``PowerParams``.

    Requires this protocol and two positive finite rates; provenance
    (``fitted_from`` / ``fit`` / ``provenance``) is optional but must be
    well-formed. Unknown keys are rejected.
    """
    if not isinstance(value, dict):
        _fail("power calibration must be a JSON object")
    unknown = set(value) - _KNOWN_KEYS
    if unknown:
        _fail(f"power calibration has unknown keys {sorted(unknown)!r}")
    protocol = value.get("protocol")
    if not isinstance(protocol, str) or protocol != PROTOCOL:
        _fail(f"power calibration protocol must be {PROTOCOL!r}")
    e_flop_j = _finite(value.get("e_flop_j"), "e_flop_j", positive=True)
    e_byte_j = _finite(value.get("e_byte_j"), "e_byte_j", positive=True)
    source = value.get("source")
    if not isinstance(source, str) or not source.strip():
        _fail("power calibration source must be nonempty text")
    fitted_from = value.get("fitted_from", ())
    if not isinstance(fitted_from, (list, tuple)) or not all(isinstance(p, dict) for p in fitted_from):
        _fail("power calibration fitted_from must be a list of objects")
    fit = value.get("fit", {})
    if not isinstance(fit, dict):
        _fail("power calibration fit must be an object")
    provenance = value.get("provenance")
    if provenance is not None and not isinstance(provenance, dict):
        _fail("power calibration provenance must be an object")
    return PowerParams(e_flop_j=e_flop_j, e_byte_j=e_byte_j, source=source,
                       protocol=protocol, fitted_from=tuple(fitted_from), fit=fit)


def load_power_calibration(path: str | Path) -> PowerParams:
    """Load and validate one power calibration JSON artifact."""
    try:
        raw = Path(path).read_bytes()
        value = json.loads(raw)
    except (OSError, ValueError, UnicodeError) as exc:
        _fail(f"{path}: {exc}")
    return power_calibration_from_dict(value)


def write_power_calibration(params: PowerParams, path: str | Path, device=None) -> None:
    """Write one immutable power calibration artifact without overwriting."""
    serialized = json.dumps(power_calibration_payload(params, device=device),
                            sort_keys=True, allow_nan=False, indent=2) + "\n"
    destination = Path(path)
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        with destination.open("x", encoding="utf-8") as stream:
            stream.write(serialized)
    except FileExistsError:
        _fail(f"Refusing to overwrite {destination}")
    except OSError as exc:
        _fail(f"Cannot write {destination}: {exc}")
