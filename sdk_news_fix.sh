#!/usr/bin/env bash
#
# sdk_news_fix.sh - open a pull request on mrc4tt/hl2sdk with what sdk_news_check.py found
# that can be added without a person: no agent, only two mechanical steps.
#
#   upstream  each alliedmodders/s2sdk commit the fork lacks is cherry-picked unchanged. A
#             commit that conflicts (the fork has its own version of those lines) or that
#             touches lib/, CI or scripts is left out and reported: that one is a person's
#             decision.
#   kv3       a KV3 id the build has and the header still lacks after the picks gets its
#             line in public/tier0/keyvalues3.h, with the name and id read from the binaries.
#
# Interface version changes are never fixed here: a bumped version means rechecking the
# whole vtable (sdk_abi_check.sh / sdk_abi_fix.sh).
#
# Works in a throwaway worktree of the fork (~/hl2sdk itself is not touched) and checks the
# result before anything leaves the machine:
#
#   1. sdk_abi_check.sh after each pick and on the final commit: nothing new (a pick that
#      breaks it is dropped and reported)
#   2. ./local-ci.sh linux and ./local-ci.sh windows build
#
# Then the branch fix/news-<gamever>-<time> is pushed and a pull request opened against the
# fork's cs2 branch. It is NEVER merged here: a person merges it, and the server's timers
# (cs2-deps-bump, cs2-plugin-rebuild) follow the new cs2 tip. Nothing is ever sent to
# alliedmodders/s2sdk; it is only fetched.
#
# A finding is tried once: its key goes to $STATE/sdk-news-fix-handled.txt whether it ended
# in a pull request or was left out, so a closed pull request is not opened again and a
# conflicting commit is not retried every hour. Delete the line to try it again.
#
# Usage:
#   ./sdk_news_fix.sh                  newest build under $BINARIES
#   ./sdk_news_fix.sh 14202
#   ./sdk_news_fix.sh 14202 --dry-run  everything but the push and the pull request
#   ./sdk_news_fix.sh --no-upstream    skip the cherry-picks (kv3 only)
#   SDK_BASE=<commit> ./sdk_news_fix.sh  start from that fork commit instead of the cs2 head
#
# Environment: SDK_REPO (~/hl2sdk), SDK_FIX_STATE (.autopilot), BINARIES (/srv/cs2-binaries).
#
# Exit: 0 pull request opened (or one is already open, or nothing to add), 1 the result was
# rejected by a check, 2 no usable setup.

set -uo pipefail
cd "$(dirname "$0")"
REPO=$PWD

GAMEVER=""
DRY_RUN=0
UPSTREAM=1
for arg in "$@"; do
    case "$arg" in
        --dry-run) DRY_RUN=1 ;;
        --no-upstream) UPSTREAM=0 ;;
        -h|--help) sed -n '3,42p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        -*) echo "unknown option $arg" >&2; exit 2 ;;
        *) GAMEVER="$arg" ;;
    esac
done

SDK_REPO="${SDK_REPO:-$HOME/hl2sdk}"
SDK_SLUG="mrc4tt/hl2sdk"
SDK_BRANCH="cs2"
STATE="${SDK_FIX_STATE:-$REPO/.autopilot}"
BINARIES="${BINARIES:-/srv/cs2-binaries}"
[ -n "$GAMEVER" ] || GAMEVER=$(ls "$BINARIES" 2> /dev/null | grep -E '^[0-9]+$' | sort -n | tail -1)
BRANCH="fix/news-$GAMEVER-$(date +%m%d%H%M)"
WORKTREE="$STATE/hl2sdk-news-$GAMEVER"
LOG="$STATE/sdk-news-fix-$GAMEVER"
HANDLED="$STATE/sdk-news-fix-handled.txt"
KV3_HEADER="public/tier0/keyvalues3.h"
# What a pick may not touch: binaries maintainers update by hand, CI and tooling.
FORBIDDEN='^(lib/|\.github/|devtools/|thirdparty/|[^/]*\.(sh|py|json)$)'

say() { printf '%s\n' "$*"; }
fail() { say "sdk news fix $GAMEVER: $*" >&2; exit 2; }
notify() { [ "$DRY_RUN" = 1 ] || { [ -x ./autopilot_notify.sh ] && ./autopilot_notify.sh "$1" "$GAMEVER" "$2"; } || true; }
reject() {
    say "sdk news fix $GAMEVER: REJECTED - $*"
    notify "sdk-news-fix-rejected" "$*
worktree: $WORKTREE (branch $BRANCH, not pushed)
logs: $LOG-*.log"
    exit 1
}
is_handled() { [ -f "$HANDLED" ] && grep -qxF "$1" "$HANDLED"; }
findings() {  # findings <json file> <section> - "key<TAB>text" of its open findings
    python3 -c '
import json, sys
for finding in json.load(open(sys.argv[1]))["sections"].get(sys.argv[2], []):
    if finding["open"]:
        print(finding["key"], finding["text"], sep="\t")' "$1" "$2"
}

command -v gh > /dev/null || fail "no gh on PATH"
[ -d "$SDK_REPO/.git" ] || fail "no hl2sdk fork checkout at $SDK_REPO"
[ -n "$GAMEVER" ] && [ -d "$BINARIES/$GAMEVER" ] || fail "no binaries in $BINARIES/$GAMEVER"
mkdir -p "$STATE"
exec 8> "$STATE/sdk-news-fix.lock"
flock -n 8 || { say "sdk news fix $GAMEVER: another run is in progress"; exit 0; }

# One at a time: an open pull request means a person has it now
if [ "$DRY_RUN" = 0 ]; then
    existing=$(gh pr list --repo "$SDK_SLUG" --state open --json url,headRefName \
        --jq '[.[] | select(.headRefName | startswith("fix/news-"))][0].url // empty' 2> /dev/null)
    if [ -n "$existing" ]; then
        say "sdk news fix $GAMEVER: already open, $existing"
        exit 0
    fi
fi

git -C "$SDK_REPO" fetch -q origin "$SDK_BRANCH" || fail "could not fetch $SDK_SLUG $SDK_BRANCH"
BASE=$(git -C "$SDK_REPO" rev-parse --verify -q "${SDK_BASE:-origin/$SDK_BRANCH}^{commit}") \
    || fail "no commit ${SDK_BASE:-origin/$SDK_BRANCH} in $SDK_REPO"

git -C "$SDK_REPO" worktree remove --force "$WORKTREE" 2> /dev/null
rm -rf "$WORKTREE"
git -C "$SDK_REPO" worktree prune
# Branches earlier runs left behind (a rejected or dry run keeps none on the remote)
git -C "$SDK_REPO" for-each-ref --format='%(refname:short)' "refs/heads/fix/news-$GAMEVER-*" \
    | while read -r stale; do git -C "$SDK_REPO" branch -q -D "$stale" 2> /dev/null; done
git -C "$SDK_REPO" worktree add -q -b "$BRANCH" "$WORKTREE" "$BASE" || fail "could not create the worktree $WORKTREE"
cleanup() { git -C "$SDK_REPO" worktree remove --force "$WORKTREE" 2> /dev/null; git -C "$SDK_REPO" branch -q -D "$BRANCH" 2> /dev/null; }

news() {  # news <output json> - the check on the worktree as it stands
    python3 sdk_news_check.py "$GAMEVER" -sdk "$WORKTREE" -bins "$BINARIES" -json > "$1" 2> "$1.err"
    [ $? -le 1 ] && [ -s "$1" ] || fail "sdk_news_check.py could not run: $(head -1 "$1.err")"
}

# The submodule is what sdk_abi_check.sh compiles; it is moved to the commit under test
# and put back where it was on the way out
SUBMODULE_WAS=$(git -C hl2sdk_cs2 rev-parse HEAD) || fail "no hl2sdk_cs2 submodule"
restore_submodule() { git -C hl2sdk_cs2 checkout -q "$SUBMODULE_WAS" 2> /dev/null || true; }
trap restore_submodule EXIT
abi_check() {  # abi_check <output file> - the worktree's HEAD against the binaries
    local head rc
    head=$(git -C "$WORKTREE" rev-parse HEAD)
    git -C hl2sdk_cs2 fetch -q "$SDK_REPO" "$head" || return 2
    SDK_REF="$head" ./sdk_abi_check.sh "$GAMEVER" > "$1" 2>&1
    rc=$?
    restore_submodule
    return $rc
}

say "sdk news fix $GAMEVER: checking hl2sdk $(git -C "$SDK_REPO" log -1 --format='%h %s' "$BASE")"
news "$LOG-before.json"
ADDED=()    # keys that ended in a commit
SKIPPED=()  # "key<TAB>reason" left for a person

# 1. upstream commits, oldest first, unchanged
if [ "$UPSTREAM" = 1 ]; then
    while IFS=$'\t' read -r key text; do
        [ -n "$key" ] || continue
        is_handled "$key" && continue
        commit=${key#upstream:}
        subject=$(git -C "$WORKTREE" log -1 --format=%s "$commit" 2> /dev/null) || { SKIPPED+=("$key"$'\t'"$commit is not in the object store"); continue; }
        outside=$(git -C "$WORKTREE" show --format= --name-only "$commit" | grep -E "$FORBIDDEN")
        if [ -n "$outside" ]; then
            SKIPPED+=("$key"$'\t'"$commit $subject: touches $(echo "$outside" | paste -sd' ' | cut -c1-120)")
            continue
        fi
        if git -C "$WORKTREE" cherry-pick "$commit" > "$LOG-pick-$commit.log" 2>&1; then
            # A pick can apply cleanly next to the fork's own version of the same change
            # (64de8f61 added GameResetStringTables beside the fork's unk_101: one slot too
            # many), so each one is held against the binaries by itself.
            if abi_check "$LOG-abi-$commit.log"; then
                ADDED+=("$key")
                say "sdk news fix $GAMEVER: picked $commit $subject"
            else
                git -C "$WORKTREE" reset -q --hard HEAD~1
                SKIPPED+=("$key"$'\t'"$commit $subject: applies, but the headers then mismatch the binaries ($(head -1 "$LOG-abi-$commit.log" | sed 's/.*: //'))")
                say "sdk news fix $GAMEVER: left out $commit $subject (abi)"
            fi
        else
            conflicts=$(git -C "$WORKTREE" diff --name-only --diff-filter=U | paste -sd' ')
            git -C "$WORKTREE" cherry-pick --abort 2> /dev/null || git -C "$WORKTREE" reset -q --hard
            SKIPPED+=("$key"$'\t'"$commit $subject: conflicts with the fork's own version in ${conflicts:-its files}")
            say "sdk news fix $GAMEVER: left out $commit $subject (conflict)"
        fi
    done < <(findings "$LOG-before.json" upstream)
fi

# 2. KV3 ids the header still lacks: one line each, after the last one of its kind
news "$LOG-picked.json"
while IFS=$'\t' read -r key text; do
    [ -n "$key" ] || continue
    is_handled "$key" && continue
    case "$key" in kv3:*) ;; *) continue ;; esac   # kv3-gone needs a person
    result=$(python3 - "$WORKTREE/$KV3_HEADER" "$text" <<'PY'
import re, sys
path, text = sys.argv[1:3]
match = re.search(r'KV3 (encoding|format) "([a-z0-9_]+)"( \(id changed\))? = (\{ "[a-z0-9_]+", 0x[0-9A-F]{16}ull, 0x[0-9A-F]{16}ull \})( - windows only)?', text)
if not match or match.group(3) or match.group(5):
    sys.exit("an id that changed or is on one platform only is not added mechanically")
kind, name, _, value, _ = match.groups()
prefix = "g_KV3Encoding_" if kind == "encoding" else "g_KV3Format_"
# The header's own style: BinaryLZ4, BinaryZSTD, BinaryBC, BinaryAuto.
parts = name.split("_")
symbol = prefix + parts[0].capitalize() + "".join(p.upper() if len(p) <= 4 and p != "auto" else p.capitalize() for p in parts[1:])
raw = open(path, "rb").read()
newline = b"\r\n" if b"\r\n" in raw else b"\n"
lines = raw.split(newline)
last = max((i for i, line in enumerate(lines) if re.match(rb"const KV3ID_t " + prefix.encode() + rb"\w+\s*=", line)), default=None)
if last is None or symbol.encode() in raw:
    sys.exit(f"no place for {symbol} in the header")
separator = re.match(rb"const KV3ID_t \w+(\s*)=", lines[last]).group(1)
lines.insert(last + 1, b"const KV3ID_t " + symbol.encode() + separator + b"= " + value.encode() + b";")
open(path, "wb").write(newline.join(lines))
print(f"Add {name} kv3 {kind}")
PY
    )
    if [ $? -ne 0 ] || [ -z "$result" ]; then
        git -C "$WORKTREE" checkout -q -- "$KV3_HEADER"
        SKIPPED+=("$key"$'\t'"$text: not added")
        continue
    fi
    git -C "$WORKTREE" commit -q -m "$result" -- "$KV3_HEADER" || { SKIPPED+=("$key"$'\t'"$text: commit failed"); continue; }
    ADDED+=("$key")
    say "sdk news fix $GAMEVER: $result"
done < <(findings "$LOG-picked.json" kv3)

record() {  # the keys tried in this run, so none is tried twice
    [ "$DRY_RUN" = 1 ] && return
    { printf '%s\n' "${ADDED[@]}"; printf '%s\n' "${SKIPPED[@]}" | cut -f1; } | awk 'NF' >> "$HANDLED"
}
SKIPPED_TEXT=$(printf '%s\n' "${SKIPPED[@]}" | cut -f2- | awk 'NF { print "- " $0 }')

if [ ${#ADDED[@]} -eq 0 ]; then
    cleanup
    if [ ${#SKIPPED[@]} -gt 0 ]; then
        say "sdk news fix $GAMEVER: nothing could be added mechanically:"
        say "$SKIPPED_TEXT"
        [ "$DRY_RUN" = 1 ] || notify "sdk-news-fix-skipped" "left for a person (not tried again):
$SKIPPED_TEXT"
    else
        say "sdk news fix $GAMEVER: nothing to add"
    fi
    record
    exit 0
fi

# 3. the result against the binaries and both compilers
abi_check "$LOG-abi.log"
case $? in
    0) say "sdk news fix $GAMEVER: abi ok ($(head -1 "$LOG-abi.log"))" ;;
    1) reject "the new commits mismatch the binaries:
$(head -12 "$LOG-abi.log" | cut -c1-200)" ;;
    *) reject "the new commits do not compile in the ABI tests:
$(head -12 "$LOG-abi.log" | cut -c1-200)" ;;
esac

for platform in linux windows; do
    (cd "$WORKTREE" && ./local-ci.sh "$platform") > "$LOG-ci-$platform.log" 2>&1 \
        || reject "./local-ci.sh $platform fails, see $LOG-ci-$platform.log
$(grep -E 'error' "$LOG-ci-$platform.log" | head -8 | cut -c1-240)"
    say "sdk news fix $GAMEVER: local-ci $platform ok"
done

news "$LOG-after.json"
COMMITS=$(git -C "$WORKTREE" log --reverse --format='- %h %s (%an)' "$BASE..HEAD")
BODY="What \`sdk_news_check.py\` found for CS2 build $GAMEVER that the fork lacked, added by \`sdk_news_fix.sh\`. Not reviewed by a person yet and not merged automatically.

$COMMITS

Checked on this branch: \`sdk_abi_check.sh $GAMEVER\` reports nothing new, \`./local-ci.sh linux\` and \`./local-ci.sh windows\` build. Cherry-picked commits are upstream's, unchanged; names in them are not verified against CS2's binaries by the script."
[ -z "$SKIPPED_TEXT" ] || BODY="$BODY

Left out, for a person:
$SKIPPED_TEXT"

if [ "$DRY_RUN" = 1 ]; then
    say "sdk news fix $GAMEVER: dry run - not pushed. Commits:"
    say "$COMMITS"
    [ -z "$SKIPPED_TEXT" ] || { say "left out:"; say "$SKIPPED_TEXT"; }
    cleanup
    exit 0
fi

git -C "$WORKTREE" push -q origin "$BRANCH" || reject "could not push $BRANCH to $SDK_SLUG"
COUNT=$(git -C "$WORKTREE" rev-list --count "$BASE..HEAD")
TITLE=$(git -C "$WORKTREE" log -1 --format=%s)
[ "$COUNT" = 1 ] || TITLE="cs2: Add what build $GAMEVER and upstream have ($COUNT commits)"
URL=$(gh pr create --repo "$SDK_SLUG" --base "$SDK_BRANCH" --head "$BRANCH" --title "$TITLE" --body "$BODY") \
    || reject "pushed $BRANCH but could not open the pull request on $SDK_SLUG"
record
git -C "$SDK_REPO" worktree remove --force "$WORKTREE" 2> /dev/null
say "sdk news fix $GAMEVER: $URL"
notify "sdk-news-fix" "pull request, waiting for you to merge: $URL
$COMMITS${SKIPPED_TEXT:+

left for a person:
$SKIPPED_TEXT}"
exit 0
