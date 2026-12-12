#!/bin/bash
set -euo pipefail

children=()
cleanup() {
    trap - EXIT INT TERM
    if (( ${#children[@]} )); then
        kill "${children[@]}" 2>/dev/null || true
        wait 2>/dev/null || true
    fi
}
trap cleanup EXIT
trap 'exit 0' TERM INT

x11vnc -display "$DISPLAY" -localhost -rfbport 5900 -forever -shared -nopw -quiet &
children+=("$!")
websockify --web /usr/share/novnc 6080 127.0.0.1:5900 &
children+=("$!")

# Publish the login URL only once the web console can respond.
for (( attempt = 0; attempt < 30; attempt++ )); do
    if /opt/max-venv/bin/python -c 'from urllib.request import urlopen; urlopen("http://127.0.0.1:6080/vnc.html", timeout=1).close()' 2>/dev/null; then
        echo "Вход в MAX · http://127.0.0.1:${MAX_CONSOLE_PORT:-6080}/vnc.html?autoconnect=1&resize=scale"
        echo "Откройте ссылку через SSH-туннель, войдите и выберите канал МелМК."
        wait -n "${children[@]}" || true
        exit 1
    fi
    sleep 0.3
done
echo "Веб-консоль MAX не запустилась." >&2
exit 1
