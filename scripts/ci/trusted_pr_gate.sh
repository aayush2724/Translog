#!/usr/bin/env bash
# Trusted pull request gate (AGENTS.md security gate, items 1 and 2).
#
# Usage: trusted_pr_gate.sh <base-commit> <head-commit> <internal|external>
#
# Runs from the trusted checkout of the base branch only. The pull request's
# commits are git objects to inspect: nothing from them is checked out,
# sourced or executed. The ancestry check run here is always the copy beside
# this file, so a pull request that edits verify_clean_ancestry.sh, this
# script or the workflow cannot change how it is judged.
#
# Checked:
# 1. the head and the merge candidate (base + head, built locally) descend
#    from the clean baseline and reach no known malicious object;
# 2. tripwire for pull requests from outside the repository: they may not
#    change a gate file or mention the required status context in .github/.
set -euo pipefail

CONTEXT=trusted-ancestry-gate
GATE_FILES=(
  .github/workflows/trusted-ancestry-gate.yml
  scripts/ci/trusted_pr_gate.sh
  scripts/ci/verify_clean_ancestry.sh
)

if [ "$#" -ne 3 ] || { [ "$3" != internal ] && [ "$3" != external ]; }; then
  echo "usage: $0 <base-commit> <head-commit> <internal|external>" >&2
  exit 2
fi
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
git() { command git -c core.hooksPath=/dev/null "$@"; }

base=$(git rev-parse --verify "$1^{commit}")
head=$(git rev-parse --verify "$2^{commit}")
origin=$3
status=0

# The merge candidate is built here rather than taken from refs/pull/N/merge,
# which GitHub computes lazily and may be stale.
if tree=$(git merge-tree --write-tree --no-messages "$base" "$head"); then
  candidate=$(GIT_AUTHOR_NAME=gate GIT_AUTHOR_EMAIL=gate@invalid \
    GIT_COMMITTER_NAME=gate GIT_COMMITTER_EMAIL=gate@invalid \
    GIT_AUTHOR_DATE="2000-01-01T00:00:00Z" GIT_COMMITTER_DATE="2000-01-01T00:00:00Z" \
    git commit-tree "$tree" -p "$base" -p "$head" -m "trusted gate merge candidate")
  echo "trusted-gate: merge candidate $candidate (base $base + head $head)"
else
  echo "trusted-gate: head $head does not merge cleanly into $base" >&2
  exit 1
fi

bash "$here/verify_clean_ancestry.sh" "$head" "$candidate" || status=1

if [ "$origin" = external ]; then
  changed=$(git diff --name-only "$base...$head" -- "${GATE_FILES[@]}")
  if [ -n "$changed" ]; then
    echo "trusted-gate: an external pull request may not change gate files:" >&2
    echo "$changed" >&2
    status=1
  fi
  # The trusted workflow itself names the context; changes to it are caught above.
  if mentions=$(git grep -l -F "$CONTEXT" "$head" -- .github \
    ':(exclude).github/workflows/trusted-ancestry-gate.yml'); then
    echo "trusted-gate: an external pull request may not name the required context in .github/:" >&2
    echo "$mentions" >&2
    status=1
  fi
fi

exit "$status"
