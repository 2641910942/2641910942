#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
[[ $(id -un) == hf && "$HOME" == /srv/hf/data && $# == 1 ]] || { echo "Run as hf: export.sh tp4|tp8" >&2; exit 1; }
umask 027
ulimit -Sn 65536
ulimit -Sl unlimited
export TMPDIR="$HOME/tmp" HF_HOME="$HOME/.cache/huggingface"
export PATH="$HOME/build/.venv/bin:$HOME/.cargo/bin:/usr/local/cuda/bin:$PATH"
exec "$HOME/build/.venv/bin/python" -Bu prepare.py export "$1" --offline
