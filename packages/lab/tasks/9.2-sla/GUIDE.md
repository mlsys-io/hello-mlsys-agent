# 9.2 Single-node serving under an SLA: task guide

## Goal

Replay a fixed bursty trace of mixed long and short requests on one 9070 XT. Keep p99 time to first token below 2000 ms and the completion rate at or above 99%, and within those limits make goodput as high as possible. The thresholds are draft values; `task/task.yaml` is authoritative.

## Teaching decision points

- A better median does not mean the SLA is met; look at p99.
- When the measured knee is lower than predicted, what explains it: KV preemption, scheduling overhead or clock throttling?
- Measure a candidate with a small simulator margin on hardware before deciding; the final choice needs margin.

## Starting candidates

- `baseline`: the control, max concurrency 32, no chunked prefill.
- `chunked_256`: changes only chunked prefill, to test "long prefills block decode".
- `low_concurrency`: only lowers max concurrency to 8, to test "overall overload".

## Key metrics and charts to check

- `ttft_ms.p99` (key metric), `goodput_tok_s` (objective), `completion_rate`.
- In a round's bar chart, read how far p99 is from the SLA line; in the request timeline, check whether long requests block short ones.
- When comparing simulator and hardware results, read the per-request ratios: did all requests shift, or only the slowest few?

## Compare SLA capacity in a batch

When two designs both deliver 22.4 tok/s, compare how much additional load each can handle. With the in-tree simulator installed, run

```python
from mlab import jobs
p = {"task": "9.2", "profile": "protocol-v1.21"}
designs = jobs.templates(p)["templates"]
for row in jobs.evaluate({**p, "candidates": designs, "capacity": True})["results"]:
    print(row["candidate_id"], row["capacity_rank"], row.get("capacity_x"), row.get("capacity_limit"))
```

The fixed-trace objective stays available. Each workload and seed has its own descending capacity ranking. Equal demonstrated loads tie. Rejected designs and designs failing at 1× receive no rank. A true `capacity_capped` means the highest tested load passed and only a lower bound is known. Use `"capacity": {"max_x": 4}` to shorten the search. Omitting the option skips extra simulations.

## Common discrepancies

- Measured knee below the prediction: KV preemption or swapping when VRAM runs short, continuous-batching scheduling overhead, clock throttling.
- With 12 requests, p99 is close to the maximum and varies a lot; a single run does not show run-to-run variation.
- The holdouts switch to short-prompt and long-prompt distributions to check whether the chosen max concurrency is still safe.

## Find the load boundary

Run mlab.service design on protocol-v1.20 with baseline concurrency limits 8, 12, 16 and 32. Keep the 1x verdict and goodput, then compare capacity_x and capacity_tok_s across passing designs. Record capacity_limit and capacity_runs. The search interleaves copies of the burst and divides offered output by 60 seconds. A passing search cap gives a lower bound. Predict how short and long prompt holdouts will change the boundary, replay both and revise the recommendation. These are workload-specific simulated limits. For hardware validation freeze the predictions and compare identical tested loads.

## When goodput cannot rank designs

Goodput divides the tokens of requests that met the SLA by the trace's fixed window. When every request completes inside the SLA, it equals the trace's total output over that window for every design (22.4 tok/s on the development trace), however fast the design is. It only separates designs that fail requests. Compare latency headroom (TTFT p99, TPOT p99) and, with the capacity search, `capacity_x`: how many times the load a design carries before it breaks the SLA.
