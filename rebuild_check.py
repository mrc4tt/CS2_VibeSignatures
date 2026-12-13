#!/usr/bin/env python3
"""Notice a CS2 rebuild that keeps its PatchVersion, and say whether our files survive it.

The autopilot learns about a build from Steam's required_version, which is the
PatchVersion (1.42.0.1 = 14201). Valve also ships binaries again under the same
PatchVersion; nothing downstream saw that: 14201 was analysed on 2026-11-24, the
depots were rebuilt on 2026-12-07 (libengine2.so and libserver.so changed) and every
tick kept saying "already analysed". Servers then run binaries nobody looked at with
gamedata made for the earlier ones.

What this does, between builds:

  1. asks Steam for the current manifest of the two binary depots (manifest only,
     no content; anonymous, the login is the fallback) and reads each file's SHA-1
     from the listing,
  2. compares those with the binaries the analysis ran on (bin/<gamever>/...).
     Nothing differs: done, silently,
  3. otherwise fetches only the changed binaries into .autopilot/rebuild/ and checks
     what we publish against them:
       - every vtable of the changed modules, old binary against new
         (audit_vtable_diff.py): a slot that moved is a wrong index in gamedata,
       - every published gamedata file (verify_plugin_gamedata.py): a signature
         that no longer resolves once, or a struct offset whose instruction no
         longer carries it.
     Stored addresses are not compared: they belong to the analysed binary and move
     in any rebuild, so the verifier's func/sig/rtti address checks say nothing here.
  4. tells the admin channel once per rebuild: what changed and whether the
     published files still hold,
  5. with -record, when everything holds: writes the rebuilt set's sha256s to
     binary_rebuilds/<gamever>.json. The feed manifest lists them next to the
     analysed set, and CounterStrikeSharp holds an update back on a server whose
     binaries are in neither list. Without this entry every server on the rebuild
     would stop taking this build's updates, so the autopilot commits and publishes
     the file as soon as it appears. Nothing is recorded for a rebuild with findings:
     that one is analysed again as <gamever>b, with a lock of its own.

Usage: rebuild_check.py -gamever 14201 [-notify] [-record] [-every HOURS] [-keep]
Exit code: 0 no rebuild or everything holds, 1 something published is broken,
2 the check itself could not run.
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

STATE = os.path.join(".autopilot", "rebuild-check.json")
WORK = os.path.join(".autopilot", "rebuild")
APP = "730"
# depot -> (DepotDownloader -os, platform name used by the other tools)
DEPOTS = {"2347773": ("linux", "linux"), "2347771": ("windows", "windows")}
BINARY_RE = re.compile(r"\.(so(\.\d+)*|dll)$")
MANIFEST_ROW = re.compile(r"^\s*(\d+)\s+(\d+)\s+([0-9a-f]{40})\s+(\d+)\s+(.+?)\s*$")
# Signature verdicts that mean the published pattern still finds exactly one place.
SIGNATURE_OK = {"ok", "ok-globalref", "ok-midfunction", "match"}
# Verdicts that say nothing about the rebuild (no binary, not shipped on this platform, ...).
NOT_JUDGED = {"-", "no-binary", "not-shipped", "no-reference", "symbol-name", "patch-unverifiable"}


# Not under binary_locks/: bin_artifact_contract.py accepts exactly one <gamever>.json per
# configured build there and nothing else.
REBUILDS_DIR = "binary_rebuilds"


def rebuilds_path(gamever):
    return os.path.join(REBUILDS_DIR, f"{gamever}.json")


def load_rebuilds(gamever):
    try:
        with open(rebuilds_path(gamever), encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {"schema_version": 1, "game_version": gamever, "rebuilds": []}
    data.setdefault("rebuilds", [])
    return data


def is_recorded(gamever, manifests):
    wanted = {depot: manifest_id for depot, (manifest_id, _) in manifests.items()}
    return any(entry.get("manifests") == wanted for entry in load_rebuilds(gamever)["rebuilds"])


def record_rebuild(gamever, manifests, new_root, changed):
    """Append the verified rebuild's binary set (every analysed module, rebuilt or not).

    Same shape per module as binary_locks/<gamever>.json, so the feed reads both alike.
    -> True when the file changed.
    """
    if is_recorded(gamever, manifests):
        return False
    paths = {(module, name): depot_path for module, name, _platform, _depot, depot_path in changed}
    try:
        with open(os.path.join("binary_locks", f"{gamever}.json"), encoding="utf-8") as handle:
            lock = json.load(handle).get("binaries", {})
    except (OSError, ValueError):
        lock = {}
    binaries = {}
    for module in sorted(os.listdir(new_root)):
        folder = os.path.join(new_root, module)
        for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
            if not BINARY_RE.search(name):
                continue
            platform = platform_of(name)
            entry = {"sha256": sha256_of(os.path.join(folder, name))}
            # The path is how a server finds its own copy; a binary without one cannot be compared.
            path = paths.get((module, name)) or lock.get(module, {}).get(platform, {}).get("path")
            if not path:
                continue
            entry["path"] = path
            binaries.setdefault(module, {})[platform] = entry
    data = load_rebuilds(gamever)
    data["rebuilds"].append({
        "manifests": {depot: manifest_id for depot, (manifest_id, _) in sorted(manifests.items())},
        "verified_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "rebuilt": sorted(name for _module, name, *_ in changed),
        "binaries": binaries,
    })
    os.makedirs(REBUILDS_DIR, exist_ok=True)
    with open(rebuilds_path(gamever), "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=1, sort_keys=True)
        handle.write("\n")
    return True


def sha256_of(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha1_of(path):
    digest = hashlib.sha1()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def auth_args():
    user = os.getenv("DEPOTDOWNLOADER_STEAM_USERNAME")
    if not user:
        return []
    return ["-username", user, "-password", os.getenv("DEPOTDOWNLOADER_STEAM_PASSWORD", ""), "-remember-password"]


def depot_downloader(args, timeout=900):
    """Anonymous first: the current build is served to anonymous accounts, so an expired
    login cannot hide a rebuild. -> (ok, output)"""
    attempts = [[]] + ([auth_args()] if auth_args() else [])
    output = ""
    for extra in attempts:
        try:
            done = subprocess.run(["DepotDownloader", *args, *extra], capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as error:
            output = str(error)
            continue
        output = done.stdout + done.stderr
        if done.returncode == 0:
            return True, output
    return False, output


def parse_manifest(text):
    """-> (manifest id, {depot path: sha1})"""
    found = re.search(r"Manifest ID / date\s*:\s*(\d+)", text)
    files = {}
    for line in text.splitlines():
        row = MANIFEST_ROW.match(line)
        if row:
            files[row.group(5)] = row.group(3)
    return (found.group(1) if found else None), files


def fetch_manifest(depot, os_name, directory):
    ok, output = depot_downloader(["-app", APP, "-depot", depot, "-os", os_name, "-dir", directory, "-manifest-only"])
    listings = sorted(glob.glob(os.path.join(directory, f"manifest_{depot}_*.txt")))
    if not ok or len(listings) != 1:
        raise RuntimeError(f"no manifest for depot {depot}: {output.strip().splitlines()[-1:] or output}")
    with open(listings[0], encoding="utf-8", errors="replace") as handle:
        manifest_id, files = parse_manifest(handle.read())
    if not manifest_id or not files:
        raise RuntimeError(f"manifest listing for depot {depot} could not be read")
    return manifest_id, files


def analysed_binaries(bindir, gamever):
    """-> [(module, file name, path)] for the binaries the analysis ran on."""
    root = os.path.join(bindir, gamever)
    out = []
    for module in sorted(os.listdir(root)) if os.path.isdir(root) else []:
        folder = os.path.join(root, module)
        if not os.path.isdir(folder):
            continue
        for name in sorted(os.listdir(folder)):
            if BINARY_RE.search(name) and os.path.isfile(os.path.join(folder, name)):
                out.append((module, name, os.path.join(folder, name)))
    return out


def platform_of(name):
    return "windows" if name.endswith(".dll") else "linux"


def changed_binaries(binaries, manifests):
    """Compare each analysed binary with the depot listing of its platform.

    -> [(module, name, platform, depot, depot path)] for the ones whose content differs.
    A binary the listing does not carry is left alone: it is not ours to judge.
    """
    changed = []
    for module, name, path in binaries:
        platform = platform_of(name)
        for depot, (_, depot_platform) in DEPOTS.items():
            if depot_platform != platform or depot not in manifests:
                continue
            marker = "/win64/" if platform == "windows" else "/linuxsteamrt64/"
            candidates = {p: s for p, s in manifests[depot][1].items()
                          if os.path.basename(p) == name and marker in "/" + p}
            if not candidates:
                continue
            if sha1_of(path) in candidates.values():
                continue
            # Same file name in two places: the game's own copy is the one we analyse.
            depot_path = sorted(candidates, key=lambda p: ("/csgo/" not in "/" + p, p))[0]
            changed.append((module, name, platform, depot, depot_path))
    return changed


def download_changed(changed, manifests, workdir, gamever, bindir):
    """Build <workdir>/<gamever> (the analysed binaries, by link) next to
    <workdir>/<gamever>r (the same, with the rebuilt binaries in place)."""
    old = os.path.join(workdir, gamever)
    new = os.path.join(workdir, gamever + "r")
    shutil.rmtree(workdir, ignore_errors=True)
    os.makedirs(new)
    os.symlink(os.path.abspath(os.path.join(bindir, gamever)), old)
    rebuilt = {(module, name) for module, name, *_ in changed}
    for module, name, path in analysed_binaries(bindir, gamever):
        os.makedirs(os.path.join(new, module), exist_ok=True)
        if (module, name) not in rebuilt:
            os.symlink(os.path.abspath(path), os.path.join(new, module, name))
    for depot in sorted({row[3] for row in changed}):
        rows = [row for row in changed if row[3] == depot]
        fetch = os.path.join(workdir, "fetch-" + depot)
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as handle:
            handle.write("\n".join(row[4] for row in rows) + "\n")
            filelist = handle.name
        try:
            ok, output = depot_downloader(["-app", APP, "-depot", depot, "-os", DEPOTS[depot][0],
                                           "-manifest", manifests[depot][0], "-dir", fetch, "-filelist", filelist],
                                          timeout=3600)
        finally:
            os.unlink(filelist)
        for module, name, _platform, _depot, depot_path in rows:
            source = os.path.join(fetch, depot_path)
            if not ok or not os.path.isfile(source):
                raise RuntimeError(f"could not download {depot_path}: {output.strip().splitlines()[-1:]}")
            if sha1_of(source) != manifests[depot][1][depot_path]:
                raise RuntimeError(f"{depot_path} does not have the manifest's SHA-1 after download")
            shutil.move(source, os.path.join(new, module, name))
        shutil.rmtree(fetch, ignore_errors=True)
    return old, new


def run_json(command):
    done = subprocess.run(command, capture_output=True, text=True)
    start = done.stdout.find("{")
    if start < 0:
        raise RuntimeError(f"{command[2]} printed no JSON: {(done.stdout + done.stderr).strip()[-300:]}")
    return json.loads(done.stdout[start:])


def vtable_findings(workdir, gamever, platforms, modules):
    """-> lines for vtables that changed between the analysed and the rebuilt binary."""
    done = subprocess.run(["uv", "run", "audit_vtable_diff.py", "-gamever", gamever + "r", "-old", gamever,
                           "-bindir", workdir, "-platform", ",".join(platforms), "-module", ",".join(modules),
                           "-factsdir", os.path.join(workdir, "facts"), "-check"],
                          capture_output=True, text=True)
    text = (done.stdout + done.stderr).strip()
    summary = text.splitlines()[-1] if text else "audit_vtable_diff printed nothing"
    match = re.search(r"(\d+) vtable\(s\) changed shape, (\d+) record finding\(s\), (\d+) contradicted", summary)
    if not match:
        raise RuntimeError(f"audit_vtable_diff: {summary[-300:]}")
    shape, findings, contradicted = (int(group) for group in match.groups())
    if not (shape or findings or contradicted):
        return []
    detail = [line for line in text.splitlines() if "->" in line and "0 changed in 0 way" not in line][:8]
    return [f"vtables: {shape} changed shape, {findings} record finding(s), {contradicted} contradicted"] + detail


def judge_entry(entry):
    """-> [(platform, reason)] for a published entry the rebuilt binary no longer supports.

    Only what can be re-read from the new binary counts: a signature's own match count and
    a struct offset's instruction. The address comparisons (func/sig/rtti) are skipped on
    purpose: they compare against addresses of the analysed binary.
    """
    out = []
    for platform, verdict in sorted((entry.get("platforms") or {}).items()):
        status = verdict.get("status")
        if status in NOT_JUDGED:
            continue
        if entry.get("kind") == "signature":
            if status not in SIGNATURE_OK:
                out.append((platform, f"signature {status}"))
        elif verdict.get("insn") not in (None, "ok"):
            out.append((platform, f"offset {verdict.get('value')}: instruction {verdict.get('insn')}"))
    return out


def gamedata_findings(new_root, workdir, gamever, gamedata_dir, platforms):
    """Verify every published gamedata file against the rebuilt binaries.

    verify_plugin_gamedata.py reads <bindir>/<gamever>/..., so it is pointed at a root
    where that name is the rebuilt set. -> (files checked, lines)
    """
    root = os.path.join(workdir, "as-current")
    os.makedirs(root, exist_ok=True)
    link = os.path.join(root, gamever)
    if not os.path.islink(link):
        os.symlink(os.path.abspath(new_root), link)
    lines, checked = [], 0
    files = sorted(glob.glob(os.path.join(gamedata_dir, gamever, "**", "*.json"), recursive=True))
    for path in files:
        try:
            report = run_json(["uv", "run", "verify_plugin_gamedata.py", "-gamever", gamever, "-gamedata", path,
                               "-bindir", root, "-platform", ",".join(platforms), "-json"])
        except (RuntimeError, ValueError):
            continue  # not a gamedata file the verifier reads (a manifest, a config)
        checked += 1
        label = os.path.relpath(path, os.path.join(gamedata_dir, gamever)).split(os.sep)[0]
        for entry in report.get("results", []):
            for platform, reason in judge_entry(entry):
                lines.append(f"  {label}: {entry.get('name')}.{platform}: {reason}")
    return checked, lines


def load_state():
    try:
        with open(STATE, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return {}


def save_state(state):
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    with open(STATE, "w", encoding="utf-8") as handle:
        json.dump(state, handle, indent=1, sort_keys=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("-gamever", required=True)
    parser.add_argument("-bindir", default="bin")
    parser.add_argument("-gamedatadir", default="gamedata")
    parser.add_argument("-notify", action="store_true", help="tell the admin channel once per rebuild, keep state")
    parser.add_argument("-every", type=float, default=0, help="with -notify: at most once per this many hours")
    parser.add_argument("-record", action="store_true",
                        help="when everything holds, add the rebuilt set to binary_rebuilds/<gamever>.json")
    parser.add_argument("-keep", action="store_true", help="keep the downloaded binaries under .autopilot/rebuild/")
    args = parser.parse_args()

    state = load_state()
    if args.notify and args.every and time.time() - state.get("_last_run", 0) < args.every * 3600:
        print(f"rebuild_check {args.gamever}: checked less than {args.every:g} h ago")
        return 0

    binaries = analysed_binaries(args.bindir, args.gamever)
    if not binaries:
        print(f"rebuild_check {args.gamever}: no analysed binaries under {args.bindir}/{args.gamever}")
        return 2

    manifests = {}
    try:
        with tempfile.TemporaryDirectory(prefix="cs2-rebuild-") as tmp:
            for depot, (os_name, platform) in DEPOTS.items():
                if any(platform_of(name) == platform for _, name, _ in binaries):
                    manifests[depot] = fetch_manifest(depot, os_name, os.path.join(tmp, depot))
    except RuntimeError as error:
        print(f"rebuild_check {args.gamever}: {error}")
        return 2

    if args.notify:
        state["_last_run"] = int(time.time())
        save_state(state)

    changed = changed_binaries(binaries, manifests)
    rebuild_id = "+".join(f"{depot}:{manifests[depot][0]}" for depot in sorted(manifests))
    if not changed:
        print(f"rebuild_check {args.gamever}: the depots carry the analysed binaries ({len(binaries)} compared)")
        return 0

    names = ", ".join(sorted(name for _, name, *_ in changed))
    # A rebuild reported before -record existed is verified again, once, to get its hashes.
    unrecorded = args.record and not state.get(args.gamever, {}).get("broken") and not is_recorded(args.gamever, manifests)
    if args.notify and state.get(args.gamever, {}).get("rebuild") == rebuild_id and not unrecorded:
        previous = state[args.gamever]
        print(f"rebuild_check {args.gamever}: rebuild already reported ({names}): {previous.get('verdict')}")
        return 1 if previous.get("broken") else 0

    workdir = os.path.join(WORK, args.gamever)
    platforms = sorted({row[2] for row in changed})
    modules = sorted({row[0] for row in changed})
    try:
        _old, new = download_changed(changed, manifests, workdir, args.gamever, args.bindir)
        findings = vtable_findings(workdir, args.gamever, platforms, modules)
        checked, lines = gamedata_findings(new, workdir, args.gamever, args.gamedatadir, platforms)
        recorded = bool(args.record and not findings and not lines
                        and record_rebuild(args.gamever, manifests, new, changed))
    except RuntimeError as error:
        print(f"rebuild_check {args.gamever}: rebuilt ({names}) but could not be checked: {error}")
        return 2
    finally:
        if not args.keep:
            shutil.rmtree(workdir, ignore_errors=True)
    findings += lines

    head = f"same PatchVersion, new binaries: {names}"
    if findings:
        verdict = f"{len(findings)} finding(s) in what we publish"
        body = "\n".join([head, verdict] + findings[:25]
                         + ["", "the feed still carries the files made for the earlier binaries - look at these by hand"])
    else:
        verdict = f"every vtable of {', '.join(modules)} is unchanged and all {checked} published gamedata file(s) still resolve"
        body = "\n".join([head, verdict, f"recorded in {rebuilds_path(args.gamever)} for the feed manifest" if recorded
                          else "nothing was changed or published"])
    print(f"rebuild_check {args.gamever}: {head}\n{verdict}" + ("\n" + "\n".join(findings) if findings else ""))

    already_told = state.get(args.gamever, {}).get("rebuild") == rebuild_id
    if args.notify:
        if os.access("./autopilot_notify.sh", os.X_OK) and not already_told:
            subprocess.run(["./autopilot_notify.sh", "rebuild", args.gamever, body[:1700]])
        state[args.gamever] = {"rebuild": rebuild_id, "binaries": sorted(name for _, name, *_ in changed),
                               "verdict": verdict, "broken": bool(findings), "at": int(time.time())}
        save_state(state)
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
