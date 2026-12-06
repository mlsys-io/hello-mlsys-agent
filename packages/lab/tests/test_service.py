"""mlab.service: one flat JSON answer per module call (lum.id compute modules)."""

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from mlab import service


def call(argv, payload):
    out, err = io.StringIO(), io.StringIO()
    with mock.patch("sys.stdin", io.StringIO(json.dumps(payload))), redirect_stdout(out), redirect_stderr(err):
        code = service.main(argv)
    return code, out.getvalue(), err.getvalue()


class ServiceTests(unittest.TestCase):
    def test_design_answers_flat_numbers_and_says_what_measured_them(self):
        code, out, _ = call(["design", "--profile", "protocol-v1.21"],
                            {"task": "9.2", "overrides": {"deployments.model": "llm-0.6b", "serving.max_concurrency": 16}})
        self.assertEqual(code, 0)
        result = json.loads(out)
        numbers = {k for k, v in result.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}
        self.assertIn("goodput_tok_s", numbers)
        self.assertIn("ttft_ms_p99", numbers, "nesting is spelled with _, never .")
        self.assertIn(result["meets_constraints"], (0, 1))
        self.assertNotIn("seed", numbers, "the seed is not a metric")
        self.assertFalse(any("." in k for k in numbers))
        self.assertEqual(result["design"], "baseline_model-llm-0_6b_max_concurrency-16")
        self.assertIn("protocol-v1.21", result["measured_on"])
        self.assertIn("task 9.2", result["measured_on"])

    def test_the_input_profile_wins_over_the_default(self):
        code, out, _ = call(["design", "--profile", "protocol-v1.21"], {"task": "9.2", "profile": "protocol-v1.20"})
        self.assertEqual(code, 0)
        self.assertIn("protocol-v1.20", json.loads(out)["measured_on"])

    def test_a_path_outside_the_decision_space_fails_in_words(self):
        code, out, err = call(["design"], {"task": "9.2", "overrides": {"serving.max_concurency": 16}})
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("not a decision variable", err)

    def test_unknown_base_and_bad_input_fail_in_words(self):
        code, _, err = call(["design"], {"task": "9.2", "base": "no_such_template"})
        self.assertEqual(code, 2)
        self.assertIn("has no template", err)
        code, _, err = call(["design"], {"task": "9.2", "overrides": "{not json"})
        self.assertEqual(code, 2)
        self.assertIn("overrides", err)

    def test_one_deployment_by_index(self):
        candidate = {"strategy": {"deployments": [{"model": "a"}, {"model": "b"}], "serving": {}}}
        out = service.apply_overrides(candidate, {"deployments[1].model": "c", "serving.max_concurrency": 4},
                                      ["deployments.model", "serving.max_concurrency"])
        self.assertEqual([d["model"] for d in out["strategy"]["deployments"]], ["a", "c"])
        self.assertEqual(out["strategy"]["serving"]["max_concurrency"], 4)
        self.assertEqual(candidate["strategy"]["deployments"][1]["model"], "b", "the template is not mutated")
        with self.assertRaises(service.ServiceError):
            service.apply_overrides(candidate, {"deployments[2].model": "x"}, ["deployments.model"])

    def test_usage(self):
        code, _, err = call(["nope"], {})
        self.assertEqual(code, 2)
        self.assertIn("usage", err)


if __name__ == "__main__":
    unittest.main()


class StepServiceTests(unittest.TestCase):
    """workload, hardware, compose: the steps before ``design`` in a workflow that shows what it measures on."""

    def test_workload_says_what_the_trace_looks_like_and_passes_its_name_on(self):
        code, out, _ = call(["workload"], {"task": "9.2"})
        self.assertEqual(code, 0)
        result = json.loads(out)
        self.assertEqual((result["task"], result["workload"]), ("9.2", "development"))
        self.assertGreater(result["requests"], 0)
        self.assertLessEqual(result["input_tokens_p50"], result["input_tokens_p99"])
        self.assertTrue(0 <= result["short_share"] <= 1)
        self.assertIn("development trace", result["measured_on"])
        code, out, _ = call(["workload"], {"task": "9.2", "workload": "long_prompt_distribution"})
        self.assertEqual(code, 0)
        self.assertLess(json.loads(out)["short_share"], result["short_share"], "the long holdout is longer")

    def test_an_unknown_workload_fails_in_words(self):
        code, out, err = call(["workload"], {"task": "9.2", "workload": "nope"})
        self.assertEqual((code, out), (2, ""))
        self.assertIn("has no workload", err)

    def test_hardware_names_the_card_its_memory_and_count(self):
        code, out, _ = call(["hardware", "--profile", "protocol-v1.21"], {"task": "9.2"})
        self.assertEqual(code, 0)
        result = json.loads(out)
        self.assertEqual((result["profile"], result["gpus"], result["gpu_memory_gib"]), ("protocol-v1.21", 1, 16.0))
        self.assertIn("RTX", result["gpu"])
        self.assertGreater(result["memory_bandwidth_gbs"], 0)
        self.assertIn("does not measure", result["measured_on"])
        code, out, _ = call(["hardware"], {"task": "9.3", "profile": "protocol-v1.20"})
        self.assertEqual(json.loads(out)["gpus"], 4, "9.3 runs on four cards")
        code, _, err = call(["hardware"], {"profile": "protocol-v0"})
        self.assertEqual(code, 2)
        self.assertIn("unknown profile", err)

    def test_compose_checks_the_rules_and_sizes_memory_from_the_workload(self):
        small = {"task": "9.2", "overrides": {"serving.max_concurrency": 8}, "prompt_tokens": 8192, "answer_tokens": 256}
        code, out, _ = call(["compose", "--profile", "protocol-v1.21"], small)
        self.assertEqual(code, 0)
        fits = json.loads(out)
        self.assertEqual((fits["design"], fits["max_concurrency"], fits["tokens_per_request"]),
                         ("baseline_max_concurrency-8", 8, 8448))
        self.assertEqual(fits["fits_memory"], 1)
        code, out, _ = call(["compose", "--profile", "protocol-v1.21"], {**small, "overrides": {"serving.max_concurrency": 32}})
        crowded = json.loads(out)
        self.assertEqual(crowded["fits_memory"], 0)
        self.assertLess(crowded["requests_that_fit"], 32)
        self.assertIn("fit in memory at once", crowded["measured_on"])
        code, out, _ = call(["compose", "--profile", "protocol-v1.21"],
                            {"task": "9.2", "overrides": {"serving.max_concurrency": 8}, "input_tokens_p99": 8192, "output_tokens_p99": 256})
        self.assertEqual(json.loads(out)["tokens_per_request"], 8448, "the workload step's names are taken as they are")
        code, _, err = call(["compose"], {"task": "9.2", "overrides": {"serving.max_concurency": 16}})
        self.assertEqual(code, 2)
        self.assertIn("not a decision variable", err)
