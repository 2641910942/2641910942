#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../../.."
[[ $(id -un) == hf && "$HOME" == /src/llm/deepseek1214/data ]] || { echo "run as hf with HOME=/src/llm/deepseek1214/data" >&2; exit 1; }
umask 027
mkdir -p "$HOME/tmp"
export TMPDIR="$HOME/tmp"
exec 9>>/src/llm/deepseek1214/data/gpu.lock
flock -n 9 || { echo 'GPU lock held' >&2; exit 1; }
export PATH="$HOME/.cargo/bin:$HOME/.local/bin:/usr/local/cuda/bin:$PATH"
export BUILD_NVEP=0 CARGO_BUILD_JOBS=16 MAX_JOBS=16
export PYTHONDONTWRITEBYTECODE=1
for tool in uv cargo rustc nvcc cmake nasm protoc numactl; do command -v "$tool"; done
rustc --version
nvcc --version
python3.12 -m llm.deepseek1214.sources
mkdir -p "$HOME/build" "$HOME/cores"
install -m 0640 llm/deepseek1214/ops/uv.lock "$HOME/build/uv.lock"
install -m 0640 llm/deepseek1214/ops/build.toml "$HOME/build/pyproject.toml"
(
    cd "$HOME/src/engine"
    cargo build --locked --release --manifest-path flare-cli/Cargo.toml --bin flare
)
(
    cd "$HOME/build"
    uv sync --python /usr/bin/python3.12 --no-install-project --locked
)
py="$HOME/build/.venv/bin/python"
uv pip install --python "$py" --no-sources --no-deps -e "$HOME/src/engine"
"$py" -m llm.deepseek1214.prepare validate tp4 --no-dcp
for capacity in 32 48 64; do
    "$py" -m llm.deepseek1214.prepare validate tp8 --capacity "$capacity"
done
"$py" -c 'import torch, flashinfer, b12x, flare_heliopause; print(torch.__version__, torch.version.cuda)'
"$py" -m pytest -q -p no:cacheprovider llm/deepseek1214/upstream/tests
python3.12 -m unittest discover -s tests
