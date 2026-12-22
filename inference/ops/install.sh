#!/usr/bin/env bash
# Installs service definitions only. Never starts a GPU job or changes disk/network settings.
set -euo pipefail
cd "$(dirname "$0")/.."
[[ $EUID == 0 && $PWD == /srv/hf/app/inference ]] || { echo 'Install under /srv/hf/app/inference as root'; exit 1; }
for account in hf hf-api; do id "$account" >/dev/null; done
[[ $(getent passwd hf | cut -d: -f6) == /srv/hf/data ]]
umask 077
install -d -o root -g root -m 0750 /srv/hf/logs
install -d -o root -g hf-api -m 0750 /srv/hf/secrets
if [[ ! -e /srv/hf/secrets/api.key ]]; then
    (set -C; openssl rand -hex 32 > /srv/hf/secrets/api.key)
    chown root:hf-api /srv/hf/secrets/api.key
    chmod 0640 /srv/hf/secrets/api.key
fi
runuser -u hf-api -- /usr/bin/python3 -B -c 'import gateway; gateway.read_key()'
systemd-analyze verify ops/hf-engine@.service ops/hf-api@.service
for f in ops/hf-*@.service; do
    dst=/etc/systemd/system/${f##*/}
    if [[ -e $dst || -L $dst ]] && [[ $(readlink -f "$dst") != "$PWD/${f}" ]]; then
        echo "$dst differs: review and back up the old unit before upgrading" >&2
        exit 1
    fi
    if [[ ! -L $dst ]]; then ln -s "$PWD/$f" "$dst"; fi
done
systemctl daemon-reload
