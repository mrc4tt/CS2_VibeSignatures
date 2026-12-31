#!/usr/bin/env python3
"""POST /api/panel/crashes: what a hosting panel sees when it starts servers on a build.

The panel boots many servers on a new CS2 build; the native status check boots one. So the
panel reports, per combination of loaded parts, how many servers it started and how many of
them crashed at start. Counts only: no server names, addresses or customer data.

  Authorization: Bearer <secret>      PANEL_REPORT_SECRET in the service's environment
                                      (/etc/cs2vibe/verify-bot.env); unset = the route is 404
  {"schemaVersion": 2,
   "build": 14202,                    PatchVersion as Steam counts it (1.42.0.2 -> 14202)
   "servers": [
     {"loaded": {"metamod": "2.0.0.1496", "counterstrikesharp": "v1.0.414"},
      "ftp": false, "started": 120, "crashed": 3},
     {"loaded": {"metamod": "2.0.0.1496", "counterstrikesharp": "v1.0.414"},
      "ftp": true, "started": 14, "crashed": 5},
     {"loaded": {}, "ftp": false, "started": 4, "crashed": 0}          {} = vanilla
   ]}

`loaded` names each part by its key in /api/native/<build>.json (or the panel's own key for a
part that file does not carry) and the installed version. `ftp` says whether the server's owner
had FTP access to the addons folder at that start, so may have put plugins of their own there:
a crash of such a server is not evidence against the parts named. One row per (loaded, ftp); a
server that gained FTP between two starts counts in both. `started` and `crashed` are totals
for the build so far, so sending the same report twice changes nothing: each report replaces
the build's record. Kept under <user-file store>/panel/<build>.json, newest KEEP_BUILDS builds.

  uv run panel_reports.py [build] [-json]      print what was reported
"""

import argparse
import datetime
import hmac
import json
import os
import re
import sys

import user_files as UF

SCHEMA_VERSION = 2
KEEP_BUILDS = 6
MAX_COMBINATIONS = 64
MAX_PARTS = 64
MAX_SERVERS = 1_000_000
PART_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$")
SECRET_ENV = "PANEL_REPORT_SECRET"
MIN_SECRET = 24


class BadReport(Exception):
    """A report this endpoint refuses; the message is safe to show the caller."""


def secret_from(environ=None):
    """The configured secret, or None: the route does not exist then."""
    secret = (os.environ if environ is None else environ).get(SECRET_ENV, "").strip()
    return secret if len(secret) >= MIN_SECRET else None


def authorised(header, secret):
    given = (header or "").strip()
    if not given.lower().startswith("bearer "):
        return False
    return hmac.compare_digest(given[7:].strip().encode(), secret.encode())


def _count(value, name):
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_SERVERS:
        raise BadReport(f"{name} must be an integer from 0 to {MAX_SERVERS}")
    return value


def parse(body):
    """-> (build, [{"loaded": {part: version}, "ftp": bool, "started": n, "crashed": n}]), rows sorted."""
    if not isinstance(body, dict):
        raise BadReport("body must be a JSON object")
    if body.get("schemaVersion") != SCHEMA_VERSION:
        raise BadReport(f"schemaVersion must be {SCHEMA_VERSION}")
    build = body.get("build")
    if isinstance(build, bool) or not isinstance(build, int) or not 10000 <= build < 10 ** 9:
        raise BadReport("build must be the PatchVersion as an integer, e.g. 14202")
    servers = body.get("servers")
    if not isinstance(servers, list) or not 1 <= len(servers) <= MAX_COMBINATIONS:
        raise BadReport(f"servers must be a list of 1 to {MAX_COMBINATIONS} combinations")
    combinations = {}
    for row in servers:
        if not isinstance(row, dict) or not isinstance(row.get("loaded"), dict):
            raise BadReport("each entry of servers needs loaded (an object), ftp, started and crashed")
        loaded = row["loaded"]
        if len(loaded) > MAX_PARTS:
            raise BadReport(f"loaded names at most {MAX_PARTS} parts")
        for part, version in loaded.items():
            if not PART_RE.match(part):
                raise BadReport("a part's key is lower case letters, digits, '.', '_' and '-' (at most 64)")
            if not isinstance(version, str) or not VERSION_RE.match(version):
                raise BadReport(f"{part}: the version must be the installed release tag")
        started, crashed = _count(row.get("started"), "started"), _count(row.get("crashed"), "crashed")
        if crashed > started:
            raise BadReport("crashed cannot be more than started")
        ftp = row.get("ftp")
        if not isinstance(ftp, bool):
            raise BadReport("ftp must be true or false")
        key = json.dumps([loaded, ftp], sort_keys=True)
        if key in combinations:
            raise BadReport("the same loaded set and ftp value is listed twice")
        combinations[key] = {"loaded": dict(sorted(loaded.items())), "ftp": ftp,
                             "started": started, "crashed": crashed}
    return str(build), [combinations[key] for key in sorted(combinations)]


def _dir(root):
    return os.path.join(root, "panel")


def load(build, root=None):
    try:
        with open(os.path.join(_dir(UF._root(root)), f"{build}.json"), encoding="utf-8") as handle:
            value = json.load(handle)
        return value if isinstance(value, dict) else None
    except (OSError, ValueError):
        return None


def builds(root=None):
    try:
        names = os.listdir(_dir(UF._root(root)))
    except OSError:
        return []
    return sorted((name[:-5] for name in names if re.fullmatch(r"\d+\.json", name)), key=int, reverse=True)


def handle_report(body, root=None, now=None):
    build, combinations = parse(body)
    stamp = (now or datetime.datetime.now(datetime.timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with UF.locked(root) as store:
        os.makedirs(_dir(store), exist_ok=True)
        known = builds(store)
        if build not in known and len(known) >= KEEP_BUILDS and int(build) < int(known[KEEP_BUILDS - 1]):
            raise BadReport(f"build {build} is older than the {KEEP_BUILDS} builds kept")
        previous = load(build, store) or {}
        record = {"schemaVersion": SCHEMA_VERSION, "build": build, "first": previous.get("first", stamp),
                  "updated": stamp, "servers": combinations}
        UF._write(os.path.join(_dir(store), f"{build}.json"), json.dumps(record, indent=1) + "\n", store)
        for old in builds(store)[KEEP_BUILDS:]:
            try:
                os.remove(os.path.join(_dir(store), f"{old}.json"))
            except OSError:
                pass
    return {"ok": True, "build": build, "combinations": len(combinations),
            "started": sum(row["started"] for row in combinations),
            "crashed": sum(row["crashed"] for row in combinations)}


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("build", nargs="?")
    parser.add_argument("-json", action="store_true")
    parser.add_argument("-root", default=None)
    args = parser.parse_args()
    wanted = [args.build] if args.build else builds(args.root)
    records = [record for record in (load(build, args.root) for build in wanted) if record]
    if args.json:
        print(json.dumps(records, indent=1))
        return 0
    if not records:
        print("no panel reports")
        return 0
    for record in records:
        print(f"CS2 {record['build']}  (first {record['first']}, updated {record['updated']})")
        for row in sorted(record["servers"], key=lambda row: (-row["crashed"], -row["started"])):
            loaded = ", ".join(f"{part} {version}" for part, version in row["loaded"].items()) or "vanilla"
            own = "   (owner has FTP)" if row.get("ftp") else ""
            print(f"  {row['crashed']:>6} of {row['started']:<6} crashed at start   {loaded}{own}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
