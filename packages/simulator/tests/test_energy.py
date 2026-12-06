"""Roofline power model: binding-resource work split, the three energy states,
closed-form calibration, and the predict_experiment wiring."""

import json
import os
import tempfile
import unittest

from mlsys_sim.config import experiment_from_dict
from mlsys_sim.energy import (PROTOCOL, energy_j, fit_power_calibration,
                              load_power_calibration, power_calibration_from_dict,
                              power_calibration_payload, power_report,
                              predict_request_energy, request_power_work,
                              step_power_work, uncalibrated_params,
                              write_power_calibration)
from mlsys_sim.performance import predict_experiment
from mlsys_sim.schema import DeviceSpec, SimulationError


def powered_exp(device=None, workload=None):
    device = device or {"id": "rx9070xt", "power_w": 304.0, "idle_power_w": 15.0,
                        "compute_tflops": 195.0, "memory_bandwidth_gbps": 640.0}
    spec = {"infra": {"devices": [device]}}
    if workload is not None:
        spec["workload"] = workload
    return experiment_from_dict(spec)


class PowerWorkSplitTests(unittest.TestCase):
    def test_macros_charge_to_their_binding_resource(self):
        breakdown = {
            "_duration_ms": 100.0,
            "linear": {"flops_per_rank": 1000.0, "hbm_bytes_per_rank": 500.0,
                       "compute_ms": 50.0, "memory_ms": 10.0, "duration_ms": 50.0},
            "attention": {"flops_per_rank": 200.0, "hbm_bytes_per_rank": 800.0,
                          "compute_ms": 10.0, "memory_ms": 30.0, "duration_ms": 30.0},
        }
        work = step_power_work(breakdown)
        self.assertAlmostEqual(work.flops_compute_bound, 1000.0)   # linear is compute-bound
        self.assertAlmostEqual(work.bytes_memory_bound, 800.0)     # attention is memory-bound
        self.assertAlmostEqual(work.active_ms, 80.0)
        self.assertAlmostEqual(work.idle_ms, 20.0)                 # residual step time

    def test_idle_floor_is_never_negative(self):
        # macros exceed the declared total -> idle clamps to zero, not negative
        breakdown = {
            "_duration_ms": 10.0,
            "linear": {"flops_per_rank": 1.0, "hbm_bytes_per_rank": 1.0,
                       "compute_ms": 20.0, "memory_ms": 0.0, "duration_ms": 20.0},
        }
        work = step_power_work(breakdown)
        self.assertAlmostEqual(work.idle_ms, 0.0)

    def test_macros_without_work_fields_are_ignored(self):
        breakdown = {
            "_duration_ms": 5.0,
            "communication": {"duration_ms": 2.0},   # no flops/bytes fields
            "linear": {"flops_per_rank": 4.0, "hbm_bytes_per_rank": 8.0,
                       "compute_ms": 1.0, "memory_ms": 1.0, "duration_ms": 3.0},
        }
        work = step_power_work(breakdown)
        self.assertAlmostEqual(work.flops_compute_bound, 4.0)
        self.assertAlmostEqual(work.active_ms, 3.0)

    def test_request_power_scales_with_output_tokens(self):
        prefill_bd = {"linear": {"flops_per_rank": 100.0, "hbm_bytes_per_rank": 50.0,
                                 "compute_ms": 10.0, "memory_ms": 5.0, "duration_ms": 10.0}}
        decode_bd = {"linear": {"flops_per_rank": 20.0, "hbm_bytes_per_rank": 10.0,
                                "compute_ms": 2.0, "memory_ms": 1.0, "duration_ms": 2.0}}
        w10 = request_power_work(prefill_bd, 10.0, decode_bd, 2.0, 10)
        w20 = request_power_work(prefill_bd, 10.0, decode_bd, 2.0, 20)
        self.assertAlmostEqual(w10.flops_compute_bound, 100.0 + 10 * 20.0)
        self.assertAlmostEqual(w20.flops_compute_bound, 100.0 + 20 * 20.0)
        self.assertGreater(w20.flops_compute_bound, w10.flops_compute_bound)

    def test_rejects_non_finite_work_fields(self):
        with self.assertRaises(SimulationError) as caught:
            step_power_work({"_duration_ms": 1.0,
                             "linear": {"flops_per_rank": float("inf"),
                                        "hbm_bytes_per_rank": 1.0,
                                        "compute_ms": 1.0, "memory_ms": 0.0}})
        self.assertEqual(caught.exception.code, "INVALID_POWER_CALIBRATION")


class EnergyStateTests(unittest.TestCase):
    def test_unavailable_when_device_declares_no_power(self):
        exp = powered_exp({"id": "no-power"})   # power_w defaults to 0
        report = predict_request_energy(exp, 256, 128)
        self.assertEqual(report["status"], "UNAVAILABLE")
        self.assertIn("power_w", report["reason"])

    def test_unavailable_for_empty_workload(self):
        exp = powered_exp(workload=[])
        self.assertEqual(power_report(exp)["status"], "UNAVAILABLE")

    def test_peak_rate_rates_are_tdp_derived(self):
        device = DeviceSpec(id="d", power_w=304.0, idle_power_w=15.0,
                            compute_tflops=195.0, memory_bandwidth_gbps=640.0)
        params = uncalibrated_params(device)
        headroom = 304.0 - 15.0
        self.assertAlmostEqual(params.e_flop_j, headroom / (195.0 * 1e12))
        self.assertAlmostEqual(params.e_byte_j, headroom / (640.0 * 1e9))
        self.assertEqual(params.source, "uncalibrated_peak_rate")
        self.assertEqual(params.protocol, PROTOCOL)

    def test_peak_rate_rejects_idle_at_or_above_tdp(self):
        for idle in (100.0, 101.0):
            device = DeviceSpec(id="d", power_w=100.0, idle_power_w=idle)
            with self.assertRaises(SimulationError):
                uncalibrated_params(device)

    def test_peak_rate_report_has_net_below_gross(self):
        report = predict_request_energy(powered_exp(), 256, 128)
        self.assertEqual(report["status"], "PEAK_RATE")
        self.assertGreater(report["per_rank"]["net_j"], 0.0)
        self.assertGreaterEqual(report["per_rank"]["gross_j"], report["per_rank"]["net_j"])
        # idle floor is strictly positive for a step with residual time
        self.assertGreater(report["per_rank"]["idle_j"], 0.0)
        self.assertEqual(report["shape"]["input_tokens"], 256)
        self.assertEqual(report["shape"]["output_tokens"], 128)

    def test_ranks_scale_the_total(self):
        exp = powered_exp()
        device = exp.infra.devices[0]
        params = uncalibrated_params(device)
        work = step_power_work(
            dict({"linear": {"flops_per_rank": 1.0, "hbm_bytes_per_rank": 1.0,
                             "compute_ms": 1.0, "memory_ms": 0.0, "duration_ms": 1.0}},
                 _duration_ms=2.0))
        one = energy_j(work, params, device, ranks=1)
        two = energy_j(work, params, device, ranks=2)
        self.assertAlmostEqual(two["total"]["net_j"], 2 * one["total"]["net_j"])
        self.assertEqual(two["ranks"], 2)

    def test_calibrated_uses_fitted_rates(self):
        exp = powered_exp()
        params = fit_power_calibration([
            {"config_id": "a", "flops_compute_bound": 1e12, "bytes_memory_bound": 1e9,
             "measured_net_j": 2.0},
            {"config_id": "b", "flops_compute_bound": 2e12, "bytes_memory_bound": 0.5e9,
             "measured_net_j": 3.0},
        ])
        report = predict_request_energy(exp, 256, 128, power_calibration=params)
        self.assertEqual(report["status"], "CALIBRATED")
        self.assertAlmostEqual(report["params"]["e_flop_j"], params.e_flop_j)
        self.assertEqual(report["params"]["source"], "calibrated")


class FitTests(unittest.TestCase):
    def test_fit_recovers_known_rates_exactly(self):
        true_flop, true_byte = 2e-12, 5e-10
        points = [
            {"config_id": "p1", "flops_compute_bound": 1e12, "bytes_memory_bound": 2e9,
             "measured_net_j": true_flop * 1e12 + true_byte * 2e9},
            {"config_id": "p2", "flops_compute_bound": 3e12, "bytes_memory_bound": 1e9,
             "measured_net_j": true_flop * 3e12 + true_byte * 1e9},
        ]
        params = fit_power_calibration(points)
        self.assertAlmostEqual(params.e_flop_j, true_flop, places=20)
        self.assertAlmostEqual(params.e_byte_j, true_byte, places=20)
        self.assertEqual(params.source, "calibrated")
        self.assertEqual(len(params.fitted_from), 2)
        self.assertEqual(params.fit["n_points"], 2)
        self.assertAlmostEqual(params.fit["residual_j_max"], 0.0)

    def test_fit_rejects_single_point(self):
        with self.assertRaises(SimulationError):
            fit_power_calibration([{"config_id": "a", "flops_compute_bound": 1e12,
                                    "bytes_memory_bound": 1e9, "measured_net_j": 1.0}])

    def test_fit_rejects_degenerate_design(self):
        # two identical configurations span no compute/memory mix
        points = [{"config_id": "a", "flops_compute_bound": 1e12,
                   "bytes_memory_bound": 1e9, "measured_net_j": 2.0},
                  {"config_id": "b", "flops_compute_bound": 1e12,
                   "bytes_memory_bound": 1e9, "measured_net_j": 2.0}]
        with self.assertRaises(SimulationError) as caught:
            fit_power_calibration(points)
        self.assertIn("degenerate", str(caught.exception))

    def test_fit_rejects_point_with_no_work(self):
        with self.assertRaises(SimulationError) as caught:
            fit_power_calibration([
                {"config_id": "a", "flops_compute_bound": 0.0,
                 "bytes_memory_bound": 0.0, "measured_net_j": 2.0},
                {"config_id": "b", "flops_compute_bound": 1e12,
                 "bytes_memory_bound": 1e9, "measured_net_j": 3.0},
            ])
        self.assertIn("no work", str(caught.exception))

    def test_fit_accepts_purely_memory_bound_point(self):
        # A config that is entirely memory-bound (F=0) is a valid design row as
        # long as the other point spans the compute axis (rank-2 design).
        params = fit_power_calibration([
            {"config_id": "a", "flops_compute_bound": 0.0,
             "bytes_memory_bound": 1e9, "measured_net_j": 2.0},
            {"config_id": "b", "flops_compute_bound": 1e12,
             "bytes_memory_bound": 1e9, "measured_net_j": 3.0},
        ])
        self.assertAlmostEqual(params.e_flop_j, 1e-12)
        self.assertAlmostEqual(params.e_byte_j, 2e-9)

    def test_fit_rejects_negative_work(self):
        with self.assertRaises(SimulationError):
            fit_power_calibration([
                {"config_id": "a", "flops_compute_bound": -1.0,
                 "bytes_memory_bound": 1e9, "measured_net_j": 2.0},
                {"config_id": "b", "flops_compute_bound": 1e12,
                 "bytes_memory_bound": 1e9, "measured_net_j": 3.0},
            ])


class CalibrationArtifactTests(unittest.TestCase):
    def device(self):
        return DeviceSpec(id="rx9070xt", name="RX9070XT", power_w=304.0, idle_power_w=15.0,
                          compute_tflops=195.0, memory_bandwidth_gbps=640.0)

    def params(self):
        return fit_power_calibration([
            {"config_id": "a", "flops_compute_bound": 1e12, "bytes_memory_bound": 1e9,
             "measured_net_j": 2.0},
            {"config_id": "b", "flops_compute_bound": 2e12, "bytes_memory_bound": 0.5e9,
             "measured_net_j": 3.0},
        ])

    def test_roundtrip_preserves_rates_and_provenance(self):
        params = self.params()
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "pcal.json")
            write_power_calibration(params, path, device=self.device())
            loaded = load_power_calibration(path)
            self.assertEqual(loaded.e_flop_j, params.e_flop_j)
            self.assertEqual(loaded.e_byte_j, params.e_byte_j)
            self.assertEqual(loaded.source, params.source)
            self.assertEqual(loaded.protocol, PROTOCOL)
            self.assertEqual(len(loaded.fitted_from), 2)
            with open(path) as stream:
                raw = json.load(stream)
            self.assertEqual(raw["provenance"]["device_id"], "rx9070xt")
            self.assertEqual(raw["provenance"]["power_w"], 304.0)

    def test_write_is_exclusive(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "pcal.json")
            write_power_calibration(self.params(), path)
            with self.assertRaises(SimulationError):
                write_power_calibration(self.params(), path)

    def test_rejects_unknown_key(self):
        value = power_calibration_payload(self.params())
        value["bogus"] = 1
        with self.assertRaises(SimulationError) as caught:
            power_calibration_from_dict(value)
        self.assertIn("unknown keys", str(caught.exception))

    def test_rejects_foreign_protocol(self):
        value = power_calibration_payload(self.params())
        value["protocol"] = "some_other_power_model_v9"
        with self.assertRaises(SimulationError):
            power_calibration_from_dict(value)

    def test_rejects_missing_or_non_positive_rates(self):
        value = power_calibration_payload(self.params())
        del value["e_flop_j"]
        with self.assertRaises(SimulationError):
            power_calibration_from_dict(value)
        value = power_calibration_payload(self.params())
        value["e_byte_j"] = -1.0
        with self.assertRaises(SimulationError):
            power_calibration_from_dict(value)

    def test_load_rejects_malformed_file(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "bad.json")
            with open(path, "w") as stream:
                stream.write("{not json")
            with self.assertRaises(SimulationError):
                load_power_calibration(path)


class PredictExperimentWiringTests(unittest.TestCase):
    def test_energy_section_defaults_to_unavailable(self):
        exp = powered_exp(device={"id": "no-power"},
                          workload=[{"request_id": "r1", "arrival_ms": 0,
                                     "input_tokens": 128, "output_tokens": 32}])
        result = predict_experiment(exp)
        self.assertEqual(result["energy"]["status"], "UNAVAILABLE")
        self.assertTrue(any("energy" in note.lower() for note in result["assumptions"]))

    def test_energy_section_is_peak_rate_with_declared_power(self):
        exp = powered_exp(workload=[{"request_id": "r1", "arrival_ms": 0,
                                     "input_tokens": 256, "output_tokens": 128}])
        result = predict_experiment(exp)
        self.assertEqual(result["energy"]["status"], "PEAK_RATE")
        direct = power_report(exp)
        self.assertAlmostEqual(result["energy"]["total"]["net_j"], direct["total"]["net_j"])

    def test_peak_rate_is_a_lower_bound_on_calibrated_energy(self):
        # Calibrating to the real (higher) per-work rates must charge at least
        # as much energy as the peak-rate minimum for the same workload.
        exp = powered_exp(workload=[{"request_id": "r1", "arrival_ms": 0,
                                     "input_tokens": 512, "output_tokens": 256}])
        peak = power_report(exp)
        params = fit_power_calibration([
            {"config_id": "a", "flops_compute_bound": 1e12, "bytes_memory_bound": 1e9,
             "measured_net_j": 3.0},
            {"config_id": "b", "flops_compute_bound": 2e12, "bytes_memory_bound": 0.5e9,
             "measured_net_j": 5.0},
        ])
        calibrated = power_report(exp, power_calibration=params)
        self.assertEqual(peak["status"], "PEAK_RATE")
        self.assertEqual(calibrated["status"], "CALIBRATED")
        self.assertGreaterEqual(calibrated["total"]["net_j"], peak["total"]["net_j"])

    def test_workload_total_scales_with_request_count(self):
        one = power_report(powered_exp(workload=[
            {"request_id": "r1", "arrival_ms": 0, "input_tokens": 256, "output_tokens": 128}]))
        two = power_report(powered_exp(workload=[
            {"request_id": "r1", "arrival_ms": 0, "input_tokens": 256, "output_tokens": 128},
            {"request_id": "r2", "arrival_ms": 1.0, "input_tokens": 256, "output_tokens": 128}]))
        self.assertAlmostEqual(two["total"]["net_j"], 2 * one["total"]["net_j"])
        self.assertEqual(two["request_count"], 2)


if __name__ == "__main__":
    unittest.main()
