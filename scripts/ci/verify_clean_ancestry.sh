#!/usr/bin/env bash
# Mandatory clean-history gate, items 1 and 2 (AGENTS.md).
#
# For every commit given: the clean baseline must be an ancestor, and no known
# malicious or suspicious object may be reachable. Needs the commits' complete
# history (not a shallow clone) and nothing else: it never fetches, checks out
# or executes anything.
set -euo pipefail

BASELINE=4e6c0b640e935246d4c7a105a6b918f16cf55b61
FORBIDDEN=(
  2997523a6220dbd774c1309ec24d9160ead39bbd
  0302eeba73c5e1b9717b60e6c07de110349cb4e9
  6bb82ffd5bb2955b67aa21ff33f3634528909792
  1e91236d3f70a97b02b4ba7944d94bfc51a01c38
)

if [ "$#" -eq 0 ]; then
  echo "usage: $0 <commit>..." >&2
  exit 2
fi
if [ "$(git rev-parse --is-shallow-repository)" = true ]; then
  echo "clean-ancestry: repository is shallow; fetch the full history first" >&2
  exit 1
fi

pattern=$(IFS='|'; echo "${FORBIDDEN[*]}")
status=0
for commit in "$@"; do
  sha=$(git rev-parse --verify "$commit^{commit}")
  if git merge-base --is-ancestor "$BASELINE" "$sha"; then
    echo "clean-ancestry: $sha descends from baseline $BASELINE"
  else
    echo "clean-ancestry: $sha does NOT descend from baseline $BASELINE" >&2
    status=1
  fi
  if found=$(git rev-list --objects "$sha" | grep -E "^($pattern)" ); then
    echo "clean-ancestry: forbidden objects reachable from $sha:" >&2
    echo "$found" >&2
    status=1
  else
    echo "clean-ancestry: no forbidden object reachable from $sha"
  fi
done
exit "$status"
