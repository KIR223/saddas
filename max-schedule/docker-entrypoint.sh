#!/bin/bash
set -euo pipefail

umask 077
if [[ "${MAX_PAUSE_IMPORT:-0}" == 1 && "${MAX_CAPTURE_ONLY:-0}" != 1 ]]; then
    echo "Фоновый импорт MAX приостановлен для пересчёта."
    exec sleep infinity
fi
export MAX_WORK_DIR="${MAX_WORK_DIR:-/state}"
mkdir -p "$MAX_WORK_DIR/browser"

# Only one container can open this profile. Clear stale Chromium IPC links
# after an unclean shutdown, while holding the exclusive volume lock.
exec 9>"$MAX_WORK_DIR/browser.lock"
if ! flock -n 9; then
    echo "Профиль Chromium уже используется другой копией сервиса." >&2
    exit 1
fi
rm -f -- "$MAX_WORK_DIR/browser/SingletonLock" "$MAX_WORK_DIR/browser/SingletonSocket" "$MAX_WORK_DIR/browser/SingletonCookie"
# A killed container may leave its last temporary batch on the volume.
find "$MAX_WORK_DIR" -mindepth 1 -maxdepth 1 -type d -name 'snapshot-*' -exec rm -rf -- {} +

children=()
watcher=
cleanup() {
    trap - EXIT TERM INT
    if [[ -n "$watcher" ]]; then
        kill "$watcher" 2>/dev/null || true
        wait "$watcher" 2>/dev/null || true
    fi
    if (( ${#children[@]} )); then
        kill "${children[@]}" 2>/dev/null || true
        wait 2>/dev/null || true
    fi
}
trap cleanup EXIT
trap 'exit 0' TERM INT

Xvfb "$DISPLAY" -screen 0 1440x900x24 -nolisten tcp &
children+=("$!")
for (( attempt = 0; attempt < 50; attempt++ )); do
    if xdpyinfo >/dev/null 2>&1; then break; fi
    sleep 0.2
done
xdpyinfo >/dev/null

openbox &
children+=("$!")
case "${MAX_APPLY:-0}" in
    0) write_mode=() ;;
    1) write_mode=(--apply) ;;
    *) echo "MAX_APPLY должен быть 0 или 1" >&2; exit 1 ;;
esac
node /app/max-schedule/watch.mjs --server "${write_mode[@]}" &
watcher=$!

# A crash of the browser runner, display or window manager restarts the stack.
ended=
status=0
wait -n -p ended "$watcher" "${children[@]}" || status=$?
if [[ "${MAX_CAPTURE_ONLY:-0}" == 1 && "${ended:-}" == "$watcher" ]]; then
    exit "$status"
fi
echo "Процесс MAX завершился. Docker перезапустит контейнер." >&2
exit 1
