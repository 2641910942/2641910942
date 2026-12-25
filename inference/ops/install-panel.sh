#!/usr/bin/env bash
# Optional administration service. No containers, engine restart or public ports.
set -euo pipefail
cd "$(dirname "$0")/.."
[[ $EUID == 0 && $PWD == /srv/hf/app/inference && -f /srv/hf/secrets/api.key ]]
mountpoint -q /srv/hf
umask 077
if ! id hf-panel >/dev/null 2>&1; then
    useradd --system --user-group --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin hf-panel
fi
if ! id hf-staff >/dev/null 2>&1; then
    useradd --system --user-group --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin hf-staff
fi
getent group hf-company >/dev/null || groupadd --system hf-company
for account in hf-api hf-panel hf-staff; do
    usermod -aG hf-company "$account"
done
install -d -o root -g hf-company -m 0750 /srv/hf/company
install -d -o hf-api -g hf-company -m 2750 /srv/hf/telemetry /srv/hf/company/usage
install -d -o hf-panel -g hf-company -m 2750 /srv/hf/company/control
install -d -o hf-staff -g hf-company -m 2750 /srv/hf/company/identity
install -d -o hf-panel -g hf-panel -m 0700 /srv/hf/panel
install -d -o root -g root -m 0755 /srv/hf/config
touch /srv/hf/control.lock
if [[ ! -e /srv/hf/secrets/panel.key ]]; then
    (set -C; openssl rand -hex 32 > /srv/hf/secrets/panel.key)
fi
chown root:root /srv/hf/secrets/panel.key
chmod 0600 /srv/hf/secrets/panel.key
/usr/bin/python3 -B -c '
import gateway
admin = gateway.read_key(gateway.KEY.with_name("panel.key"))
if any(admin == gateway.read_key(p) for p in (gateway.KEY, gateway.WORKER_KEY) if p.exists()):
    raise SystemExit("Management and inference credentials must be different")'
units=(ops/hf-panel.service ops/hf-staff.service ops/hf-tune.service ops/hf-tune.path workers/hfworkers.slice)
systemd-analyze verify "${units[@]}"
for f in "${units[@]}"; do
    dst="/etc/systemd/system/${f##*/}"
    if [[ -L $dst && $(readlink -f "$dst") == "$PWD/$f" ]]; then continue; fi
    ln -s "$PWD/$f" "$dst"
done
install -d -o root -g root -m 0755 /etc/systemd/system/hfworkers.slice.d
drop=/etc/systemd/system/hfworkers.slice.d/50-budget.conf
if [[ ! -e /srv/hf/config/workers.conf ]]; then
    printf '[Slice]\n' > /srv/hf/config/workers.conf
fi
if [[ ! -L $drop ]]; then ln -s /srv/hf/config/workers.conf "$drop"; fi
[[ $(readlink -f "$drop") == /srv/hf/config/workers.conf ]]
systemctl daemon-reload
systemctl start hfworkers.slice hf-tune.path hf-panel.service
