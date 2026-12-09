# Postawienie na VPS (zalecane: bez Dockera, Chrome na wirtualnym ekranie)

Na VPS bot działa 24 h na dobę. Uwaga: bid.cars, Copart i IAAI ostrzej traktują
adresy z serwerowni niż domowy internet - zrób najpierw próbne sprawdzenie (krok 5) i zobacz, co przechodzi.

## 1. Klucz SSH (raz, ze swojego komputera) - hasło roota wpisujesz sam

```bash
ssh-copy-id root@IP_VPS
```

## 2. Wyślij projekt i .env (ze swojego komputera)

```bash
rsync -av --exclude .venv --exclude data --exclude .playwright-mcp --exclude __pycache__ --exclude '*.patch' ./ root@IP_VPS:/opt/bidcars-watcher/
```

## 3. Instalacja (na VPS)

```bash
ssh root@IP_VPS 'bash /opt/bidcars-watcher/deploy/install-vps.sh'
```

Instaluje Google Chrome, wirtualny ekran (Xvfb), podgląd VNC i usługi systemd. Bota jeszcze nie włącza.

## 4. (Opcjonalnie) przenieś pamięć bota z innego komputera
Żeby bot nie wysłał wszystkiego od nowa, skopiuj `data/seen.db` z poprzedniej instalacji (najpierw ją zatrzymaj):

```bash
scp data/seen.db root@IP_VPS:/opt/bidcars-watcher/data/ && ssh root@IP_VPS 'chown bidcars:bidcars /opt/bidcars-watcher/data/seen.db'
```

## 5. Próbne sprawdzenie na sucho (nic nie wysyła)

```bash
ssh root@IP_VPS "sudo -u bidcars bash -c 'cd /opt/bidcars-watcher && DISPLAY=:99 .venv/bin/python watcher.py --once --dry-run 2>&1 | grep -E \"INFO|ERROR\"'"
```

## 6. Podgląd ekranu bota (weryfikacje, logowanie na bid.cars)
Na swoim komputerze otwórz tunel i zostaw okno terminala otwarte:

```bash
ssh -L 5900:localhost:5900 root@IP_VPS
```

Potem połącz się klientem VNC z `localhost:5900` (na macOS: Finder → Idź → Połącz z serwerem → `vnc://localhost:5900`). W drugim terminalu na VPS np.:

```bash
sudo -u bidcars bash -c 'cd /opt/bidcars-watcher && DISPLAY=:99 .venv/bin/python watcher.py --login'
```

## 7. Start na stałe
Jeśli bot działa też gdzie indziej, najpierw go tam wyłącz (dwa boty z jednym tokenem się gryzą). Potem na VPS:

```bash
systemctl enable --now bidcars-watcher && journalctl -u bidcars-watcher -f
```

Aktualizacja: `rsync` jak w kroku 2, potem `systemctl restart bidcars-watcher`.

---

# Alternatywa: Docker na VPS (Chromium bez okna)


## 1. Dane serwera
W panelu dostawcy VPS zapisz **adres IP** serwera i hasło root (albo dodaj swój klucz SSH). System: Ubuntu 22.04/24.04.

## 2. Bot Telegram (raz)
1. W Telegramie napisz do **@BotFather** → `/newbot` → skopiuj token.
2. Dodaj bota do swojej grupy i napisz w niej cokolwiek.
3. Otwórz w przeglądarce `https://api.telegram.org/bot<TOKEN>/getUpdates`, znajdź `"chat":{"id":-100...}`.

## 3. Przygotuj pliki na swoim komputerze
W folderze projektu: uzupełnij `.env` (wzór w `.env.example`) i `config.yaml`, potem sprawdź Telegram:

```bash
cp .env.example .env
```

```bash
.venv/bin/python watcher.py --test-telegram
```

## 4. Wyślij projekt na serwer (ze swojego komputera)

```bash
rsync -av --exclude .venv --exclude data --exclude .playwright-mcp --exclude __pycache__ ./ root@IP_SERWERA:/opt/bidcars-watcher/
```

## 5. Zainstaluj Dockera (na serwerze)

```bash
ssh root@IP_SERWERA
```

```bash
curl -fsSL https://get.docker.com | sh
```

(Jeśli przy zakładaniu VPS wybrałeś szablon „Ubuntu with Docker”, Docker już jest - pomiń.)

## 6. Uruchom

```bash
cd /opt/bidcars-watcher && docker compose up -d --build
```

```bash
docker compose logs -f
```

Kontener startuje sam po restarcie serwera (`restart: unless-stopped`).

## Codzienna obsługa
- Zmiana filtrów: edytuj `config.yaml` (na serwerze albo lokalnie i znowu `rsync`), potem
  `docker compose restart`. Nowe wyszukiwanie przy pierwszym przebiegu tylko zapamiętuje obecne auta.
- Aktualizacja skryptu: `rsync` jak w kroku 4, potem `docker compose up -d --build`.
- Logi: `docker compose logs --tail 100`.
- Stop: `docker compose down`.

## Przeglądarka: Google Chrome
Domyślnie na Linuksie/macOS bot używa oficjalnego Google Chrome (`BROWSER_CHANNEL=chrome` w `.env`),
bo działa stabilniej niż Chromium dołączony do Playwright.
Na Ubuntu/Mint/Debian skrypt `deploy/install-linux-desktop.sh` instaluje pakiet `google-chrome-stable`
(w Dockerze pozostaje bundlowany Chromium dzięki `BROWSER_CHANNEL=""`).
Aby wrócić do bundlowanego Chromium lokalnie, ustaw w `.env`: `BROWSER_CHANNEL=`.
