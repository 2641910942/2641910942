#!/usr/bin/env bash
set -euo pipefail
exec bash "$(dirname "$0")/ops/control.sh" tp4 "$@"
