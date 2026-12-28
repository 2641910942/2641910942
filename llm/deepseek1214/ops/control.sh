#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../../.."
mode=$1
action=${2:---plan}
case "$mode" in
    tp4) other=tp8 ;;
    tp8) other=tp4 ;;
    *) exit 2 ;;
esac
preview=("${action#--}" "$mode")
if (( $# > 2 )); then
    [[ $# == 3 && $action =~ ^--(plan|check)$ ]] || exit 2
    case "$mode:$3" in
        tp8:32|tp8:48|tp8:64) preview+=(--capacity "$3") ;;
        tp4:--dcp|tp4:--no-dcp) preview+=("$3") ;;
        *) exit 2 ;;
    esac
fi
case "$action" in
    --plan|--check) exec python3 -B -m llm.deepseek1214.runtime "${preview[@]}" ;;
    --start|--switch|--stop|--status) ;;
    *) echo 'Use --plan, --check, --start, --switch, --stop or --status' >&2; exit 2 ;;
esac
if [[ $action == --status ]]; then
    exec systemctl --no-pager status "hf-engine@$mode" "hf-api@$mode"
fi
[[ $EUID == 0 ]] || { echo 'Use sudo for service operations' >&2; exit 1; }
exec 8>>/src/admin/data/control.lock
flock -n 8 || { echo 'Concurrent mode change' >&2; exit 1; }
stop_mode() {
    systemctl stop "hf-api@$1" "hf-engine@$1"
}
running() {
    systemctl is-active --quiet "hf-engine@$1" || systemctl is-active --quiet "hf-api@$1"
}
start_mode() {
    systemctl reset-failed "hf-engine@$1" "hf-api@$1" 2>/dev/null || true
    systemctl start "hf-engine@$1" "hf-api@$1" || return 1
    runuser -u hf-api -- /usr/bin/python3 -B -m admin.probe "$1" --wait 1200
}
if [[ $action == --stop ]]; then stop_mode "$mode"; exit 0; fi
runuser -u hf -- /usr/bin/python3 -B -m llm.deepseek1214.runtime artifact "$mode"
runuser -u hf-api -- /usr/bin/python3 -B -c 'from admin import gateway; gateway.read_key()'
if running "$mode"; then
    runuser -u hf-api -- /usr/bin/python3 -B -m admin.probe "$mode"
    exit 0
fi
restore=
if running "$other"; then
    [[ $action == --switch ]] || { echo "Drain $other first, then use --switch" >&2; exit 1; }
    runuser -u hf-api -- /usr/bin/python3 -B -m admin.probe "$other"
    runuser -u hf -- /usr/bin/python3 -B -m llm.deepseek1214.runtime artifact "$other"
    restore=$other
    stop_mode "$other"
fi
if ! start_mode "$mode"; then
    echo "Failed: $mode; inspect /src/llm/deepseek1214/logs and /src/admin/data/logs" >&2
    stop_mode "$mode"
    if [[ -n $restore ]]; then
        echo "Restoring $restore" >&2
        start_mode "$restore" || { echo "ROLLBACK FAILED" >&2; exit 2; }
    fi
    exit 1
fi
echo "$mode ready; boot selection unchanged"
