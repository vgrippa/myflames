#!/bin/sh
# Fast pre-handback check for a patch: one command before handing work back.
#
#   scripts/check_fast.sh [FILE ...]
#
# The files to check are the arguments (paths relative to the repository
# root). With no arguments, and git available inside a work tree, the files
# changed against `git merge-base HEAD origin/master` plus staged, unstaged
# and untracked files are checked. With neither, print usage and exit 2.
#
# Steps (each prints one PASS/FAIL line, details on the lines above it):
#   python-tests        selects test modules via scripts/affected.py (using
#                       local/test_impact.json when present) and runs them
#                       with ./run-tests.sh --only-from.
#   typescript          tsc --noEmit -p . in apps/workspace when anything
#                       under apps/workspace/src or apps/workspace/test
#                       changed (skipped with a message when node_modules
#                       is missing).
#   shell               sh -n on each changed .sh file.
#   workflow-yaml       ruby -ryaml parse of each changed .github/workflows
#                       file (skipped with a message when ruby is missing).
#
# Exit status: 0 when every step passes, 1 when any step fails, 2 on usage
# errors.

set -u

script_dir=${0%/*}
[ "$script_dir" = "$0" ] && script_dir=.
ROOT=$(CDPATH= cd "$script_dir/.." && pwd) || exit 2
cd "$ROOT" || exit 2

failed=0
failed_steps=""
mark_failed() {
  failed=1
  case " $failed_steps " in
    *" $1 "*) ;;
    *) failed_steps="$failed_steps $1" ;;
  esac
}

has_args=0
if [ "$#" -gt 0 ]; then
  has_args=1
  files="$*"
else
  if command -v git >/dev/null 2>&1 && git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    base=$(git merge-base HEAD origin/master 2>/dev/null || true)
    files=$(
      {
        if [ -n "$base" ]; then git diff --name-only "$base" --; fi
        git diff --name-only --cached --
        git diff --name-only --
        git ls-files --others --exclude-standard
      } | sort -u
    )
    if [ -z "$files" ]; then
      echo "check_fast: no changed files against ${base:-origin/master}; nothing to check"
      exit 0
    fi
  else
    echo "usage: scripts/check_fast.sh [FILE ...]" >&2
    exit 2
  fi
fi

# Normalize: absolute paths under the root become relative; anything outside
# the root or no longer on disk is reported and skipped.
checked=""
for f in $files; do
  case "$f" in
    /*)
      case "$f" in
        "$ROOT"/*) f=${f#"$ROOT"/} ;;
        *) echo "note: $f is outside the repository root; skipped"; continue ;;
      esac ;;
  esac
  if [ -f "$f" ]; then
    checked="$checked $f"
  else
    echo "note: $f does not exist; skipped"
  fi
done
files=$checked

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

# --- python-tests --------------------------------------------------------
run_affected() {
  set -- scripts/affected.py --python-out "$tmp/selected" --github-output "$tmp/affected-gh"
  if [ "$has_args" -eq 1 ]; then
    set -- "$@" --files-from "$tmp/files-from"
  fi
  if [ -f local/test_impact.json ]; then
    set -- "$@" --impact local/test_impact.json
  fi
  python3 "$@" > "$tmp/affected-out" 2> "$tmp/affected-err"
}

if command -v python3 >/dev/null 2>&1; then
  if [ "$has_args" -eq 1 ]; then
    : > "$tmp/files-from"
    for f in "$@"; do
      case "$f" in
        /*)
          case "$f" in
            "$ROOT"/*) f=${f#"$ROOT"/} ;;
            *) continue ;;
          esac ;;
      esac
      printf '%s\n' "$f" >> "$tmp/files-from"
    done
  fi
  : > "$tmp/affected-gh"
  if run_affected; then
    py_count=0
    py_full="false"
    while IFS='=' read -r k v; do
      case "$k" in
        python_count) py_count=$v ;;
        full_python) py_full=$v ;;
      esac
    done < "$tmp/affected-gh"
    if [ "$py_full" = "true" ]; then
      py_scope="full"
    else
      py_scope="partial"
    fi
    echo "python-tests selection: $py_count modules ($py_scope)"
    if [ -s "$tmp/selected" ]; then
      if ./run-tests.sh --only-from "$tmp/selected"; then
        echo "PASS python-tests ($py_count modules)"
      else
        echo "FAIL python-tests"
        mark_failed python-tests
      fi
    else
      echo "PASS python-tests (no test modules to run)"
    fi
  else
    if [ -s "$tmp/affected-err" ]; then
      cat "$tmp/affected-err"
    fi
    echo "FAIL python-tests"
    mark_failed python-tests
  fi
else
  echo "FAIL python-tests (python3 not found)"
  mark_failed python-tests
fi

# --- typescript ----------------------------------------------------------
ts=0
for f in $files; do
  case "$f" in
    apps/workspace/src/*|apps/workspace/test/*) ts=1; break ;;
  esac
done
if [ "$ts" -eq 1 ]; then
  if [ ! -d apps/workspace/node_modules ]; then
    echo "SKIP typescript (apps/workspace/node_modules missing; run npm ci in apps/workspace)"
  elif [ ! -x apps/workspace/node_modules/.bin/tsc ]; then
    echo "SKIP typescript (tsc not installed in apps/workspace)"
  else
    if (cd apps/workspace && ./node_modules/.bin/tsc --noEmit -p .); then
      echo "PASS typescript"
    else
      echo "FAIL typescript"
      mark_failed typescript
    fi
  fi
else
  echo "PASS typescript (no workspace files changed)"
fi

# --- shell ---------------------------------------------------------------
sh_files=""
for f in $files; do
  case "$f" in
    *.sh) sh_files="$sh_files $f" ;;
  esac
done
if [ -n "$sh_files" ]; then
  step_failed=0
  for f in $sh_files; do
    if sh -n "$f" 2> "$tmp/sh-err"; then
      echo "PASS shell $f"
    else
      echo "FAIL shell $f: $(cat "$tmp/sh-err")"
      step_failed=1
    fi
  done
  if [ "$step_failed" -ne 0 ]; then
    echo "FAIL shell"
    mark_failed shell
  fi
else
  echo "PASS shell (no shell files changed)"
fi

# --- workflow-yaml -------------------------------------------------------
yaml_files=""
for f in $files; do
  case "$f" in
    .github/workflows/*.yml|.github/workflows/*.yaml) yaml_files="$yaml_files $f" ;;
  esac
done
if [ -n "$yaml_files" ]; then
  if command -v ruby >/dev/null 2>&1; then
    step_failed=0
    for f in $yaml_files; do
      if ruby -ryaml -e 'YAML.parse_file(ARGV[0])' "$f" 2> "$tmp/yaml-err"; then
        echo "PASS workflow-yaml $f"
      else
        echo "FAIL workflow-yaml $f: $(cat "$tmp/yaml-err")"
        step_failed=1
      fi
    done
    if [ "$step_failed" -ne 0 ]; then
      echo "FAIL workflow-yaml"
      mark_failed workflow-yaml
    fi
  else
    echo "SKIP workflow-yaml (ruby not found; workflows not parsed)"
  fi
fi

# --- summary -------------------------------------------------------------
echo
if [ "$failed" -eq 0 ]; then
  echo "check_fast: PASS"
  exit 0
fi
echo "check_fast: FAIL (failed steps:$failed_steps)"
exit 1
