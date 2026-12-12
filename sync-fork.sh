#!/usr/bin/env bash
# Sync the jedilord/openalgo fork from marketcalls/openalgo.
#
# Branch model:
#   main        - pristine mirror of upstream/main. Never carries private commits.
#   local/*     - private branches. Never merged or pushed upstream.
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

echo "[4/5] Merging main into local/main..."
git switch local/main
if git merge --no-edit main; then
    echo "[5/5] Pushing local/main to origin..."
    git push origin local/main
else
    echo "Merge conflicts in local/main. Resolve them, commit, then run:" >&2
    echo "  git push origin local/main" >&2
    exit 1
fi

echo "Done. local/main is current with marketcalls/openalgo main."
