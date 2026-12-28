#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../.."
[[ $(id -un) == hf && "$HOME" == /src/llm/deepseek1214/data ]] &&
  [[ ($# == 1 && $1 =~ ^tp[48]$) || ($# == 2 && $1 == tp8 && $2 =~ ^(32|48|64)$) || ($# == 2 && $1 == tp4 && $2 =~ ^--(no-)?dcp$) ]] || { echo "Run as hf: export.sh tp4 [--dcp|--no-dcp] or export.sh tp8 [32|48|64]" >&2; exit 1; }
umask 027
ulimit -Sn 65536
ulimit -Sl unlimited
export TMPDIR="$HOME/tmp" HF_HOME="$HOME/.cache/huggingface"
export PATH="$HOME/build/.venv/bin:$HOME/.cargo/bin:/usr/local/cuda/bin:$PATH"
args=("$1" --offline)
if [[ $# == 2 ]]; then
    if [[ "$1" == tp8 ]]; then args+=(--capacity "$2"); else args+=("$2"); fi
fi
exec "$HOME/build/.venv/bin/python" -Bu -m llm.deepseek1214.prepare export "${args[@]}"
