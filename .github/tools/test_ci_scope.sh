#!/usr/bin/env bash
# Controls for ci-scope.sh. A scope that can only say "docs" is a gate that never
# runs the full suite, so every case that must stay "full" is listed next to the
# ones that may be "docs".
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
S="$HERE/ci-scope.sh"
fails=0
case_() { # case_ <label> <expected> <paths...>
  local label="$1" want="$2" got
  shift 2
  got="$(printf '%s\n' "$@" | bash "$S" classify)"
  if [ "$got" = "$want" ]; then echo "ok   $label -> $got"; else echo "FAIL $label: want $want got $got"; fails=$((fails+1)); fi
}

case_ "readme only" docs README.md
case_ "guide and image" docs documentation/guides/setup.md images/header.png
case_ "changelog only" docs CHANGELOG.md
case_ "root community files" docs SUPPORT.md SECURITY.md CONTRIBUTING.md CODE_OF_CONDUCT.md info.md
case_ "python file" full custom_components/ecoflow_energy/sensor.py
case_ "docs plus python" full README.md custom_components/ecoflow_energy/const.py
case_ "docs plus a test" full README.md tests/test_const.py
case_ "workflow" full .github/workflows/tests.yml
case_ "this script" full .github/tools/ci-scope.sh
case_ "manifest" full custom_components/ecoflow_energy/manifest.json
case_ "translations" full custom_components/ecoflow_energy/translations/en.json
case_ "requirements" full requirements_test.txt
case_ "hacs.json" full hacs.json
case_ "unknown new root file" full NEWFILE.md
case_ "nested look-alike" full custom_components/documentation/x.py
case_ "path traversal look-alike" full documentation/../custom_components/x.py
case_ "script below documentation" full documentation/tools/register_scan.py
case_ "json below documentation" full documentation/x.json
case_ "python below images" full images/a.py
case_ "bare documentation dir" full documentation/
case_ "blank lines only" full "" ""
got="$(: | bash "$S" classify)"
[ "$got" = full ] && echo "ok   zero-byte input -> full" || { echo "FAIL zero-byte input: got $got"; fails=$((fails+1)); }

# The decision of a pull request, end to end in a scratch repo: a merge commit of
# a branch into main, as actions/checkout presents it. The rename cases are the
# ones a plain `git diff --name-only` gets wrong (it lists only the destination).
scratch="$(mktemp -d)"
trap 'rm -rf "$scratch"' EXIT
g() { git -C "$scratch/r" -c user.name=t -c user.email=t@example.invalid -c core.quotepath=true "$@"; }
pr_case() { # pr_case <label> <expected> <event> <shell snippet run inside the repo on the PR branch>
  local label="$1" want="$2" event="$3" snippet="$4" got
  rm -rf "$scratch/r"; mkdir -p "$scratch/r"
  g init -q -b main
  mkdir -p "$scratch/r/custom_components/x" "$scratch/r/documentation" "$scratch/r/images"
  printf 'x = 1\n' > "$scratch/r/custom_components/x/const.py"
  printf '# doc\n' > "$scratch/r/documentation/d.md"
  printf '# readme\n' > "$scratch/r/README.md"
  g add -A; g commit -q -m base
  g checkout -q -b pr
  (cd "$scratch/r" && eval "$snippet")
  g add -A; g commit -q -m change
  g checkout -q main
  g merge -q --no-ff pr -m merge
  got="$(cd "$scratch/r" && bash "$S" scope "$event")"
  if [ "$got" = "$want" ]; then echo "ok   $label -> $got"; else echo "FAIL $label: want $want got $got"; fails=$((fails+1)); fi
}
pr_case "pr: readme edit" docs pull_request 'echo more >> README.md'
pr_case "pr: guide edit and new image" docs pull_request 'echo more >> documentation/d.md; printf x > images/a.png'
pr_case "pr: code edit" full pull_request 'echo y = 2 >> custom_components/x/const.py'
pr_case "pr: code moved into documentation (rename)" full pull_request 'git mv custom_components/x/const.py documentation/const.md'
pr_case "pr: code deleted, doc added" full pull_request 'git rm -q custom_components/x/const.py; echo n > documentation/new.md'
pr_case "pr: doc renamed to python" full pull_request 'git mv documentation/d.md custom_components/x/d.py'
pr_case "pr: doc deleted" docs pull_request 'git rm -q documentation/d.md'
pr_case "pr: non-ascii name stays full" full pull_request 'echo a > "documentation/Guide-ä.md"'
pr_case "push to main is always full" full push 'echo more >> README.md'
pr_case "manual run is always full" full workflow_dispatch 'echo more >> README.md'
pr_case "no event name is full" full "" 'echo more >> README.md'
# not a merge commit (a plain checkout of the head): full
rm -rf "$scratch/r"; mkdir -p "$scratch/r"; g init -q -b main; echo a > "$scratch/r/README.md"; g add -A; g commit -q -m one
got="$(cd "$scratch/r" && bash "$S" scope pull_request)"
[ "$got" = full ] && echo "ok   pr event without a merge commit -> full" || { echo "FAIL no merge commit: got $got"; fails=$((fails+1)); }

# the test selection: only test files, never the independence suite, never empty
sel="$(cd "$HERE/../.." && bash "$S" tests)"
if [ "$sel" = full ]; then echo "FAIL tests: selection fell back to full"; fails=$((fails+1)); else echo "ok   tests: $(printf '%s\n' "$sel" | wc -l | tr -d ' ') files selected"; fi
# a reader pattern that shrank to a handful of files would pass every other check
[ "$(printf '%s\n' "$sel" | wc -l | tr -d ' ')" -ge 15 ] || { echo "FAIL tests: fewer than 15 files selected"; fails=$((fails+1)); }
printf '%s\n' "$sel" | grep -q 'test_ha_independence' && { echo "FAIL tests: independence suite selected"; fails=$((fails+1)); }
printf '%s\n' "$sel" | grep -q 'test_entity_documentation.py' || { echo "FAIL tests: the entity documentation test is not selected"; fails=$((fails+1)); }
printf '%s\n' "$sel" | grep -vq '^tests/.*test_[^/]*\.py$' && { echo "FAIL tests: a non-test path in the selection"; fails=$((fails+1)); }

# a helper that reads documentation must force full: plant one in a scratch repo
tmp="$(mktemp -d)"; trap 'rm -rf "$tmp" "$scratch"' EXIT
mkdir -p "$tmp/tests"
git -C "$tmp" init -q
printf 'x = open("README.md")\n' > "$tmp/tests/helper.py"
printf 'def test_a():\n    open("README.md")\n' > "$tmp/tests/test_a.py"
got="$(cd "$tmp" && bash "$S" tests)"
[ "$got" = full ] && echo "ok   helper that reads docs -> full" || { echo "FAIL helper case: got $got"; fails=$((fails+1)); }
rm "$tmp/tests/helper.py"
got="$(cd "$tmp" && bash "$S" tests)"
[ "$got" = "tests/test_a.py" ] && echo "ok   without the helper -> its test file" || { echo "FAIL scratch selection: got $got"; fails=$((fails+1)); }
printf 'def test_b():\n    pass\n' > "$tmp/tests/test_b.py"
rm "$tmp/tests/test_a.py"
got="$(cd "$tmp" && bash "$S" tests)"
[ "$got" = full ] && echo "ok   no reader at all -> full" || { echo "FAIL no-reader case: got $got"; fails=$((fails+1)); }

[ "$fails" -eq 0 ] && echo "ci-scope: all controls passed" || echo "ci-scope: $fails control(s) failed" >&2
exit "$fails"
