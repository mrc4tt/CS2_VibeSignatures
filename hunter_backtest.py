#!/usr/bin/env python3
"""How often is each hunter strategy right? Measured on the newest build.

The hunter (hunt_core, what Ctrl-Alt-H and the run use before an agent) decides by
which strategies agree. This asks it for every function record of a build the answer
is already known for - the build's own verified artifacts - as if that one record
were missing while all others are known, with the previous build's facts as the
baseline, exactly the inputs a run gives it:

  per strategy   how often it votes, and how often its vote is the function
  full           the decision with every strategy
  blind          the decision with the signature strategies off: what the hunter
                 would say for a function whose signature broke

A wrong decision is either a strategy that should not be trusted alone or a wrong
artifact; each one is printed for a look in the binary. idat runs on a copy of the
warm IDB, which is never opened.

  uv run hunter_backtest.py -gamever 14201                       # every module with facts
  uv run hunter_backtest.py -gamever 14201 -module server -platform linux -limit 100
  uv run hunter_backtest.py -gamever 14201 -report               # print the stored result again

Needs baseline_facts/<previous>/<module>.<platform>.json (the run builds them).
Results: hunter_backtest/<gamever>/<module>.<platform>.json (gitignored).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

REPO = os.path.dirname(os.path.abspath(__file__))


def family(how):
    return how.split()[0] if how else "?"


def summarise(doc):
    """{'strategies': {name: [voted, alone and right, right among several, wrong]},
    'full' / 'blind': Counter(right, wrong, undecided), 'wrong': [...]}"""
    strategies, wrong = {}, []
    modes = {"full": Counter(), "blind": Counter()}
    blind_how = {}
    for row in doc["rows"]:
        truth = row["truth"]
        for name, votes in row["votes"].items():
            heads = {head for head, _how in votes}
            if not heads:
                continue
            stat = strategies.setdefault(name, [0, 0, 0, 0])
            stat[0] += 1
            stat[1 if heads == {truth} else 2 if truth in heads else 3] += 1
        for mode in modes:
            va = row[mode]["va"]
            outcome = "undecided" if va is None else "right" if va == truth else "wrong"
            modes[mode][outcome] += 1
            if outcome == "wrong":
                wrong.append({"mode": mode, "symbol": row["symbol"], "truth": truth, "va": va, "how": row[mode]["how"]})
            if mode == "blind" and va is not None:
                key = " + ".join(sorted({family(h) for h in row[mode]["how"].split(" + ")}))
                stat = blind_how.setdefault(key, [0, 0])
                stat[0 if va == truth else 1] += 1
    return {"strategies": strategies, "full": modes["full"], "blind": modes["blind"], "wrong": wrong,
            "blind_how": blind_how, "functions": len(doc["rows"])}


def print_summary(label, summary):
    print(f"{label}: {summary['functions']} function(s)")
    print(f"  {'strategy':<18}{'votes':>7}{'right':>7}{'among':>7}{'wrong':>7}  precision")
    for name, (voted, alone, among, bad) in sorted(summary["strategies"].items(), key=lambda kv: -kv[1][0]):
        print(f"  {name[2:]:<18}{voted:>7}{alone:>7}{among:>7}{bad:>7}  {alone / voted:8.1%}")
    for mode in ("full", "blind"):
        c = summary[mode]
        decided = c["right"] + c["wrong"]
        rate = f"{c['right'] / decided:.1%} of decided" if decided else "nothing decided"
        print(f"  {mode:<6} right {c['right']}, wrong {c['wrong']}, undecided {c['undecided']}  ({rate})")
    if summary["blind_how"]:
        print("  blind decisions by the evidence that made them (right / wrong):")
        for key, (good, bad) in sorted(summary["blind_how"].items(), key=lambda kv: (-kv[1][1], -kv[1][0]))[:14]:
            print(f"    {good:>5} / {bad:<3} {key}")
    for item in summary["wrong"]:
        print(f"  WRONG {item['mode']:<5} {item['symbol']}: decided {item['va']:#x}, record says {item['truth']:#x}  "
              f"via {item['how'][:110]}")


def run_one(ida, gamever, old, module, platform, bindir, artifactdir, out_path, limit, timeout):
    from emit_artifact import BINARY_NAMES
    binary = os.path.join(bindir, gamever, module, BINARY_NAMES[(module, platform)])
    idb = binary + ".i64"
    facts = os.path.join(REPO, "baseline_facts", old, f"{module}.{platform}.json")
    if not (os.path.isfile(idb) and os.path.isfile(facts)):
        return f"{module}/{platform}: skipped (no warm IDB or no baseline_facts/{old})"
    with tempfile.TemporaryDirectory(prefix="cs2_backtest_") as scratch:
        copy = os.path.join(scratch, os.path.basename(idb))
        shutil.copyfile(idb, copy)
        os.symlink(os.path.realpath(binary), os.path.join(scratch, os.path.basename(binary)))
        log = os.path.join(scratch, "ida.log")
        args = [REPO, gamever, module, platform, facts, os.path.join(REPO, artifactdir, old, module),
                os.path.join(REPO, artifactdir, gamever, module), out_path, str(limit)]
        command = [ida, "-A", f"-L{log}", f"-S{os.path.join(REPO, 'ida_hunter_backtest.py')} {' '.join(args)}", copy]
        proc = subprocess.run(command, cwd=scratch, env=dict(os.environ, TVHEADLESS="1"), stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, timeout=timeout, check=False)
        if not os.path.isfile(out_path):
            tail = open(log, errors="replace").read()[-600:] if os.path.isfile(log) else proc.stdout[-600:]
            return f"{module}/{platform}: idat produced nothing (exit {proc.returncode}): {tail}"
    return None


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("-gamever", required=True)
    parser.add_argument("-old", help="baseline gamever (default: the one before -gamever)")
    parser.add_argument("-module", help="comma separated; default: every module with baseline facts")
    parser.add_argument("-platform", default="linux,windows")
    parser.add_argument("-bindir", default="bin")
    parser.add_argument("-artifactdir", default="bin_artifacts")
    parser.add_argument("-outdir", default="hunter_backtest")
    parser.add_argument("-limit", type=int, default=0, help="only the first N functions per binary")
    parser.add_argument("-timeout", type=int, default=7200)
    parser.add_argument("-ida")
    parser.add_argument("-report", action="store_true", help="print stored results, run nothing")
    parser.add_argument("-json", action="store_true")
    args = parser.parse_args(argv)
    os.chdir(REPO)
    old = args.old
    if not old:
        from audit_identity_drift import previous_gamever
        old = previous_gamever(args.artifactdir, args.gamever, args.bindir)
    if not old:
        print(f"hunter_backtest: no gamever before {args.gamever}", file=sys.stderr)
        return 2
    facts_dir = os.path.join("baseline_facts", old)
    platforms = [p for p in args.platform.split(",") if p in ("linux", "windows")]
    modules = args.module.split(",") if args.module else sorted(
        {n.split(".")[0] for n in (os.listdir(facts_dir) if os.path.isdir(facts_dir) else [])})
    out_root = os.path.join(args.outdir, args.gamever)
    os.makedirs(out_root, exist_ok=True)
    jobs = [(m, p, os.path.join(REPO, out_root, f"{m}.{p}.json")) for m in modules for p in platforms]
    if not args.report:
        from emit_artifact import find_ida
        ida = find_ida(args.ida)
        for _m, _p, path in jobs:
            if os.path.isfile(path):
                os.remove(path)
        with ThreadPoolExecutor(max_workers=max(1, min(4, len(jobs)))) as pool:
            notes = pool.map(lambda j: run_one(ida, args.gamever, old, j[0], j[1], args.bindir, args.artifactdir,
                                               j[2], args.limit, args.timeout), jobs)
        for note in notes:
            if note:
                print(note)
    total = {"full": Counter(), "blind": Counter()}
    out = {}
    for module, platform, path in jobs:
        if not os.path.isfile(path):
            continue
        with open(path, encoding="utf-8") as handle:
            summary = summarise(json.load(handle))
        out[f"{module}.{platform}"] = summary
        for mode in total:
            total[mode].update(summary[mode])
        if not args.json:
            print_summary(f"{module}/{platform} {args.gamever} vs {old}", summary)
    if args.json:
        json.dump(out, sys.stdout, indent=1)
        print()
    else:
        for mode in ("full", "blind"):
            c = total[mode]
            print(f"hunter_backtest {args.gamever} {mode}: right {c['right']}, wrong {c['wrong']}, "
                  f"undecided {c['undecided']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
