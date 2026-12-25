#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../.."
[[ $(id -un) == hf && "$HOME" == /src/llm/deepseek1214/data ]] || { echo "Run as hf on the data disk" >&2; exit 1; }
umask 027
mkdir -p "$HOME/tmp"
export TMPDIR="$HOME/tmp" HF_HOME="$HOME/.cache/huggingface"
export PATH="$HOME/.local/bin:$PATH"
for arg in "$@"; do
    if [[ $arg == --offline || $arg == --manifest || $arg == --manifest=* ]]; then
        exec /usr/bin/python3 -B -m llm.deepseek1214.prepare download "$@"
    fi
done
if [[ -x "$HOME/build/.venv/bin/python" ]]; then
    exec "$HOME/build/.venv/bin/python" -B -m llm.deepseek1214.prepare download "$@"
fi
uv run --no-project --isolated --python /usr/bin/python3.12 --with 'huggingface-hub==1.33.0' python -B -m llm.deepseek1214.prepare download "$@"
