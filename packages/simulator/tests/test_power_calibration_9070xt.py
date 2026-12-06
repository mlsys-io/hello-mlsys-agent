"""The committed RX 9070 XT power calibration closes the predict -> measure ->
calibrate loop: it reproduces the two measured fit configurations and predicts
the held-out configuration within the validation tolerance."""

import json
import unittest
from pathlib import Path

from mlsys_sim.agent_catalog import resolve_agent_device, resolve_agent_model
from mlsys_sim.energy import load_power_calibration, predict_request_energy
from mlsys_sim.schema import Experiment, InfraSpec, RequestSpec, StrategySpec

EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "course"
MEASUREMENTS = EXAMPLES / "power-calibration-9070xt.measurements.json"
CALIBRATION = EXAMPLES / "power-calibration-9070xt.json"

# The fit is a closed-form two-point solve, so the train configurations are
# reproduced to machine precision; the holdout is the genuine generalization
# check. Keep the tolerance tight but not floating-point-exact.
HOLDOUT_REL_TOL = 0.01


def work_for(model, device, isl, osl):
    exp = Experiment(strategy=StrategySpec(model=model, tensor_parallel_size=1),
                     infra=InfraSpec(devices=(device,)),
                     workload=(RequestSpec(request_id="r", arrival_ms=0.0,
                                           input_tokens=isl, output_tokens=osl),))
    return predict_request_energy(exp, isl, osl)["work"]


class PowerCalibration9070xtTests(unittest.TestCase):
    def setUp(self):
        with open(MEASUREMENTS) as stream:
            self.measurements = json.load(stream)
        self.params = load_power_calibration(CALIBRATION)
        self.model = resolve_agent_model("qwen3-0.6b", "BF16", "BF16", 4096)
        self.device = resolve_agent_device("rx9070xt", "rx9070xt")

    def test_calibration_is_valid_and_calibrated(self):
        self.assertEqual(self.params.source, "calibrated")
        self.assertGreater(self.params.e_flop_j, 0.0)
        self.assertGreater(self.params.e_byte_j, 0.0)
        self.assertEqual(len(self.params.fitted_from), 2)

    def test_work_split_is_pure_memory_at_short_context(self):
        # The ISL 256 configuration is entirely memory-bound: zero compute-bound
        # FLOPs. This is the design row that lets the fit span the byte axis.
        work = work_for(self.model, self.device, 256, 128)
        self.assertEqual(work["flops_compute_bound"], 0.0)
        self.assertGreater(work["bytes_memory_bound"], 0.0)

    def test_train_configurations_are_reproduced(self):
        for record in self.measurements["records"]:
            if record["role"] != "train":
                continue
            work = work_for(self.model, self.device,
                            record["input_tokens"], record["output_tokens"])
            predicted = (self.params.e_flop_j * work["flops_compute_bound"]
                         + self.params.e_byte_j * work["bytes_memory_bound"])
            relative = abs(predicted - record["measured_net_j"]) / record["measured_net_j"]
            self.assertLessEqual(relative, 1e-9,
                                 f"{record['config_id']} not reproduced: {predicted} vs {record['measured_net_j']}")

    def test_holdout_is_predicted_within_tolerance(self):
        for record in self.measurements["records"]:
            if record["role"] != "holdout":
                continue
            work = work_for(self.model, self.device,
                            record["input_tokens"], record["output_tokens"])
            predicted = (self.params.e_flop_j * work["flops_compute_bound"]
                         + self.params.e_byte_j * work["bytes_memory_bound"])
            relative = abs(predicted - record["measured_net_j"]) / record["measured_net_j"]
            self.assertLessEqual(relative, HOLDOUT_REL_TOL,
                                 f"holdout {record['config_id']} off: "
                                 f"{predicted} vs {record['measured_net_j']} ({relative * 100:.2f}%)")

    def test_calibration_predicts_workload_via_power_report(self):
        # The calibrated rates charge at least as much energy as the peak-rate
        # minimum for a real workload (the lower-bound semantics hold end-to-end).
        exp = Experiment(strategy=StrategySpec(model=self.model, tensor_parallel_size=1),
                         infra=InfraSpec(devices=(self.device,)),
                         workload=(RequestSpec(request_id="r", arrival_ms=0.0,
                                               input_tokens=512, output_tokens=256),))
        from mlsys_sim.energy import power_report
        peak = power_report(exp)
        calibrated = power_report(exp, power_calibration=self.params)
        self.assertEqual(peak["status"], "PEAK_RATE")
        self.assertEqual(calibrated["status"], "CALIBRATED")
        self.assertGreaterEqual(calibrated["total"]["net_j"], peak["total"]["net_j"])


if __name__ == "__main__":
    unittest.main()
