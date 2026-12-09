# Szczegółowa dokumentacja (PL)

> Ten plik opisuje konfigurację krok po kroku.

## Aukcje aut → Telegram

Regularnie sprawdza wyszukiwania na **bid.cars** (Copart i IAAI w USA), **Copart** (USA i Kanada) i **IAAI Kanada**
i wysyła na Telegram auta, które pojawiły się od ostatniego sprawdzenia (zdjęcie, przebieg w km,
silnik, uszkodzenie, dokument, cena, link). Bot tylko przegląda wyniki wyszukiwania i nie licytuje.

## Jak to działa

- bid.cars ładuje wyniki z wewnętrznego API JSON `https://bid.cars/app/search/request?...`.
  Skrypt otwiera stronę wyników w Chromium (Playwright) i wywołuje to samo API.
- Część filtrów idzie do bid.cars (marka, model, rocznik, przebieg, moc), reszta jest sprawdzana w skrypcie:
  - `keywords_any`: wersja w nazwie, np. `T5`, `B5` (całe słowo, więc `B5` nie złapie `B55`),
  - `exclude_damage`: np. `flood`, sprawdzane w uszkodzeniu, typie szkody i dokumencie,
  - przebieg: bid.cars podaje mile, skrypt przelicza na km; `999999` = nieznany (domyślnie pomijany).
- Przeglądane auta trafiają do `data/seen.db` (SQLite). Przy pierwszym uruchomieniu wyszukiwania skrypt
  tylko zapamiętuje to, co już jest, a powiadamia dopiero o nowych (`notify_on_first_run`).
- Gdy bid.cars nie odda danych, skrypt wysyła ostrzeżenie na Telegram (najwyżej raz na 6 h).

## Konfiguracja

1. Utwórz bota u [@BotFather](https://t.me/BotFather) i skopiuj token.
2. Dodaj bota do grupy i weź `chat_id` (np. wyślij coś w grupie i otwórz
   `https://api.telegram.org/bot<TOKEN>/getUpdates`).
3. `cp .env.example .env` i wpisz token oraz chat_id.
4. `cp config.example.yaml config.yaml` i ustaw wyszukiwania.

## Uruchomienie lokalnie

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt && .venv/bin/playwright install chromium
```

```bash
.venv/bin/python watcher.py --test-telegram
```

```bash
.venv/bin/python watcher.py --once --dry-run
```

```bash
.venv/bin/python watcher.py
```

Test offline na zapisanej odpowiedzi API (bez łączenia z bid.cars):

```bash
.venv/bin/python watcher.py --fixture tests/fixtures/volvo_search.json --dry-run --once
```

## Copart (copart.com: USA + Kanada)

Wyszukiwania z `sources: [copart]` biorą auta z copart.com - to jedno źródło ma loty z USA i z Kanady
(te same numery co copart.ca, więc `copart_ca` nie jest potrzebne). Wiadomość ma dopisek „🇺🇸 Copart USA”
albo „🇨🇦 Copart Canada”. Rocznik i przebieg są zawężane już po stronie Copart (mniej zapytań).

- **Przebieg**: auta z USA w milach (bot przelicza na km), z Kanady w km. Status „Not Actual” / nieznany
  przechodzi z ostrzeżeniem ⚠️; `copart: accept_not_actual_odometer: false` takie auta odrzuca.
- **Dokument** (`require_export_ok`) - USA: odpadają Certificate of Destruction, Junk, Parts only, Non-repairable,
  Bill of Sale, Dealer/Export only, Lien papers, MV-907A (lista `US_TITLE_RED`, te same kategorie co czerwony
  dokument na bid.cars). Salvage / Rebuildable / Clean title przechodzą. Kanada - patrz niżej.
- **Moc silnika**: Copart jej nie podaje, więc silnik rozpoznaje się po nazwie wersji (sekcja `copart: keywords_any` w wyszukiwaniu).

### Szczegóły dla aut z Kanady

Auta z Kanady przechodzą przez te same filtry. Różnice:

- **Wersje Audi** mają w Kanadzie inne nazwy: Komfort ≈ Premium, **Progressiv ≈ Premium Plus**, **Technik ≈ Prestige**.
- **Moc silnika** nie jest podawana, więc silnik rozpoznajemy po kodzie w nazwie
  (sekcja `copart: keywords_any: [...]` w wyszukiwaniu).
- **Przebieg** jest w km. Większość aut ma go oznaczonego jako „Not Actual” (niepotwierdzony) - przechodzą, ale
  w wiadomości jest ostrzeżenie. `copart: accept_not_actual_odometer: false` je odrzuca.
- **Stan**: Runs and Drives → „Run / Drive”, Engine Start Program → „Starts”, „Enhanced” = stan nieznany.
- **Dokument** (`require_export_ok`): odpadają tytuły typu Irrepairable / Non-repairable / Parts only / Scrap
  (lista `CA_TITLE_RED` w watcher.py, można ją nadpisać w `copart: title_exclude: [...]`).
  Salvage, „No Brand - Unfit”, „BOS”, „Gravement accidenté” przechodzą - sprawdź sam, czy pasują do rejestracji w PL.
- **Data aukcji**: auta z datą „Future” (nieustaloną) przy `max_days_ahead` są pomijane, dopóki Copart nie ustali daty.
- **Obserwowane** (❤️) działają tylko na bid.cars - pod autami z Copart jest tylko 🙈 i link do copart.com.
- Sprzedawcę Copart pokazuje rzadko, więc `exclude_sellers` działa tylko czasem.

Regulamin Copart pozwala korzystać z danych tylko do użytku osobistego, niekomercyjnego.
IAAI Canada nie jest obsługiwane: jej robots.txt zabrania botom korzystania z wyszukiwarki (`/Search/`).

## Grupa Telegram z wątkami i przyciskami

1. W Telegramie utwórz grupę, wejdź w jej ustawienia i włącz **Tematy** (Topics).
2. Dodaj bota do grupy jako **administratora** z uprawnieniami **Zarządzanie tematami** i **Usuwanie wiadomości**.
3. `TELEGRAM_CHAT_ID` w `.env` = ID tej grupy (zaczyna się od `-100...`).

Bot sam zakłada wątki: `🚗 <nazwa wyszukiwania>` dla każdego wyszukiwania z `config.yaml` i `⚠️ Alerty`
na ostrzeżenia (prośba o weryfikację, wylogowanie, błąd źródła). Gdy ktoś usunie wątek, bot założy go ponownie.

### Osobna grupa na markę (np. Toyota → RAV4, Camry)

Telegram nie ma wątków w wątkach, więc markę robi się osobną grupą: np. grupa „Toyota” z wątkami RAV4/Camry,
grupa „Honda” z wątkami CR-V/Civic. Grupy możesz zebrać w folder w Telegramie (Ustawienia → Foldery czatów).

1. Utwórz grupę marki, włącz Tematy i dodaj bota jako admina (jak wyżej).
2. Gdy bot działa, sam napisze w wątku `⚠️ Alerty` (w głównej grupie) nazwę i ID nowej grupy (`-100...`).
   (Podgląd `getUpdates` w przeglądarce przy działającym bocie nie pokaże wiadomości - bot odbiera je pierwszy.)
3. W wyszukiwaniu w `config.yaml` dopisz `telegram_chat_id: "-100..."` i nazwij je modelem, np. `name: "RAV4"`.

Wyszukiwania bez `telegram_chat_id` idą do głównej grupy (`TELEGRAM_CHAT_ID`), a alerty zawsze do wątku
`⚠️ Alerty` w głównej grupie. Przyciski działają we wszystkich grupach z `config.yaml`.

### Społeczność w grupie

Aby grupa działała jak uporządkowana społeczność bez spamu (wątki aut tylko do odczytu, otwarty `💬 Czat`, przypięty `📜 Regulamin` oraz prywatna akceptacja regulaminu przed wejściem):

1. **Uprawnienia bota (jako administrator w każdej grupie):**
   - **Zarządzanie tematami** (`can_manage_topics`)
   - **Usuwanie wiadomości** (`can_delete_messages`)
   - **Przypinanie wiadomości** (`can_pin_messages`)
   - **Dodawanie użytkowników** (`can_invite_users`, wymagane do zatwierdzania próśb o dołączenie przez link)
   Poprawność uprawnień sprawdzisz poleceniem `.venv/bin/python watcher.py --test-telegram`.
2. **Uprawnienia członków grupy:**
   - **Wysyłanie wiadomości: WŁĄCZONE** (żeby użytkownicy mogli pisać w wątku `💬 Czat`).
   - **Tworzenie tematów: WYŁĄCZONE** (nowe wątki zakłada wyłącznie bot, a wątki z autami od razu zamyka).
3. **Link zaproszenia:**
   - Podawaj ludziom link zaproszenia z włączoną opcją **„Zatwierdzanie przez administratora”** — wtedy bot wyśle nowej osobie regulamin prywatnie przed wpuszczeniem do grupy (osoby dodane ręcznie przez admina wchodzą bez akceptacji regulaminu).
4. **Kolejność wątków:**
   - Kolejności wątków bot nie ustawi przez API — przypnij ręcznie w aplikacji Telegram wątki `📜 Regulamin` i `💬 Czat` na górze listy.

Pod każdą ofertą są przyciski:
- **❤️ Obserwuj** / **💔 Usuń z Obserwowanych** - zmienia Obserwowane na koncie bid.cars (wymaga `--login`).
  Auto usunięte przyciskiem nie zostanie potem dodane automatycznie ponownie.
- **🙈 Nie interesuje** - usuwa wiadomość (i auto z Obserwowanych), a bot nie pokaże tego auta ponownie.
- **🔗 Otwórz na bid.cars**.

Kliknięcia są obsługiwane od razu, w przerwach między sprawdzeniami (bot otwiera wtedy na chwilę przeglądarkę).
Gdy bot akurat sprawdza bid.cars, kliknięcie zostanie wykonane zaraz po zakończeniu sprawdzania.
Bez Tematów (zwykła grupa albo kanał) wszystko idzie do jednego czatu; `telegram: topics: false` wyłącza wątki,
`buttons: false` przyciski.

## Obserwowane (serduszko na bid.cars)

Przy `add_to_watchlist: true` bot dodaje każde nowe pasujące auto do „Obserwowane” na Twoim koncie
(to samo co przycisk „Obserwuj” na stronie auta), a w wiadomości na Telegram dopisuje „❤️ Dodano do Obserwowanych”.

Jednorazowo zaloguj się w profilu przeglądarki bota (otworzy się okno; login i hasło wpisujesz sam):

```bash
.venv/bin/python watcher.py --login
```

Sesja zostaje w `data/browser-profile`. Gdy się wyloguje, bot wyśle na Telegram prośbę o ponowne `--login`
(najwyżej raz na 6 h), a powiadomienia o autach dalej będą przychodzić.

## Domowy komputer z Linuksem (zamiast VPS)

Skopiuj folder projektu na ten komputer (bez `.venv`) i uruchom w nim:

```bash
bash deploy/install-linux-desktop.sh
```

Skrypt instaluje biblioteki i Chromium, ustawia `HEADLESS=false` i dodaje bota do autostartu pulpitu
(logi w `data/watcher.log`). Na końcu wypisuje, co zostało do zrobienia (token, `--login`, autologowanie, cron).

Na komputerze z pulpitem `HEADLESS=false` oznacza, że bot pracuje w zwykłym oknie Chromium z domowego IP.

Ręczne sterowanie (np. przez SSH):

```bash
bash deploy/run-desktop.sh            # start (nie odpali drugiej kopii)
bash deploy/run-desktop.sh restart    # po zmianie config.yaml
bash deploy/run-desktop.sh stop
tail -f data/watcher.log              # podgląd
python watcher.py --chats             # grupy bota z ich ID
python watcher.py --test-telegram     # wiadomość testowa + sprawdzenie uprawnień bota w grupie
```

Pierwsze uruchomienie tylko zapamiętuje auta, które już pasują (i wysyła jedno podsumowanie) - potem idą tylko nowe.

## Serwer

Docker: `docker compose up -d --build` (config.yaml i .env obok docker-compose.yml, stan w `./data`).
Bez Dockera: `deploy/bidcars-watcher.service` dla systemd.
