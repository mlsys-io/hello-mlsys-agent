"""Fit main's alpha-beta formulas per operation/world size from frozen captures.

Requires the existing November 28 observation snapshot. This is an offline
study tool; the simulator itself has no numerical-library dependency.
"""
from collections import defaultdict
import gzip
import hashlib
import json
from pathlib import Path
import statistics
import sys


EXPECTED_SHA = "5e13b15dd67014b1652425479a0162200fb28e96e00815e3577b7fed08142bba"


def features(operation, ranks, size):
    if operation == "p2p":
        return 1.0, size / 1e6
    factor = 2 if operation == "allreduce" else 1
    return factor * (ranks - 1), factor * (ranks - 1) / ranks * size / 1e6


def fit(rows):
    by_size = defaultdict(list)
    for row in rows:
        by_size[(tuple(row["group"]), row["message_bytes"])].append(row["duration_ms"])
    counts = defaultdict(int)
    for group, _ in by_size:
        counts[group] += 1
    aa = ab = bb = ay = by = 0.0
    for (group, size), durations in by_size.items():
        mean = statistics.mean(durations)
        a, b = features(rows[0]["operation"], len(group), size)
        weight = 1 / (mean * mean * counts[group])
        aa += weight * a * a
        ab += weight * a * b
        bb += weight * b * b
        ay += weight * a * mean
        by += weight * b * mean
    determinant = aa * bb - ab * ab
    if determinant <= 0:
        raise ValueError("No identifiable latency/bandwidth pair")
    alpha = (ay * bb - by * ab) / determinant
    beta = (by * aa - ay * ab) / determinant
    if alpha < 0:
        alpha, beta = 0.0, by / bb
    if beta <= 0:
        beta, alpha = 1e-12, max(0.0, ay / aa)
    return dict(primitive=rows[0]["operation"], world_size=len(rows[0]["group"]),
                latency_us=1000 * alpha, bandwidth_gbps=1 / beta,
                training_samples=len(rows), training_groups=len(counts), training_sizes=len(by_size))


def score(rows, cost):
    grouped = defaultdict(list)
    for row in rows:
        group = tuple(row["group"])
        a, b = features(row["operation"], len(group), row["message_bytes"])
        prediction = a * cost["latency_us"] / 1000 + b / cost["bandwidth_gbps"]
        grouped[group].append(100 * abs(prediction - row["duration_ms"]) / row["duration_ms"])
    return dict(groups=len(grouped), mean_group_mape_percent=statistics.mean(statistics.mean(v) for v in grouped.values()),
                worst_group_mape_percent=max(statistics.mean(v) for v in grouped.values()))


def main(source, output):
    raw = Path(source).read_bytes()
    if hashlib.sha256(raw).hexdigest() != EXPECTED_SHA:
        raise ValueError("Observation snapshot differs from frozen source")
    records = json.loads(gzip.decompress(raw))["communication"]
    by_key = defaultdict(list)
    for row in records:
        ranks = len(row["group"])
        if ranks in (2, 4, 8) and (row["operation"] != "p2p" or ranks == 2):
            by_key[row["operation"], ranks, row["cohort"]].append(row)
    fits, validation = [], []
    for primitive, ranks in sorted({(p, n) for p, n, _ in by_key}):
        train = by_key[primitive, ranks, "train"]
        test = by_key[primitive, ranks, "validation"]
        cost = fit(train)
        fits.append(cost)
        seen = {(tuple(row["group"]), row["message_bytes"]) for row in train}
        for unseen in (False, True):
            selected = [row for row in test if ((tuple(row["group"]), row["message_bytes"]) not in seen) == unseen]
            if not selected:
                continue
            baseline = dict(latency_us=5., bandwidth_gbps=20.)
            shared = dict(latency_us=52.450326607920594, bandwidth_gbps=22.14101391316591)
            validation.append(dict(primitive=primitive, world_size=ranks, unseen_size=unseen,
                                   baseline=score(selected, baseline), shared_fit=score(selected, shared),
                                   world_size_fit=score(selected, cost)))
    result = dict(source_sha256=EXPECTED_SHA,
                  model="Original main P2P/ring alpha-beta formulas, separate by primitive and world size",
                  costs=fits, validation=validation,
                  limitations=["One pair per primitive/world size, not per physical placement",
                               "Host synchronized primitive timing is not pure link time or proof of vLLM accuracy",
                               "No communication/compute overlap or fabric contention",
                               "Retrospective validation; the separate validation cohort was previously inspected"])
    target = Path(output)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(result, stream, indent=2)
        stream.write("\n")
    print(json.dumps({"costs": fits, "unseen_validation": [v for v in validation if v["unseen_size"]]}))


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("usage: fit_world_size_communication.py observations.json.gz output.json")
    main(sys.argv[1], sys.argv[2])
