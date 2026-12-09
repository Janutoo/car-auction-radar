#!/usr/bin/env bash
# Uruchamia bota w tle w sesji pulpitu (okno przeglądarki na ekranie). Nie odpali drugiej kopii.
#   bash deploy/run-desktop.sh          # start
#   bash deploy/run-desktop.sh stop     # zatrzymanie
#   bash deploy/run-desktop.sh restart  # restart (np. po zmianie config.yaml)
#   tail -f data/watcher.log            # podgląd
cd "$(dirname "$0")/.." || exit 1
mkdir -p data
PIDFILE=data/watcher.pid

# po restarcie komputera w pliku zostaje stary PID, który może mieć teraz zupełnie inny program -
# dlatego sprawdzamy też, że to naprawdę watcher.py
running() {
    [ -f "$PIDFILE" ] || return 1
    local pid
    pid=$(cat "$PIDFILE")
    kill -0 "$pid" 2>/dev/null && ps -p "$pid" -o args= 2>/dev/null | grep -q "watcher.py"
}

stop() {
    if running; then
        kill "$(cat "$PIDFILE")" && echo "Zatrzymano bota (PID $(cat "$PIDFILE"))"
        sleep 2
    else
        echo "Bot nie działa"
    fi
    rm -f "$PIDFILE"
}

case "${1:-start}" in
    stop) stop; exit 0 ;;
    restart) stop ;;
esac

if running; then
    echo "Bot już działa (PID $(cat "$PIDFILE"))"
    exit 0
fi

if [ "$(uname)" = "Darwin" ]; then
    # macOS: nie ma setsid ani zmiennych sesji Linuksa - wystarczy nohup
    nohup .venv/bin/python watcher.py >> data/watcher.log 2>&1 < /dev/null &
    echo $! > "$PIDFILE"
    echo "Uruchomiono bota (PID $!). Logi: tail -f data/watcher.log"
    exit 0
fi

# zmienne sesji pulpitu - potrzebne, gdy skrypt jest uruchamiany przez SSH
uid=$(id -u)
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$uid}"
export DISPLAY="${DISPLAY:-:0}"
export WAYLAND_DISPLAY="${WAYLAND_DISPLAY:-wayland-0}"
export DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=$XDG_RUNTIME_DIR/bus}"
if [ -z "${XAUTHORITY:-}" ]; then
    XAUTHORITY=$(ls "$XDG_RUNTIME_DIR"/.mutter-Xwaylandauth.* 2>/dev/null | head -1)
    export XAUTHORITY
fi

# Nikt nie jest zalogowany do pulpitu (np. zaraz po włączeniu komputera albo start przez SSH / cron)?
# Wtedy przeglądarka nie ma gdzie otworzyć okna - używamy wirtualnego ekranu Xvfb (pakiet xvfb).
disp=${DISPLAY#*:}
disp=${disp%%.*}
if [ ! -S "/tmp/.X11-unix/X$disp" ]; then
    if command -v Xvfb >/dev/null 2>&1; then
        export DISPLAY=:99
        unset WAYLAND_DISPLAY XAUTHORITY
        if [ ! -S /tmp/.X11-unix/X99 ]; then
            setsid nohup Xvfb :99 -screen 0 1366x768x24 -nolisten tcp >> data/xvfb.log 2>&1 < /dev/null &
            sleep 2
        fi
        echo "Brak zalogowanego pulpitu - bot pracuje na wirtualnym ekranie (Xvfb :99)"
    else
        echo "BŁĄD: nikt nie jest zalogowany do pulpitu, a nie ma wirtualnego ekranu."
        echo "Zaloguj się do pulpitu albo zainstaluj Xvfb:  sudo apt install -y xvfb"
        exit 1
    fi
fi

setsid nohup .venv/bin/python watcher.py >> data/watcher.log 2>&1 < /dev/null &
echo $! > "$PIDFILE"
echo "Uruchomiono bota (PID $!). Logi: tail -f data/watcher.log"
