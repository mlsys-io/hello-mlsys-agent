"""The agent API's per-deployment energy (the roofline power model, #15)."""

from copy import deepcopy
import json
from pathlib import Path
import unittest

from mlsys_sim.agent_adapter import simulate_agent_request
from mlsys_sim.agent_catalog import CATALOG_VERSION
from mlsys_sim.agent_contract import validate_agent_response
from mlsys_sim.schema import SimulationError

EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "agent"


def fixture(task="9.2"):
    return json.loads((EXAMPLES / f"task-{task}.protocol.request.json").read_text())


def execute(value):
    raw = json.dumps(value, ensure_ascii=False).encode("utf-8")
    result = simulate_agent_request(raw)
    validate_agent_response(raw, result)
    return raw, result


def on(request, hardware):
    request = deepcopy(request)
    request["catalog_version"] = CATALOG_VERSION  # v1 examples know only the RX 9070 XT
    for node in request["infra"]["nodes"]:
        for device in node["devices"]:
            device["hardware"] = hardware
    return request


class AgentEnergyTests(unittest.TestCase):
    def test_a_successful_run_reports_energy_per_deployment(self):
        _, response = execute(on(fixture(), "rx9070xt"))
        self.assertEqual(response["status"], "succeeded")
        (entry,) = response["energy"]
        self.assertEqual(entry["deployment_model"], response["effective_config"]["strategy"]["deployments"][0]["model"])
        self.assertEqual(entry["status"], "PEAK_RATE")
        self.assertIsNone(entry["reason"])
        self.assertTrue(entry["idle_power_declared"], "the RX 9070 XT declares a 15 W idle floor")
        self.assertEqual(entry["request_count"], 12)
        self.assertGreater(entry["gross_j"], entry["net_j"])
        self.assertGreater(entry["net_j"], 0)
        self.assertAlmostEqual(entry["j_per_request"], entry["gross_j"] / 12)
        self.assertGreater(entry["j_per_output_token"], 0)

    def test_multi_replica_and_multi_model_runs_charge_each_replica_its_requests(self):
        request = on(fixture("9.3"), "rx9070xt")
        _, response = execute(request)
        deployments = [d["model"] for d in request["strategy"]["deployments"]]
        self.assertEqual([e["deployment_model"] for e in response["energy"]], deployments)
        if response["status"] == "succeeded":
            for entry in response["energy"]:
                if entry["request_count"]:
                    self.assertEqual(entry["status"], "PEAK_RATE", entry)
                    self.assertGreater(entry["gross_j"], 0)
        self.assertTrue(any(d.get("replicas", 1) > 1 for d in request["strategy"]["deployments"]),
                        "the 9.3 example exercises a multi-replica deployment")

    def test_an_undeclared_idle_floor_is_said_not_hidden(self):
        _, response = execute(on(fixture(), "rtx5080"))
        (entry,) = response["energy"]
        self.assertEqual(entry["status"], "PEAK_RATE")
        self.assertFalse(entry["idle_power_declared"], "the RTX 5080 declares no idle power")

    def test_a_device_without_declared_power_is_unavailable(self):
        _, response = execute(on(fixture(), "ryzen-ai-max-395"))
        (entry,) = response["energy"]
        self.assertEqual(entry["status"], "UNAVAILABLE")
        self.assertIn("power", entry["reason"])
        self.assertIsNone(entry["gross_j"])

    def test_a_failed_run_reports_no_energy(self):
        request = on(fixture(), "rx9070xt")
        request["strategy"]["serving"]["gpu_memory_utilization"] = 0.01
        _, response = execute(request)
        self.assertEqual(response["failure_class"], "modeled_oom")
        (entry,) = response["energy"]
        self.assertEqual(entry["status"], "UNAVAILABLE")
        self.assertIn("did not succeed", entry["reason"])

    def test_the_contract_keeps_older_responses_valid_and_refuses_forged_energy(self):
        raw, response = execute(on(fixture(), "rx9070xt"))
        legacy = deepcopy(response)
        del legacy["energy"]
        validate_agent_response(raw, legacy)
        bad = deepcopy(response)
        bad["energy"][0]["gross_j"] = None
        with self.assertRaises(SimulationError):
            validate_agent_response(raw, bad)
        bad = deepcopy(response)
        bad["energy"] = []
        with self.assertRaises(SimulationError):
            validate_agent_response(raw, bad)
        bad = deepcopy(response)
        bad["energy"][0].update(status="UNAVAILABLE", reason="x")
        with self.assertRaises(SimulationError):
            validate_agent_response(raw, bad)
        failed_raw, failed = execute(dict(on(fixture(), "rx9070xt"), strategy={
            **fixture()["strategy"], "serving": {**fixture()["strategy"]["serving"], "gpu_memory_utilization": 0.01}}))
        forged = deepcopy(failed)
        forged["energy"][0].update(status="PEAK_RATE", reason=None, net_j=1.0, gross_j=2.0)
        with self.assertRaises(SimulationError):
            validate_agent_response(failed_raw, forged)


if __name__ == "__main__":
    unittest.main()
