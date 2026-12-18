"""Trusted maintainer utility for frozen, paired scientific comparisons.

This is not a biological metric, a submission sandbox, or a task admission test.
Independent blocks and scientifically meaningful margins are caller obligations.
Python standard library only. See README.md for input and statistical details.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
from collections import defaultdict
from pathlib import Path
from typing import Any


class ProtocolError(ValueError):
    """The supplied protocol or complete paired panel is invalid."""


def _number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ProtocolError(f"{name} must be a finite number")
    value = float(value)
    if not math.isfinite(value):
        raise ProtocolError(f"{name} must be a finite number")
    return value


def _integer(value: Any, name: str, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ProtocolError(f"{name} must be an integer >= {minimum}")
    return value


def _label(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ProtocolError(f"{name} must be a nonempty string")
    return value


def _labels(value: Any, name: str) -> list[str]:
    if not isinstance(value, list) or not value:
        raise ProtocolError(f"{name} must be a nonempty list")
    labels = [_label(v, name) for v in value]
    if len(set(labels)) != len(labels):
        raise ProtocolError(f"duplicate {name}")
    return labels


def _mean(values: list[float]) -> float:
    # Divide before summing to reduce overflow for large valid observations.
    result = math.fsum(v / len(values) for v in values)
    if not math.isfinite(result):
        raise ProtocolError("nonfinite aggregate")
    return result


def _quantile(sorted_values: list[float], probability: float) -> float:
    position = (len(sorted_values) - 1) * probability
    lower = math.floor(position)
    upper = math.ceil(position)
    fraction = position - lower
    return (1 - fraction) * sorted_values[lower] + fraction * sorted_values[upper]


def _digest(value: Any) -> str:
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def compare(protocol: dict, measurements: dict) -> dict:
    """Compare one candidate to all preregistered contrasts on complete blocks.

    Repeats are averaged inside blocks; blocks are resampled within strata;
    strata have equal weight. All contrasts reuse the same bootstrap draws.
    Percentile bounds with Bonferroni tails are approximate, not exact coverage.
    """
    if not isinstance(protocol, dict) or not isinstance(measurements, dict):
        raise ProtocolError("protocol and measurements must be JSON objects")
    candidate = _label(protocol.get("candidate"), "candidate")
    strata = _labels(protocol.get("strata"), "strata")
    repeats = _labels(protocol.get("repeats"), "repeats")
    alpha = _number(protocol.get("familywise_alpha"), "familywise_alpha")
    if not 0 < alpha < 0.5:
        raise ProtocolError("familywise_alpha must lie strictly between 0 and 0.5")
    draws = _integer(protocol.get("bootstrap_samples"), "bootstrap_samples", 1000)
    seed = _integer(protocol.get("bootstrap_seed"), "bootstrap_seed", 0)
    minimum = _integer(protocol.get("min_blocks_per_stratum"), "min_blocks_per_stratum", 2)
    contrasts = protocol.get("contrasts")
    if not isinstance(contrasts, list) or not contrasts:
        raise ProtocolError("contrasts must be a nonempty list")
    ids: set[str] = set()
    contrast_keys: set[tuple[str, str, str]] = set()
    required_pairs: set[tuple[str, str]] = set()
    specifications = []
    for item in contrasts:
        if not isinstance(item, dict):
            raise ProtocolError("each contrast must be an object")
        cid = _label(item.get("id"), "contrast id")
        baseline = _label(item.get("baseline"), "baseline")
        metric = _label(item.get("metric"), "metric")
        direction = item.get("direction")
        margin = _number(item.get("margin"), "margin")
        if direction not in ("higher", "lower"):
            raise ProtocolError("direction must be higher or lower")
        if baseline == candidate:
            raise ProtocolError("candidate cannot be its own baseline")
        key = (baseline, metric, direction)
        if cid in ids or key in contrast_keys:
            raise ProtocolError("duplicate contrast")
        ids.add(cid)
        contrast_keys.add(key)
        required_pairs.update(((candidate, metric), (baseline, metric)))
        specifications.append((cid, baseline, metric, direction, margin))
    tail_alpha = alpha / len(specifications)
    if draws * tail_alpha < 20:
        raise ProtocolError("too few bootstrap samples for the adjusted tail; require >=20 expected tail draws")

    blocks = measurements.get("blocks")
    rows = measurements.get("rows")
    if not isinstance(blocks, list) or not blocks or not isinstance(rows, list):
        raise ProtocolError("measurements need nonempty blocks and a rows list")
    block_strata = {}
    grouped = defaultdict(list)
    for block in blocks:
        if not isinstance(block, dict):
            raise ProtocolError("each block must be an object")
        bid = _label(block.get("id"), "block id")
        stratum = _label(block.get("stratum"), "block stratum")
        if bid in block_strata or stratum not in strata:
            raise ProtocolError("duplicate block or unregistered stratum")
        block_strata[bid] = stratum
        grouped[stratum].append(bid)
    for stratum in strata:
        grouped[stratum].sort()
        if len(grouped[stratum]) < minimum:
            raise ProtocolError(f"too few independent blocks in stratum {stratum}")

    values = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ProtocolError("each measurement row must be an object")
        method = _label(row.get("method"), "method")
        bid = _label(row.get("block"), "row block")
        repeat = _label(row.get("repeat"), "repeat")
        metric = _label(row.get("metric"), "metric")
        if (method, metric) not in required_pairs or bid not in block_strata or repeat not in repeats:
            raise ProtocolError("unexpected method/metric, block or repeat")
        key = (method, metric, bid, repeat)
        if key in values:
            raise ProtocolError(f"duplicate measurement {key}")
        values[key] = _number(row.get("value"), "measurement")
    expected = {
        (method, metric, bid, repeat)
        for method, metric in required_pairs
        for bid in block_strata
        for repeat in repeats
    }
    if set(values) != expected:
        raise ProtocolError(f"incomplete paired panel: {len(expected - set(values))} measurements missing")
    block_means = {
        (method, metric, bid): _mean([values[method, metric, bid, repeat] for repeat in repeats])
        for method, metric in required_pairs
        for bid in block_strata
    }
    differences = []
    estimates = []
    for _, baseline, metric, direction, _ in specifications:
        sign = 1 if direction == "higher" else -1
        per_stratum = []
        for stratum in strata:
            delta = [
                _number(sign * (block_means[candidate, metric, bid] - block_means[baseline, metric, bid]), "paired difference")
                for bid in grouped[stratum]
            ]
            per_stratum.append(delta)
        differences.append(per_stratum)
        estimates.append(_mean([_mean(delta) for delta in per_stratum]))

    rng = random.Random(seed)
    distributions = [[] for _ in specifications]
    for _ in range(draws):
        indices = [[rng.randrange(len(grouped[s])) for _ in grouped[s]] for s in strata]
        for distribution, per_stratum in zip(distributions, differences):
            distribution.append(_mean([
                _mean([delta[i] for i in sampled])
                for delta, sampled in zip(per_stratum, indices)
            ]))
    results = []
    for specification, estimate, distribution in zip(specifications, estimates, distributions):
        cid, baseline, metric, direction, margin = specification
        distribution.sort()
        lower = _quantile(distribution, tail_alpha)
        results.append({
            "id": cid, "baseline": baseline, "metric": metric, "direction": direction,
            "oriented_mean_improvement": estimate, "one_sided_lower_bound": lower,
            "required_margin": margin, "adjusted_tail_alpha": tail_alpha,
            "passes": lower > margin,
        })
    return {
        "status": "compared",
        "scope": "Paired contrasts only; no domain validity, runtime, novelty or admission certification.",
        "comparison_pass": all(r["passes"] for r in results),
        "method": "stratified paired cluster percentile bootstrap; Bonferroni-adjusted lower tails",
        "candidate": candidate, "independent_blocks": len(block_strata),
        "blocks_by_stratum": {s: len(grouped[s]) for s in strata},
        "repeats_per_block": len(repeats), "stratum_weighting": "equal",
        "bootstrap_samples": draws, "bootstrap_seed": seed,
        "familywise_alpha": alpha, "contrasts": results,
        "protocol_sha256": _digest(protocol), "measurements_sha256": _digest(measurements),
    }


def _reject_constant(value: str) -> None:
    raise ProtocolError(f"nonstandard JSON numeric constant {value}")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ProtocolError(f"duplicate JSON key {key}")
        result[key] = value
    return result


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(), parse_constant=_reject_constant, object_pairs_hook=_unique_object)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--protocol", required=True, type=Path)
    parser.add_argument("--measurements", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    try:
        result = compare(read_json(args.protocol), read_json(args.measurements))
    except (ProtocolError, OSError, json.JSONDecodeError, OverflowError) as error:
        result = {"status": "invalid_comparison_input", "error": str(error)}
        args.output.write_text(json.dumps(result, indent=2) + "\n")
        return 2
    args.output.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")
    # A valid comparison that fails its scientific margin is still a valid run.
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
