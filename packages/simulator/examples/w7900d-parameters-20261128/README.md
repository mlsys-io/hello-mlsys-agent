# W7900D analytical parameters

This directory contains a small example of the main simulator's analytical model. The simulator still uses its existing P2P, ring collective, and roofline formulas. The measured W7900D parameters are in [hardware/w7900d.json](hardware/w7900d.json); [hardware/w7900d-baseline.json](hardware/w7900d-baseline.json) has the original scalar defaults with the same physical device specifications.

[experiment.json](experiment.json) and [baseline-experiment.json](baseline-experiment.json) use the same Qwen3-4B model, four selected GPUs (TP2 x PP2), and batch 8 / input 128 / output 8 workload. The only difference is which hardware parameter file they reference. The model definition is [model-qwen3-4b.json](model-qwen3-4b.json).

Run from the repository root:

```sh
python -m mlsys_sim simulate --experiment examples/w7900d-parameters-20261128/experiment.json --out runs/w7900d-fitted
python -m mlsys_sim simulate --experiment examples/w7900d-parameters-20261128/baseline-experiment.json --out runs/w7900d-baseline
```

The `hardware` reference is resolved by `load_experiment` and expands to the existing `infra` and `calibration` fields. `hardware.device_ids` sets the exact GPU order. See [the configuration contract](../../docs/hardware-parameters.md). CPU replay needs no GPU, model weights, NumPy or SciPy.

An optional [world-size hardware file](hardware/w7900d-world-size.json) uses
separate alpha-beta coefficients for P2P2, AllReduce2/4/8 and AllGather2/4/8,
selected by operation and participating ranks. TP1 local collectives cost zero.
Run [world-size-experiment.json](world-size-experiment.json) with the same
strategy and workload to select it:

```sh
python -m mlsys_sim simulate --experiment examples/w7900d-parameters-20261128/world-size-experiment.json --out runs/w7900d-world-size
python -m mlsys_sim simulate --experiment examples/w7900d-parameters-20261128/tp8-experiment.json --out runs/w7900d-tp8
```

The [communication validation](communication-validation.json) compares the new
coefficients with the original and shared-pair fits on independent primitive
measurements. The [stage comparison](stage-communication-comparison.json)
holds the existing compute coefficients fixed and changes only communication.
TP2/TP4 and mixed-layout stage MAPE improves on these records. Pure PP stage
times are unchanged because PP transfer is accounted outside the stage estimate;
end-to-end throughput accuracy has not been re-evaluated.
For example, TP4 decode MAPE falls from 60.04% to 18.12%, and TP2 x PP2
decode from 47.93% to 16.24%. These are retrospective checks on the same
frozen capture; the independent cohort was previously inspected.
For TP8, decode stage MAPE falls from 59.51% to 15.30%. Independent unseen
message-size MAPE is still 31.60% for AllGather8 and 21.30% for AllReduce8;
the eight-rank fit has only one physical GPU group.

## Fit and validation

The six fitted values are: link latency 52.4503 µs (original 5), link bandwidth 22.1410 GB/s (20), compute efficiency 1.0 (0.5), memory bandwidth efficiency 0.472283 (0.5), launch overhead approximately zero (2 µs), and framework overhead approximately zero (5 µs). Device specifications were held fixed. One communication pair is shared by all operations and placements; one set of execution coefficients is shared by all layouts and phases.

[validation-summary.json](validation-summary.json) compares original, communication-only, and fully fitted parameters on the same independent-process validation records. Stage fitting also excluded batch 4 and input length 512, which are reported separately. The full raw observations and per-request predictions are retained outside this PR. The source observation snapshot has SHA256 `5e13b15dd67014b1652425479a0162200fb28e96e00815e3577b7fed08142bba`; the frozen fit has SHA256 `12b882ca4423344bdfe3551699e4474c70c485e6e8c26ab97c509038cb9c5ec7`.

| Unseen message size, group-weighted MAPE | Original | Fitted |
| --- | ---: | ---: |
| P2P | 59.91% | 33.63% |
| AllReduce | 54.73% | 16.76% |
| AllGather | 61.05% | 30.60% |

The average hides a regression: four-rank AllReduce on GPUs 0–3 worsens from 56.82% to 94.04% MAPE. The historical [validation summary](validation-summary.json) was generated before TP8 support and records TP8 as unsupported. Across the ten layouts it evaluated, stage MAPE changes from 22.53–62.75% to 11.71–47.09%; TP4 remains at 47.09%. TP2 x PP4 throughput MAPE remains 51.90%. These parameters are an experimental fit, not a general accuracy guarantee or a physical measurement of launch overhead. The study used Qwen3-4B BF16 only, so cross-model accuracy has not been established.
