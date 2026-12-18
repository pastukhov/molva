#!/usr/bin/env bash
set -euo pipefail
node evals/test.cjs
for role in researcher persona-generator interviewer respondent observer analyst critic; do
  test -s "prompts/$role.md"
  grep -Fq "prompts/$role.md" SKILL.md
done
for file in scripts/*.sh; do bash -n "$file"; done
root=$PWD
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
cd "$tmp"
git init -q -b main
git config user.name test
git config user.email test@example.org
echo invalid > msg
if "$root/scripts/validate_conventional_commit.sh" msg 2>/dev/null; then exit 1; fi
check() {
  git commit --allow-empty -qm "$1"
  test "$(bash "$root/scripts/version.sh")" = "$2"
}
check 'docs: readme' ''
check 'feat: pilot' v0.1.0
git tag v0.1.0
check 'fix(core): count' v0.1.1
check 'feat(core): schema' v0.2.0
check 'fix!: change format' v1.0.0
git tag v1.0.0
check $'chore: migrate\n\nBREAKING CHANGE: new schema' v2.0.0
echo 'SemVer checks passed'
