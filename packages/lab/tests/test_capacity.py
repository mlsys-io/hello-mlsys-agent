"""Capacity under the SLA (mlab.capacity, mlab.service design): the highest load multiple a design still serves."""

import io
import json
import unittest
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from mlab import capacity, service
from mlab.core.io import ROOT

TRACE = ROOT / "tasks/9.2-sla/workloads/mixed_burst.requests.jsonl"
ROWS = [json.loads(line) for line in TRACE.read_text(encoding="utf-8").splitlines() if line.strip()]


def design(payload, argv=("design", "--profile", "protocol-v1.21")):
    out, err = io.StringIO(), io.StringIO()
    with mock.patch("sys.stdin", io.StringIO(json.dumps(payload))), redirect_stdout(out), redirect_stderr(err):
        code = service.main(list(argv))
    return code, json.loads(out.getvalue()) if out.getvalue() else None, err.getvalue()


def mix(rows):
    return Counter((r["input_tokens"], r["output_tokens_target"], r.get("category"), r.get("prefix_group")) for r in rows)


class TilingTests(unittest.TestCase):
    def test_one_copy_is_the_trace_itself(self):
        self.assertEqual(capacity.tile(ROWS, len(ROWS)), ROWS)
        self.assertEqual(capacity.offered_x(ROWS, len(ROWS)), 1)

    def test_k_copies_keep_each_copys_mix_and_multiply_the_offered_tokens(self):
        base_tokens = sum(r["output_tokens_target"] for r in ROWS)
        self.assertEqual(base_tokens, 1344, "9.2 development: 22.4 tok/s over its 60 s window")
        for k in (2, 3, 8, 64):
            tiled = capacity.tile(ROWS, k * len(ROWS))
            self.assertEqual(sum(r["output_tokens_target"] for r in tiled), k * base_tokens)
            self.assertEqual(capacity.offered_x(ROWS, k * len(ROWS)), k)
            self.assertEqual(len({r["request_id"] for r in tiled}), len(tiled), "request IDs stay unique")
            copies = {}
            for row in tiled:
                _, _, copy = row["request_id"].partition("~")
                copies.setdefault(int(copy or 0), []).append(row)
            self.assertEqual(sorted(copies), list(range(k)))
            cycle = capacity.cycle_ms(ROWS)
            for copy, rows in copies.items():
                self.assertEqual(mix(rows), mix(ROWS), f"copy {copy} keeps the trace's request mix")
                shifted = sorted(r["arrival_ms"] for r in rows)
                expected = sorted(r["arrival_ms"] + copy * cycle / k for r in ROWS)
                for got, want in zip(shifted, expected):
                    self.assertAlmostEqual(got, want, places=2)
            arrivals = [r["arrival_ms"] for r in tiled]
            self.assertEqual(arrivals, sorted(arrivals))
            self.assertLess(max(arrivals), 2 * cycle, "the copies interleave inside the burst, not across the window")

    def test_a_partial_copy_adds_the_first_requests_in_arrival_order(self):
        tiled = capacity.tile(ROWS, len(ROWS) + 3)
        extra = [r for r in tiled if r["request_id"].endswith("~1")]
        self.assertEqual([r["request_id"] for r in extra], ["r001~1", "r002~1", "r003~1"])
        self.assertAlmostEqual(capacity.offered_x(ROWS, len(ROWS) + 3), (1344 + 64 + 64 + 256) / 1344)

    def test_dags_and_sequential_traces_are_refused_in_words(self):
        self.assertIsNone(capacity.unsupported("open_loop", ROWS))
        self.assertIn("DAG", capacity.unsupported("dag", [{"request_id": "b", "depends_on": ["a"]}]))
        self.assertIn("sequential", capacity.unsupported("sequential", [{"request_id": "a"}]))


class SearchTests(unittest.TestCase):
    """The search itself, on a stand-in runner: a design that passes up to a fixed request count."""

    def runner(self, limit, calls):
        def run(count):
            calls.append(count)
            ok = count <= limit
            return {"meets_constraints": ok, "metrics": {"goodput_tok_s": capacity.offered_x(ROWS, count) * 22.4},
                    "constraints": [{"metric": "ttft_ms.p99", "op": "<", "value": 2000,
                                     "observed": 1500 if ok else 2140.4, "met": ok}]}
        return run

    def test_doubles_then_bisects_to_one_request_or_five_percent(self):
        calls = []
        base = self.runner(10**9, [])(len(ROWS))
        found = capacity.search(self.runner(30, calls), ROWS, base, 60)
        self.assertEqual(calls[:2], [24, 48])
        self.assertEqual(found["capacity_x"], round(capacity.offered_x(ROWS, 30), 3))
        self.assertEqual(found["capacity_req_s"], 0.5)
        self.assertEqual(found["capacity_runs"], 1 + len(calls))
        self.assertRegex(found["capacity_limit"], r"^TTFT p99 2140 ms > 2000 ms at [\d.]+x$")
        self.assertEqual(calls, sorted(set(calls), key=calls.index), "no load is run twice")
        self.assertEqual(found, capacity.search(self.runner(30, []), ROWS, base, 60), "deterministic")

    def test_a_design_that_never_fails_stops_at_the_cap(self):
        calls = []
        base = self.runner(10**9, [])(len(ROWS))
        found = capacity.search(self.runner(10**9, calls), ROWS, base, 60)
        self.assertEqual(calls, [24, 48, 96, 192, 384, 768])
        self.assertEqual((found["capacity_x"], found["capacity_runs"]), (64, 7))
        self.assertEqual(found["capacity_limit"], "not reached by 64x (the search stops there)")
        capped = capacity.search(self.runner(10**9, []), ROWS, base, 60, max_x=12)
        self.assertEqual(capped["capacity_x"], 12)
        self.assertEqual(capped["capacity_limit"], "not reached by 12x (the search stops there)")

    def test_failing_at_one_x_is_zero_with_words(self):
        failing = self.runner(0, [])(len(ROWS))
        found = capacity.search(self.runner(0, []), ROWS, failing, 60)
        self.assertEqual((found["capacity_x"], found["capacity_tok_s"], found["capacity_runs"]), (0, 0, 1))
        self.assertEqual(found["capacity_limit"], "fails at 1x: TTFT p99 2140 ms > 2000 ms")


class DesignCapacityTests(unittest.TestCase):
    """On the in-tree simulator (protocol-v1.21, the RTX 5080)."""

    def payload(self, concurrency, model="llm-0.6b", **extra):
        return {"task": "9.2", "base": "baseline", "profile": "protocol-v1.21",
                "overrides": {"serving.max_concurrency": concurrency, "deployments.model": model}, **extra}

    def test_capacity_false_is_todays_answer_and_capacity_only_adds(self):
        code, off, _ = design(self.payload(16, capacity=False))
        self.assertEqual(code, 0)
        self.assertFalse(any(key.startswith("capacity") for key in off))
        self.assertNotIn("capacity", off["measured_on"])
        code, on, _ = design(self.payload(16))
        self.assertEqual(code, 0)
        added = {key: value for key, value in on.items() if key.startswith("capacity")}
        self.assertEqual(set(added), {"capacity_x", "capacity_tok_s", "capacity_req_s", "capacity_limit", "capacity_runs"})
        self.assertEqual({k: v for k, v in on.items() if k not in added and k != "measured_on"},
                         {k: v for k, v in off.items() if k != "measured_on"}, "every k = 1 metric is unchanged")
        self.assertTrue(on["measured_on"].startswith(off["measured_on"] + "; capacity: highest load meeting the SLA, "))
        self.assertIn(f"{on['capacity_runs']} simulator runs", on["measured_on"])

    def test_the_tiled_trace_at_one_x_measures_exactly_the_designs_own_numbers(self):
        probe = {}

        def search(run, rows, base_row, duration_s, max_x):
            probe.update(tiled=run(len(rows)), base=base_row)
            return {"capacity_runs": 1}

        with mock.patch("mlab.capacity.search", side_effect=search):
            code, _, _ = design(self.payload(8))
        self.assertEqual(code, 0)
        self.assertEqual(probe["tiled"]["metrics"], probe["base"]["metrics"])
        self.assertEqual(probe["tiled"]["constraints"], probe["base"]["constraints"])

    def test_capacity_grows_with_max_concurrency(self):
        found = {}
        for concurrency in (1, 4, 8, 12, 16, 32):
            code, result, _ = design(self.payload(concurrency))
            self.assertEqual(code, 0)
            found[concurrency] = result["capacity_x"]
            if concurrency >= 4:
                self.assertEqual(result["goodput_tok_s"], 22.4,
                                 "at 1x every design that meets the SLA scores the same goodput -- the reason for capacity")
        self.assertEqual(found[1], 0)
        self.assertLess(found[1], found[4])
        self.assertLess(found[4], found[8])
        self.assertLessEqual(found[12], found[16])
        self.assertLess(found[12], found[32], "concurrency beyond the trace's 12 requests now shows")

    def test_a_design_failing_at_one_x_has_zero_capacity_in_words(self):
        code, result, _ = design(self.payload(1, model="llm-1.7b"))
        self.assertEqual(code, 0)
        self.assertEqual((result["capacity_x"], result["capacity_tok_s"], result["capacity_runs"]), (0, 0, 1))
        self.assertRegex(result["capacity_limit"], r"^fails at 1x: TTFT p99 \d+ ms > 2000 ms$")

    def test_max_x_caps_the_search(self):
        code, result, _ = design(self.payload(32, capacity={"max_x": 2}))
        self.assertEqual(code, 0)
        self.assertLessEqual(result["capacity_x"], 2)

    def test_the_switch_and_unsupported_traces(self):
        code, result, _ = design({"task": "9.3"})
        self.assertEqual(code, 0)
        self.assertFalse(any(key.startswith("capacity") for key in result), "9.3 minimizes makespan; off by default")
        code, result, err = design({"task": "9.3", "capacity": True})
        self.assertEqual((code, result), (2, None))
        self.assertIn("DAG", err)
        for bad in ({"max_x": 0}, {"max_x": 65}, {"steps": 3}, 7, "maybe"):
            code, _, err = design(self.payload(8, capacity=bad))
            self.assertEqual(code, 2, bad)
            self.assertIn("bad_capacity", err)


if __name__ == "__main__":
    unittest.main()
