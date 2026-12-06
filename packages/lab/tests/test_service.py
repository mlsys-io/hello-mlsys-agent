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
