#!/usr/bin/env bash
# Opt in only on a dedicated Ubuntu host, before starting hf-api.
set -euo pipefail
cd "$(dirname "$0")/../.."
[[ $EUID == 0 && $PWD == /src && -f /src/admin/data/secrets/api.key ]]
mountpoint -q /src
[[ $(docker info --format '{{.CgroupDriver}}:{{.CgroupVersion}}') == systemd:2 ]] || {
    echo 'Requires rootful Docker with systemd and cgroup v2' >&2
    exit 1
}
security=$(docker info --format '{{json .SecurityOptions}}')
if [[ $security == *rootless* || $security == *userns* ]]; then
    echo 'Use a reviewed GID mapping for rootless or userns-remap installations' >&2
    exit 1
fi
systemctl start hfworkers.slice
if ! docker network inspect hf-workers >/dev/null 2>&1; then
    docker network create --internal --driver bridge --subnet 172.30.121.0/24 --gateway 172.30.121.1 \
        --opt com.docker.network.bridge.name=br-hf-workers hf-workers
fi
docker network inspect hf-workers | python3 -c '
import json,sys
n, = json.load(sys.stdin)
if not (n["Internal"] and n["Driver"] == "bridge" and n["Options"]["com.docker.network.bridge.name"] == "br-hf-workers"
        and n["IPAM"]["Config"][0]["Gateway"] == "172.30.121.1"
        and n["IPAM"]["Config"][0]["Subnet"] == "172.30.121.0/24"):
    sys.exit("Network conflicts with required private worker bridge")'
umask 077
if [[ ! -e /src/admin/data/secrets/workers.key ]]; then
    (set -C; openssl rand -hex 32 > /src/admin/data/secrets/workers.key)
    chown root:hf-api /src/admin/data/secrets/workers.key
    chmod 0640 /src/admin/data/secrets/workers.key
fi
if [[ -f /src/admin/data/secrets/panel.key ]] && cmp -s /src/admin/data/secrets/panel.key /src/admin/data/secrets/workers.key; then
    echo 'Worker and panel credentials must be different' >&2
    exit 1
fi
runuser -u hf-api -- /usr/bin/python3 -B -c '
from admin import gateway
if gateway.read_key(gateway.WORKER_KEY) == gateway.read_key():
    raise SystemExit("Worker key must differ from the primary key")'
HF_API_GID=$(id -g hf-api) docker compose -f admin/workers/compose.yaml config --quiet
