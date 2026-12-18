#!/usr/bin/env bash
set -euo pipefail
last=$(git describe --tags --match 'v[0-9]*' --abbrev=0 2>/dev/null || :)
range=HEAD
if [[ -n $last ]]; then range="$last..HEAD"; fi
IFS=. read -r major minor patch <<< "${last#v}"
messages=$(git log --format=%B "$range")
titles=$(git log --format=%s "$range")
if grep -Eq '^[a-z]+(\([^)]+\))?!: ' <<< "$titles" || grep -q '^BREAKING CHANGE: ' <<< "$messages"; then
  echo "v$((major+1)).0.0"
elif grep -Eq '^feat(\([^)]+\))?: ' <<< "$titles"; then
  echo "v${major:-0}.$((minor+1)).0"
elif grep -Eq '^fix(\([^)]+\))?: ' <<< "$titles"; then
  echo "v${major:-0}.${minor:-0}.$((patch+1))"
fi
