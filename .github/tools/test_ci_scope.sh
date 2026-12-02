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
case_ "empty list" full
case_ "blank lines only" full "" ""

# the test selection: only test files, never the independence suite, never empty
sel="$(cd "$HERE/../.." && bash "$S" tests)"
if [ "$sel" = full ]; then echo "FAIL tests: selection fell back to full"; fails=$((fails+1)); else echo "ok   tests: $(printf '%s\n' "$sel" | wc -l | tr -d ' ') files selected"; fi
printf '%s\n' "$sel" | grep -q 'test_ha_independence' && { echo "FAIL tests: independence suite selected"; fails=$((fails+1)); }
printf '%s\n' "$sel" | grep -q 'test_entity_documentation.py' || { echo "FAIL tests: the entity documentation test is not selected"; fails=$((fails+1)); }
printf '%s\n' "$sel" | grep -vq '^tests/.*test_[^/]*\.py$' && { echo "FAIL tests: a non-test path in the selection"; fails=$((fails+1)); }

# a helper that reads documentation must force full: plant one in a scratch repo
tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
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
