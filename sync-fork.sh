#!/usr/bin/env bash
# Sync the jedilord/openalgo fork from marketcalls/openalgo.
#
# Branch model:
#   main        - pristine mirror of upstream/main. Never carries private commits.
#   local/*     - private branches. Never merged or pushed upstream.
#
# Conflict policy: on overlap, the fork's version wins (-X ours), so private
# changes are always maintained. Every overlapped file is reported so the
# dropped upstream side can be reviewed.
#
# Usage: ./sync-fork.sh
set -euo pipefail

if ! git diff --quiet || ! git diff --cached --quiet; then
    echo "Working tree is dirty. Commit or stash your changes first." >&2
    exit 1
fi

echo "[1/5] Fetching upstream (marketcalls) and origin (jedilord fork)..."
git fetch upstream --prune
git fetch origin --prune

echo "[2/5] Fast-forwarding main to upstream/main..."
git switch main
git merge --ff-only upstream/main

echo "[3/5] Pushing mirror main to origin..."
git push origin main

echo "[4/5] Merging main into local/main (fork keeps its own changes on overlap)..."
git switch local/main
MERGE_OUT=$(git merge -X ours --no-edit main 2>&1) || {
    echo "$MERGE_OUT" >&2
    echo "Merge failed unexpectedly. Inspect with: git status" >&2
    exit 1
}
OVERLAP=$(printf '%s\n' "$MERGE_OUT" | grep '^Auto-merging' | awk '{print $2}') || true
if [ -n "$OVERLAP" ]; then
    echo
    echo "NOTE: upstream changes overlapped your fork edits in these files."
    echo "Your fork's version was kept. Review these before deploying:"
    printf '  - %s\n' $OVERLAP
    echo
fi

echo "[5/5] Pushing local/main to origin..."
git push origin local/main

echo "Done. local/main is current with marketcalls/openalgo main."
