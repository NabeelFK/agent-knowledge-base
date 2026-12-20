#!/bin/sh
set -eu
extras=""
offer_onboarding=1
add_extra() {
  case "$1" in
    dev|mcp|telegram|tray|onboarding) ;;
    *)
      printf '%s\n' "Unsupported extra '$1'. Allowed: dev, mcp, telegram, tray, onboarding." >&2
      exit 2
      ;;
  esac
  case ",$extras," in
    *",$1,"*) ;;
    *) extras="${extras:+$extras,}$1" ;;
  esac
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --dev)
      add_extra dev
      shift
      ;;
    --skip-onboarding|--non-interactive)
      offer_onboarding=0
      shift
      ;;
    --extra)
      [ "$#" -ge 2 ] || { printf '%s\n' 'Usage: sh scripts/setup.sh [--dev] [--extra EXTRAS] [--skip-onboarding | --non-interactive]' >&2; exit 2; }
      old_ifs=$IFS
      IFS=','
      for item in $2; do
        [ -n "$item" ] && add_extra "$item"
      done
      IFS=$old_ifs
      shift 2
      ;;
    *)
      printf '%s\n' 'Usage: sh scripts/setup.sh [--dev] [--extra EXTRAS] [--skip-onboarding | --non-interactive]' >&2
      exit 2
      ;;
  esac
done

if [ "$offer_onboarding" -eq 1 ] && [ -t 0 ] && [ -t 1 ]; then
  add_extra onboarding
else
  offer_onboarding=0
fi
target="."
if [ -n "$extras" ]; then
  target=".[$extras]"
fi

root=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
cd "$root"
python=${PYTHON:-python3}
if [ -L .venv ]; then
  printf '%s\n' 'The project virtual environment must not be a symbolic link.' >&2
  exit 1
fi
venv_valid=0
if [ -x .venv/bin/python ]; then
  if .venv/bin/python -I -c 'import pathlib, sys; sys.exit(sys.version_info < (3, 11) or sys.prefix == sys.base_prefix or pathlib.Path(sys.prefix).resolve() != pathlib.Path(sys.argv[1]).resolve())' .venv 2>/dev/null; then
    venv_valid=1
  fi
fi
if [ "$venv_valid" -ne 1 ]; then
  "$python" -c 'import sys; sys.exit(sys.version_info < (3, 11))' || {
    printf '%s\n' 'Python 3.11 or later is required.' >&2
    exit 1
  }
  if [ -e .venv ]; then
    printf '%s\n' 'Recovering incomplete project virtual environment...'
    "$python" -m venv --clear .venv
  else
    "$python" -m venv .venv
  fi
fi
.venv/bin/python -I -c 'import pathlib, sys; sys.exit(sys.version_info < (3, 11) or sys.prefix == sys.base_prefix or pathlib.Path(sys.prefix).resolve() != pathlib.Path(sys.argv[1]).resolve())' .venv || {
  printf '%s\n' 'The project virtual environment is invalid or uses an unsupported Python.' >&2
  exit 1
}
if ! .venv/bin/python -I -m pip --version >/dev/null 2>&1; then
  printf '%s\n' 'Virtual environment is missing pip; bootstrapping pip...'
  if ! .venv/bin/python -I -m ensurepip --upgrade; then
    printf '%s\n' 'ensurepip failed; recreating project virtual environment...'
    "$python" -c 'import sys; sys.exit(sys.version_info < (3, 11))' || {
      printf '%s\n' 'Python 3.11 or later is required.' >&2
      exit 1
    }
    "$python" -m venv --clear .venv
  fi
  .venv/bin/python -I -m pip --version >/dev/null 2>&1 || {
    printf '%s\n' 'pip is unavailable in the project virtual environment after recovery.' >&2
    exit 1
  }
fi
.venv/bin/python -I -m pip install --no-input --no-user --editable "$target"
.venv/bin/python -m akb doctor
if [ "$offer_onboarding" -eq 1 ]; then
  printf '%s' 'Open AKB setup now? [Y/n] '
  if IFS= read -r answer; then
    case "$answer" in
      ''|[Yy]|[Yy][Ee][Ss])
        .venv/bin/python -m akb setup || printf '%s\n' 'AKB is installed. Setup did not finish.'
        ;;
    esac
  fi
fi
printf '%s\n' 'Run .venv/bin/akb setup for guided onboarding, or .venv/bin/akb --help.'
