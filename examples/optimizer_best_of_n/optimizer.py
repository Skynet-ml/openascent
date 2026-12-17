"""Best-of-N: ask the Proposer for N candidates at once, keep the best mean score.

The optimizer is a component: the runner starts it with ``ASCENT_INPUT``,
``ASCENT_OUTPUT`` and the step URLs. Try it on the toy task from this folder:

    python -m openascent.optimize -- python optimizer.py
"""

from openascent import Sdk, run_optimizer


def optimize(sdk: Sdk) -> dict:
    """Make N candidates from the baseline in one edit call and keep the best.

    Args:
        sdk: The steps of the runner. ``sdk.input`` holds ``baseline``,
            ``cases`` and ``budget.edits``.

    Returns:
        ``{"best": <candidate id>, "score": <mean score>}``.
    """
    baseline = sdk.input["baseline"]
    cases = range(sdk.input["cases"])
    n = sdk.input.get("budget", {}).get("edits", 4)
    sign = -1 if sdk.input.get("direction") == "minimize" else 1

    parent = baseline
    # Memory lasts across runs on the repository: read what past runs found.
    [seen] = sdk.memory([{"op": "get", "key": "best-of-n/runs"}])
    past = seen["value"] if seen.get("found") else []

    # One call, N items: the runner makes the N candidates in parallel.
    edits = sdk.edit([{"parents": [parent], "context": {"sample": i}} for i in range(n)])
    candidates = [parent] + [e["candidate"] for e in edits if "candidate" in e]

    pairs = [(c, k) for c in candidates for k in cases]
    runs = sdk.run([{"candidate": c, "case": k} for c, k in pairs])
    done = [(c, run["run"]) for (c, _), run in zip(pairs, runs, strict=True) if "run" in run]
    scores = sdk.eval([{"run": run} for _, run in done])

    # A candidate with a failed run or a failed score is out.
    failed = {c for (c, _), run in zip(pairs, runs, strict=True) if "run" not in run}
    totals = dict.fromkeys(candidates, 0.0)
    for (c, _), score in zip(done, scores, strict=True):
        if "score" in score:
            totals[c] += score["score"]
        else:
            failed.add(c)
    kept = [c for c in candidates if c not in failed] or [parent]
    best = max(kept, key=lambda c: sign * totals[c])
    mean = totals[best] / max(len(cases), 1)

    record = {"n": n, "best": best, "score": mean}
    sdk.memory([{"op": "set", "key": "best-of-n/runs", "value": [*past, record]}])
    sdk.log([{"event": "best-of-n", "fields": {**record, "past_runs": len(past)}}])
    return {"best": best, "score": mean}


if __name__ == "__main__":
    run_optimizer(optimize)
