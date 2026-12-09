#!/usr/bin/env bash
# Instalacja bota na VPS (Ubuntu 22.04/24.04, x86_64) - bez Dockera, z prawdziwym Google Chrome w oknie
# na wirtualnym ekranie (Xvfb).
# Podgląd ekranu (do kliknięcia weryfikacji / logowania na bid.cars) przez VNC tunelowany po SSH.
#
# Uruchom jako root, w folderze z projektem (np. /opt/bidcars-watcher):
#   bash deploy/install-vps.sh
# Bota NIE włącza od razu - najpierw zrób próbne sprawdzenie (instrukcja na końcu).
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
    echo "Uruchom jako root: sudo bash deploy/install-vps.sh"
    exit 1
fi
cd "$(dirname "$0")/.."
DIR="$(pwd)"
BOT_USER=bidcars
echo "Folder projektu: $DIR"

apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y python3-venv python3-pip xvfb x11vnc wget ca-certificates \
    fonts-noto-color-emoji fonts-dejavu-core

if ! command -v google-chrome >/dev/null 2>&1 && ! command -v google-chrome-stable >/dev/null 2>&1; then
    echo "Instaluję Google Chrome..."
    TMP_DEB=$(mktemp /tmp/google-chrome-XXXXXX.deb)
    wget -qO "$TMP_DEB" https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb
    DEBIAN_FRONTEND=noninteractive apt-get install -y "$TMP_DEB"
    rm -f "$TMP_DEB"
fi

id "$BOT_USER" >/dev/null 2>&1 || useradd --create-home --shell /bin/bash "$BOT_USER"
mkdir -p "$DIR/data"
chown -R "$BOT_USER:$BOT_USER" "$DIR"

sudo -u "$BOT_USER" bash -c "cd '$DIR' && ([ -d .venv ] || python3 -m venv .venv) && .venv/bin/pip install -q --upgrade pip && .venv/bin/pip install -q -r requirements.txt"

[ -f "$DIR/config.yaml" ] || sudo -u "$BOT_USER" cp "$DIR/config.example.yaml" "$DIR/config.yaml"
if [ -f "$DIR/.env" ]; then
    # Chrome w oknie (na wirtualnym ekranie), nie w trybie bez okna
    if grep -q '^HEADLESS=' "$DIR/.env"; then sed -i 's/^HEADLESS=.*/HEADLESS=false/' "$DIR/.env"; else echo 'HEADLESS=false' >> "$DIR/.env"; fi
    chown "$BOT_USER:$BOT_USER" "$DIR/.env" && chmod 600 "$DIR/.env"
else
    echo "UWAGA: brak pliku .env - skopiuj go ze swojego komputera (token bota i ID grupy)."
fi

# wirtualny ekran :99, podgląd VNC tylko lokalnie (dostęp przez tunel SSH) i sam bot
cat > /etc/systemd/system/bidcars-xvfb.service <<EOF
[Unit]
Description=Wirtualny ekran dla bota (Xvfb :99)
After=network.target

[Service]
User=$BOT_USER
ExecStart=/usr/bin/Xvfb :99 -screen 0 1366x768x24 -nolisten tcp
Restart=always
Nice=10
MemoryMax=512M

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/bidcars-vnc.service <<EOF
[Unit]
Description=Podgląd wirtualnego ekranu bota (VNC tylko na localhost - przez tunel SSH)
After=bidcars-xvfb.service
Requires=bidcars-xvfb.service

[Service]
User=$BOT_USER
ExecStart=/usr/bin/x11vnc -display :99 -localhost -forever -shared -nopw -quiet
Restart=always

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/bidcars-watcher.service <<EOF
[Unit]
Description=Bot aukcji aut -> Telegram
After=network-online.target bidcars-xvfb.service
Wants=network-online.target
Requires=bidcars-xvfb.service

[Service]
User=$BOT_USER
WorkingDirectory=$DIR
Environment=DISPLAY=:99
ExecStart=$DIR/.venv/bin/python watcher.py
Restart=always
RestartSec=60
# bot nie może zabrać zasobów innym projektom na serwerze: niższy priorytet i twarde limity
Nice=10
IOSchedulingClass=idle
CPUQuota=200%
MemoryHigh=2500M
MemoryMax=3G

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now bidcars-xvfb.service bidcars-vnc.service

cat <<EOF

Gotowe (bot jeszcze NIE działa). Dalej:

1. Próbne sprawdzenie na sucho (nic nie wysyła do grupy) - pokaże, które źródła przechodzą:
   sudo -u $BOT_USER bash -c 'cd $DIR && DISPLAY=:99 .venv/bin/python watcher.py --once --dry-run 2>&1 | grep -E "INFO|ERROR"'

2. Podgląd ekranu bota (np. do kliknięcia weryfikacji albo logowania na bid.cars):
   na swoim komputerze:  ssh -L 5900:localhost:5900 root@IP_VPS
   potem klient VNC -> localhost:5900
   a na VPS np.: sudo -u $BOT_USER bash -c 'cd $DIR && DISPLAY=:99 .venv/bin/python watcher.py --login'

3. Gdy wszystko gra - WYŁĄCZ bota na innych komputerach (dwa boty z tym samym tokenem się gryzą), potem:
   systemctl enable --now bidcars-watcher
   journalctl -u bidcars-watcher -f        (albo: tail -f $DIR/data/watcher.log)
EOF
