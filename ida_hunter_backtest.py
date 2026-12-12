"""ida_hunter_backtest.py - IDA side of hunter_backtest.py (run by idat on a COPY of an IDB).

    idat -A -S"ida_hunter_backtest.py <repo> <gamever> <module> <platform> <facts.json>
               <baseline_artifact_dir> <truth_dir> <out.json> [limit]" x.i64

For every function the baseline facts know and the build's own artifacts name (the
truth), the hunter is asked as if that one record were missing while every other record
of the build is known: each strategy's votes, the decision with everything, and the
decision with the signature strategies switched off (the case the hunter exists for).
Nothing is written but <out.json>.
"""
import json
import os
import sys
import time

import ida_auto
import idc

STRATEGIES = ("s_reloc", "s_headreloc", "s_samelayout", "s_vtable", "s_strings", "s_callgraph", "s_calleeheads",
              "s_neighbour", "s_siblingcallees", "s_consts", "s_slotwindow", "s_dataptr", "s_callchain", "s_shape")
SIGNATURE = ("s_reloc", "s_headreloc")


def backtest(repo, gamever, module, platform, facts_path, baseline_dir, truth_dir, out_path, limit=0):
    import hunt_core
    import ida_backend
    with open(facts_path, "r", encoding="utf-8") as handle:
        facts = json.load(handle)
    backend = ida_backend.IdaBackend()
    lines = []
    hunter = hunt_core.Hunter(backend, gamever, module, platform, facts, truth_dir, dry_run=True, log=lines.append)
    hunter.baseline_artifact_dir, hunter.existing_dirs = baseline_dir, ()
    real = {name: getattr(hunter, name) for name in STRATEGIES}
    suffix = f".{platform}.yaml"
    rows, started = [], time.time()
    names = sorted(s for s, base in facts["symbols"].items() if base.get("category") in ("func", "vfunc"))
    for symbol in names:
        truth = hunter.resolved.get(symbol)
        path = os.path.join(baseline_dir, symbol + suffix)
        if truth is None or not os.path.isfile(path):
            continue
        base, artifact = facts["symbols"][symbol], hunt_core.parse_yaml(path)
        if not artifact.get("func_va"):
            continue                                    # slot-only records take another path
        # leave this one out: nothing may read its own answer
        del hunter.resolved[symbol]
        owner = hunter.resolved_va.get(truth)
        if owner == symbol:
            del hunter.resolved_va[truth]
        votes = {}
        for name in STRATEGIES:
            try:
                votes[name] = [(va, how) for va, how in real[name](symbol, base, artifact)]
            except Exception as error:                  # noqa: BLE001 - a failing strategy votes nothing
                votes[name] = []
                lines.append(f"{symbol} {name}: {error}")
        row = {"symbol": symbol, "truth": truth, "votes": {}}
        for name, found in votes.items():
            heads = [(hunter.func_start(va), how) for va, how in found]
            row["votes"][name] = [[head, how] for head, how in heads if head is not None]
        for mode, off in (("full", ()), ("blind", SIGNATURE)):
            for name in STRATEGIES:
                stored = [] if name in off else votes[name]
                setattr(hunter, name, lambda _s, _b, _a, _stored=stored: _stored)
            try:
                va, how, score, _ranked = hunter.resolve_function(symbol, base, artifact)
            except Exception as error:                  # noqa: BLE001
                va, how, score = None, f"error: {error}", 0.0
            row[mode] = {"va": va, "how": how, "score": score}
        for name in STRATEGIES:
            setattr(hunter, name, real[name])
        hunter.resolved[symbol] = truth
        if owner == symbol:
            hunter.resolved_va[truth] = symbol
        rows.append(row)
        if int(limit) and len(rows) >= int(limit):
            break
    with open(out_path, "w", encoding="utf-8") as handle:
        json.dump({"gamever": gamever, "baseline": facts.get("gamever"), "module": module, "platform": platform,
                   "seconds": round(time.time() - started, 1), "rows": rows, "log": lines[-100:]}, handle)
    print(f"[backtest] {module}/{platform}: {len(rows)} function(s) -> {out_path}")


if __name__ == "__main__":
    try:
        sys.path.insert(0, idc.ARGV[1])
        ida_auto.auto_wait()
        backtest(*idc.ARGV[1:])
    finally:
        idc.qexit(0)
