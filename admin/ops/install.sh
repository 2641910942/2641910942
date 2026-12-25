#!/usr/bin/env bash
# Installs service definitions only. Never starts a GPU job or changes disk/network settings.
set -euo pipefail
cd "$(dirname "$0")/../.."
[[ $EUID == 0 && $PWD == /src ]] || { echo 'Install under /src as root'; exit 1; }
mountpoint -q /src
for account in hf hf-api; do id "$account" >/dev/null; done
[[ $(getent passwd hf | cut -d: -f6) == /src/llm/deepseek1214/data ]]
umask 077
install -d -o root -g root -m 0755 /src/admin/data /src/admin/data/config /src/llm/deepseek1214/config
install -d -o root -g root -m 0750 /src/llm/deepseek1214/logs
install -d -o root -g root -m 0750 /src/admin/data/logs
install -d -o root -g hf-api -m 0750 /src/admin/data/secrets
if [[ ! -e /src/admin/data/secrets/api.key ]]; then
    (set -C; openssl rand -hex 32 > /src/admin/data/secrets/api.key)
    chown root:hf-api /src/admin/data/secrets/api.key
    chmod 0640 /src/admin/data/secrets/api.key
fi
# Included only by the trusted loopback Nginx upstream. Never display this file.
proxy=/src/admin/data/secrets/proxy.conf
if [[ ! -e $proxy ]]; then
    token=$(openssl rand -hex 32)
    (set -C; printf 'proxy_set_header X-HF-Proxy %s;\n' "$token" > "$proxy")
    unset token
    chown root:hf-api "$proxy"
    chmod 0640 "$proxy"
fi
runuser -u hf-api -- /usr/bin/python3 -B -c 'from admin import gateway; gateway.read_key(); gateway.proxy_key()'
units=(llm/deepseek1214/ops/hf-engine@.service admin/ops/hf-api@.service)
systemd-analyze verify "${units[@]}"
for f in "${units[@]}"; do
    dst=/etc/systemd/system/${f##*/}
    if [[ -e $dst || -L $dst ]] && [[ $(readlink -f "$dst") != "$PWD/${f}" ]]; then
        echo "$dst differs: review and back up the old unit before upgrading" >&2
        exit 1
    fi
    if [[ ! -L $dst ]]; then ln -s "$PWD/$f" "$dst"; fi
done
systemctl daemon-reload
