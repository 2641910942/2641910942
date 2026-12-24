#!/bin/sh
set -eu
umask 077
mkdir -p /work/home /work/workspace /work/state
HF_WORKER_KEY=$(cat /run/secrets/hf_worker_key)
test -n "$HF_WORKER_KEY"
export HF_WORKER_KEY
exec node /app/dist/index.js "$@"
