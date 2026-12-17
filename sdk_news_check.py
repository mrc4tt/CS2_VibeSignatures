#!/usr/bin/env python3
"""sdk_news_check.py - what a CS2 build (or alliedmodders/s2sdk) has that the hl2sdk fork lacks.

sdk_abi_check.sh only sees vtable slots, hl2sdk-lib-sync only exports and protos. A new
data constant or interface version passes both: 14202 added the "binary_z3" KV3 encoding
and nothing here said so until upstream committed it. This looks for that kind of news:

  upstream    commits on alliedmodders/s2sdk cs2 the fork does not have (by patch id),
              each marked "applies" (its added lines are not in the fork) or "covered"
  kv3         KV3ID_t records in the game's modules against public/tier0/keyvalues3.h:
              an id the header declares that no module holds any more, and ids new since
              the previous build in a family the header declares (binary_*, text, generic)
  interface   interface version strings the headers define that were in the previous
              build and are gone from this one, with the names that replaced them, and
              version-like strings new in both the .dll and the .so of a module
  exports     tier0 exports new since the previous build, by family, with how many the
              headers already declare

Reports only; nothing is changed in the SDK. A finding stays in the report until the fork
has it or its key is listed in sdk_news_accept.txt (one key per line, # comments).

  ./sdk_news_check.py                    newest build under the binaries directory
  ./sdk_news_check.py 14202 -prev 14201
  ./sdk_news_check.py -notify            send findings not sent before (autopilot)
  ./sdk_news_check.py -notify -every 1   at most hourly (autopilot's idle tick)
  ./sdk_news_check.py -no-fetch          do not fetch upstream

Exit: 0 nothing open, 1 findings, 2 could not run.
"""
import argparse
import json
import os
import re
import struct
import subprocess
import sys
import time

REPO = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(REPO, ".autopilot", "sdk-news.json")
ACCEPT = os.path.join(REPO, "sdk_news_accept.txt")
UPSTREAM_URL = "https://github.com/alliedmodders/s2sdk"
BRANCH = "cs2"
KV3_HEADER = "public/tier0/keyvalues3.h"
# Steamworks headers are Valve's own and follow the Steamworks SDK, not the game.
HEADER_DIRS = ("public", "game", "entity2", "networksystem", "tier0_perproject", "interfaces")
HEADER_SKIP = ("public/steam/",)
VERSION_RE = re.compile(rb"[A-Za-z][A-Za-z0-9_]{3,60}?_?[0-9]{3}")
DEFINE_RE = re.compile(r'^\s*#\s*define\s+(\w+)\s+"([A-Za-z][A-Za-z0-9_]*?[0-9]{3})"', re.M)
KV3_DECL_RE = re.compile(r'KV3ID_t\s+(\w+)\s*=\s*\{\s*"([^"]+)"\s*,\s*(0x[0-9A-Fa-f]+)ull\s*,\s*(0x[0-9A-Fa-f]+)ull')
STD_EXPORT_RE = re.compile(r"^(__|_Z(N?K?St|N?K?9__gnu_cxx|T[ISV]|GV|Z|N?K?10__cxxabiv))")


def git(sdk, *args, check=True):
    result = subprocess.run(["git", "-C", sdk, *args], capture_output=True, text=True)
    if check and result.returncode:
        raise RuntimeError(f"git {' '.join(args)}: {result.stderr.strip()}")
    return result.stdout


def modules(build_dir):
    """{module: {"dll": path, "so": path}} for the binaries of one build."""
    found = {}
    for module in sorted(os.listdir(build_dir)):
        folder = os.path.join(build_dir, module)
        if not os.path.isdir(folder):
            continue
        for name in sorted(os.listdir(folder)):
            if name.endswith(".dll"):
                found.setdefault(module, {})["dll"] = os.path.join(folder, name)
            elif re.search(r"\.so(\.[0-9]+)*$", name):  # not IDA's libserver.so.i64 / .id0
                found.setdefault(module, {})["so"] = os.path.join(folder, name)
    return found


def read(path):
    with open(path, "rb") as handle:
        return handle.read()


# --- upstream ---------------------------------------------------------------------------

def check_upstream(sdk, fetch):
    ref = "FETCH_HEAD"
    if fetch:
        git(sdk, "fetch", "-q", UPSTREAM_URL, BRANCH)
    else:
        ref = "upstream/" + BRANCH
        if not git(sdk, "rev-parse", "-q", "--verify", ref, check=False).strip():
            return []
    findings = []
    for line in git(sdk, "cherry", "-v", "HEAD", ref).splitlines():
        if not line.startswith("+ "):
            continue
        commit, subject = line[2:].split(" ", 1)
        added, missing = 0, 0
        path, cache = None, {}
        for diff_line in git(sdk, "show", "--format=", "--no-color", "-U0", commit).splitlines():
            if diff_line.startswith("+++ "):
                path = diff_line[6:] if diff_line.startswith("+++ b/") else None
            elif diff_line.startswith("+") and path and diff_line[1:].strip():
                if path not in cache:
                    blob = subprocess.run(["git", "-C", sdk, "show", f"HEAD:{path}"], capture_output=True)
                    cache[path] = {l.strip() for l in blob.stdout.decode("utf-8", "replace").splitlines()}
                added += 1
                missing += diff_line[1:].strip() not in cache[path]
        state = f"applies, {missing} of {added} added lines not in the fork" if missing else "covered, the fork has its lines"
        findings.append({"key": f"upstream:{commit[:8]}", "open": bool(missing),
                         "text": f"{commit[:8]} {subject} ({state})"})
    return findings


# --- kv3 --------------------------------------------------------------------------------

def pe_sections(data):
    pe = struct.unpack_from("<I", data, 0x3C)[0]
    count = struct.unpack_from("<H", data, pe + 6)[0]
    optional = pe + 24
    base = struct.unpack_from("<Q", data, optional + 24)[0]
    table = optional + struct.unpack_from("<H", data, pe + 20)[0]
    sections = []
    for index in range(count):
        entry = table + 40 * index
        name = data[entry:entry + 8].rstrip(b"\0").decode("ascii", "replace")
        virtual_size, rva, raw_size, raw_offset = struct.unpack_from("<IIII", data, entry + 8)
        sections.append((name, rva, raw_size, raw_offset))
    return base, sections


def kv3_records(dll_path):
    """{name: (id1, id2)} for every { const char *, uint64, uint64 } KV3ID_t in the DLL's data."""
    data = read(dll_path)
    base, sections = pe_sections(data)

    def file_offset(address):
        rva = address - base
        for _, start, raw_size, raw_offset in sections:
            if start <= rva < start + raw_size:
                return raw_offset + rva - start
        return None

    image_end = base + max(start + size for _, start, size, _ in sections)
    records = {}
    for name, _, raw_size, raw_offset in sections:
        if name not in (".rdata", ".data"):
            continue
        for offset in range(raw_offset, raw_offset + raw_size - 24, 8):
            pointer, id1, id2 = struct.unpack_from("<QQQ", data, offset)
            # KV3 ids are version 4 GUIDs: the high nibble of id1's top byte is 4.
            if not base < pointer < image_end or id1 >> 60 != 4 or not id2 >> 48:
                continue
            text_offset = file_offset(pointer)
            if text_offset is None:
                continue
            text = data[text_offset:text_offset + 48].split(b"\0")[0]
            if re.fullmatch(rb"[a-z][a-z0-9_]{1,40}", text):
                records[text.decode()] = (id1, id2)
    return records


def family(name):
    return re.sub(r"[_0-9]+$", "", name.split("_")[0])


def all_kv3_records(build):
    records = {}
    for paths in build.values():
        if "dll" in paths:
            records.update(kv3_records(paths["dll"]))
    return records


def check_kv3(sdk, current, previous):
    header = read(os.path.join(sdk, KV3_HEADER)).decode("utf-8", "replace")
    declared = {m.group(2): (m.group(1), int(m.group(3), 16), int(m.group(4), 16)) for m in KV3_DECL_RE.finditer(header)}
    encoding_families = {family(name) for name, (symbol, _, _) in declared.items() if "Encoding" in symbol}
    families = {family(name) for name in declared}
    # tier0 builds some ids in code; the modules that use them hold them as data.
    binaries = {kind: [read(paths[kind]) for paths in current.values() if kind in paths] for kind in ("dll", "so")}
    older = {kind: [read(paths[kind]) for paths in (previous or {}).values() if kind in paths] for kind in ("dll", "so")}

    def held(blobs, id1, id2):
        # The two halves need not be adjacent: compilers also load them as separate constants.
        return any(struct.pack("<Q", id1) in blob and struct.pack("<Q", id2) in blob for blob in blobs)

    findings = []
    for name, (symbol, id1, id2) in sorted(declared.items()):
        # Only a loss counts: the modules kept per build differ, so absence alone proves nothing.
        gone = [kind for kind in ("dll", "so") if held(older[kind], id1, id2) and not held(binaries[kind], id1, id2)]
        if gone:
            findings.append({"key": f"kv3-gone:{name}", "open": True,
                             "text": f"{symbol} \"{name}\": id was in the previous build, in no module of this one ({', '.join(gone)})"})
    now = all_kv3_records(current)
    before = all_kv3_records(previous) if previous else None
    for name, (id1, id2) in sorted(now.items()):
        if name in declared and declared[name][1:] == (id1, id2):
            continue
        is_new = before is not None and before.get(name) != (id1, id2)
        # Without a previous build only the families the header declares are comparable.
        if not (is_new or family(name) in encoding_families) or family(name) not in families:
            continue
        pair = struct.pack("<QQ", id1, id2)
        linux = not binaries["so"] or any(pair in blob for blob in binaries["so"])
        kind = "encoding" if family(name) in encoding_families else "format"
        changed = " (id changed)" if name in declared else ""
        findings.append({"key": f"kv3:{name}:{id1:016X}", "open": True,
                         "text": f"KV3 {kind} \"{name}\"{changed} = {{ \"{name}\", 0x{id1:016X}ull, 0x{id2:016X}ull }}"
                                 + ("" if linux else " - windows only, in no .so")})
    return findings


# --- interfaces -------------------------------------------------------------------------

def version_strings(path):
    data = read(path)
    return {m.group(0).decode() for m in re.finditer(rb"(?<=\x00)" + VERSION_RE.pattern + rb"(?=\x00)", data)}


def sdk_defines(sdk):
    defines = {}
    for top in HEADER_DIRS:
        for folder, _, files in os.walk(os.path.join(sdk, top)):
            for name in files:
                if not name.endswith((".h", ".cpp")):
                    continue
                path = os.path.join(folder, name)
                relative = os.path.relpath(path, sdk)
                if relative.startswith(HEADER_SKIP):
                    continue
                for match in DEFINE_RE.finditer(read(path).decode("utf-8", "replace")):
                    defines.setdefault(match.group(2), f"{match.group(1)} ({relative})")
    return defines


def check_interfaces(sdk, current, previous):
    if not previous:
        return []
    defines = sdk_defines(sdk)
    now, before, both_new = set(), set(), set()
    for module, paths in current.items():
        per_kind = {kind: version_strings(path) for kind, path in paths.items()}
        old = set()
        for path in previous.get(module, {}).values():
            old |= version_strings(path)
        now |= set().union(*per_kind.values())
        before |= old
        if len(per_kind) == 2 and old:
            both_new |= {(module, s) for s in (per_kind["dll"] & per_kind["so"]) - old}
    findings = []
    stems = {}
    for text in now:
        stems.setdefault(text[:-3].rstrip("_"), set()).add(text)
    for text, where in sorted(defines.items()):
        if text in before and text not in now:
            successors = sorted(stems.get(text[:-3].rstrip("_"), ()))
            findings.append({"key": f"interface-gone:{text}", "open": True,
                             "text": f"\"{text}\" {where}: gone from this build"
                                     + (f", now {', '.join(successors)}" if successors else "")})
    known_stems = {text[:-3].rstrip("_") for text in defines}
    for module, text in sorted(both_new):
        if text in defines or text in before:
            continue
        stem = text[:-3].rstrip("_")
        note = "the headers define another version" if stem in known_stems else "not in the headers"
        findings.append({"key": f"interface-new:{text}", "open": stem in known_stems,
                         "text": f"\"{text}\" new in {module} ({note})"})
    return findings


# --- exports ----------------------------------------------------------------------------

def exports(so_path):
    out = subprocess.run(["nm", "-D", "--defined-only", so_path], capture_output=True, text=True).stdout
    return {line.split()[-1] for line in out.splitlines() if line.strip()}


def check_exports(sdk, current, previous):
    if not previous or "so" not in current.get("tier0", {}) or "so" not in previous.get("tier0", {}):
        return []
    added = {name for name in exports(current["tier0"]["so"]) - exports(previous["tier0"]["so"])
             if not STD_EXPORT_RE.match(name)}
    if not added:
        return []
    demangled = dict(zip(sorted(added), subprocess.run(["c++filt"], input="\n".join(sorted(added)),
                                                       capture_output=True, text=True).stdout.splitlines()))
    headers = ""
    for folder, _, files in os.walk(os.path.join(sdk, "public", "tier0")):
        headers += "".join(read(os.path.join(folder, f)).decode("utf-8", "replace") for f in files if f.endswith(".h"))
    for folder in ("public/tier1",):
        for name in os.listdir(os.path.join(sdk, folder)):
            if name.endswith(".h"):
                headers += read(os.path.join(sdk, folder, name)).decode("utf-8", "replace")
    groups = {}
    for name, pretty in demangled.items():
        base = re.split(r"[(<]", pretty)[0].split("::")
        function = base[-1]
        group = "::".join(base[:-1]) if len(base) > 1 else "_".join(function.split("_")[:2]) + ("_*" if "_" in function else "")
        entry = groups.setdefault(group, [0, 0])
        entry[0] += 1
        entry[1] += bool(re.search(rf"\b{re.escape(function)}\b", headers))
    findings = []
    for group, (count, declared) in sorted(groups.items(), key=lambda item: -item[1][0]):
        findings.append({"key": f"export:{group}:{count}", "open": False,
                         "text": f"tier0 +{count} {group} ({declared} declared in the headers)"})
    return findings


# --- main -------------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("gamever", nargs="?")
    parser.add_argument("-prev", help="build to compare with (default: the one before gamever)")
    parser.add_argument("-sdk", default=os.path.expanduser("~/hl2sdk"), help="the fork's checkout")
    parser.add_argument("-bins", default="/srv/cs2-binaries", help="directory holding <gamever>/<module>/")
    parser.add_argument("-no-fetch", action="store_true", help="use upstream/cs2 as it is, do not fetch")
    parser.add_argument("-notify", action="store_true", help="send findings not sent before")
    parser.add_argument("-every", type=float, default=0, help="hours: skip when the last -notify run is more recent")
    parser.add_argument("-json", action="store_true")
    args = parser.parse_args()

    try:
        state = json.load(open(STATE, encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    if args.every and time.time() - state.get("_last_run", 0) < args.every * 3600:
        return 0

    builds = sorted(d for d in os.listdir(args.bins) if d.isdigit() and os.path.isdir(os.path.join(args.bins, d)))
    gamever = args.gamever or (builds[-1] if builds else None)
    if not gamever or gamever not in builds:
        print(f"no binaries for {gamever or 'any build'} under {args.bins}", file=sys.stderr)
        return 2
    older = [b for b in builds if int(b) < int(gamever)]
    prev = args.prev or (older[-1] if older else None)
    current = modules(os.path.join(args.bins, gamever))
    previous = modules(os.path.join(args.bins, prev)) if prev else None

    accepted = set()
    if os.path.exists(ACCEPT):
        accepted = {line.split("#")[0].strip() for line in open(ACCEPT, encoding="utf-8")} - {""}

    sections, failed = [], []
    for title, check in (("upstream", lambda: check_upstream(args.sdk, not args.no_fetch)),
                         ("kv3", lambda: check_kv3(args.sdk, current, previous)),
                         ("interface", lambda: check_interfaces(args.sdk, current, previous)),
                         ("exports", lambda: check_exports(args.sdk, current, previous))):
        try:
            sections.append((title, [f for f in check() if f["key"] not in accepted]))
        except Exception as error:  # one source that is down must not hide the others
            failed.append(f"{title}: {error}")
            sections.append((title, []))

    open_findings = [f for _, findings in sections for f in findings if f["open"]]
    head = git(args.sdk, "log", "-1", "--format=%h %s", check=False).strip()
    if args.json:
        print(json.dumps({"gamever": gamever, "prev": prev, "sdk": head, "failed": failed,
                          "sections": dict(sections)}, indent=1))
    else:
        print(f"sdk news {gamever} (vs {prev or 'no earlier build'}) on hl2sdk {head}: "
              f"{len(open_findings)} open, {len(failed)} check(s) failed")
        for title, findings in sections:
            for finding in findings:
                print(f"  {'!' if finding['open'] else '-'} [{title}] {finding['text']}")
        for line in failed:
            print(f"  ? {line}")

    if args.notify:
        sent = set(state.get("sent", []))
        fresh = [f for f in open_findings if f["key"] not in sent]
        if fresh and os.access(os.path.join(REPO, "autopilot_notify.sh"), os.X_OK):
            body = "\n".join(f["text"][:300] for f in fresh[:15])
            if len(fresh) > 15:
                body += f"\n... and {len(fresh) - 15} more (./sdk_news_check.py {gamever})"
            subprocess.run([os.path.join(REPO, "autopilot_notify.sh"), "sdk-news", gamever, body], cwd=REPO)
        os.makedirs(os.path.dirname(STATE), exist_ok=True)
        with open(STATE, "w", encoding="utf-8") as handle:
            json.dump({"_last_run": time.time(), "sent": sorted(sent | {f["key"] for f in fresh})}, handle, indent=1)

    if failed and not open_findings:
        return 2
    return 1 if open_findings else 0


if __name__ == "__main__":
    sys.exit(main())
