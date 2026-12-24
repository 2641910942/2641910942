#!/usr/bin/env bash
# Installs optional employee SSO. Does not start services or change ingress.
set -euo pipefail
cd "$(dirname "$0")/.."
[[ $EUID == 0 && $PWD == /srv/hf/app/inference ]] || { echo 'Install under /srv/hf/app/inference as root'; exit 1; }
getent group hf-api >/dev/null
id hf-panel >/dev/null || { echo 'Install the private panel first'; exit 1; }
if ! id hf-sso >/dev/null 2>&1; then
    useradd --system --user-group --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin hf-sso
fi
[[ $(id -gn hf-sso) == hf-sso ]]
if id -nG hf-sso | tr ' ' '\n' | grep -qx hf-api; then
    echo 'hf-sso must not be a member of hf-api'; exit 1
fi
umask 027
install -d -o root -g hf-sso -m 0750 /srv/hf/employee-sso
install -d -o hf-sso -g hf-api -m 2750 /srv/hf/employee-keys
install -d -o hf-sso -g hf-panel -m 2750 /srv/hf/employee-control
install -d -o hf-api -g hf-panel -m 2750 /srv/hf/telemetry
cfg=/srv/hf/employee-sso/config.json
if [[ ! -e $cfg ]]; then
    install -o root -g hf-sso -m 0640 employee-sso.example.json "$cfg"
fi
dst=/etc/systemd/system/hf-employee-sso.service
if [[ -e $dst || -L $dst ]] && [[ $(readlink -f "$dst") != "$PWD/ops/hf-employee-sso.service" ]]; then
    echo "$dst differs: review before upgrading" >&2; exit 1
fi
[[ -L $dst ]] || ln -s "$PWD/ops/hf-employee-sso.service" "$dst"
systemd-analyze verify ops/hf-employee-sso.service
systemctl daemon-reload
echo 'Configure /srv/hf/employee-sso/config.json locally before enabling the optional service.'
