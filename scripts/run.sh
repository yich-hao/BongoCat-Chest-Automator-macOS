#!/bin/zsh
set -eu
cd -- "${0:A:h}/.."
exec python3 -u "$PWD/src/main.py" "$@"
