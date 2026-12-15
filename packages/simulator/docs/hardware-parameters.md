# Reusable analytical hardware parameters

`load_experiment` accepts an optional `hardware` file reference. It expands the
file into the existing `infra` and `calibration` sections before constructing an
`Experiment`; it does not add a new performance backend or change any equations.
The CLI continues to use `simulate --experiment experiment.json`.

```json
{
  "hardware": {
    "path": "hardware/w7900d.json",
    "device_ids": ["wx-w7900d-gpu0", "wx-w7900d-gpu1"]
  },
  "strategy": {
    "model": "model-qwen3-4b.json",
    "tensor_parallel_size": 2
  }
}
```

This is a configuration fragment; add the workload and other execution options.
The [complete example](../examples/w7900d-parameters-20261128/experiment.json)
uses TP2 x PP2 with batch 8, input 128 and output 8.

The path is relative to the experiment file, not the process working directory.
The short form `"hardware": "hardware/w7900d.json"` uses all listed devices.
`device_ids` selects an explicit subset **in replica/stage/rank order**. The
selected count must still equal replicas x PP x TP; missing or duplicate IDs
are errors. Do not repeat device specifications in `infra.devices` when using
this reference.

The hardware file has this contract:

```json
{
  "schema_version": 1,
  "kind": "analytical_hardware_parameters",
  "hardware_id": "my-device-and-runtime-fit-v1",
  "infra": {
    "devices": [
      {"id": "gpu0", "name": "example", "memory_bytes": 51539607552,
       "compute_tflops": 61.3, "memory_bandwidth_gbps": 864.0}
    ],
    "link_bandwidth_gbps": 20.0,
    "link_latency_us": 5.0
  },
  "calibration": {
    "backend": "analytical",
    "profile_version": "my-fit-v1",
    "compute_efficiency": 0.5,
    "bandwidth_efficiency": 0.5,
    "launch_overhead_us": 2.0,
    "framework_overhead_us": 5.0
  },
  "metadata": {"note": "Illustrative values, not calibrated hardware evidence"}
}
```

`infra` uses the existing `InfraSpec` fields. `calibration` permits only the
fields shown above; stage tables and runtime cost catalogs do not belong in a
hardware bundle. Unknown fields and invalid values are rejected. Metadata is
descriptive provenance, not a model-compatibility or accuracy certification.

`infra.communication_costs` may provide analytical latency/bandwidth pairs by
`primitive` (`p2p`, `allreduce`, `allgather`) and `world_size` (2, 4 or 8). TP1 has
zero local collective cost. Each listed pair keeps the existing alpha-beta
formula; missing pairs fail rather than use the global fallback. When the list
is absent, legacy `link_latency_us` and `link_bandwidth_gbps` remain in use.
The optional W7900D world-size hardware file includes fitted pairs for P2P2,
AllReduce2/4/8 and AllGather2/4/8. The single pair per operation/rank count still does not capture
individual physical placements or shared-fabric contention.

Explicit scalar values in the experiment's `infra`/`calibration` override file
defaults. Existing section-file references and strategy-relative model paths
continue to work. A hardware bundle requires `backend: analytical` after
merging. The resolved experiment is serialized with ordinary inline fields,
so its numerical parameters remain usable on this simulator. The CLI
run manifest records the hardware file path and SHA256 with its other inputs.

The pre-existing Python `experiment_from_dict` API accepts only resolved inline
experiments; use `load_experiment` to resolve file references. The optional
`infra.communication_costs` field is available in resolved inline experiments
and hardware bundles.

The [W7900D fit](../examples/w7900d-parameters-20261128/README.md) is an
experimental fit to one model/runtime dataset. Changing a model is allowed by
the analytical model, but this dataset does not validate cross-model accuracy.
