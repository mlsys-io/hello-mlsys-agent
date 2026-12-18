# 9.3 Deep-research DAG cluster: task guide

## Goal

Given a frozen deep-research trace (several subagents whose requests go to a 32B or a 7B model and depend on each other), change only the infra strategy so that all requests complete and the total wall-clock time (`makespan_s`) is as short as possible. Request contents cannot change.

## Teaching decision points

- Run the 32B model with TP=2 across two GPUs, or in FP8 or INT4 on one GPU and give the freed GPU to more 7B replicas?
- Where is the critical path? `critical_path_s` is the lower bound on total wall-clock time; queueing pushes the actual wall-clock time above it.
- Compare at least 3 candidates; simulator predictions are frozen before hardware measurement.

## Starting candidates

- `tp2_bf16`: 32B BF16 with TP across two GPUs and 7B as two single-GPU replicas; checks whether communication overhead cancels out the gain.
- `fp8_single`: 32B FP8 on one GPU, which frees a GPU for one more 7B replica.
- `int4_single`: 32B INT4 on one GPU, with the most KV headroom, but dequantization may slow the critical path.

## Key metrics and charts to check

- `makespan_s` (key metric), `critical_path_s`, `completion_rate`.
- A run's request timeline has one lane per model and replica and marks the critical path; look for the chain that is waiting.
- The holdouts change one configuration dimension (concurrency halved) and add a second DAG from the same distribution, to guard against tuning for a single trace.

## Common discrepancies

- Cross-GPU communication overhead, scheduling overhead, KV preemption and swapping, and clock throttling all make measured wall-clock time longer than simulated.
- When real hardware can measure only part of the configuration, mark the rest as extrapolated; it is not a measured conclusion.

## Replay the full chapter traces with mlab.jobs

Use the in-tree simulator and explicitly select `native-dag-v1` in the jobs API. The default workspace and HTTP exercise still use the short sample. From the repository root, run

```sh
python - <<'PY'
from mlab import jobs
p = {"task": "9.3", "profile": "native-dag-v1"}
design = jobs.templates(p)["templates"][2]
design["pools"]["32B"].update(devices=["gpu0","gpu1","gpu2"], max_concurrency=6, kv_budget_gib=28)
design["pools"]["7B"].update(devices=["gpu3"], max_concurrency=8, kv_budget_gib=36, weight_precision="INT4")
for pool in design["pools"].values():
    pool.update(chunked_prefill_tokens=64, kv_precision="FP8")
print(jobs.evaluate({**p, "candidates": [design], "workloads": ["development", "second_trace"]}))
PY
```

Each pool owns exclusive devices in replica, pipeline stage, then tensor rank order. Replicas equal device count divided by `tp × pp`. The optional `pp` defaults to 1. To split the first template's two 32B GPUs into pipeline stages, use `design = jobs.templates(p)["templates"][0]` and `design["pools"]["32B"].update(tp=1, pp=2)`. Concurrency applies per replica, KV GiB per rank. The four assumed 48 GiB cards and analytical model geometry are frozen in `native/pools.json`. There is no hardware calibration or quality evaluation.

The 613-request development and 292-request second traces preserve the shipped lengths, normalized times, model assignments and dependencies. Seed 42 is fixed. Rank completed designs by makespan within each workload. Set `ledger` to true for the node and device records. Follow `observed_completion_chain` backwards from the last completion. Release, queue and execution seconds on this chain sum to makespan. Execution includes interruptions. Independent service times are unavailable, so `critical_path_s` stays null.

To check the 63 development and 9 second-trace configurations against a trusted textbook checkout, run

```sh
python packages/lab/scripts/verify_ch93.py ../hello-mlsys/code/part2-ai-design/chapter9-3 --workers 4
```
