#!/usr/bin/env bash
#
# autopilot.sh - take a new CS2 build through the whole pipeline unattended.
#
# Runs on the analysis box (the one with IDA, the depot binaries and the disk).
# Detection is a Steam query, so there is nothing inbound to expose: the machine
# asks, nobody tells it. One instance at a time: within it, linux and windows are
# analysed side by side (AUTOPILOT_PARALLEL_PLATFORMS), which is safe because each
# run reaps only its own port and cleans only its own platform's databases.
#
# The verification battery is a gate, not a report: anything red stops the chain
# before a single file reaches a plugin repo. Deploying is decided separately by
# autopilot_safe_gate.py, which holds any build that is more than a rebuild
# relocation.
#
# Usage:
#   ./autopilot.sh              # detect, and do nothing if there is no new build
#   ./autopilot.sh 14182        # force one specific tag
#   ./autopilot.sh -n           # dry run: detect and report, touch nothing
#
# Environment (read from .env by systemd, or exported by hand):
#   AUTOPILOT_DEPLOY=safe|verified|auto|off   default safe
#       safe      deploy only when the change is a pure relocation (the gate)
#       verified  deploy whenever the battery is green and every shipped entry
#                 holds against the binaries, even if values changed
#       auto      deploy no matter what the gate says
#       off       analyse, commit and push; never deploy
#   AUTOPILOT_PUBLISH=off|nginx      default off; nginx builds pages/ and rsyncs
#   AUTOPILOT_PUBLISH_TARGET=...     required for nginx: /srv/sig or user@host:/srv/sig
#   AUTOPILOT_PUBLISH_KEEP=N         releases to keep on the target, default 5
#   AUTOPILOT_NOTIFY_URL=...         optional outgoing webhook (ntfy or Discord)
#   AUTOPILOT_NOTIFY_START=0         do not announce detection; only the outcome
#   AUTOPILOT_BOT_URL=...            the Discord bot's event endpoint (bot/), e.g.
#                                    http://127.0.0.1:13410/event
#   AUTOPILOT_BOT_SECRET=...         its shared secret (BOT_EVENT_SECRET in bot/.env)
#   AUTOPILOT_REBUILD_CHECK=0       do not look for a rebuild that keeps its PatchVersion
#   AUTOPILOT_REBUILD_ANALYSE=0     report such a rebuild only, never analyse it as <VER>b
#   AUTOPILOT_IMPACT_PLUGINS=a:b     plugin dirs (colon-separated) for the schema impact
#                                    report; the CounterStrikeSharp API is always checked
#   AUTOPILOT_IMPACT_CSS=path        CounterStrikeSharp checkout, default /root/CounterStrikeSharp
#   AUTOPILOT_HL2SDK=0               do not bump hl2sdk_cs2 to the fork's cs2 head, nor
#                                    report CounterStrikeSharp's hl2sdk lagging behind it
#   AUTOPILOT_SDK_NEWS=0             do not report what the build or alliedmodders/s2sdk has
#                                    that the hl2sdk fork lacks (sdk_news_check.py)
#   AUTOPILOT_SDK_NEWS_FIX=0         only report it; do not have sdk_news_fix.sh open the
#                                    pull request on mrc4tt/hl2sdk (it never merges)
#   AUTOPILOT_SDK_ABI_FIX=0          only report an hl2sdk header the build broke; do not
#                                    have sdk_abi_fix.sh open the pull request that fixes it
#   AUTOPILOT_SDK_ABI_MERGE=0        open that pull request but leave the merge to a person
#                                    (also: touch .autopilot/sdk-abi-fix.pause)
#   AUTOPILOT_AUTOCOMMIT=0           refuse a dirty tree instead of committing and
#                                    pushing the tracked changes before a run
#   AUTOPILOT_LINUX_FIRST=0          analyse both platforms before releasing anything,
#                                    instead of releasing linux while windows still runs
#   AUTOPILOT_PARALLEL_PLATFORMS=0   analyse windows after linux instead of beside it
#   DEPOTDOWNLOADER_STEAM_USERNAME / _PASSWORD
#   CS2VIBE_AGENT, CS2VIBE_LLM_APIKEY ...
set -uo pipefail
cd "$(dirname "$0")"
REPO="$PWD"

DEPLOY_MODE="${AUTOPILOT_DEPLOY:-safe}"
LINUX_FIRST="${AUTOPILOT_LINUX_FIRST:-1}"
# Analyse windows alongside linux instead of after it. server is one database per
# platform and takes ~20 of each platform's ~25 minutes on one core, so side by side
# a build's analysis takes about as long as linux's alone (14196: 51 min in series).
# The linux release is unchanged: it starts when linux is analysed, and windows is
# published to bin_artifacts/ only after it, so it never sees half a windows run.
PARALLEL_PLATFORMS="${AUTOPILOT_PARALLEL_PLATFORMS:-1}"
WINDOWS_BG_PID=""

# Deploy, then prove it landed. Running the scripts is not evidence that the files
# moved: update_css_gamedata.sh merges by key and deploy_local_plugins.sh skips a
# target whose dist file is missing, both without failing. The CCSCustomHudLayout
# win64 signatures sat in the install for a whole generation that way - stale, but
# still resolving uniquely, so every entry-level check called them healthy.
deploy_all() {
    # CSS first: deploy_local_plugins.sh is the one that commits and pushes the
    # CounterStrikeSharp repo, so running it before the merge committed the
    # previous build's file and left this one uncommitted (14186).
    # CSS_PREBUILT: the files were generated and verified above. Letting the script
    # analyse again ran windows' server tasks inside the linux early release, before
    # run_windows.sh, and failed it (14194, 14195).
    CSS_PREBUILT=1 ./update_css_gamedata.sh "$1" || die "css deploy"
    ./deploy_local_plugins.sh "$1" || die "deploy"
    uv run check_deploy_drift.py -gamever "$1" || die "deploy drift: a target is still behind the generated gamedata"
    record_deploy "$1"
}

# Write down which commit of each plugin repo now carries this build's gamedata
# (deployments/<build>.json, served next to latest.json). The fshost panel installs
# exactly that commit on live servers, and its absence is how a held build reads as
# "analysed, not deployed". After the drift check, so a record means "verified in place".
record_deploy() {
    uv run record_deploy.py -gamever "$1" || die "deploy record: a target is missing or not pushed"
    git add -- "deployments/$1.json"
    if git diff --cached --quiet; then
        return 0
    fi
    git commit -q -m "chore($1): record gamedata deploy" -- "deployments/$1.json" || die "commit"
    sync_push || die "push"
    dispatch_pages
}
PUBLISH_MODE="${AUTOPILOT_PUBLISH:-off}"
PUBLISH_TARGET="${AUTOPILOT_PUBLISH_TARGET:-}"
PUBLISH_KEEP="${AUTOPILOT_PUBLISH_KEEP:-5}"
STATE="${AUTOPILOT_STATE:-$REPO/.autopilot}"
MIN_FREE_GB="${AUTOPILOT_MIN_FREE_GB:-40}"
MAX_ATTEMPTS="${AUTOPILOT_MAX_ATTEMPTS:-2}"
# A resume (push + deploy of a build already committed) is cheap, so it gets its
# own, larger budget: one per timer tick until it lands or this runs out.
MAX_FINISH_ATTEMPTS="${AUTOPILOT_MAX_FINISH_ATTEMPTS:-6}"
RESUMING=0
AUTOCOMMIT="${AUTOPILOT_AUTOCOMMIT:-1}"
DRY=0
TAG=""
for arg in "$@"; do
    case "$arg" in
        -n|--dry-run) DRY=1 ;;
        *) TAG="$arg" ;;
    esac
done
mkdir -p "$STATE"

log() { printf '%s %s\n' "$(date -Is)" "$*"; }
# What to type next, per failure. A notification that only says a step broke
# still costs an SSH session to find out which command to run, and at 03:00 the
# useful message is the one you can act on from a phone.
hint_for() {  # hint_for <failure text>
    local repo="$PWD" ver="${TAG:-<VER>}" sfx=""
    # The linux early release writes verify-<VER>-linux.log / repair-<VER>-linux.log,
    # the full gate the unsuffixed pair; its failures start with "linux:".
    case "$1" in linux:*) sfx="-linux" ;; esac
    case "$1" in
        *"uncommitted changes"*)
            printf 'git -C %s status --short\n' "$repo"
            printf 'then commit or "git stash", and: systemctl start cs2vibe-autopilot.service\n' ;;
        *"free, need"*)
            printf 'df -h %s\n' "$repo"
            printf 'du -sh %s/bin/* | sort -h | tail -5     # old depots are the usual culprit\n' "$repo" ;;
        *"not in PATH"*|*"no agent CLI"*)
            printf 'check Environment=PATH in: systemctl cat cs2vibe-autopilot.service\n' ;;
        *"analysing linux"*)
            printf 'cd %s && ./run_linux.sh %s          # resumes, does not start over\n' "$repo" "$ver"
            printf 'uv run missing_report.py -gamever %s -all\n' "$ver" ;;
        *"analysing windows"*)
            printf 'cd %s && ./run_windows.sh %s\n' "$repo" "$ver" ;;
        *"gamedata generation"*)
            printf 'less %s/gamedata-%s.log\n' "${STATE:-.autopilot}" "$ver"
            printf 'cd %s && uv run update_gamedata.py -gamever %s -snapshot gamesymbols/%s.yaml -outputdir gamedata/%s -debug\n' "$repo" "$ver" "$ver" "$ver" ;;
        *"verify_plugin_gamedata"*|*"do not hold against the binaries"*)
            printf 'grep -E "^\\[(repair|left)\\]|still " %s/repair-%s%s.log\n' "${STATE:-.autopilot}" "$ver" "$sfx"
            printf 'grep -B20 "^unhealthy: [1-9]" %s/verify-%s%s.log\n' "${STATE:-.autopilot}" "$ver" "$sfx"
            printf 'cd %s && uv run verify_plugin_gamedata.py -gamever %s -gamedata <the file named above>\n' "$repo" "$ver" ;;
        *"artifact contract"*)
            printf 'cd %s && uv run audit_artifact_contract.py -gamever %s      # BAD lines name the artifact and what differs\n' "$repo" "$ver"
            printf 're-run its task, never edit the artifact: uv run ida_analyze_bin.py -gamever %s -platform <p> -modules <m> -skill <task> -require_warm_idb\n' "$ver" ;;
        *"validate"*|*"artifact"*)
            printf 'cd %s && uv run validate_artifacts.py -gamever %s -json | head -40\n' "$repo" "$ver" ;;
        *"binary lock"*)
            printf 'cd %s && uv run write_binary_lock.py -gamever %s -check      # which module differs\n' "$repo" "$ver"
            printf 're-download the pinned manifests: uv run download_depot.py -tag %s, then copy_depot_bin.py\n' "$ver" ;;
        *"slot shift"*)
            printf 'cd %s && uv run audit_vtable_slots.py -gamever %s      # SHIFTED lines name the symbol and both slots\n' "$repo" "$ver"
            printf 'decide which build is wrong with the other platform (most vtables: linux = windows + 1), then add an abi_guard.py rule and run it with --fix\n' ;;
        *"table diff"*)
            printf 'cd %s && uv run audit_vtable_diff.py -gamever %s      # CONTRADICTED lines name the record, its old slot and the proven new one\n' "$repo" "$ver"
            printf 'see the class slot by slot: uv run audit_vtable_diff.py -gamever %s -class <Class>; then re-run the record'"'"'s task\n' "$ver" ;;
        *"twin swap"*)
            printf 'cd %s && uv run audit_twin_identity.py -gamever %s      # SWAPPED lines name the record and the twin that kept the old operands
' "$repo" "$ver"
            printf 'decide which build names the right twin in the binary, then: uv run emit_artifact.py -gamever %s -module <m> -platform <p> -symbol <name> -kind func -ea <right address>
' "$ver" ;;
        *"identity evidence"*)
            printf 'cd %s && uv run audit_identity_evidence.py -gamever %s -shipped      # UNCONFIRMED (shipped) lines: a plugin ships a function record nothing identifies
' "$repo" "$ver"
            printf 'verify each in the binary on its platform (string set, call graph, decompile), then add it to identity_confirmed.yaml under confirmed: with the evidence, or give its finder an anchor - never under unproven:
' ;;
        *"anchor drift"*)
            printf 'cd %s && uv run audit_identity_drift.py -gamever %s      # DRIFT lines name the symbol and where its strings went\n' "$repo" "$ver"
            printf 'decide which build is wrong: uv run audit_identity_drift.py -gamever %s -old <an earlier VER> -symbol <name> -v\n' "$ver" ;;
        *"anchor"*)
            printf 'cd %s && uv run audit_xref_identity.py -gamever %s      # BAD lines name the symbol and where its anchor really is\n' "$repo" "$ver"
            printf 're-run its task: uv run ida_analyze_bin.py -gamever %s -platform <p> -modules <m> -skill <task> -require_warm_idb\n' "$ver" ;;
        *"audit"*)
            printf 'cd %s && uv run audit_duplicate_va.py -gamever %s\n' "$repo" "$ver" ;;
        *"ABI identity"*)
            printf 'cd %s && uv run abi_guard.py -gamever %s      # BAD lines name the symbol\n' "$repo" "$ver"
            printf '"good_sig has 0 hits" = the guard table in abi_guard.py needs the new head\n' ;;
        *"site datasets"*)
            printf 'cd %s && uv run publish_site_data.py -check && uv run publish_site_data.py\n' "$repo" ;;
        *"snapshot"*|*"pack"*|*"contract"*)
            printf 'cd %s && uv run gamesymbol_snapshot.py pack -gamever %s -snapshot gamesymbols/%s.yaml\n' "$repo" "$ver" "$ver" ;;
        push|*": push")
            printf 'autopilot pulled with --autostash and retried 3 times; git said:\n%s\n' "${PUSH_ERROR:-(no output captured)}"
            printf 'cd %s && git status -sb && git log --oneline -3 origin/main HEAD\n' "$repo" ;;
        commit)
            printf 'cd %s && git status --short\n' "$repo" ;;
        *"deploy drift"*)
            printf 'cd %s && uv run check_deploy_drift.py -gamever %s\n' "$repo" "$ver"
            printf 'the deploy scripts ran but a target still differs; the lines above name the keys\n' ;;
        *"deploy record"*)
            printf 'cd %s && uv run record_deploy.py -gamever %s      # ❌ lines name the target\n' "$repo" "$ver"
            printf 'then: git add deployments/%s.json && git commit -m "chore(%s): record gamedata deploy" && git push\n' "$ver" "$ver" ;;
        *deploy*)
            printf 'cd %s && CSS_PREBUILT=1 ./update_css_gamedata.sh %s && ./deploy_local_plugins.sh %s && uv run record_deploy.py -gamever %s\n' "$repo" "$ver" "$ver" "$ver"
            printf 'the analysis itself is committed and pushed; only the copy out failed\n' ;;
        *"site publish"*|*AUTOPILOT_PUBLISH*)
            printf 'cd %s/pages && PAGES_RELEASE_INPUT_ROOT=%s npm run build\n' "$repo" "$repo" ;;
        *)
            printf 'journalctl -u cs2vibe-autopilot -n 200 --no-pager\n' ;;
    esac
    # Say whether the timer will retry by itself, and only ask for a reset when
    # the budget is spent - "rm the attempts file" is no use while it still has
    # tries left, and none at all once the build is committed.
    local state="${STATE:-.autopilot}"
    if [ "${RESUMING:-0}" = 1 ] \
            || [ -n "$(git log -1 --format=%h -F --grep="feat($ver): analysed by autopilot" HEAD 2>/dev/null)" ]; then
        local used; used=$(cat "$state/finish-attempts-$ver" 2>/dev/null || echo 0)
        if [ "$used" -lt "${MAX_FINISH_ATTEMPTS:-6}" ]; then
            printf 'nothing to run: the next timer tick resumes at the push/deploy (%s of %s used)\n' "$used" "${MAX_FINISH_ATTEMPTS:-6}"
        else
            printf 'resume budget spent: rm -f %s/finish-attempts-%s; systemctl start cs2vibe-autopilot.service\n' "$state" "$ver"
        fi
    elif [ "$(( ${ATTEMPTS:-0} + 1 ))" -lt "${MAX_ATTEMPTS:-2}" ]; then
        printf 'nothing to run: the next timer tick retries the chain (attempt %s of %s used)\n' "$(( ${ATTEMPTS:-0} + 1 ))" "${MAX_ATTEMPTS:-2}"
    else
        printf 'retry the whole chain: rm -f %s/attempts-%s; systemctl start cs2vibe-autopilot.service\n' "$state" "$ver"
    fi
}

die() {
    log "FAILED: $*"
    # Inside the linux-first release (a subshell): this exits that release only. The
    # chain goes on to windows, whose release carries both platforms as it always did.
    if [ "${PHASE:-}" = linux ]; then
        notify "linux-failed" "$*
the windows analysis goes ahead and its release carries both platforms.

what to run:
$(hint_for "$*")"
        exit 1
    fi
    notify "failed" "$*

what to run:
$(hint_for "$*")"
    # A windows analysis running beside linux is left to finish: its artifacts are what
    # the next tick resumes from, and the service stopping would kill IDA mid-save.
    if [ -n "${WINDOWS_BG_PID:-}" ] && [ "${BASHPID:-$$}" = "$$" ]; then
        log "    the windows analysis is still running; waiting for it before exiting"
        wait "$WINDOWS_BG_PID" || true
    fi
    # Only once the run has really started (the status file says "started"):
    # a refusal in the preflight is not news for the site.
    if [ -n "${STATUS_PUBLISHED:-}" ]; then site_status failed; fi
    exit 1
}

# Rebase onto origin, then push. A push after hours of analysis must not fail just
# because a commit landed on origin from the local PC in the meantime. A rebase
# that conflicts is aborted, so the tree is never left mid-rebase for the next run.
#
# --autostash: a tracked file edited while the chain ran (somebody working in the
# checkout) made the pull refuse - "cannot pull with rebase: You have unstaged
# changes" - and 14190 stopped there. The edit is stashed, the rebase and push
# go through, and the edit is put back untouched; it is never committed here.
# Three tries with a pause, because a dropped connection or a push that lost a
# race with another one is gone a minute later.
#
# Why it failed is kept in PUSH_ERROR (git's own last lines, and the paths a
# rebase stopped on) and goes into the failure notice: "push" alone sent someone
# to SSH in and run git status, which by then shows a clean tree - the rebase was
# aborted and the stash put back - so the cause was gone before anyone looked.
PUSH_ERROR=""
sync_push() {
    local branch try out conflicts
    branch=$(git rev-parse --abbrev-ref HEAD)
    PUSH_ERROR=""
    for try in 1 2 3; do
        if out=$(git pull -q --rebase --autostash origin "$branch" 2>&1); then
            out=$(git push -q origin HEAD 2>&1) && { PUSH_ERROR=""; return 0; }
            PUSH_ERROR="git push: $(printf '%s\n' "$out" | grep -vE '^hint:|^remote: *$|vulnerabilities|security/dependabot' | tail -4)"
        else
            conflicts=$(git diff --name-only --diff-filter=U 2>/dev/null | head -10 | tr '\n' ' ')
            git rebase --abort 2>/dev/null
            PUSH_ERROR="git pull --rebase: $(printf '%s\n' "$out" | grep -vE '^hint:' | tail -4)"
            [ -n "$conflicts" ] && PUSH_ERROR="$PUSH_ERROR
conflicting paths: $conflicts"
        fi
        log "    push attempt $try failed: $(printf '%s' "$PUSH_ERROR" | head -1)"
        [ "$try" -lt 3 ] && { log "    retrying in 60s"; sleep 60; }
    done
    printf '%s\n' "$PUSH_ERROR" | while IFS= read -r line; do log "    $line"; done
    return 1
}

# A new build's push never starts deploy-pages.yml on its own. GitHub evaluates a
# `paths:` filter against only the first 300 files of a push, and an analysis
# commit changes ~3700, alphabetically all bin_artifacts/ - so the filter matched
# nothing, no run was created, and sig.miksen.me kept showing 14188 after 14189
# had been pushed. Dispatch it explicitly. Not fatal: the analysis is pushed, and
# a missing gh login must not fail a green build.
dispatch_pages() {
    local slug
    slug=$(git remote get-url origin | sed -E 's#^(git@github\.com:|https://github\.com/)##; s#\.git$##')
    # The stored `gh auth login` first: .env exports a GITHUB_TOKEN for other tools,
    # a fine-grained PAT without actions:write, and gh prefers it - so every
    # dispatch from systemd failed with "HTTP 403: Resource not accessible by
    # personal access token" while the same command worked from a shell.
    # GitHub Pages is only the standby: publish-nginx.yml publishes sig.miksen.me on
    # the push itself. With deploy-pages.yml disabled on GitHub (its CDN check cannot
    # pass while it is not what serves the site) there is nothing to dispatch, and
    # every build warned "could not dispatch".
    local state
    state=$(env -u GITHUB_TOKEN -u GH_TOKEN gh api "repos/$slug/actions/workflows/deploy-pages.yml" --jq .state 2>/dev/null || true)
    case "$state" in disabled_*) return 0 ;; esac
    local ref; ref=$(git rev-parse --abbrev-ref HEAD)
    if command -v gh >/dev/null 2>&1 \
            && { env -u GITHUB_TOKEN -u GH_TOKEN gh workflow run deploy-pages.yml -R "$slug" --ref "$ref" >/dev/null 2>&1 \
                 || gh workflow run deploy-pages.yml -R "$slug" --ref "$ref" >/dev/null 2>&1; }; then
        log "    site build dispatched (deploy-pages.yml on $slug)"
    else
        log "    WARNING: could not dispatch deploy-pages.yml - run: gh workflow run deploy-pages.yml -R $slug --ref main"
    fi
}

# The site's "CS2 updated, gamedata is on the way" banner reads this file
# (pages/src/api/siteStatus.ts). A run takes hours and publishes only at the end,
# so without it a server owner checking the site after an update sees the old
# build and no sign that a new one is coming. Only `started` and `failed` are
# written: on success the published build catches up and the banner hides itself.
# Best effort throughout - a status that does not reach the site must never fail
# or stall the run it describes.
site_status() {  # site_status <started|failed>
    [ "${AUTOPILOT_SITE_STATUS:-1}" = "0" ] && return 0
    [ -n "${TAG:-}" ] || return 0
    local now started
    now=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    started=$(date -u -d "@${STARTED_EPOCH:-$(date +%s)}" +%Y-%m-%dT%H:%M:%SZ)
    mkdir -p diagnostics
    printf '{\n  "schemaVersion": 1,\n  "build": "%s",\n  "state": "%s",\n  "startedAt": "%s",\n  "updatedAt": "%s"\n}\n' \
        "$TAG" "$1" "$started" "$now" > diagnostics/status.json
    git add -- diagnostics/status.json 2>/dev/null || return 0
    git diff --cached --quiet -- diagnostics/status.json && return 0
    git commit -q -m "chore($TAG): site status $1" -- diagnostics/status.json >/dev/null 2>&1 || return 0
    if sync_push; then
        dispatch_pages
    else
        log "    WARNING: site status '$1' committed but not pushed"
    fi
}

notify() {  # notify <outcome> <text>
    [ -x ./autopilot_notify.sh ] || return 0
    local took=""
    if [ -n "${STARTED_EPOCH:-}" ] && [ "$1" != "started" ]; then
        local seconds=$(( $(date +%s) - STARTED_EPOCH ))
        took="took $((seconds / 3600))h $(((seconds % 3600) / 60))m
"
    fi
    ./autopilot_notify.sh "$1" "${TAG:-unknown}" "${took}$2" || true
}

# The two things that otherwise cost an SSH session: which keys actually moved,
# and where to look at the result. Compared against the builds before this one
# (publish_site_data.build_key_changes, the rule the site's keyChanges counts),
# NOT read from the *.metadata.json companions: their "before" is the plugin's
# template, so they reported every key the template spells differently as
# changed on every build - 14192 said 13 files where 5 changed.
changed_keys_block() {
    uv run python - "$TAG" <<'PYEOF' 2>/dev/null || true
import sys

import publish_site_data as P

changes = P.build_key_changes(sys.argv[1])
names = sorted({key for keys in changes.values() for key in keys})
if not names:
    print("no key changed value")
else:
    total = sum(len(keys) for keys in changes.values())
    head = ", ".join(names[:5])
    rest = f" and {len(names) - 5} more" if len(names) > 5 else ""
    print(f"{total} key(s) changed across {len(changes)} file(s): {head}{rest}")
PYEOF
}

# The convar/command lines of the notification from source2_dump.py's output: its summary,
# then what a server config or plugin trips over first (renamed and removed), then the
# names of what is new. The full list stays in source2dumps/<VER>/ and the state file.
source2_line() {  # source2_line <source2_dump.py output>
    local f=$1 last
    [ -s "$f" ] || return 0
    last=$(tail -1 "$f")
    case "$last" in
        "source2 "*) ;;
        *) printf 'source2 dump skipped: %s\n' "$last"; return 0 ;;
    esac
    printf '%s\n' "$last"
    grep -E '^  [~-] ' "$f" | head -10
    local added
    added=$(grep -E '^  \+ ' "$f" | awk '{print $2}' | head -15 | paste -sd' ' -)
    [ -n "$added" ] && printf '  new: %s\n' "$added"
    return 0
}

# printf, not a quoted "\n\n": inside double quotes those are two literal
# characters, which is exactly how the first version reached Discord.
final_body() {
    printf '%s\n%s\n%s\n%s\n%s\n\n%s\n\n%s\n' "$(changed_keys_block)" "$IMPACT_LINE" "${SOURCE2_LINE:-}" "${ARGS_LINE:-}" "${TEMPLATES_LINE:-}" "$(cat "$GATE_OUT")" "$(site_links)"
}

site_links() {
    printf 'https://sig.miksen.me/game-data   the files, per build\n'
    printf 'https://sig.miksen.me/check       drop your own file to compare it\n'
}

# Everything after the push: optional site publish, the deploy decision, and the
# marker that says this build needs nothing more. A function because two paths
# reach it - the end of a fresh chain, and a resume of a build whose analysis was
# committed but whose push or deploy then failed (14190: "cannot pull with rebase:
# You have unstaged changes", after which every tick said "already analysed" and
# the build was never pushed or deployed).
finish_build() {
    # ---------------------------------------------------------------- publish the site
    # Independent of the plugin deploy gate below: that gate decides whether a build
    # is safe to put under a live server's plugins, which says nothing about showing
    # the numbers on a web page. GitHub Pages needs none of this - dispatch_pages
    # starts its build from the pushed commit - so the default is off and this only
    # runs when asked.
    publish_site() {
        local target="$1" stamp release
        stamp="$TAG-$(date -u +%Y%m%dT%H%M%SZ)"

        if [ ! -d "$REPO/pages/node_modules" ]; then
            log "    installing pages dependencies"
            ( cd "$REPO/pages" && npm ci --silent ) || return 1
        fi
        log "    building"
        ( cd "$REPO/pages" && PAGES_RELEASE_INPUT_ROOT="$REPO" npm run build --silent ) || return 1

        # The same checks the workflow runs, because moving off Pages must not mean
        # publishing unverified assets: both verifiers re-read every emitted file and
        # match it against its index, and -check catches a stale committed dataset.
        log "    verifying the emitted assets"
        ( cd "$REPO/pages" && npm run verify:gamesymbols --silent && npm run verify:gamedata --silent ) || return 1
        uv run publish_site_data.py -check || return 1

        # Published as a new release directory with the serving symlink flipped at the
        # end, so a visitor never sees a half-copied site and a rollback is one
        # symlink. nginx must therefore have its root on <target>/current.
        local remote="" base=""
        case "$target" in
            *:*) remote="${target%%:*}"; base="${target#*:}" ;;
            *)   base="$target" ;;
        esac
        release="$base/releases/$stamp"

        if [ -n "$remote" ]; then
            ssh "$remote" "mkdir -p '$base/releases'" || return 1
            rsync -a --delete "$REPO/pages/dist/" "$remote:$release/" || return 1
            ssh "$remote" "ln -sfn '$release' '$base/current.new' && mv -T '$base/current.new' '$base/current' \
                && ls -1dt '$base'/releases/* | tail -n +$((PUBLISH_KEEP + 1)) | xargs -r rm -rf" || return 1
        else
            mkdir -p "$base/releases" || return 1
            rsync -a --delete "$REPO/pages/dist/" "$release/" || return 1
            ln -sfn "$release" "$base/current.new" || return 1
            mv -T "$base/current.new" "$base/current" || return 1
            ls -1dt "$base"/releases/* | tail -n +$((PUBLISH_KEEP + 1)) | xargs -r rm -rf
        fi
        log "    serving $release"
    }

    case "$PUBLISH_MODE" in
        off) : ;;
        nginx)
            [ -n "$PUBLISH_TARGET" ] || die "AUTOPILOT_PUBLISH=nginx needs AUTOPILOT_PUBLISH_TARGET"
            log "==> publishing the site to $PUBLISH_TARGET"
            if [ "$DRY" = 1 ]; then
                log "    dry run: would build pages/, verify the assets and rsync to $PUBLISH_TARGET"
            elif ! publish_site "$PUBLISH_TARGET"; then
                die "site publish"
            fi
            ;;
        *) die "unknown AUTOPILOT_PUBLISH: $PUBLISH_MODE" ;;
    esac

    # ---------------------------------------------------------------- scanner pools
    # verify_service warms one worker pool per build at start-up and only for the
    # builds on disk then (BuildPools), so the new build would start cold: ~13 s
    # for its first scan, against 0.1-0.2 s warm. A restart warms it now and drops
    # the oldest pool. Before the deploy decision, so a deploy that dies cannot skip
    # it; try-restart leaves a stopped service stopped. Never fatal.
    if [ "$DRY" != 1 ] && [ "${AUTOPILOT_VERIFY_RESTART:-1}" != "0" ]; then
        log "==> restarting the scanner so $TAG is warm"
        systemctl try-restart cs2vibe-verify.service \
            || log "    restarting cs2vibe-verify.service failed (not fatal)"
    fi

    # ---------------------------------------------------------------- deploy decision
    GATE_OUT="$STATE/gate-$TAG.txt"
    uv run autopilot_safe_gate.py -gamever "$TAG" > "$GATE_OUT" 2>&1
    GATE=$?
    cat "$GATE_OUT"

    case "$DEPLOY_MODE" in
        off)
            log "deploy mode 'off': stopping here"
            notify "analysed" "$(final_body)"
            ;;
        verified)
            # What the gate refuses is CHANGE, not breakage: a new key or a moved
            # slot holds a build back even when every shipped entry verifies. This
            # mode trusts the battery instead - generation clean, every artifact
            # checked against the binaries, no duplicate VAs, and every shipped
            # entry re-scanned with unhealthy zero - and deploys on that.
            log "deploy mode 'verified': battery green and every shipped entry holds, deploying"
            deploy_all "$TAG"
            notify "deployed" "$(final_body)"
            ;;
        auto)
            log "deploy mode 'auto': deploying regardless of the gate"
            deploy_all "$TAG"
            notify "deployed" "$(final_body)"
            ;;
        safe|*)
            if [ "$GATE" = 0 ]; then
                log "gate says SAFE: deploying"
                deploy_all "$TAG"
                notify "deployed" "$(final_body)"
            elif [ "$GATE" = 10 ]; then
                log "gate says HOLD: analysed and pushed, deploy is yours"
                notify "held" "$(final_body)"
            else
                die "the safe gate could not decide"
            fi
            ;;
    esac

    # ---------------------------------------------------------------- user files
    # Server owners' stored gamedata files (sig.miksen.me "keep it updated"). After the
    # deploy decision, because it only reads what the build already published, and
    # never fatal: a file that cannot be updated keeps its text and says why.
    if [ "$DRY" != 1 ] && [ "${AUTOPILOT_USER_FILES:-1}" != "0" ]; then
        log "==> updating stored user gamedata files"
        ./user_gamedata.sh "$TAG" 2>&1 | while IFS= read -r line; do log "    $line"; done \
            || log "    user_gamedata.sh failed (not fatal)"
    fi

    : > "$STATE/finished-$TAG"
    rm -f "$ATTEMPTS_FILE" "$STATE/finish-attempts-$TAG"
    log "done with $TAG"

    # Last, after the build is marked finished: an agent fixes the header and opens the
    # pull request on mrc4tt/hl2sdk; sdk_abi_fix.sh checks its work and, with --merge,
    # merges it when every check and the live-server test pass.
    # It can take an hour and moves the hl2sdk_cs2 checkout while it runs, so it must not
    # sit in front of the gamedata, and its outcome never fails the build.
    if [ -f "$STATE/sdk-abi-fix-wanted-$TAG" ]; then
        rm -f "$STATE/sdk-abi-fix-wanted-$TAG"
        if [ "$DRY" != 1 ]; then
            log "==> fixing the hl2sdk headers for $TAG"
            fix_args=("$TAG")
            [ "${AUTOPILOT_SDK_ABI_MERGE:-1}" != "0" ] && fix_args+=(--merge)
            ./sdk_abi_fix.sh "${fix_args[@]}" 2>&1 | while IFS= read -r line; do log "    $line"; done
        fi
    fi
}

# Tags of one PatchVersion in download.yaml: 14201, then 14201b, 14201c, ... for each
# rebuild that was analysed. sort -V orders them that way.
rebuild_tags() {  # rebuild_tags <tag>
    grep -oP '^\s*- tag: "\K'"${1%[a-z]}"'[a-z]?(?=")' download.yaml 2>/dev/null | sort -V
}
newest_rebuild_tag() { rebuild_tags "$1" | tail -1; }
next_rebuild_tag() {  # next_rebuild_tag <tag> -> the first free suffix after the newest, or nothing
    local base=${1%[a-z]} last letter
    last=$(newest_rebuild_tag "$1")
    [ -n "$last" ] || { printf '%s\n' "$base"; return 0; }
    letter=${last#"$base"}
    case "$letter" in
        "") printf '%sb\n' "$base" ;;
        z)  return 0 ;;
        *)  printf '%s%s\n' "$base" "$(printf '%s' "$letter" | tr 'a-y' 'b-z')" ;;
    esac
}

# ---------------------------------------------------------------- single instance
exec 9>"$STATE/lock"
if ! flock -n 9; then
    log "another autopilot run holds the lock; nothing to do"
    exit 0
fi

# ---------------------------------------------------------------- detect
TAG_FROM_STEAM=0
if [ -z "$TAG" ]; then
    TAG_FROM_STEAM=1
    TAG=$(curl -sL --max-time 10 -A "Mozilla/5.0" \
        "https://api.steampowered.com/ISteamApps/UpToDateCheck/v1/?appid=730&version=0" |
        python3 -c "import sys,json;print(json.load(sys.stdin)['response']['required_version'])" 2>/dev/null || true)
fi
if ! [[ "$TAG" =~ ^[0-9]+[a-z]?$ ]]; then
    log "could not determine the current build from Steam; leaving it for the next tick"
    exit 0
fi
# Steam only knows the PatchVersion. When this build was analysed again after a rebuild
# (14201b, see the rebuild check below), that newest tag is the build: its resume state,
# its markers and its binaries are the ones every later step must look at.
if [ "$TAG_FROM_STEAM" = 1 ]; then
    NEWEST_TAG=$(newest_rebuild_tag "$TAG")
    [ -n "$NEWEST_TAG" ] && TAG=$NEWEST_TAG
fi
# Done means committed, not merely packed: run_linux.sh and run_windows.sh each pack
# the snapshot when they finish, so a build whose chain failed after analysis - or
# was finished by hand - has the file on disk with the battery, commit and deploy
# never run. Keyed on the file alone, the timer then skipped 14186 for good.
#
# Committed is still not finished, though. The chain commits before it pushes and
# deploys, so a push or deploy that failed left a committed build every later tick
# called done - 14190 sat analysed, unpushed and undeployed until someone typed
# the commands from the notification. A build this script committed (its own
# feat() commit is in HEAD) without reaching the end (no finished marker, no
# deploy record) is resumed instead: push, then the deploy decision. Nothing
# before the commit is repeated - the battery already passed, or the commit
# would not exist. A commit made by hand carries no such message and stays done.
ATTEMPTS_FILE="$STATE/attempts-$TAG"
# Linux-first leaves a third state: linux committed (and usually deployed), windows not
# analysed yet. That build is not done - a deployments/<build>.json from the linux
# release must not read as finished - so it resumes at the windows analysis.
WINDOWS_PENDING=0
if git ls-files --error-unmatch "gamesymbols/$TAG.yaml" >/dev/null 2>&1 \
        && [ ! -f "$STATE/finished-$TAG" ] \
        && [ -n "$(git log -1 --format=%h -F --grep="feat($TAG): linux analysed by autopilot" HEAD)" ] \
        && [ -z "$(git log -1 --format=%h -F --grep="feat($TAG): analysed by autopilot" HEAD)" ]; then
    WINDOWS_PENDING=1
    log "build $TAG: linux is committed, windows is not; resuming at the windows analysis"
elif git ls-files --error-unmatch "gamesymbols/$TAG.yaml" >/dev/null 2>&1; then
    # A record counts only when it says "deployed": record_deploy.py writes a "partial"
    # one too, and on 14196 that untracked file turned a failed deploy into "already
    # analysed; nothing to do" on every tick after.
    if [ -f "$STATE/finished-$TAG" ] || grep -qs '"status": "deployed"' "deployments/$TAG.json" \
            || [ -z "$(git log -1 --format=%h -F --grep="feat($TAG): analysed by autopilot" HEAD)" ]; then
        log "build $TAG is already analysed; nothing to do"
        # Between builds: follow the plugins' own gamedata files (at most every 6 h) and
        # republish this build when one changed and the result still verifies.
        [ "$DRY" = 1 ] || [ "${AUTOPILOT_TEMPLATE_REFRESH:-1}" = "0" ] \
            || uv run template_refresh.py -gamever "$TAG" 2>&1 | while IFS= read -r line; do log "    $line"; done
        # Gamedata other people propose upstream (open CounterStrikeSharp PRs), scanned in
        # this build: a wrong or new signature reaches the admin channel once per PR head.
        # Read only, never posts upstream. At most hourly.
        [ "$DRY" = 1 ] || [ "${AUTOPILOT_UPSTREAM_WATCH:-1}" = "0" ] \
            || uv run upstream_watch.py -gamever "$TAG" -notify -every 1 2>&1 | tail -1 | while IFS= read -r line; do log "    $line"; done
        # HLND2T's artifacts for this build against ours: a shared record with another
        # address, slot or offset means one side named the wrong thing - the defect no
        # gate of ours sees. Fetch only, results only; the admin channel gets a new set of
        # differences once. Upstream lands after us, hence here and not in the run.
        [ "$DRY" = 1 ] || [ "${AUTOPILOT_UPSTREAM_ARTIFACTS:-1}" = "0" ] \
            || uv run upstream_artifact_check.py -gamever "$TAG" -notify -every 6 2>&1 | tail -1 | while IFS= read -r line; do log "    $line"; done
        # What alliedmodders/s2sdk committed that the fork lacks, and what this build has that
        # the SDK's headers do not (sdk_news_check.py). Hourly, each finding notified once.
        # What can be added mechanically (an upstream commit that picks cleanly and keeps
        # the ABI, a new KV3 id) becomes a pull request on mrc4tt/hl2sdk through
        # sdk_news_fix.sh; it is never merged from here.
        if [ "$DRY" != 1 ] && [ "${AUTOPILOT_SDK_NEWS:-1}" != "0" ]; then
            news_line=$(python3 sdk_news_check.py "$TAG" -notify -every 1 2>&1 | head -1)
            case "$news_line" in
                "") ;;
                *": 0 open"*) log "    $news_line" ;;
                *) log "    $news_line"
                   [ "${AUTOPILOT_SDK_NEWS_FIX:-1}" = "0" ] || [ ! -x ./sdk_news_fix.sh ] \
                       || ./sdk_news_fix.sh "$TAG" 2>&1 | while IFS= read -r line; do log "    $line"; done ;;
            esac
        fi
        # Valve also ships binaries again under the same PatchVersion, and required_version
        # does not move then: 14201 was rebuilt on 2026-12-07 while every tick said "already
        # analysed". Compares the depots' file hashes with the analysed binaries and, when
        # they differ, checks the published files against the new ones. Reports only; hourly.
        #
        # A rebuild that breaks something published (exit 1) is analysed like a new build,
        # under the next manifest-suffix tag (14201 -> 14201b): add_gamever.sh pins the
        # depots' current manifests to it and the chain below runs unchanged. The feed keeps
        # the newest rebuild per build and CounterStrikeSharp drops the suffix, so servers
        # get it as this build's files. A rebuild that breaks nothing is not analysed: they
        # are frequent, and an analysis costs IDA time. AUTOPILOT_REBUILD_ANALYSE=0 leaves
        # it at the report. No loop: the new tag's own binaries are what the depots carry,
        # so its check finds nothing changed.
        if [ "$DRY" != 1 ] && [ "${AUTOPILOT_REBUILD_CHECK:-1}" != "0" ]; then
            REBUILD_OUT=$(uv run rebuild_check.py -gamever "$TAG" -notify -record -every 1 2>&1)
            REBUILD_RC=$?
            printf '%s\n' "$REBUILD_OUT" | sed -n '1,2p' | while IFS= read -r line; do log "    $line"; done
            # A rebuild that holds is recorded with its binaries' sha256s, and the feed
            # manifest lists them beside the analysed set. CounterStrikeSharp holds an update
            # back on binaries the manifest does not list, so until this is published every
            # server on the rebuild stops taking this build's updates: commit, push and
            # publish it now, not with the next build.
            REBUILDS_FILE="binary_rebuilds/$TAG.json"
            if [ -n "$(git status --porcelain -- "$REBUILDS_FILE" 2>/dev/null)" ]; then
                git add -- "$REBUILDS_FILE"
                if git commit -q -m "chore($TAG): record a verified rebuild's binaries" -- "$REBUILDS_FILE" && sync_push; then
                    log "    recorded the rebuilt binaries for the feed manifest and pushed"
                    dispatch_pages
                else
                    log "    could not commit or push $REBUILDS_FILE: ${PUSH_ERROR:-commit failed}"
                fi
            fi
            if [ "$REBUILD_RC" = 1 ] && [ "${AUTOPILOT_REBUILD_ANALYSE:-1}" != "0" ]; then
                NEXT_TAG=$(next_rebuild_tag "$TAG")
                if [ -n "$NEXT_TAG" ]; then
                    log "build $TAG was rebuilt and something published no longer holds; analysing it as $NEXT_TAG"
                    exec "$0" "$NEXT_TAG"
                fi
                log "build $TAG was rebuilt but no suffix tag is free; leaving it at the report"
            fi
        fi
        exit 0
    fi
    FINISH_FILE="$STATE/finish-attempts-$TAG"
    FINISH_ATTEMPTS=$(cat "$FINISH_FILE" 2>/dev/null || echo 0)
    if [ "$FINISH_ATTEMPTS" -ge "$MAX_FINISH_ATTEMPTS" ]; then
        log "build $TAG: push/deploy failed $FINISH_ATTEMPTS times; not trying again (rm $FINISH_FILE to reset)"
        exit 0
    fi
    log "build $TAG is committed but not finished; resuming at the push (attempt $((FINISH_ATTEMPTS + 1)) of $MAX_FINISH_ATTEMPTS)"
    if [ "$DRY" = 1 ]; then
        log "dry run: would push, then deploy mode '$DEPLOY_MODE'"
        exit 0
    fi
    echo $((FINISH_ATTEMPTS + 1)) > "$FINISH_FILE"
    RESUMING=1
    STARTED_EPOCH=$(date +%s)
    sync_push || die "push"
    log "    pushed"
    dispatch_pages
    IMPACT_LINE=""
    [ -f "$STATE/impact-$TAG.txt" ] && IMPACT_LINE="schema: $(grep -m1 '^summary:' "$STATE/impact-$TAG.txt" | sed 's/^summary: //')"
    SOURCE2_LINE=$(source2_line "$STATE/source2-$TAG.txt")
    # A resumed build rebuilds every summary line from the files the analysed run left,
    # so its message says what a fresh run's would (14191's resume said only "arguments").
    ARGS_LINE=""
    [ -f "$STATE/args-$TAG.txt" ] && ARGS_LINE="arguments: $(tail -1 "$STATE/args-$TAG.txt" | sed 's/^audit_arg_fingerprint [^:]*: //')"
    if [ -f "$STATE/declarations-$TAG.txt" ]; then
        if grep -q '^SHORT' "$STATE/declarations-$TAG.txt"; then
            ARGS_LINE="$ARGS_LINE
PLUGIN CALLS SHORT: $(grep -c '^SHORT' "$STATE/declarations-$TAG.txt") declaration(s) pass fewer arguments than the function reads:
$(grep '^SHORT' "$STATE/declarations-$TAG.txt" | sed 's/^SHORT /  /' | head -10)"
        else
            ARGS_LINE="$ARGS_LINE
plugin calls: $(tail -1 "$STATE/declarations-$TAG.txt" | sed 's/^audit_plugin_declarations [^:]*: //')"
        fi
    fi
    if [ -f "$STATE/shape-$TAG.txt" ]; then
        if grep -q '^SHAPE CHANGED' "$STATE/shape-$TAG.txt"; then
            ARGS_LINE="$ARGS_LINE
SHAPE CHANGED: $(grep -c '^SHAPE CHANGED' "$STATE/shape-$TAG.txt") shipped function(s) now do something else:
$(grep '^SHAPE CHANGED' "$STATE/shape-$TAG.txt" | sed 's/^SHAPE CHANGED /  /' | head -10)"
        else
            ARGS_LINE="$ARGS_LINE
shape: $(tail -1 "$STATE/shape-$TAG.txt" | sed 's/^audit_shape_drift [^:]*: //')"
        fi
    fi
    TEMPLATES_LINE=""
    if [ -f "$STATE/templates-$TAG.txt" ]; then
        if grep -qE '^  [+!-] ' "$STATE/templates-$TAG.txt"; then
            TEMPLATES_LINE="PLUGIN TEMPLATES: $(grep -cE '^  [+-] ' "$STATE/templates-$TAG.txt") key(s) added/removed, $(grep -c '^  ! ' "$STATE/templates-$TAG.txt") value(s) where the plugin author disagrees:
$(grep -E '^\[|^  [+!-] ' "$STATE/templates-$TAG.txt" | cut -c1-200 | head -14)"
        else
            TEMPLATES_LINE="plugin templates: in step"
        fi
    fi
    finish_build
    exit 0
fi

# ---------------------------------------------------------------- backoff
ATTEMPTS=$(cat "$ATTEMPTS_FILE" 2>/dev/null || echo 0)
if [ "$ATTEMPTS" -ge "$MAX_ATTEMPTS" ]; then
    log "build $TAG has failed $ATTEMPTS times; not trying again (rm $ATTEMPTS_FILE to reset)"
    exit 0
fi

log "new build detected: $TAG (attempt $((ATTEMPTS + 1)) of $MAX_ATTEMPTS)"
STARTED_EPOCH=$(date +%s)
if [ "$DRY" = 1 ]; then
    if [ "$WINDOWS_PENDING" = 1 ]; then
        log "dry run: would run run_windows, the battery, then deploy mode '$DEPLOY_MODE'"
    elif [ "$LINUX_FIRST" != 0 ]; then
        log "dry run: would run add_gamever, run_linux, release linux (deploy mode '$DEPLOY_MODE'), then run_windows, the battery, and release both"
    else
        log "dry run: would run add_gamever, run_linux, run_windows, the battery, then deploy mode '$DEPLOY_MODE'"
    fi
    exit 0
fi

# ---------------------------------------------------------------- preflight
FREE_GB=$(df -BG --output=avail "$REPO" | tail -1 | tr -dc '0-9')
[ "${FREE_GB:-0}" -ge "$MIN_FREE_GB" ] || die "only ${FREE_GB}G free, need ${MIN_FREE_GB}G for a depot download plus IDBs"
command -v DepotDownloader >/dev/null || die "DepotDownloader is not in PATH"
command -v uv >/dev/null || die "uv is not in PATH"
[ -n "${CS2VIBE_AGENT:-}" ] || command -v claude >/dev/null || command -v opencode >/dev/null \
    || die "no agent CLI found and CS2VIBE_AGENT is unset"
# Tracked edits only (commit -a): untracked files never block a run and are never
# swept in, which is what CLAUDE.md rule 3 is about. A tree mid-merge or with
# conflicts cannot be committed, and still stops the run.
if ! git diff --quiet || ! git diff --cached --quiet; then
    [ "$AUTOCOMMIT" = 1 ] || die "the working tree has uncommitted changes; refusing to start"
    log "committing local changes before the run"
    git diff --stat | tail -1
    git commit -q -a -m "chore: local changes committed by autopilot before $TAG" \
        || die "the working tree has uncommitted changes; refusing to start"
fi
sync_push || die "push"

echo $((ATTEMPTS + 1)) > "$ATTEMPTS_FILE"
OLD_TAG=$(ls -d gamesymbols/*.yaml 2>/dev/null | sed 's|.*/||;s|\.yaml$||' |
          sort -V | awk -v new="$TAG" '$0 != new' | tail -1)
log "previous build: ${OLD_TAG:-none}"

# A build lands while you are asleep, and the run takes hours: without this the
# first sign of life is the finished message, so there is no way to tell "still
# working" from "never started". Off with AUTOPILOT_NOTIFY_START=0.
if [ "$DRY" != 1 ] && [ "${AUTOPILOT_NOTIFY_START:-1}" != "0" ]; then
    notify "started" "previous build : ${OLD_TAG:-none}
deploy mode   : $DEPLOY_MODE
attempt       : $((ATTEMPTS + 1)) of $MAX_ATTEMPTS
expect the next message when the chain finishes, or if a step fails."
fi
# The windows half of a linux-first release is not news: linux already published
# this build, so the site has nothing to announce.
if [ "$DRY" != 1 ] && [ "${WINDOWS_PENDING:-0}" != 1 ]; then
    site_status started
    STATUS_PUBLISHED=1
fi


step() {  # step <label> <command...>
    log "==> $1"
    if ! "${@:2}"; then
        die "$1"
    fi
}

# The analysis scripts resume: a re-run skips every artifact that already exists
# and only retries what is missing. So a failed analysis step is re-run in place
# before the whole chain is given up on. On 14186 both chain attempts died this
# way - linux on 28 deferred tasks whose inputs a resume then produced, windows on
# an idalib-mcp that failed to open twice - and each cost a new 3-hour chain from
# a systemd retry, when a resume of the one step would have finished in minutes.
STEP_RESUMES="${AUTOPILOT_STEP_RESUMES:-2}"
step_resume() {  # step_resume <label> <command...>
    local n=0
    log "==> $1"
    until "${@:2}"; do
        n=$((n + 1))
        if [ "$n" -gt "$STEP_RESUMES" ]; then
            die "$1 (after $STEP_RESUMES resume(s))"
        fi
        log "    $1 failed; resuming ($n of $STEP_RESUMES)"
        sleep 30
    done
}


# ---------------------------------------------------------------- linux first
# Linux is analysed first and is done hours before windows, and most servers run
# linux. So linux goes out on its own as soon as it holds: its half of the battery,
# its own pack and generation, every shipped linux value verified, committed, pushed
# and deployed. Windows keeps the values it shipped with on the previous build - the
# deployed files already carry those - until the windows release below regenerates
# everything from both platforms, exactly as a chain without this step does.
#
# Run in a subshell: any failure here (die exits the subshell) stops the linux release
# only, notifies, and the windows analysis goes ahead. So this can bring a build to
# linux servers earlier, never later. AUTOPILOT_LINUX_FIRST=0 turns it off.
linux_release() {
    PHASE=linux
    if [ -f "binary_locks/$TAG.json" ]; then
        step "linux: checking bin/ against the binary lock" uv run write_binary_lock.py -gamever "$TAG" -check
    fi
    step "linux: checking ABI identity" uv run abi_guard.py -gamever "$TAG" -platform linux --fix
    step "linux: checking each function still holds its anchor" uv run audit_xref_identity.py -gamever "$TAG" -platform linux
    step "linux: checking each function against the previous gamever (anchor drift)" uv run audit_identity_drift.py -gamever "$TAG" -platform linux
    step "linux: checking each virtual's slot against the previous gamever (slot shift)" uv run audit_vtable_slots.py -gamever "$TAG" -platform linux
    step "linux: checking each virtual's slot against the two builds' vtables (table diff)" uv run audit_vtable_diff.py -gamever "$TAG" -platform linux -check
    step "linux: checking each twin function is the twin it was (twin swap)" uv run audit_twin_identity.py -gamever "$TAG" -platform linux
    step "linux: checking every shipped function record is identified (identity evidence)" uv run audit_identity_evidence.py -gamever "$TAG" -platform linux -shipped
    log "==> linux: checking each artifact against its task's fields (artifact contract)"
    if ! uv run audit_artifact_contract.py -gamever "$TAG" -platform linux; then
        if [ "${AUTOPILOT_HEAL_CONTRACT:-1}" != "0" ] && [ -n "${OLD_TAG:-}" ]; then
            log "    contract broken - re-making the artifacts it names"
            uv run heal_contract.py -gamever "$TAG" -oldgamever "$OLD_TAG" 2>&1 | while IFS= read -r line; do log "    $line"; done
        fi
        step "linux: checking each artifact against its task's fields (artifact contract)" uv run audit_artifact_contract.py -gamever "$TAG" -platform linux
    fi
    # run_linux.sh packed already, but --fix and the heal above may have rewritten artifacts.
    # From a copy holding only the linux YAMLs: windows may be mid-analysis
    # beside this release, writing into the same bin_artifacts/$TAG, and its records are
    # not verified until the windows release - they must not reach this snapshot.
    local view="$STATE/linux-view-$TAG"
    rm -rf "$view" && mkdir -p "$view/$TAG"
    (cd bin_artifacts && find "$TAG" -name '*.linux.yaml' -print0 | xargs -0 -r cp -p --parents -t "$view") \
        || die "linux: building the linux-only artifact view"
    step "linux: packing the snapshot" uv run gamesymbol_snapshot.py pack -gamever "$TAG" \
        -snapshot "gamesymbols/$TAG.yaml" -platform linux -artifactdir "$view"
    rm -rf "$view"

    # update_gamedata -platform linux starts each file from the one already in the output
    # directory. A new build has none, so it would start from the templates and ship their
    # windows values; start from the previous build's files instead, so windows keeps
    # exactly what is deployed today.
    local disabled dir
    disabled=$(uv run python -c "import publish_site_data as P; print(' '.join(sorted(P.disabled_plugins())))" 2>/dev/null || echo "")
    if [ ! -d "gamedata/$TAG" ] && [ -n "${OLD_TAG:-}" ] && [ -d "gamedata/$OLD_TAG" ]; then
        log "    starting gamedata/$TAG from $OLD_TAG's files (windows keeps its values until the windows release)"
        mkdir -p "gamedata/$TAG"
        for dir in "gamedata/$OLD_TAG"/*/; do
            case " $disabled " in *" $(basename "$dir") "*) continue ;; esac
            cp -a "$dir" "gamedata/$TAG/"
        done
    fi
    local gen_log="$STATE/gamedata-$TAG-linux.log" warnings
    log "==> linux: generating gamedata"
    if ! uv run update_gamedata.py -gamever "$TAG" -snapshot "gamesymbols/$TAG.yaml" \
            -outputdir "gamedata/$TAG" -platform linux > "$gen_log" 2>&1; then
        tail -20 "$gen_log"
        die "linux: gamedata generation"
    fi
    warnings=$(grep -oP 'Unique warning diagnostics:\s*\K\d+' "$gen_log" | tail -1 || echo 0)
    [ "${warnings:-0}" = "0" ] || { tail -20 "$gen_log"; die "linux: gamedata generation reported $warnings warning diagnostics"; }
    log "    $(grep -oP 'Total: \K.*' "$gen_log" | tail -1)"

    step "linux: validating every artifact against the binaries" uv run validate_artifacts.py -gamever "$TAG" -platform linux
    step "linux: auditing for batch contamination" uv run audit_duplicate_va.py -gamever "$TAG" -platform linux

    log "==> linux: verifying every shipped plugin file"
    local verify_log="$STATE/verify-$TAG-linux.log" unhealthy=0 files=0 plugin_file plugin_dir bad
    : > "$verify_log"
    for plugin_file in $(find "gamedata/$TAG" -type f \( -name '*.json' -o -name '*.jsonc' -o -name '*.txt' \) ! -name '*.metadata.json' | sort); do
        plugin_dir=${plugin_file#gamedata/$TAG/}
        plugin_dir=${plugin_dir%%/*}
        case " $disabled " in *" $plugin_dir "*) continue ;; esac
        if ! uv run verify_plugin_gamedata.py -gamever "$TAG" -gamedata "$plugin_file" -require-verified \
                -platform linux >> "$verify_log" 2>&1; then
            tail -20 "$verify_log"
            die "linux: verify_plugin_gamedata failed on $plugin_file"
        fi
        files=$((files + 1))
        bad=$(grep -oP '^unhealthy:\s*\K\d+' "$verify_log" | tail -1 || echo 0)
        [ "${bad:-0}" = "0" ] || unhealthy=$((unhealthy + bad))
    done
    if [ "$unhealthy" != "0" ] && [ "${AUTOPILOT_AUTO_REPAIR:-1}" != "0" ]; then
        log "    $unhealthy unhealthy - trying auto-repair (log: $STATE/repair-$TAG-linux.log)"
        if uv run auto_repair.py -gamever "$TAG" -platform linux -apply > "$STATE/repair-$TAG-linux.log" 2>&1; then
            unhealthy=0
        else
            tail -20 "$STATE/repair-$TAG-linux.log"
        fi
    fi
    [ "$unhealthy" = "0" ] || die "linux: $unhealthy shipped gamedata entr(ies) do not hold against the binaries"
    log "    $files shipped file(s) checked, every linux entry holds and is verified"

    step "linux: publishing the site datasets" uv run publish_site_data.py -gamever "$TAG"
    if [ -f "binary_locks/$TAG.json" ]; then
        step "linux: checking the binary lock" uv run write_binary_lock.py -gamever "$TAG" -check
    else
        step "linux: writing the binary lock" uv run write_binary_lock.py -gamever "$TAG"
    fi

    log "==> linux: committing"
    # linux artifacts only, for the same reason as the pack above
    git add -A -- "configs/$TAG.yaml" ":(glob)bin_artifacts/$TAG/**/*.linux.yaml" "gamesymbols/$TAG.yaml" "gamedata/$TAG" \
        gamedata/history.json "diagnostics/$TAG.json" gamedata-generators/*/gamedata \
        "binary_locks/$TAG.json" download.yaml ida_preprocessor_scripts .claude/skills 2>/dev/null || true
    git diff --cached --quiet && die "linux: nothing to commit"
    # The windows release keys "done" on its own message, "feat(<build>): analysed by
    # autopilot", which this one must not contain.
    git commit -q -m "feat($TAG): linux analysed by autopilot

Linux half of the verification battery green; windows values are still
${OLD_TAG:-the previous build}'s until the windows analysis is released." || die "linux: commit"
    if uv run publish_site_data.py -history-only >/dev/null \
            && ! git diff --quiet -- gamedata/history.json; then
        git commit -q -m "chore($TAG): record publish date in site history" \
            -- gamedata/history.json || die "linux: commit"
    fi
    uv run publish_site_data.py -check || die "linux: site datasets stale after commit"
    linux_finish
}

# Push and the deploy decision for the linux release. A function of its own because a
# build whose linux commit exists but whose linux push or deploy failed retries it.
linux_finish() {
    PHASE=linux
    sync_push || die "linux: push"
    log "    linux committed and pushed"
    dispatch_pages
    GATE_OUT="$STATE/gate-$TAG-linux.txt"
    uv run autopilot_safe_gate.py -gamever "$TAG" -platform linux > "$GATE_OUT" 2>&1
    local gate=$?
    cat "$GATE_OUT"
    IMPACT_LINE="windows: ${OLD_TAG:-the previous build}'s values until the windows release"
    case "$DEPLOY_MODE" in
        off) notify "linux-analysed" "$(final_body)" ;;
        verified|auto) deploy_all "$TAG"; notify "linux-deployed" "$(final_body)" ;;
        safe|*)
            if [ "$gate" = 0 ]; then
                deploy_all "$TAG"; notify "linux-deployed" "$(final_body)"
            elif [ "$gate" = 10 ]; then
                notify "linux-held" "$(final_body)"
            else
                die "linux: the safe gate could not decide"
            fi ;;
    esac
    : > "$STATE/linux-finished-$TAG"
    log "linux release of $TAG done; windows next"
}

# The windows analysis beside linux: the same resume rule as step_resume, in the
# background, its lines prefixed [windows]. Only the analyse phase - prepare ran once
# before both, and the publish phase waits for the linux release.
start_windows_analysis() {
    WINDOWS_STATUS_FILE="$STATE/windows-analysis-$TAG.status"
    rm -f "$WINDOWS_STATUS_FILE"
    log "==> analysing windows alongside linux (its lines are prefixed [windows])"
    (
        n=0
        until CS2VIBE_RUN_PHASES=analyse ./run_windows.sh "$TAG"; do
            n=$((n + 1))
            if [ "$n" -gt "$STEP_RESUMES" ]; then
                echo 1 > "$WINDOWS_STATUS_FILE"
                exit 1
            fi
            echo "analysing windows failed; resuming ($n of $STEP_RESUMES)"
            sleep 30
        done
        echo 0 > "$WINDOWS_STATUS_FILE"
    ) > >(sed -u 's/^/[windows] /') 2>&1 &
    WINDOWS_BG_PID=$!
}

wait_windows_analysis() {  # 0 when the background windows analysis succeeded
    log "==> waiting for the windows analysis"
    wait "$WINDOWS_BG_PID" || true
    WINDOWS_BG_PID=""
    [ "$(cat "$WINDOWS_STATUS_FILE" 2>/dev/null)" = 0 ]
}

# ---------------------------------------------------------------- the chain
if [ "$WINDOWS_PENDING" = 1 ]; then
    if [ "$LINUX_FIRST" != 0 ] && [ ! -f "$STATE/linux-finished-$TAG" ]; then
        ( linux_finish ) || log "    linux release still not finished; the windows release carries both platforms"
    fi
else
    step "registering $TAG in download.yaml" ./add_gamever.sh "$TAG"
    step "re-asserting this fork's config decisions" uv run ensure_local_gamedata_symbols.py
    step "seeding relocation preprocessors" uv run ensure_seed_preprocessors.py
    if [ "$PARALLEL_PLATFORMS" != 0 ]; then
        step_resume "preparing $TAG (depot, binaries, baseline)" env CS2VIBE_RUN_PHASES=prepare ./run_linux.sh "$TAG"
        start_windows_analysis
        step_resume "analysing linux" env CS2VIBE_RUN_PHASES="analyse publish" ./run_linux.sh "$TAG"
    else
        step_resume "analysing linux" ./run_linux.sh "$TAG"
    fi
    if [ "$LINUX_FIRST" != 0 ]; then
        log "==> linux first: releasing linux before the windows analysis"
        ( linux_release ) || log "    linux release stopped; the windows release carries both platforms"
    fi
fi
if [ -n "$WINDOWS_BG_PID" ]; then
    wait_windows_analysis || die "analysing windows (after $STEP_RESUMES resume(s))"
    step "publishing the windows analysis" env CS2VIBE_RUN_PHASES=publish ./run_windows.sh "$TAG"
else
    step_resume "analysing windows" ./run_windows.sh "$TAG"
fi
# What this run's agents cost, from opencode's own ledger: billed, and what the same
# tokens cost at the API list price. Kept beside the run's logs, sent nowhere; one file
# per run, since a resumed build starts a new run. Never a gate.
uv run agent_cost.py -since "$STARTED_EPOCH" -json > ".autopilot/agent-cost-$TAG-$STARTED_EPOCH.json" 2>/dev/null || true
log "$(uv run agent_cost.py -since "$STARTED_EPOCH" -top 5 2>/dev/null || echo 'agent cost: unavailable')"
# The work list that makes the next build cheaper: skills paid for again and again.
uv run agent_cost.py -recurring -out .autopilot/needs-preprocessor.txt >/dev/null 2>&1 \
    && log "    recurring agent skills: $(grep -cv '^#' .autopilot/needs-preprocessor.txt) (.autopilot/needs-preprocessor.txt)" || true

# ---------------------------------------------------------------- battery, as a gate
# ABI identity before the pack (CLAUDE.md rule 21): relocation reproduces a wrong
# baseline faithfully, and nothing after this point would notice. --fix rewrites
# an artifact onto the guarded head; a guard whose own pattern no longer matches
# still fails, because that needs a person to update the table.
# Every check below reads bin/$TAG. If a lock already exists, those files must be
# the ones it names - otherwise every verdict is about some other build.
if [ -f "binary_locks/$TAG.json" ]; then
    step "checking bin/ against the binary lock" uv run write_binary_lock.py -gamever "$TAG" -check
fi
step "checking ABI identity" uv run abi_guard.py -gamever "$TAG" --fix
# The general form of the same question: does every relocated function still
# reference the string (or byte pattern) its finder anchors on? A sig that outlived
# its function matches uniquely in another one - JoinTeam.linux sat on the wrong
# function 14182-14188 and crashed MatchZy servers. The run already discards such a
# relocation; this catches one that reached the artifacts any other way.
step "checking each function still holds its anchor" uv run audit_xref_identity.py -gamever "$TAG"
# And every function artifact, anchored or not, against the previous gamever: its
# strings must carry over. DRIFT = the previous strings now sit together in another
# function, so one of the two builds names the wrong one. The run already discards
# such a relocation (CS2VIBE_RELOC_DRIFT_CHECK=0 turns that off).
step "checking each function against the previous gamever (anchor drift)" uv run audit_identity_drift.py -gamever "$TAG"
# And every virtual's slot: between two builds a slot only moves with its
# neighbours, by at most the vtable's change in length, or the same way on both
# platforms. vtidx_FinishMove.windows named the next virtual's slot on 14184 and
# 14186-14188 and every other check passed it, because that slot does hold that
# function. The run already discards such a relocation (CS2VIBE_RELOC_SLOT_CHECK=0).
step "checking each virtual's slot against the previous gamever (slot shift)" uv run audit_vtable_slots.py -gamever "$TAG"
# The same question from the binaries alone: every vtable of both builds, slot
# fingerprints aligned. A record whose index disagrees with a PROVEN slot fails; that
# evidence owes nothing to the record's own signature or to its neighbours' records.
step "checking each virtual's slot against the two builds' vtables (table diff)" uv run audit_vtable_diff.py -gamever "$TAG" -check
# And every function that has a twin (one instruction stream, other operands): the
# signature wildcards the operands, so a record can slide to the twin next door and stay
# unique, head-aligned and string-free. CCSBot_Idle.linux named EscapeFromBomb's setter
# from 14190 to 14201. SWAPPED = a twin still carries exactly the previous operands.
step "checking each twin function is the twin it was (twin swap)" uv run audit_twin_identity.py -gamever "$TAG"
# And what says each function record IS the function it is named after: an anchor
# string, its own name in a string or a registration, a vtable slot, an ABI guard, the
# other platform agreeing, or a written confirmation. A unique signature is placement,
# not identity. A record a plugin ships with none of these stops the build, unless it is
# the debt identity_confirmed.yaml already lists as unproven.
step "checking every shipped function record is identified (identity evidence)" uv run audit_identity_evidence.py -gamever "$TAG" -shipped
# And every artifact against its task's declared fields: a record that names
# another symbol, another class's vtable, or carries fields its task never writes
# resolves cleanly in the binary, so nothing above sees it. 14190 shipped thirteen
# of those from an agent (CBaseEntity_OnTakeDamage.windows filed as
# CBasePlayerPawn_OnTakeDamage). The run already rejects such a hunter or agent
# output; this catches one that arrived any other way.
# A BAD artifact is re-made, not just reported: heal_contract.py removes it and re-runs the
# tasks that declare it (preprocessor -> hunter -> agent, all held to the contract), then
# the audit runs again. Without this a retry re-audited the same file and failed again -
# 14191 at 01:46 and 03:48, over one artifact an agent had written with the class spelled
# <...> and no func_sig. AUTOPILOT_HEAL_CONTRACT=0 turns it off.
log "==> checking each artifact against its task's fields (artifact contract)"
if ! uv run audit_artifact_contract.py -gamever "$TAG"; then
    if [ "${AUTOPILOT_HEAL_CONTRACT:-1}" != "0" ] && [ -n "${OLD_TAG:-}" ]; then
        log "    contract broken - re-making the artifacts it names"
        uv run heal_contract.py -gamever "$TAG" -oldgamever "$OLD_TAG" 2>&1 | while IFS= read -r line; do log "    $line"; done
    fi
    step "checking each artifact against its task's fields (artifact contract)" uv run audit_artifact_contract.py -gamever "$TAG"
fi
step "packing the snapshot" uv run gamesymbol_snapshot.py pack -gamever "$TAG" -snapshot "gamesymbols/$TAG.yaml"
step "checking the snapshot against the config" uv run gamesymbol_snapshot.py check-contract \
    -gamever "$TAG" -snapshot "gamesymbols/$TAG.yaml"

# Every repository's mrc4tt/hl2sdk pointer against the fork's cs2 head. Here it is bumped
# and committed (the build's own push carries it): sdk_abi_check.sh below moves the
# checkout to that head anyway, and without the bump the pointer was left behind and the
# submodule showed as modified until someone noticed. CounterStrikeSharp is only checked -
# a new SDK there needs a build before it is trusted - and a lag is reported to the admin
# channel. Not a gate. AUTOPILOT_HL2SDK=0 turns both off.
if [ "${AUTOPILOT_HL2SDK:-1}" != "0" ] && [ -x ./update_hl2sdk_submodules.sh ]; then
    log "==> bringing hl2sdk_cs2 to the fork's cs2 head"
    ./update_hl2sdk_submodules.sh --no-push "$PWD" 2>&1 | sed 's/^/    /'
    CSS_REPO="${AUTOPILOT_IMPACT_CSS:-/root/CounterStrikeSharp}"
    if [ -d "$CSS_REPO" ]; then
        HL2SDK_OUT="$STATE/hl2sdk-css-$TAG.txt"
        if ! ./update_hl2sdk_submodules.sh --check "$CSS_REPO" > "$HL2SDK_OUT" 2>&1; then
            log "    CounterStrikeSharp's hl2sdk is behind the fork"
            notify "hl2sdk-behind" "$(grep -E 'BEHIND|skip' "$HL2SDK_OUT")

to bump it (then build CounterStrikeSharp before a release):
./update_hl2sdk_submodules.sh $CSS_REPO"
        fi
    fi
fi

# The hl2sdk fork's headers against this build's vtables. Not a gate: gamedata does not
# depend on the SDK, but a plugin built against a header with a moved slot calls the
# wrong function (1.41.9.2: IVEngineServer2::GetClientSteamID returned the app id). A
# new mismatch is reported so the header is fixed in mrc4tt/hl2sdk the same day, and
# sdk_abi_fix.sh is queued for the end of the run (finish_build) to open the pull request
# with the fix. AUTOPILOT_SDK_ABI=0 turns the check off, AUTOPILOT_SDK_ABI_FIX=0 the fix.
if [ "${AUTOPILOT_SDK_ABI:-1}" != "0" ]; then
    SDK_ABI_OUT="$STATE/sdk-abi-$TAG.txt"
    log "==> checking the hl2sdk fork's headers against the binaries"
    ./sdk_abi_check.sh "$TAG" > "$SDK_ABI_OUT" 2>&1
    case $? in
        0) log "    $(head -1 "$SDK_ABI_OUT")" ;;
        1) log "    $(head -1 "$SDK_ABI_OUT")"
           notify "sdk-abi" "$(cut -c1-200 "$SDK_ABI_OUT" | head -16)"
           if [ "${AUTOPILOT_SDK_ABI_FIX:-1}" != "0" ] && [ -x ./sdk_abi_fix.sh ]; then
               : > "$STATE/sdk-abi-fix-wanted-$TAG"
           fi ;;
        *) log "    sdk abi check could not run: $(head -1 "$SDK_ABI_OUT")" ;;
    esac
fi

# What sdk_abi_check.sh cannot see: constants and interface versions this build has that the
# fork's headers lack, and upstream SDK commits not in the fork (14202's "binary_z3" KV3
# encoding passed the vtable check). Not a gate; each finding reaches the channel once.
# AUTOPILOT_SDK_NEWS=0 turns it off.
if [ "${AUTOPILOT_SDK_NEWS:-1}" != "0" ]; then
    SDK_NEWS_OUT="$STATE/sdk-news-$TAG.txt"
    log "==> looking for what this build has that the hl2sdk fork lacks"
    python3 sdk_news_check.py "$TAG" -notify > "$SDK_NEWS_OUT" 2>&1
    news_rc=$?
    log "    $(head -1 "$SDK_NEWS_OUT")"
    # The pull request with what can be added mechanically; never merged from here.
    if [ "$news_rc" = 1 ] && [ "$DRY" != 1 ] && [ "${AUTOPILOT_SDK_NEWS_FIX:-1}" != "0" ] && [ -x ./sdk_news_fix.sh ]; then
        ./sdk_news_fix.sh "$TAG" 2>&1 | while IFS= read -r line; do log "    $line"; done
    fi
fi

# Follow the plugins' own gamedata files before generating: a plugin that added, renamed or
# dropped a key since the template was taken gets it from this build on, and a value its
# author changed is compared with ours (it found bot-hider's m_UserIDString/m_bIsHLTV
# misreads). Keys we have no record for ship the author's value and are reported as
# "upstream" by the verify gate below. Never a failure: a plugin repo that is down just
# leaves the template as it was.
SYNC_OUT="$STATE/templates-$TAG.txt"
log "==> following the plugins' gamedata files"
uv run sync_plugin_templates.py -gamever "$TAG" -apply > "$SYNC_OUT" 2>&1
case $? in
    0) TEMPLATES_LINE="plugin templates: in step" ;;
    1) TEMPLATES_LINE="PLUGIN TEMPLATES: $(grep -cE '^  [+-] ' "$SYNC_OUT") key(s) added/removed, $(grep -c '^  ! ' "$SYNC_OUT") value(s) where the plugin author disagrees:
$(grep -E '^\[|^  [+!-] ' "$SYNC_OUT" | cut -c1-200 | head -14)" ;;
    *) TEMPLATES_LINE="plugin templates: $(tail -1 "$SYNC_OUT")" ;;
esac
log "    $(printf '%s' "$TEMPLATES_LINE" | head -1)"

GEN_LOG="$STATE/gamedata-$TAG.log"
log "==> generating gamedata"
if ! uv run update_gamedata.py -gamever "$TAG" -snapshot "gamesymbols/$TAG.yaml" \
        -outputdir "gamedata/$TAG" > "$GEN_LOG" 2>&1; then
    tail -20 "$GEN_LOG"
    die "gamedata generation"
fi
WARNINGS=$(grep -oP 'Unique warning diagnostics:\s*\K\d+' "$GEN_LOG" | tail -1 || echo 0)
[ "${WARNINGS:-0}" = "0" ] || { tail -20 "$GEN_LOG"; die "gamedata generation reported $WARNINGS warning diagnostics"; }
log "    $(grep -oP 'Total: \K.*' "$GEN_LOG" | tail -1)"

step "validating every artifact against the binaries" uv run validate_artifacts.py -gamever "$TAG"
step "auditing for batch contamination" uv run audit_duplicate_va.py -gamever "$TAG"

# The artifacts being sound is not the same claim as the SHIPPED files being
# sound: a generator can leave a key at a frozen template value, and
# validate_artifacts never looks at a plugin file. Checking only
# CounterStrikeSharp is how CS2Fixes went four gamevers unverified. Every
# shipped file, every entry re-scanned against the binaries, and "unhealthy"
# must be zero - this is the gate that answers "are the offsets and signatures
# actually intact".
log "==> verifying every shipped plugin file"
# Only what this fork still generates. The directories of the five disabled
# plugins survive from older builds, and their data is stale on purpose - the
# first run of this check died on cs2kz's own 4 unhealthy entries, which would
# have blocked every future build for data nobody here ships. MODULE_ENABLED is
# the same source of truth the published site uses.
DISABLED=$(uv run python -c "import publish_site_data as P; print(' '.join(sorted(P.disabled_plugins())))" 2>/dev/null || echo "")
[ -n "$DISABLED" ] && log "    skipping disabled generators: $DISABLED"
VERIFY_LOG="$STATE/verify-$TAG.log"
: > "$VERIFY_LOG"
UNHEALTHY_TOTAL=0
VERIFIED_FILES=0
while IFS= read -r plugin_file; do
    [ -n "$plugin_file" ] || continue
    plugin_dir=${plugin_file#gamedata/$TAG/}
    plugin_dir=${plugin_dir%%/*}
    case " $DISABLED " in *" $plugin_dir "*) continue ;; esac
    # -require-verified: every shipped value must be re-read from the binary by a method
    # of its own (signature, vtable, call site, instruction, schema...), not merely equal
    # what this pipeline produced - "match" alone is circular.
    if ! uv run verify_plugin_gamedata.py -gamever "$TAG" -gamedata "$plugin_file" -require-verified >> "$VERIFY_LOG" 2>&1; then
        tail -20 "$VERIFY_LOG"
        die "verify_plugin_gamedata failed on $plugin_file"
    fi
    VERIFIED_FILES=$((VERIFIED_FILES + 1))
    bad=$(grep -oP '^unhealthy:\s*\K\d+' "$VERIFY_LOG" | tail -1 || echo 0)
    if [ "${bad:-0}" != "0" ]; then
        log "    ${plugin_file}: $bad unhealthy entr(ies)"
        UNHEALTHY_TOTAL=$((UNHEALTHY_TOTAL + bad))
    fi
done <<EOF
$(find "gamedata/$TAG" -type f \( -name '*.json' -o -name '*.jsonc' -o -name '*.txt' \) ! -name '*.metadata.json' | sort)
EOF
if [ "$UNHEALTHY_TOTAL" != "0" ] && [ "${AUTOPILOT_AUTO_REPAIR:-1}" != "0" ]; then
    # Most contradicted values are a record read from the wrong instruction of a right
    # signature. auto_repair.py rebuilds such an artifact from the binary when an
    # independent signal (the other platform, an identified function) backs the repair,
    # then packs, generates and verifies again. AUTOPILOT_AUTO_REPAIR=0 turns it off.
    REPAIR_LOG="$STATE/repair-$TAG.log"
    log "    $UNHEALTHY_TOTAL unhealthy - trying auto-repair (log: $REPAIR_LOG)"
    if uv run auto_repair.py -gamever "$TAG" -apply > "$REPAIR_LOG" 2>&1; then
        log "    auto-repair: $(grep -c '^\[repair\]' "$REPAIR_LOG") value(s) repaired, every entry verifies now"
        grep '^\[repair\]' "$REPAIR_LOG" | sed 's/^/      /' | while IFS= read -r line; do log "$line"; done
        UNHEALTHY_TOTAL=0
    else
        tail -20 "$REPAIR_LOG"
    fi
fi
if [ "$UNHEALTHY_TOTAL" != "0" ]; then
    die "$UNHEALTHY_TOTAL shipped gamedata entr(ies) do not hold against the binaries"
fi
log "    $VERIFIED_FILES shipped file(s) checked, every entry holds and is verified on both platforms"

# A second opinion on the signatures the gate above just passed: gdc (tools/gdc) scans
# the same files with its own ELF/PE reader and scanner, and gdc_compare.py reports
# where it and verify_plugin_gamedata disagree. Warn-only; AUTOPILOT_GDC=0 turns it off.
if [ "${AUTOPILOT_GDC:-1}" != "0" ]; then
    GDC_OUT="$STATE/gdc-$TAG.txt"
    log "==> second-opinion signature scan (gdc)"
    AUTOPILOT_STATE="$STATE" ./gdc_check.sh "$TAG" > "$GDC_OUT" 2>&1
    case $? in
        0) log "    $(head -1 "$GDC_OUT")" ;;
        1) log "    $(head -1 "$GDC_OUT")"
           notify "gdc" "$(cut -c1-200 "$GDC_OUT" | head -16)" ;;
        *) log "    gdc check could not run: $(head -1 "$GDC_OUT")" ;;
    esac
fi

# The same SDK and CounterStrikeSharp gamedata inside a running Linux server: CS2SDKTest
# calls the interfaces and the gamedata's functions, slots and offsets under a fault
# guard. Not a gate yet: a regression against runtime/cs2sdktest/baseline.txt is
# reported. Needs the slim server setup runtime_smoke.sh describes; AUTOPILOT_RUNTIME=0
# turns it off.
if [ "${AUTOPILOT_RUNTIME:-1}" != "0" ]; then
    RUNTIME_OUT="$STATE/runtime-$TAG.txt"
    log "==> running CS2SDKTest in a live server"
    ./runtime_smoke.sh "$TAG" > "$RUNTIME_OUT" 2>&1
    case $? in
        0) log "    $(grep '^compare: .*completed' "$RUNTIME_OUT")" ;;
        1) log "    runtime regressions: $(grep -c '^REGRESSION' "$RUNTIME_OUT")"
           notify "runtime" "$(grep -E '^compare: .*completed|^REGRESSION' "$RUNTIME_OUT" | cut -c1-200 | head -16)" ;;
        *) log "    runtime smoke could not run: $(tail -1 "$RUNTIME_OUT")" ;;
    esac
fi

uv run detect_aliases.py -gamever "$TAG" -platform linux || true
uv run detect_aliases.py -gamever "$TAG" -platform windows || true
uv run missing_report.py -gamever "$TAG" -all > "$STATE/missing-$TAG.txt" 2>&1 || true

# The site's history and diagnostics panels read committed datasets rather than
# recomputing in the browser, so they are refreshed here while the binaries are
# still on disk. -skip-validator is not passed: the validator section is the
# evidence that this build was checked.
step "publishing the site datasets" uv run publish_site_data.py -gamever "$TAG"

# Bind the build to its manifests and binary hashes. Nothing else writes these per
# build, and without one anything that maps a build through binary_locks/ (the
# cs2-signatures tracker's reference lookup) silently skips it - locks stopped at
# 14181 that way. -force: a re-run of the same tag rewrites identical content.
if [ -f "binary_locks/$TAG.json" ]; then
    # A re-run must analyse the SAME files: overwriting the lock here is how a
    # bin/ holding another build's binaries would go unnoticed (bin/14171 held
    # 14170's, bin/14167 and bin/14168 files no manifest matched).
    step "checking the binary lock" uv run write_binary_lock.py -gamever "$TAG" -check
else
    step "writing the binary lock" uv run write_binary_lock.py -gamever "$TAG"
fi

# Schema impact: which schema fields CounterStrikeSharp and the plugins actually use
# were removed or renamed by this build. Gamedata says nothing about that - a plugin
# can break on a renamed m_ field with every signature healthy. Informational, never a
# gate: schema is resolved by name at runtime, so a break is a plugin fix, not a
# reason to hold gamedata back. The summary line goes into the final notification.
IMPACT_OUT="$STATE/impact-$TAG.txt"
IMPACT_LINE=""
if [ -n "${OLD_TAG:-}" ]; then
    log "==> schema impact $OLD_TAG -> $TAG"
    impact_args=(-old "$OLD_TAG" -new "$TAG")
    [ -n "${AUTOPILOT_IMPACT_CSS:-}" ] && impact_args+=(-css "$AUTOPILOT_IMPACT_CSS")
    IFS=':' read -r -a impact_dirs <<< "${AUTOPILOT_IMPACT_PLUGINS:-}"
    for dir in "${impact_dirs[@]}"; do
        [ -n "$dir" ] && [ -d "$dir" ] && impact_args+=(-plugins "$dir")
    done
    uv run schema_dump.py impact "${impact_args[@]}" > "$IMPACT_OUT" 2>&1
    case $? in
        0) IMPACT_LINE="schema: $(grep -m1 '^summary:' "$IMPACT_OUT" | sed 's/^summary: //')" ;;
        1) IMPACT_LINE="SCHEMA BREAK: $(grep -m1 '^summary:' "$IMPACT_OUT" | sed 's/^summary: //') (see $IMPACT_OUT)" ;;
        *) IMPACT_LINE="schema impact skipped: $(tail -1 "$IMPACT_OUT")" ;;
    esac
    log "    $IMPACT_LINE"
fi

# Source2 dump: every convar and command (flags, default, range, help), the interfaces,
# logging channels and networked classes of this build, read by DumpSource2 from the Linux
# binaries (source2_dump.py, tools/build_dumpsource2.sh), stored in source2dumps/<VER>/ and
# compared with the previous dump. A renamed or removed convar breaks server configs and
# plugins that set it, which no gamedata check sees. Informational and never fatal: a
# missing tool or a failed download only says so in the notification.
SOURCE2_OUT="$STATE/source2-$TAG.txt"
SOURCE2_LINE=""
if [ "$DRY" != 1 ] && [ "${AUTOPILOT_SOURCE2:-1}" != "0" ]; then
    log "==> source2 dump (convars, commands, networked classes)"
    uv run source2_dump.py run -gamever "$TAG" > "$SOURCE2_OUT" 2>&1 || true
    SOURCE2_LINE=$(source2_line "$SOURCE2_OUT")
    log "    $(printf '%s' "$SOURCE2_LINE" | head -1)"
fi

# Argument fingerprints: did a shipped function's parameters change? Every check above
# proves an address names the right function; none sees Valve add or drop a parameter,
# after which the plugin calls it the old way and the server crashes. Informational like
# the schema impact - the fix is in plugin code - but it is in the final notification.
ARGS_OUT="$STATE/args-$TAG.txt"
ARGS_LINE=""
if [ -n "${OLD_TAG:-}" ]; then
    log "==> argument fingerprints $OLD_TAG -> $TAG"
    uv run audit_arg_fingerprint.py -gamever "$TAG" -prev "$OLD_TAG" > "$ARGS_OUT" 2>&1
    case $? in
        0) ARGS_LINE="arguments: $(tail -1 "$ARGS_OUT" | sed 's/^audit_arg_fingerprint [^:]*: //')" ;;
        1) ARGS_LINE="ARGUMENTS CHANGED: $(grep -c '^ARGS CHANGED' "$ARGS_OUT") shipped function(s), check the plugins that call them:
$(grep '^ARGS CHANGED' "$ARGS_OUT" | sed 's/^ARGS CHANGED /  /' | head -10)" ;;
        *) ARGS_LINE="argument fingerprints skipped: $(tail -1 "$ARGS_OUT")" ;;
    esac
    log "    $(printf '%s' "$ARGS_LINE" | head -1)"
fi
# The plugins' own declarations against this build: a function that reads more
# arguments than a plugin passes reads garbage. Informational, in the notification.
DECL_OUT="$STATE/declarations-$TAG.txt"
uv run audit_plugin_declarations.py -gamever "$TAG" > "$DECL_OUT" 2>&1
case $? in
    0) DECL_LINE="plugin calls: $(tail -1 "$DECL_OUT" | sed 's/^audit_plugin_declarations [^:]*: //')" ;;
    1) DECL_LINE="PLUGIN CALLS SHORT: $(grep -c '^SHORT' "$DECL_OUT") declaration(s) pass fewer arguments than the function reads:
$(grep '^SHORT' "$DECL_OUT" | sed 's/^SHORT /  /' | head -10)" ;;
    *) DECL_LINE="plugin declarations skipped: $(tail -1 "$DECL_OUT")" ;;
esac
log "    $(printf '%s' "$DECL_LINE" | head -1)"
ARGS_LINE="${ARGS_LINE:+$ARGS_LINE
}$DECL_LINE"
# Shape drift: a shipped function whose named callees, strings or constants mostly did not
# survive from the previous build - same place, same arguments, different meaning.
# Informational, in the notification like the two lines above.
if [ -n "${OLD_TAG:-}" ]; then
    SHAPE_OUT="$STATE/shape-$TAG.txt"
    uv run audit_shape_drift.py -gamever "$TAG" -prev "$OLD_TAG" -v > "$SHAPE_OUT" 2>&1
    case $? in
        0) SHAPE_LINE="shape: $(tail -1 "$SHAPE_OUT" | sed 's/^audit_shape_drift [^:]*: //')" ;;
        1) SHAPE_LINE="SHAPE CHANGED: $(grep -c '^SHAPE CHANGED' "$SHAPE_OUT") shipped function(s) now do something else:
$(grep '^SHAPE CHANGED' "$SHAPE_OUT" | sed 's/^SHAPE CHANGED /  /' | head -10)" ;;
        *) SHAPE_LINE="shape drift skipped: $(tail -1 "$SHAPE_OUT")" ;;
    esac
    log "    $(printf '%s' "$SHAPE_LINE" | head -1)"
    ARGS_LINE="$ARGS_LINE
$SHAPE_LINE"
fi

# ---------------------------------------------------------------- record it
log "==> committing"
git add -A -- "configs/$TAG.yaml" "bin_artifacts/$TAG" "gamesymbols/$TAG.yaml" "gamedata/$TAG" \
    "source2dumps/$TAG" gamedata/history.json "diagnostics/$TAG.json" gamedata-generators/*/gamedata \
    "binary_locks/$TAG.json" download.yaml ida_preprocessor_scripts .claude/skills 2>/dev/null || true
if git diff --cached --quiet; then
    log "    nothing to commit"
else
    git commit -q -m "feat($TAG): analysed by autopilot

Verification battery green: 0 gamedata warnings, 0 validator errors, no
duplicate-VA clusters." || die "commit"
    # publishedAt is the date of the first commit that added gamedata/<build>/,
    # which did not exist when the datasets were built above - so the newest
    # build always went out as null and -check failed until the NEXT build's run
    # repaired it. Now that the commit exists, re-derive the history only.
    if uv run publish_site_data.py -history-only >/dev/null \
            && ! git diff --quiet -- gamedata/history.json; then
        git commit -q -m "chore($TAG): record publish date in site history" \
            -- gamedata/history.json || die "commit"
    fi
    uv run publish_site_data.py -check || die "site datasets stale after commit"
    sync_push || die "push"
    log "    committed and pushed"
    dispatch_pages
fi

finish_build
