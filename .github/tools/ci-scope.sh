#!/usr/bin/env bash
# ci-scope.sh - decide how much of the test and type gate a change needs.
#
#   ci-scope.sh classify   < changed paths   -> prints "docs" or "full"
#   ci-scope.sh scope <event>                -> the decision for the checked-out
#                                               commit (git diff of a PR merge commit)
#   ci-scope.sh tests                        -> prints the test files that read
#                                               documentation files, or "full"
#
# "docs" only when every changed path is a documentation file below. Anything
# else, an empty list, an unreadable list or a path this script does not know
# prints "full": a path nobody classified never gets a cheaper run.
#
# Callers list the changed paths with `git diff --name-only --no-renames`: with
# renames detected only the destination is listed, so moving a code file into
# documentation/ would show as a documentation change.
#
# The docs run keeps the tests that can see a documentation file (they name one
# or walk the tree) and skips the type check, which cannot change on a change
# that touches no Python file. tests/test_ha_independence.py is left out: it
# re-runs the other top-level tests in a subprocess, reads no documentation
# file and alone takes about half a minute.
#
# Controls: .github/tools/test_ci_scope.sh. Used by .github/workflows/tests.yml.
set -u

# Below documentation/ and images/ only prose and pictures count: a script that
# lives there (documentation/tools/*.py is tracked) is code and runs in full.
DOC_PATHS='^(README\.md|CHANGELOG\.md|CONTRIBUTING\.md|SUPPORT\.md|SECURITY\.md|CODE_OF_CONDUCT\.md|info\.md|(documentation|images)/.+\.(md|png|svg|jpg|jpeg|gif|webp))$'
# What makes a test file a reader of documentation files.
READS_DOCS='documentation/|"documentation"|README|CHANGELOG|CONTRIBUTING|SUPPORT\.md|SECURITY\.md|CODE_OF_CONDUCT|info\.md|images/|"images"|[A-Za-z_]+\.md|rglob|\.glob\(|iterdir|os\.walk|ls-files'

classify() {
  local seen=0 path
  while IFS= read -r path; do
    [ -z "$path" ] && continue
    seen=1
    case "$path" in *..*) echo full; return 0 ;; esac
    printf '%s\n' "$path" | grep -qE "$DOC_PATHS" || { echo full; return 0; }
  done
  [ "$seen" -eq 1 ] && echo docs || echo full
}

tests() {
  local root hits f out
  root="$(git rev-parse --show-toplevel 2>/dev/null)" || { echo full; return 0; }
  cd "$root" || { echo full; return 0; }
  hits="$(grep -rlE "$READS_DOCS" tests --include='*.py' | LC_ALL=C sort)"
  [ -n "$hits" ] || { echo full; return 0; }
  out=""
  for f in $hits; do
    case "$(basename "$f")" in
      test_ha_independence.py) ;;
      test_*.py) out="$out$f"$'\n' ;;
      # a helper or conftest that reads documentation can feed any test: do not guess
      *) echo full; return 0 ;;
    esac
  done
  [ -n "$out" ] || { echo full; return 0; }
  printf '%s' "$out"
}

# scope <event name>: the decision for the checked-out commit. Only a pull
# request merge commit (two parents, the first is the base) can be "docs".
scope() {
  [ "${1:-}" = pull_request ] || { echo full; return 0; }
  git rev-parse -q --verify HEAD^2 >/dev/null 2>&1 || { echo full; return 0; }
  git diff --name-only --no-renames HEAD^1 HEAD 2>/dev/null | classify
}

case "${1:-}" in
  classify) classify ;;
  tests) tests ;;
  scope) scope "${2:-}" ;;
  *) echo "usage: $0 classify|tests|scope <event>" >&2; exit 2 ;;
esac
