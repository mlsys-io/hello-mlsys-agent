"""mlab.service_gpu: prepare a design for a real GPU, and score what the card measured into service-design names.

No GPU is needed: the measure stage's output is built here from the prepared trace, with the harness's own record."""

import copy
import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from mlab import service, service_gpu
from mlab.sandbox import vllm_harness as harness

DESIGN = {"task": "9.2", "base": "baseline", "overrides": {"serving.max_concurrency": 16}, "workload": "development",
          "profile": "protocol-v1.21", "site": "office", "gpu": "RTX 5080", "sandbox": "sandbox-v0.2.3"}


def call(argv, payload):
    out, err = io.StringIO(), io.StringIO()
    with mock.patch("sys.stdin", io.StringIO(json.dumps(payload))), redirect_stdout(out), redirect_stderr(err):
        code = service_gpu.main(argv)
    return code, out.getvalue(), err.getvalue()


def replayed(trace, first_ms=120.0, per_token_ms=12.0, failed=()):
    """What the harness observes replaying `trace` on an unloaded card: every request starts on arrival."""
    rows = [json.loads(line) for line in trace["text"].splitlines() if line.strip()]
    out = []
    for row in rows:
        ready = float(row["arrival_ms"])
        tokens = row["output_tokens_target"]
        status = "completed"
        if row["request_id"] in failed:
            tokens, status = tokens // 2, "failed"
        finished = ready + first_ms + per_token_ms * (tokens - 1)
        out.append({"request_id": row["request_id"], "ready_ms": ready, "started_ms": ready,
                    "first_token_ms": ready + first_ms, "finished_ms": finished, "output_tokens": tokens,
                    "output_tokens_target": row["output_tokens_target"], "status": status,
                    "service_ms": finished - ready})
    return out


def record(prepared, observations, energy=True):
    rec = harness.build_record(observations=observations, vram_peak_mib=13312, kv_usage_peak=0.25,
                               log_text="INFO Available KV cache memory: 4.00 GiB\n",
                               engine=harness.plan(next(iter(prepared["runs"].values()))["spec"]), revision="70d244cc",
                               gpu=("NVIDIA GeForce RTX 5080", "GPU-abc", "595.99.02"),
                               versions={"vllm": "0.34.0", "torch": "2.14.0"}, ready_s=40, label="t")
    if energy:
        rec.update(harness.energy_fields("nvml_counter", 1200.0, 6.0, len(observations), idle_w=30.0))
    else:
        rec.update(harness.energy_fields("unavailable", None, 6.0, len(observations)))
    return rec


def measured(prepared, results):
    """The measure stage's output, as identity's stage code returns it."""
    return {"ok": True, "results": results, "session": {}, "score": prepared["score"]}


class PrepareTests(unittest.TestCase):
    def test_prepare_builds_the_design_service_design_builds_and_the_exact_trace(self):
        prepared = service_gpu.prepare(dict(DESIGN))
        score = prepared["score"]
        self.assertEqual(prepared["label"], "baseline_max_concurrency-16")
        self.assertEqual(score["design"], service.design_id("baseline", {"serving.max_concurrency": 16}))
        self.assertEqual(list(prepared["runs"]), ["load-12"], "1x only unless capacity is asked for")
        run = prepared["runs"]["load-12"]
        rows, fields = harness.trace_rows(run["trace"])  # the harness accepts the bytes and their hash
        self.assertEqual(len(rows), 12)
        self.assertEqual(fields["trace_sha256"], run["spec"]["workload"]["requests"]["sha256"])
        self.assertEqual(run["spec"]["strategy"]["serving"]["max_concurrency"], 16)
        engine = prepared["engine"]
        self.assertEqual(engine["model"], "Qwen/Qwen3-1.7B")
        self.assertEqual(engine["args"][engine["args"].index("--max-num-seqs") + 1], "16")
        self.assertFalse(prepared["sequential"])
        self.assertEqual((score["site"], score["gpu"], score["sandbox"]), ("office", "RTX 5080", "sandbox-v0.2.3"))
        self.assertEqual(score["max_x"], 0)
        json.dumps(prepared, allow_nan=False)  # it travels as a FlowMesh stage value

    def test_a_design_vllm_cannot_reproduce_never_reaches_a_gpu(self):
        design = dict(DESIGN, overrides={"serving.continuous_batching": False, "serving.max_concurrency": 8})
        with self.assertRaises(service_gpu.NotMeasurable) as caught:
            service_gpu.prepare(design)
        self.assertIn("cannot reproduce", str(caught.exception))
        self.assertEqual(type(caught.exception).__name__, "NotMeasurable", "lum.id matches the class name")

    def test_bad_inputs_fail_in_words(self):
        for change, code in (({"overrides": {"serving.nope": 1}}, "bad_overrides"), ({"base": "nope"}, "bad_base"),
                             ({"workload": "nope"}, "bad_workload"), ({"seed": "x"}, "E_SCHEMA"),
                             ({"capacity": {"max_x": 99}}, "bad_capacity"), ({"task": "8.1"}, "E_SCHEMA")):
            with self.subTest(change=change), self.assertRaises(service_gpu.ServiceError) as caught:
                service_gpu.prepare(dict(DESIGN, **change))
            self.assertEqual(caught.exception.code, code)

    def test_overrides_may_arrive_as_json_text(self):
        prepared = service_gpu.prepare(dict(DESIGN, overrides='{"serving.max_concurrency": 16}'))
        self.assertEqual(prepared["label"], "baseline_max_concurrency-16")

    def test_capacity_switch_and_ladder(self):
        self.assertEqual(service_gpu.capacity_max_x(None), 0)
        self.assertEqual(service_gpu.capacity_max_x(""), 0)
        self.assertEqual(service_gpu.capacity_max_x("false"), 0)
        self.assertEqual(service_gpu.capacity_max_x(True), 8)
        self.assertEqual(service_gpu.capacity_max_x('{"max_x": 4}'), 4)
        self.assertEqual(service_gpu.ladder(8), [1, 2, 4, 8])
        self.assertEqual(service_gpu.ladder(6), [1, 2, 4, 6])
        self.assertEqual(service_gpu.ladder(1), [1])
        with self.assertRaises(service_gpu.ServiceError):
            service_gpu.capacity_max_x({"max_x": 0})


class ScoreTests(unittest.TestCase):
    def setUp(self):
        self.prepared = service_gpu.prepare(dict(DESIGN))
        trace = self.prepared["runs"]["load-12"]["trace"]
        self.rec = record(self.prepared, replayed(trace))

    def score(self, results):
        return service_gpu.score(measured(self.prepared, results))

    def test_score_answers_the_names_service_design_answers(self):
        answer = self.score([{"id": "load-12", "status": "measured", "record": self.rec}])
        # At one load, as this replay was: a capacity search is asked for separately on a card (a ladder of loads).
        simulated = service.design({**{k: DESIGN[k] for k in ("task", "base", "overrides", "workload", "profile")},
                                    "capacity": False})
        numbers = {k for k, v in simulated.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}
        # Every number the simulator answers with, the card answers with too (same names, same code), except what
        # only a simulator has: an idle-free critical path is the one the replay cannot isolate.
        missing = numbers - set(answer) - {"critical_path_s"}
        self.assertEqual(missing, set(), f"names the GPU answer lacks: {sorted(missing)}")
        self.assertEqual(answer["status"], "succeeded")
        self.assertEqual(answer["gpu_measured"], 1)
        self.assertEqual(answer["ttft_ms_p99"], 120.0)
        self.assertEqual(answer["meets_constraints"], 1)
        self.assertEqual(answer["completion_rate"], 1.0)
        self.assertEqual(answer["vram_peak_gib"], 13.0)
        self.assertEqual(answer["objective_value"], answer["goodput_tok_s"])
        self.assertEqual(answer["gpu"], "NVIDIA GeForce RTX 5080")
        self.assertEqual(answer["measured_on"], "vLLM on NVIDIA GeForce RTX 5080 at office (sandbox-v0.2.3) · "
                                                "task 9.2, development workload, seed 42")
        self.assertFalse(any("." in k for k in answer), "nesting is spelled with _")
        self.assertNotIn("seed", answer, "the seed is not a metric")
        json.dumps(answer, allow_nan=False)

    def test_energy_per_output_token_from_the_cards_reading(self):
        answer = self.score([{"id": "load-12", "status": "measured", "record": self.rec}])
        tokens = sum(o["output_tokens"] for o in self.rec["observations"])
        self.assertEqual(answer["output_tokens"], tokens)
        self.assertEqual(answer["energy_source"], "nvml_counter")
        self.assertEqual(answer["energy_j"], 1200.0)
        self.assertAlmostEqual(answer["energy_j_per_tok"], 1200.0 / tokens, places=4)
        self.assertAlmostEqual(answer["energy_j_per_tok_net"], (1200.0 - 30.0 * 6.0) / tokens, places=4)
        self.assertEqual(answer["power_w_idle"], 30.0)

    def test_no_energy_reading_is_absent_never_zero(self):
        rec = record(self.prepared, self.rec["observations"], energy=False)
        answer = self.score([{"id": "load-12", "status": "measured", "record": rec}])
        self.assertEqual(answer["energy_source"], "unavailable")
        for key in ("energy_j", "energy_j_per_tok", "energy_j_per_req", "power_w_avg"):
            self.assertNotIn(key, answer)

    def test_a_missed_limit_is_a_measurement_that_does_not_meet_it(self):
        slow = record(self.prepared, replayed(self.prepared["runs"]["load-12"]["trace"], first_ms=2500.0))
        answer = self.score([{"id": "load-12", "status": "measured", "record": slow}])
        self.assertEqual((answer["status"], answer["meets_constraints"]), ("succeeded", 0))
        self.assertEqual(answer["ttft_ms_p99"], 2500.0)
        self.assertTrue(any(c["metric"] == "ttft_ms.p99" and c["met"] is False for c in answer["constraints"]))

    def test_not_measured_and_failed_say_why(self):
        cases = [
            ({"ok": False, "error": {"code": "E_UNSUPPORTED", "message": "only BF16"}}, "not_measured", "only BF16"),
            ({"ok": False, "error": {"code": "E_SANDBOX", "message": "image too old"}}, "failed", "image too old"),
            ({"ok": True, "results": [{"id": "load-12", "status": "unsupported",
                                        "error": {"code": "E_UNSUPPORTED", "message": "no model"}}]},
             "not_measured", "no model"),
            ({"ok": True, "results": [{"id": "load-12", "status": "not_measured",
                                        "reason": "out of time in this GPU session"}]}, "not_measured", "out of time"),
            ({"ok": True, "results": [{"id": "load-12", "status": "failed",
                                        "error": {"code": "E_SANDBOX", "message": "vLLM did not become ready"}}]},
             "failed", "did not become ready"),
            ({"ok": True, "results": []}, "not_measured", "returned nothing"),
        ]
        for measure, status, words in cases:
            with self.subTest(status=status, words=words):
                answer = service_gpu.score({**measure, "score": self.prepared["score"]})
                self.assertEqual(answer["status"], status)
                self.assertIn(words, answer["reason"])
                self.assertEqual(answer["gpu_measured"], 0)
                self.assertNotIn("ttft_ms_p99", answer, "no number that a GPU did not produce")

    def test_cli_round_trip(self):
        code, out, _ = call(["prepare"], dict(DESIGN))
        self.assertEqual(code, 0)
        prepared = json.loads(out)
        rec = record(prepared, replayed(prepared["runs"]["load-12"]["trace"]))
        code, out, _ = call(["score"], measured(prepared, [{"id": "load-12", "status": "measured", "record": rec}]))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["status"], "succeeded")
        code, _, err = call(["prepare"], dict(DESIGN, overrides={"serving.continuous_batching": False,
                                                                 "serving.max_concurrency": 8}))
        self.assertEqual(code, 2)
        self.assertTrue(err.startswith("not_measurable: "))
        self.assertEqual(call(["nope"], {})[0], 2)


try:
    from mlab import capacity  # feat/capacity-under-sla
except ImportError:
    capacity = None


@unittest.skipIf(capacity is None, "mlab.capacity is not in this tree yet (feat/capacity-under-sla)")
class CapacityTests(unittest.TestCase):
    def setUp(self):
        self.prepared = service_gpu.prepare(dict(DESIGN, capacity={"max_x": 8}))

    def results(self, slow_from=None):
        out = []
        for load in self.prepared["score"]["loads"]:
            trace = self.prepared["runs"][load["id"]]["trace"]
            first = 2500.0 if slow_from and load["x"] >= slow_from else 120.0
            out.append({"id": load["id"], "status": "measured",
                        "record": record(self.prepared, replayed(trace, first_ms=first))})
        return out

    def test_the_ladder_is_tiled_by_mlab_capacity_on_one_engine(self):
        loads = self.prepared["score"]["loads"]
        self.assertEqual([load["count"] for load in loads], [12, 24, 48, 96])
        self.assertEqual([load["x"] for load in loads], [1.0, 2.0, 4.0, 8.0])
        specs = {json.dumps(run["spec"], sort_keys=True) for run in self.prepared["runs"].values()}
        self.assertEqual(len(specs), 1, "every load on the same engine: one vLLM server")
        for load in loads:
            rows, _ = harness.trace_rows(self.prepared["runs"][load["id"]]["trace"])
            self.assertEqual(len(rows), load["count"])

    def test_capacity_is_the_highest_passing_load_and_the_first_failure_says_why(self):
        answer = service_gpu.score(measured(self.prepared, self.results(slow_from=4)))
        self.assertEqual(answer["capacity_x"], 2.0)
        self.assertEqual(answer["capacity_req_s"], round(24 / 60, 4))
        self.assertEqual(answer["capacity_runs"], 3)
        self.assertIn("TTFT p99 2500 ms > 2000 ms at 4x", answer["capacity_limit"])
        self.assertIn("ladder 1x, 2x, 4x, 8x", answer["measured_on"])
        self.assertEqual(answer["ttft_ms_p99"], 120.0, "the top-level numbers are the design's own 1x run")

    def test_every_load_passing_says_where_the_ladder_stopped(self):
        answer = service_gpu.score(measured(self.prepared, self.results()))
        self.assertEqual((answer["capacity_x"], answer["capacity_runs"]), (8.0, 4))
        self.assertIn("not reached by 8x", answer["capacity_limit"])

    def test_failing_at_1x_is_zero_capacity(self):
        answer = service_gpu.score(measured(self.prepared, self.results(slow_from=1)))
        self.assertEqual((answer["capacity_x"], answer["capacity_tok_s"], answer["capacity_runs"]), (0, 0, 1))
        self.assertTrue(answer["capacity_limit"].startswith("fails at 1x: "))

    def test_a_load_the_session_ran_out_of_time_for_bounds_it(self):
        results = self.results()
        results[2] = {"id": results[2]["id"], "status": "not_measured", "reason": harness.OUT_OF_TIME}
        answer = service_gpu.score(measured(self.prepared, results))
        self.assertEqual(answer["capacity_x"], 2.0)
        self.assertIn("4x was not measured (out of time", answer["capacity_limit"])

    def test_a_trace_with_dependencies_has_no_capacity(self):
        with self.assertRaises(service_gpu.ServiceError) as caught:
            service_gpu.prepare(dict(DESIGN, task="9.3", overrides={}, capacity=True))
        self.assertEqual(caught.exception.code, "bad_capacity")


class ConstraintsTests(unittest.TestCase):
    def test_score_judges_against_the_tasks_own_constraints(self):
        from mlab import jobs
        prepared = service_gpu.prepare(dict(DESIGN))
        with jobs._exercise("9.2", "protocol-v1.21") as lab:
            task_constraints = [{k: c[k] for k in ("metric", "op", "value", "status")} for c in lab.task["constraints"]]
        spec_constraints = [{k: c[k] for k in ("metric", "op", "value", "status")}
                            for c in prepared["score"]["evaluation"]["constraints"]]
        self.assertEqual(copy.deepcopy(spec_constraints), task_constraints)


if __name__ == "__main__":
    unittest.main()
