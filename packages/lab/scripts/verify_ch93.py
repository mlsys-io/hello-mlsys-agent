"""Rebuild the textbook DAG plans and check native lab predictions against the published summaries."""

import argparse
import importlib.util
import json
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from mlab.backends.native_dag import make_plan, summarize
from mlsys_sim.dag import simulate_dag


def candidate(reference):
    pools = {}
    for pool in reference["pools"]:
        exp = pool["experiment"]
        strategy = exp["strategy"]
        model = strategy["model"]
        pools[pool["model_id"]] = {
            "devices": [device["id"] for device in exp["infra"]["devices"]],
            "tp": strategy["tensor_parallel_size"],
            "weight_precision": {2: "BF16", 1: "FP8", 0.515625: "INT4"}[model["weight_bytes"]],
            "kv_precision": {1: "FP8", 2: "BF16"}[model["kv_bytes"]],
            "kv_budget_gib": strategy["memory"]["kv_pool_bytes"] // 2**30,
            "max_concurrency": strategy["max_active_requests"],
            "chunked_prefill_tokens": strategy["prefill_chunk_tokens"],
        }
    return pools


def check(item):
    split, key, reference, expected, saved = item
    plan = make_plan(split, candidate(reference))
    if plan != reference:
        raise ValueError(f"Plan mismatch for {split}/{key}")
    result = simulate_dag(plan) if saved is None else json.loads((saved / f"{split}-{key}.json").read_text())
    metrics = summarize(result)
    observed = [metrics[f"chain_{part}_s"] for part in ("release_wait", "queue_wait", "execution")]
    if (
        any(
            result[k] != expected[k]
            for k in ("configuration_sha256", "trace_sha256", "counts", "status", "events_processed")
        )
        or metrics["makespan_s"] != expected["makespan_s"]
        or metrics["observed_completion_chain"] != expected["chain"]
        or observed != expected["chain_release_queue_execution_s"]
        or metrics["preemption_count"] != expected["preemptions"]
        or metrics["recomputed_tokens"] != expected["recomputed_tokens"]
        or any(metrics[m]["median_queue_s"] != expected[m]["median_queue_s"] for m in ("32B", "7B"))
    ):
        raise ValueError(f"Result mismatch for {split}/{key}")
    return split, key, metrics["makespan_s"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("chapter", type=Path, help="Trusted textbook checkout, chapter9-3 directory")
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument(
        "--saved", type=Path, help="Check saved <split>-<key>.json simulator results without replay"
    )
    args = parser.parse_args()
    spec = importlib.util.spec_from_file_location("book", args.chapter / "replay.py")
    book = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(book)
    data = book.read("results/summary.json")
    if {s: len(group) for s, group in data.items()} != {"large": 63, "small": 9}:
        raise ValueError("Expected the chapter 9.3 suite with 63 development and 9 second-trace designs")
    items = (
        (split, key, book.make_plan(split, key), expected, args.saved)
        for split, group in data.items()
        for key, expected in group.items()
    )
    with ProcessPoolExecutor(args.workers) as pool:
        for row in pool.map(check, items):
            print(*row, flush=True)


if __name__ == "__main__":
    main()
