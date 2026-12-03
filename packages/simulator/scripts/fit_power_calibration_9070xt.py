"""Fit the RX 9070 XT power calibration from measured net joules and validate it
against the held-out configuration.

Closes the predict -> measure -> calibrate loop for the ch2 power model:
the measurement half (course repo, PR #11) produced net joules per request on
the batch-1 basis; this script computes the matching analytical work split
(compute-bound FLOPs / memory-bound bytes) for each configuration, fits
``e_flop_j`` / ``e_byte_j`` in closed form, and checks the held-out config.

Usage:
    python fit_power_calibration_9070xt.py            # fit + validate (print)
    python fit_power_calibration_9070xt.py --write P  # also write the artifact
"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mlsys_sim.agent_catalog import resolve_agent_device, resolve_agent_model
from mlsys_sim.energy import fit_power_calibration, predict_request_energy
from mlsys_sim.schema import Experiment, InfraSpec, RequestSpec, StrategySpec

MEASUREMENTS = (Path(__file__).resolve().parents[1]
                / "examples" / "course" / "power-calibration-9070xt.measurements.json")


def work_split(model, device, input_tokens, output_tokens):
    exp = Experiment(strategy=StrategySpec(model=model, tensor_parallel_size=1),
                     infra=InfraSpec(devices=(device,)),
                     workload=(RequestSpec(request_id="r", arrival_ms=0.0,
                                           input_tokens=input_tokens, output_tokens=output_tokens),))
    return predict_request_energy(exp, input_tokens, output_tokens)["work"]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", metavar="PATH", default=None,
                        help="write the power calibration artifact to PATH (exclusive)")
    args = parser.parse_args()

    with open(MEASUREMENTS) as stream:
        measurements = json.load(stream)

    model = resolve_agent_model("qwen3-0.6b", "BF16", "BF16", 4096)
    device = resolve_agent_device("rx9070xt", "rx9070xt")

    train, holdout = [], []
    for record in measurements["records"]:
        work = work_split(model, device, record["input_tokens"], record["output_tokens"])
        point = {"config_id": record["config_id"],
                 "flops_compute_bound": work["flops_compute_bound"],
                 "bytes_memory_bound": work["bytes_memory_bound"],
                 "measured_net_j": record["measured_net_j"]}
        print(f"{point['config_id']:22s} F={point['flops_compute_bound']:.4e} "
              f"B={point['bytes_memory_bound']:.4e} J={point['measured_net_j']:.3f}")
        if record["role"] == "train":
            train.append(point)
        else:
            holdout.append((record, point))

    params = fit_power_calibration(train)
    print(f"\nFIT  e_flop_j={params.e_flop_j:.6e}  e_byte_j={params.e_byte_j:.6e}")
    print(f"     residual_j_max={params.fit['residual_j_max']:.3e}  "
          f"residual_rel_max={params.fit['residual_rel_max']:.3e}")

    worst = 0.0
    for record, point in holdout:
        predicted = params.e_flop_j * point["flops_compute_bound"] + params.e_byte_j * point["bytes_memory_bound"]
        relative = (predicted - point["measured_net_j"]) / point["measured_net_j"]
        worst = max(worst, abs(relative))
        print(f"\nHOLDOUT {point['config_id']}: predicted={predicted:.3f} J  "
              f"measured={point['measured_net_j']:.3f} J  rel_err={relative * 100:+.3f}%")
    print(f"\nworst holdout relative error: {worst * 100:.3f}%")

    if args.write:
        from mlsys_sim.energy import write_power_calibration
        write_power_calibration(params, args.write, device=device)
        print(f"\nwrote power calibration artifact to {args.write}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
