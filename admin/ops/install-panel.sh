#!/usr/bin/env bash
# Optional administration service. No containers, engine restart or public ports.
set -euo pipefail
cd "$(dirname "$0")/../.."
[[ $EUID == 0 && $PWD == /src && -f /src/admin/data/secrets/api.key ]]
mountpoint -q /src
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
install -d -o root -g hf-company -m 0750 /src/admin/data/company
install -d -o hf-api -g hf-company -m 2750 /src/admin/data/telemetry /src/admin/data/company/usage
install -d -o hf-panel -g hf-company -m 2750 /src/admin/data/company/{control,guard}
install -d -o hf-staff -g hf-company -m 2750 /src/admin/data/company/identity
[[ $# == 0 || ( $# == 1 && $1 == --reviewed-legacy ) ]] || exit 2
runuser -u hf-panel -- /usr/bin/python3 -B -c '
import sys
from admin import company
company.installed().initialize(reviewed=len(sys.argv) == 2)' "$@"
if [[ -e /src/admin/data/company/identity/staff.sqlite ]]; then
    runuser -u hf-staff -- /usr/bin/python3 -B -c '
import sys
from admin import company
company.installed().init_staff(reviewed=len(sys.argv) == 2)' "$@"
fi
install -d -o hf-panel -g hf-panel -m 0700 /src/admin/data/panel
install -d -o root -g root -m 0755 /src/admin/data/config
touch /src/admin/data/control.lock
if [[ ! -e /src/admin/data/secrets/panel.key ]]; then
    (set -C; openssl rand -hex 32 > /src/admin/data/secrets/panel.key)
fi
chown root:root /src/admin/data/secrets/panel.key
chmod 0600 /src/admin/data/secrets/panel.key
/usr/bin/python3 -B -c '
from admin import gateway
admin = gateway.read_key(gateway.KEY.with_name("panel.key"))
if any(admin == gateway.read_key(p) for p in (gateway.KEY, gateway.WORKER_KEY) if p.exists()):
    raise SystemExit("Management and inference credentials must be different")'
units=(admin/ops/hf-panel.service admin/ops/hf-staff.service admin/ops/hf-tune.service admin/ops/hf-tune.path admin/workers/hfworkers.slice)
systemd-analyze verify "${units[@]}"
for f in "${units[@]}"; do
    dst="/etc/systemd/system/${f##*/}"
    if [[ -L $dst && $(readlink -f "$dst") == "$PWD/$f" ]]; then continue; fi
    ln -s "$PWD/$f" "$dst"
done
install -d -o root -g root -m 0755 /etc/systemd/system/hfworkers.slice.d
drop=/etc/systemd/system/hfworkers.slice.d/50-budget.conf
if [[ ! -e /src/admin/data/config/workers.conf ]]; then
    printf '[Slice]\n' > /src/admin/data/config/workers.conf
fi
if [[ ! -L $drop ]]; then ln -s /src/admin/data/config/workers.conf "$drop"; fi
[[ $(readlink -f "$drop") == /src/admin/data/config/workers.conf ]]
systemctl daemon-reload
systemctl start hfworkers.slice hf-tune.path hf-panel.service
