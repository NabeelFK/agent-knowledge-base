#!/bin/sh
set -eu
case "${1:-}" in
  "") target=. ;;
  --dev) target='.[dev]' ;;
  *) printf '%s\n' 'Usage: sh scripts/setup.sh [--dev]' >&2; exit 2 ;;
esac
[ "$#" -le 1 ] || exit 2
root=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
cd "$root"
python=${PYTHON:-python3}
if [ -L .venv ]; then
  printf '%s\n' 'The project virtual environment must not be a symbolic link.' >&2
  exit 1
fi
if [ ! -x .venv/bin/python ]; then
  "$python" -c 'import sys; sys.exit(sys.version_info < (3, 11))' || {
    printf '%s\n' 'Python 3.11 or later is required.' >&2
    exit 1
  }
  "$python" -m venv .venv
fi
.venv/bin/python -I -c 'import pathlib, sys; sys.exit(sys.version_info < (3, 11) or sys.prefix == sys.base_prefix or pathlib.Path(sys.prefix).resolve() != pathlib.Path(sys.argv[1]).resolve())' .venv || {
  printf '%s\n' 'The project virtual environment is invalid or uses an unsupported Python.' >&2
  exit 1
}
.venv/bin/python -I -m pip install --no-user --editable "$target"
.venv/bin/python -m akb doctor
printf '%s\n' 'Run .venv/bin/akb from the repository root.'
