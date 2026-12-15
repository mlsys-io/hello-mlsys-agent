"""Capacity under the SLA: the highest load at which one design still meets the task's performance constraints.

A task's trace offers a fixed amount of work inside the task's ``duration_s`` window (9.2: 12 requests,
1344 output tokens in 60 s, so 22.4 tok/s), and goodput divides by that window. Every design that serves
the whole trace inside the SLA therefore scores the same goodput, however much headroom it has left.
Capacity asks the next question: how many times that load can the design take and still meet the SLA?

Load multiple k (``tile``)
    The base trace has N requests arriving over one *arrival cycle* P (the arrival span plus one mean
    gap: N arrivals every P/N; 9.2's 0..2200 ms is a 2400 ms cycle). Load k plays k copies of the
    trace, copy j shifted j*P/k later, so the arrivals interleave inside the burst instead of being
    spread over the window. Each copy keeps every request's input and output length, category and
    prefix group; copy j's request IDs get a ``~j`` suffix (copy 0 keeps the trace's own IDs, so
    k = 1 is the trace byte for byte). Offered output tokens per ``duration_s`` -- and requests -- are
    k times the base, and every request still has to finish inside the same window, as at k = 1.
    A load between whole copies adds the first requests of one more copy, in arrival order, so the
    search can count in single requests; ``capacity_x`` is then the exact offered multiple (offered
    output tokens / the base trace's), not a rounded k.

    Supported traces are open loop without dependencies (9.2 and its holdouts). A DAG trace (9.3)
    measures one workflow's makespan; repeating it is not "more of the same load", so it is refused.
    A sequential trace (9.1) has no arrival rate to multiply.

Search (``search``)
    k = 1 is the design's own run. Then k doubles (2, 4, ... up to ``max_x``, at most 64) until a load
    fails, then bisects (geometric midpoints, whole requests) until the last passing and first failing
    loads are within 5% or one request apart. One request can be a big step at low k (one of 9.2's
    256-token requests is 19% of its 1344 tokens), so ``capacity_limit`` names the failing load too.
    Pass/fail is the task's verdict from ``mlab.jobs`` (the same constraint check as
    ``evaluate``), so the SLA logic lives in one place. The simulator is deterministic, so the search is
    too. It assumes a heavier load never passes where a lighter one failed (it never re-checks below).
"""

import math

MAX_X = 64
STEP = 0.05
CAPACITY_OBJECTIVES = {"goodput_tok_s", "throughput_tok_s"}
_UNITS = {"ttft_ms": "ms", "tpot_ms": "ms", "e2e_ms": "ms", "makespan_s": "s", "critical_path_s": "s",
          "goodput_tok_s": "tok/s", "throughput_tok_s": "tok/s", "vram_peak_gib": "GiB", "kv_peak_gib": "GiB"}
_NAMES = {"ttft_ms": "TTFT", "tpot_ms": "TPOT", "e2e_ms": "end-to-end latency", "completion_rate": "completion rate",
          "goodput_tok_s": "goodput", "throughput_tok_s": "throughput"}


def unsupported(mode, rows):
    """Why this trace cannot be tiled into a load multiple, or None when it can."""
    if mode == "sequential":
        return "the trace is sequential (each request waits for the previous one), so it has no arrival rate to multiply"
    dependent = sum(1 for row in rows if row.get("depends_on"))
    if mode == "dag" or dependent:
        return (f"the trace is a workflow DAG ({dependent} dependent requests); repeating a workflow is not more of "
                "the same load, so capacity covers open-loop traces without dependencies only")
    if any(not isinstance(row.get("arrival_ms"), (int, float)) for row in rows):
        return "some requests have no arrival time"
    return None


def _tokens(rows):
    return sum(int(row.get("output_tokens_target") or 0) for row in rows)


def _order(rows):
    return sorted(range(len(rows)), key=lambda i: (rows[i]["arrival_ms"], i))


def cycle_ms(rows):
    """The trace's arrival cycle: its arrival span plus one mean gap (N arrivals, one every cycle/N)."""
    arrivals = [row["arrival_ms"] for row in rows]
    if len(arrivals) < 2:
        return 0.0
    return (max(arrivals) - min(arrivals)) * len(arrivals) / (len(arrivals) - 1)


def offered_x(rows, count):
    """The offered multiple of ``count`` requests: their output tokens over the base trace's (requests if none)."""
    full, part = divmod(count, len(rows))
    total = _tokens(rows)
    if not total:
        return count / len(rows)
    return (full * total + _tokens([rows[i] for i in _order(rows)[:part]])) / total


def tile(rows, count):
    """``count`` requests of the trace offered at its load multiple (see the module docstring); ``count`` >= 1."""
    if count == len(rows):
        return [dict(row) for row in rows]
    full, part = divmod(count, len(rows))
    order = _order(rows)
    shift = cycle_ms(rows) / offered_x(rows, count)
    tiled = []
    for copy in range(full + (1 if part else 0)):
        for i in order if copy < full else order[:part]:
            row = dict(rows[i])
            if copy:
                row["request_id"] = f"{row['request_id']}~{copy}"
                row["arrival_ms"] = round(row["arrival_ms"] + copy * shift, 3)
            tiled.append(row)
    if len({row["request_id"] for row in tiled}) != len(tiled):
        raise ValueError("tiled request IDs collide with the trace's own IDs")
    return sorted(tiled, key=lambda row: row["arrival_ms"])


def _number(value, unit):
    if unit == "ms":
        return f"{value:.0f} ms"
    return f"{value:.3g}" + (f" {unit}" if unit else "")


def describe(constraint):
    """``TTFT p99 2140 ms > 2000 ms`` for a constraint that was not met."""
    metric = constraint["metric"]
    base, _, stat = metric.partition(".")
    unit = _UNITS.get(base, "")
    name = _NAMES.get(base, base) + (f" {stat}" if stat else "")
    observed, value = constraint.get("observed"), constraint.get("value")
    if observed is None:
        return f"{name} was not measured (needs {constraint['op']} {_number(value, unit)})"
    relation = "=" if observed == value else ">" if observed > value else "<"
    return f"{name} {_number(observed, unit)} {relation} {_number(value, unit)}"


def _why(row, duration_s):
    """Why a run did not meet the task's constraints, in words."""
    broken = [describe(c) for c in row.get("constraints", []) if c.get("met") is False]
    if broken:
        return "; ".join(broken)
    if row.get("status") == "rejected":
        error = row.get("error") or {}
        return f"the simulator refused the run ({error.get('code', 'rejected')}: {error.get('message', '')[:160]})"
    failure = row.get("failure_class")
    if failure == "simulation_limit":
        return f"some requests did not finish inside the {duration_s:g} s window"
    if failure == "modeled_oom":
        return "the design runs out of memory (modeled)"
    if row.get("status") != "succeeded":
        return f"the run {row.get('status')} ({failure or 'no failure class'})"
    pending = [c["metric"] for c in row.get("constraints", []) if c.get("met") is None]
    return "could not judge " + ", ".join(pending) if pending else "the task's constraints were not met"


def _x_words(x):
    return f"{x:.3g}x"


def search(run, rows, base_row, duration_s, max_x=MAX_X, *, details=False):
    """The highest load multiple meeting the task's constraints.

    ``run(count)`` evaluates the trace tiled to ``count`` requests and returns an ``mlab.jobs`` result row;
    ``base_row`` is the design's own row at k = 1 (it is not run again)."""
    n = len(rows)
    passes = {n: bool(base_row.get("meets_constraints"))}
    found = {n: base_row}
    runs = 1
    if not passes[n]:
        limit = f"fails at 1x: {_why(base_row, duration_s)}"
        return {**({"capacity_capped": False} if details else {}), "capacity_x": 0, "capacity_tok_s": 0, "capacity_req_s": 0, "capacity_limit": limit, "capacity_runs": runs}
    most = max(n, math.floor(max_x * n + 1e-9))

    def judge(count):
        nonlocal runs
        found[count] = run(count)
        passes[count] = bool(found[count].get("meets_constraints"))
        runs += 1
        return passes[count]

    low, high = n, None
    while high is None and low < most:
        nxt = min(2 * low, most)
        if judge(nxt):
            low = nxt
        else:
            high = nxt
    if high is not None:
        while high - low > 1 and offered_x(rows, high) / offered_x(rows, low) - 1 > STEP:
            mid = min(high - 1, max(low + 1, round(math.sqrt(low * high))))
            if judge(mid):
                low = mid
            else:
                high = mid
        limit = f"{_why(found[high], duration_s)} at {_x_words(offered_x(rows, high))}"
    else:
        limit = f"not reached by {_x_words(offered_x(rows, low))} (the search stops there)"
    metrics = found[low].get("metrics") or {}
    served = metrics.get("goodput_tok_s")
    if served is None:
        served = metrics.get("throughput_tok_s", 0)
    return {**({"capacity_capped": high is None} if details else {}), "capacity_x": round(offered_x(rows, low), 3), "capacity_tok_s": served,
            "capacity_req_s": round(low / duration_s, 4), "capacity_limit": limit, "capacity_runs": runs}


def rank(rows):
    """Competition rank by demonstrated passing load within one trace and seed."""
    groups = {}
    for row in rows:
        row["capacity_rank"] = None
        if row.get("meets_constraints") and row.get("capacity_x", 0) > 0:
            groups.setdefault((row["workload"], row["seed"]), []).append(row)
    for group in groups.values():
        loads = sorted({row["capacity_x"] for row in group}, reverse=True)
        ranks = {load: 1 + sum(row["capacity_x"] > load for row in group) for load in loads}
        for row in group:
            row["capacity_rank"] = ranks[row["capacity_x"]]
