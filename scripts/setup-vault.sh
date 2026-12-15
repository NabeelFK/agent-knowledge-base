#!/bin/sh
set -eu
if [ "$#" -ne 1 ]; then
  printf '%s\n' 'Usage: sh scripts/setup-vault.sh /path/to/vault' >&2
  exit 2
fi
root=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
python="$root/.venv/bin/python"
if [ ! -x "$python" ]; then
  printf '%s\n' 'Run sh scripts/setup.sh first.' >&2
  exit 1
fi
exec "$python" -m akb init --vault "$1"
