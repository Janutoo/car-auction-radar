#!/usr/bin/env bash
# Instalacja bota na domowym komputerze z Linuksem i pulpitem (Ubuntu / Mint / Debian).
# Uruchom z folderu projektu:  bash deploy/install-linux-desktop.sh
# Robi: venv + biblioteki + Google Chrome (google-chrome-stable) / Chromium, HEADLESS=false w .env, autostart bota razem z pulpitem.
set -euo pipefail

cd "$(dirname "$0")/.."
DIR="$(pwd)"
echo "Folder projektu: $DIR"

if ! python3 -m venv --help >/dev/null 2>&1 || ! python3 -c "import ensurepip" >/dev/null 2>&1; then
    echo "Instaluję python3-venv (poprosi o hasło)..."
    sudo apt-get update && sudo apt-get install -y python3-venv
fi

[ -d .venv ] || python3 -m venv .venv
.venv/bin/pip install --upgrade pip >/dev/null
.venv/bin/pip install -r requirements.txt
if ! command -v google-chrome >/dev/null 2>&1 && ! command -v google-chrome-stable >/dev/null 2>&1; then
    if [ "$(uname -m)" = "x86_64" ]; then
        echo "Instaluję Google Chrome (google-chrome-stable) dla Playwright (może poprosić o hasło)..."
        TMP_DEB=$(mktemp /tmp/google-chrome-XXXXXX.deb)
        if command -v curl >/dev/null 2>&1; then
            curl -fsSL -o "$TMP_DEB" https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb
        else
            wget -qO "$TMP_DEB" https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb
        fi
        sudo apt-get update && sudo apt-get install -y "$TMP_DEB"
        rm -f "$TMP_DEB"
    else
        echo "UWAGA: Architektura $(uname -m) nie ma pakietu google-chrome-stable; instaluję Chromium z Playwright..."
        .venv/bin/playwright install --with-deps chromium
    fi
else
    echo "Google Chrome jest już zainstalowany."
fi

[ -f config.yaml ] || cp config.example.yaml config.yaml
if [ ! -f .env ]; then
    cp .env.example .env
    echo "Utworzono .env - uzupełnij TELEGRAM_BOT_TOKEN i TELEGRAM_CHAT_ID."
fi
# na komputerze z pulpitem bot pracuje w zwykłym oknie przeglądarki
if grep -q '^HEADLESS=' .env; then
    sed -i 's/^HEADLESS=.*/HEADLESS=false/' .env
else
    echo 'HEADLESS=false' >> .env
fi
mkdir -p data

mkdir -p "$HOME/.config/autostart"
cat > "$HOME/.config/autostart/bidcars-watcher.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=bid.cars watcher
Comment=Sprawdza bid.cars i wysyła nowe auta na Telegram
Exec=bash -c 'sleep 30; bash "$DIR/deploy/run-desktop.sh" start'
Terminal=false
X-GNOME-Autostart-enabled=true
EOF
echo "Dodano autostart: ~/.config/autostart/bidcars-watcher.desktop"

cat <<'EOF'

Gotowe. Dalej:
  1. Uzupełnij .env (token i ID grupy), potem sprawdź:  .venv/bin/python watcher.py --test-telegram
  2. Zaloguj się na bid.cars w oknie bota:              .venv/bin/python watcher.py --login
  3. Włącz automatyczne logowanie do pulpitu (Ustawienia -> Użytkownicy -> Automatyczne logowanie).
  4. Wyłączanie o 16:00:  sudo crontab -e  i dopisz linijkę:  0 16 * * * /sbin/shutdown -h now
  5. Wyloguj się i zaloguj (albo zrestartuj) - bot wystartuje sam po ~30 s.
Logi: tail -f data/watcher.log
EOF
