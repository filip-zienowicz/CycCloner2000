# CycCloner2000

Masowy kloner dyskow po partycjach. Robisz jeden obraz dysku wzorcowego, przenosisz go na hosty klonujace i odtwarzasz rownolegle na wiele dyskow.

Obslugiwane uklady:

- Windows only
- Linux only
- Windows + Linux na jednym dysku

## Pliki

- `cyc-cloner.sh` - glowne narzedzie do clone/restore.
- `install.sh` - instalacja zaleznosci i tuning hosta klonujacego.
- `cyccloner.conf` - lokalna konfiguracja sciezek i zachowania skryptu.

## Instalacja hosta klonujacego

```bash
sudo ./install.sh
```

Installer uzywa nieinteraktywnych pakietow GRUB (`grub-efi-amd64-bin`, `grub-pc-bin`), zeby live system nie pytal o docelowy dysk podczas instalacji. Jesli paczki sa juz zainstalowane i chcesz tylko poprawic limity systemowe:

```bash
sudo ./install.sh --no-packages
```

Installer kopiuje domyslna konfiguracje do `/etc/cyccloner2000.conf`, jezeli ten plik jeszcze nie istnieje.

## Konfiguracja

Najwazniejsze ustawienie to katalog obrazow:

```bash
BACKUP_DIR="/root/images"
```

Mozesz zmienic je w:

- `./cyccloner.conf` - konfiguracja obok skryptu,
- `/etc/cyccloner2000.conf` - konfiguracja systemowa,
- pliku podanym przez `CYC_CONFIG=/sciezka/do/pliku.conf`.

Przykladowo:

```bash
sudo CYC_CONFIG=/mnt/clone/cyccloner.conf ./cyc-cloner.sh list-backups
```

## Szybki workflow

1. Przygotuj dysk wzorcowy i upewnij sie, ze bootuje.
2. Zrob obraz:

```bash
sudo ./cyc-cloner.sh clone sda
```

Obrazy trafiaja do katalogu ustawionego w `BACKUP_DIR`.

3. Przywroc obraz na jeden dysk:

```bash
sudo ./cyc-cloner.sh restore sda_20260513_120000 sdb
```

4. Przywroc obraz na wiele dyskow rownolegle:

```bash
sudo ./cyc-cloner.sh restore-many sda_20260513_120000 sdb sdc sdd sde sdf
```

Nie trzeba osobno uruchamiac `partprobe`. Skrypt automatycznie robi rescan/partprobe/udev settle przed clone/restore oraz po odtworzeniu tablicy partycji.

Mozesz podac pelna sciezke do obrazu zamiast samej nazwy katalogu.

## Boot po klonowaniu

Skrypt zapisuje w metadanych typ obrazu (`WINDOWS`, `LINUX`, `MIXED`) oraz tryb bootowania (`UEFI` albo `BIOS`). Po restore:

- Windows UEFI: sprawdza `EFI/Microsoft/Boot/bootmgfw.efi` i tworzy fallback `EFI/BOOT/BOOTX64.EFI`.
- Linux UEFI: instaluje GRUB z `--removable --no-nvram`.
- Windows + Linux: instaluje GRUB, wlacza `os-prober` i zachowuje Windows Boot Manager.
- BIOS/MBR: odtwarza boot code MBR z obrazu.

Domyslnie GPT GUID-y sa zachowywane, bo Windows BCD i Linux `/etc/fstab` moga sie na nich opierac. Jezeli potrzebujesz losowac GPT GUID-y po restore:

```bash
sudo RANDOMIZE_GPT_GUIDS=true ./cyc-cloner.sh restore-many obraz sdb sdc sdd
```

Wpisy EFI NVRAM sa domyslnie pomijane, bo przy masowym klonowaniu zapisalyby sie w komputerze klonujacym, nie w docelowych PC. Jezeli testujesz boot na tej samej maszynie:

```bash
sudo CREATE_EFI_NVRAM_ENTRY=true ./cyc-cloner.sh restore obraz sdb
```

## Komendy pomocnicze

```bash
sudo ./cyc-cloner.sh list-disks
sudo ./cyc-cloner.sh list-backups
sudo ./cyc-cloner.sh menu
sudo ./cyc-cloner.sh --help
```

## Instalacja na serwerze (jednym poleceniem)

Na stacji Ubuntu 26.04:

```bash
curl -fsSL https://raw.githubusercontent.com/filip-zienowicz/CycCloner2000/main/deploy/install-server.sh | sudo bash
```

Instalator doinstaluje `docker.io` i `docker-compose-v2`, zapyta o hasło panelu
(login `admin`), wygeneruje losowy `CYC_SECRET` i uruchomi obraz GHCR oraz timer.
Hasło można też przekazać przez env `CYC_PASSWORD`; opcjonalnie `SENTRY_DSN`.
Pliki i dane trafiają do `/opt/cyccloner`; konfiguracja jest w `.env` (tryb 600).
Ponowne uruchomienie zachowuje hasło, klucz i działającą stację. Po instalacji
ustaw magazyn `IMAGES_DIR` i ochronę dysków w `.env`, sprawdź oznaczenia w panelu
pod `http://ADRES_STACJI:8080` przed pierwszym klonowaniem.

## Aktualizacje automatyczne

Timer `cyccloner-update.timer` co 15 minut pobiera obraz
`ghcr.io/filip-zienowicz/cyccloner2000:latest` oraz pliki compose/deploy z gałęzi
`main`. Pliki podmienia po sprawdzeniu składni skryptów i `docker compose config -q`;
`.env` i dane pozostają zachowane. Zadania queued/running/cancelling odkładają
aktualizację; działający kontener bez odpowiedzi API również ją blokuje.
Kontener zatrzymany zostanie uruchomiony. Sprawdzenie `/api/busy` odbywa się przez
`docker compose exec` na loopback wewnątrz kontenera, bez logowania.

Logi: `journalctl -u cyccloner-update.service` lub `journalctl -t cyccloner-update`.
Ręczne sprawdzenie: `sudo systemctl start cyccloner-update.service`.
Wyłączenie: `sudo systemctl disable --now cyccloner-update.timer`.
`CYC_TAG=sha-…` w `.env` przypina obraz; lokalny build nadal jest możliwy przez
`docker compose up -d --build` (repozytorium z Dockerfile).
Publikacja obrazu w GitHub Actions następuje po testach, z tagiem `latest`, `sha-…`
i wersją commita w `CYC_VERSION`.

## Raportowanie błędów (GlitchTip)

Domyślnie wyłączone. W `.env` ustaw `SENTRY_DSN` projektu GlitchTip/Sentry,
`SENTRY_ENVIRONMENT=production` i `CYC_STATION` (hostname stacji; instalator go wpisuje).
Zastosuj konfigurację przez `docker compose up -d` przy wolnej stacji.
Raporty zawierają wyjątki FastAPI i błędy zadań: obraz, SERIAL/WWN, model, rozmiar,
etap, partycję, kod wyjścia i ostatnie 30 linii logu. Wersja pochodzi z obrazu
(`ARG CYC_VERSION` przy lokalnym buildzie). Te same błędy grupują się niezależnie
od numeru dysku i liczb w komunikacie; konkretny dysk widać w tagach.

Anulowanie przez operatora nie jest zgłaszane. Restart, utrata dysku oraz awaria
wykrywania utrzymująca się co najmniej 30 s to ostrzeżenia (wykrywanie: raz na epizod).
Wysyłka działa w tle; brak sieci nie blokuje klonowania. Filtr usuwa ciasteczka,
Authorization/Cookie, body, IP klienta i hasło; lokalne zmienne i tracing są wyłączone.
Konfiguracja SDK: [dokumentacja Sentry](https://docs.sentry.io/platforms/python/configuration/options/).

## Web GUI (docker compose)

Stacja **Ubuntu 26.04, amd64**, Docker Engine + Compose v2. Panel działa jako root
w kontenerze `ubuntu:26.04`. Docker z pakietów Ubuntu:

```bash
sudo apt update && sudo apt install -y docker.io docker-compose-v2
sudo systemctl enable --now docker
```

W katalogu repozytorium:

```bash
cp .env.example .env
chmod 600 .env
# Edytuj .env: ustaw CYC_PASSWORD, IMAGES_DIR i zalecany CYC_SECRET
# Klucz można wygenerować: openssl rand -hex 32
mkdir -p images data
sudo docker compose up -d --build
```

Następne uruchomienia: `sudo docker compose up -d`. Adres:
`http://ADRES_STACJI:8080` (port zmienia `CYC_PORT`). Domyślny login: `admin`.
Brak hasła blokuje start; puste `CYC_SECRET` daje losowy klucz i wylogowanie po
restarcie. Sesja trwa 12 godzin, ciasteczko ma HttpOnly i SameSite=Strict;
limit logowania: 5 prób/minutę/IP. Nie ma domyślnego hasła.

- **Kopia:** wybierz niezamontowany dysk wzorcowy i nazwę obrazu, np. `win11_v1`.
  Nazwa ma 1–96 znaków ASCII (litery, cyfry, `_`, `.`, `-`), zaczyna się literą,
  cyfrą lub `_`, bez `..`. Istniejącego obrazu nie można nadpisać.
- **Wgranie:** wybierz obraz i kafelki celów albo „Zaznacz wszystkie wolne”.
  Potwierdzenie pokazuje nazwę sdX, SERIAL, model i rozmiar; wymaga wpisania `TAK`.
  Backend ponownie sprawdza tożsamość, ochronę, montowania i pojemność przed startem.
  Każdy cel dostaje osobny proces `restore`, log i kod wyjścia. Domyślnie działa
  maks. 8 procesów; pozostałe zadania czekają w kolejce z rezerwacją dysku.
- Kafelki pokazują postęp bieżącej partycji, etap i czas. Błąd pozostaje przy dysku
  i w historii razem z SERIAL/WWN; można rozwinąć ostatnie 20 linii i pobrać pełny log.
  „Anuluj” wymaga `TAK`, wysyła SIGTERM do grupy procesów i po 3 s SIGKILL.
- Stan i logi są w `./data` (`jobs.json`, `logs/*.log`), obrazy w `IMAGES_DIR`.
  Po restarcie niedokończone zadania dostają BŁĄD „przerwane restartem”.
  Ekran pokazuje aktywne i ostatnie 50 zakończonych zadań.
  „Wyczyść zakończone” usuwa ich historię i logi. Logi zadań nie są automatycznie
  rotowane; rotacja `json-file` dotyczy logów serwera.
- Lista dysków odświeża się co 2 s; skan SCSI i `udevadm settle` działają w tle co
  około 5 s, bez globalnego `partprobe`. Timeout `lsblk` wynosi 20 s; pojedynczy
  błąd pokazuje ostrzeżenie, a utrata odczytu przez co najmniej 30 s przerywa zadania.
  `CYC_SMART=true` włącza `smartctl -H`
  z cache 5 minut; część mostków USB nie udostępnia SMART.
- Nazwa sdX służy wyświetlaniu. Rezerwacje używają WWN albo serialu. Dysk bez obu
  identyfikatorów lub ze zduplikowanym identyfikatorem jest widoczny, ale zablokowany.
  W kolejce dysk może zmienić sdX; w trakcie pracy zniknięcie, podmiana lub zmiana
  ścieżki potwierdzone w dwóch kolejnych odczytach kończy zadanie błędem.
  Odczyt co 2 s (dłużej przy obciążeniu) zostawia okno detekcji:
  **nie wyjmuj aktywnych dysków**, hot-swap wykonuj po zakończeniu zadania.

### Pendrive'y

Paczki umieszczaj ręcznie w `/opt/cyccloner/images/usb-paczki/<nazwa>/`
(wewnątrz kontenera: `/images/usb-paczki/<nazwa>/`; przy innym `IMAGES_DIR`
użyj tego magazynu). Przykład, osobno dla `cycek-1` i `cycek-2`:

```sh
rsync -r ./INF02/ operator@cycek-1:/opt/cyccloner/images/usb-paczki/INF02/
```

W sekcji **Pendrive'y** wybierz paczkę lub „(pusta — tylko sformatuj)”,
FAT32 (domyślnie), NTFS albo exFAT, zaznacz nośniki i kliknij **Przygotuj**.
Lista paczek podaje rozmiar, liczbę plików i największy plik. Puste katalogi
są kopiowane; dowiązania i pliki specjalne są odrzucane. Nie zmieniaj paczki
podczas zadań. Etykieta `EGZAMIN-{n}` daje kolejne numery od pola „Numer startowy”
(domyślnie 1), według kolejności zaznaczania. Podgląd i potwierdzenie `TAK`
pokazują docelowe etykiety, SERIAL i listę dysków do wyczyszczenia.

FAT32: etykieta maks. 11 znaków ASCII, automatycznie wielkie litery;
NTFS: 32, exFAT: 15 jednostek UTF-16, bez znaków niedozwolonych.
FAT32 odrzuca pliki od 4 GiB. Walidacja pojemności zostawia zapas na metadane
systemu plików (co najmniej 32 MiB lub 2% nośnika); min. nośnik 64 MiB,
maksimum według zakresu MBR. SATA/NVMe i chronione dyski systemu/magazynu
nie trafiają na listę USB. Wymagany jest jednoznaczny SERIAL/WWN.
Montowania w kontenerze zostają odmontowane; montowania hosta trzeba odmontować
na hoście. Aktywne LVM/RAID/crypt blokują przygotowanie.

Każdy nośnik ma osobne zadanie, postęp, log i wynik OK/BŁĄD z SERIAL w historii
`jobs.json`; wspólny limit `CYC_MAX_PARALLEL` obejmuje też klonowanie/restore.
Błędy korzystają z istniejącego raportowania GlitchTip. Operacja usuwa sygnatury,
zeruje pierwsze i ostatnie 16 MiB, tworzy MBR z jedną partycją i formatuje ją.
To nie jest pełne, bezpieczne wymazanie danych całego nośnika. Po kopiowaniu
wykonuje `sync`, ponowne montowanie do odczytu, porównanie list plików/katalogów
i SHA-256, następnie odmontowanie. Nie wyjmuj nośników przed końcem zadania.

Próba ręczna na stacji z nowo zbudowanym obrazem:

1. Wgraj małą paczkę z plikiem, podkatalogiem i pustym katalogiem; podłącz dwa
   przeznaczone do wyczyszczenia pendrive'y. Sprawdź modele, SERIAL i etykiety.
2. Zaznacz je w odwrotnej kolejności listy, ustaw `EGZAMIN-{n}` od 9 i FAT32.
   Sprawdź podgląd `EGZAMIN-9`/`EGZAMIN-10`, listę potwierdzenia i wpisz `TAK`.
3. Poczekaj na dwa wyniki OK, sprawdź logi weryfikacji, odłącz i podłącz nośniki
   ponownie; sprawdź etykiety, zawartość i pusty katalog na innym komputerze.
4. Powtórz dla NTFS, exFAT oraz opcji pustej. Sprawdź odmowę FAT32 dla pliku
   ≥4 GiB, za długiej etykiety i paczki większej niż wybrany nośnik.

### Ochrona dysków i bezpieczeństwo

Wystawiaj panel wyłącznie w zaufanym LAN-ie. **`privileged: true` i dostęp do
`/dev` oznaczają uprawnienia roota hosta**, włącznie z możliwością zniszczenia
wszystkich danych. HTTP nie szyfruje hasła; dla niezaufanej sieci użyj HTTPS przez
reverse proxy i `CYC_COOKIE_SECURE=true`. Uvicorn nie ufa nagłówkom proxy dla limitu
logowania (za proxy wszystkie próby liczą się pod adresem proxy).

Compose udostępnia `/proc` hosta jako `/host/proc:ro`; backend czyta montowania
PID 1 hosta oraz kontenera i mapuje urządzenia przez sysfs, także partycje,
LVM i MD RAID. Dyski zawierające `/`, `/images` lub `/data` są SYSTEMOWE;
zamontowane partycje hosta również blokują wybór. W szczególnych konfiguracjach
(np. wielourządzeniowy Btrfs, ZFS, nietypowy root) wpisz **wszystkie** dyski systemu
i magazynu w `CYC_PROTECTED_SERIALS` (SERIAL lub WWN, oddzielone przecinkiem).
`CYC_PROTECTED_DISKS=sda,nvme0n1` jest alternatywą, ale sdX może zmienić się po
hot-swap. Bez rozpoznania systemowego dysku lub jawnej konfiguracji ochrona blokuje
wszystkie operacje. Sprawdź oznaczenia SYSTEMOWY przed pierwszym użyciem.

Obrazy przechowuj na zamontowanym magazynie niewybieranym do klonowania. Obraz
bez metadanych, pojemności źródła, tablicy partycji lub kompletu plików partycji
nie jest dostępny do wgrania. Skrypt tworzy `backup.incomplete` w katalogu obrazu, a po sukcesie
zapisuje `backup.complete` i usuwa znacznik niekompletności. Format 3 wymaga
znacznika ukończenia; stare obrazy bez znacznika są dostępne po sprawdzeniu
metadanych, tablicy, mapowania i wszystkich partycji. Stary znacznik GUI
`.<nazwa>.cyc-incomplete` nadal blokuje niedokończone kopie. Wyczyszczenie historii
nie zmienia kompletności obrazu.
Panel nie weryfikuje sum kontrolnych całego obrazu.
Nie uruchamiaj równolegle niezależnych operacji CLI ani automatycznego montowania
dysków na stacji — blokady panelu obejmują tylko jego własne zadania. Skrypt sprząta montowania przez trap;
po wymuszonym SIGKILL sprawdź stan dysku przed ponowną próbą.

### Zasoby i tuning

`CYC_CPUS=4.0`, `CYC_MEM_LIMIT=4g`, `CYC_MEMSWAP_LIMIT=4g` ograniczają całą usługę,
łącznie z partclone/pigz; równe limity pamięci i memory+swap wyłączają swap.
`CYC_PIGZ_THREADS=2` ogranicza wątki każdego pigz. Dostosuj równoległość do liczby
portów, przepustowości magazynu i RAM. **Page cache wlicza się do pamięci cgroup v2**;
kernel odzyskuje cache pod presją, ale brudne strony i pamięć procesów nadal mogą
spowodować OOM. `docker stats` na Linuxie odejmuje część cache, więc nie pokazuje
wprost wartości całego rozliczenia cgroup. 4 GiB to punkt wyjścia, nie gwarancja dla
każdego zestawu dysków. Przy OOM zmniejsz równoległość lub zwiększ oba limity.
Źródła: [limity Docker](https://docs.docker.com/engine/containers/resource_constraints/),
[pamięć cgroup v2](https://www.kernel.org/doc/html/latest/admin-guide/cgroup-v2.html),
[docker stats](https://docs.docker.com/reference/cli/docker/container/stats/).

Opcjonalny tuning **hosta**, bez instalowania pakietów klonera:
`sudo ./install.sh --host-only`. Podobnie jak `--no-packages`, pomija pakiety;
dodatkowo pomija kopiowanie konfiguracji CLI. Zmienia limity sesji,
logind i sysctl; Docker ma dodatkowo własne `ulimits` i `pids_limit` w Compose.
Skryptu instalacyjnego nie uruchamia się w obrazie.

### CLI i testy

Dotychczasowe komendy CLI działają dalej. Dodatkowo:

```bash
sudo ./cyc-cloner.sh clone sda moja_kopia
```

Bez drugiego argumentu nazwa nadal ma format `<dysk>_<data>`. Jawna nazwa jest
walidowana i wymaga nieistniejącego katalogu (także domyślna nazwa nie nadpisuje obrazu).

`CYC_SKIP_GLOBAL_REFRESH=true`: pomija globalny rescan/partprobe w procesach
uruchamianych przez GUI; odświeżanie własnego celu pozostaje aktywne. GUI używa
`CYC_CONFIG=/dev/null`, `BACKUP_DIR=/images` i `LOG_FILE=/dev/stderr`, aby nie czytać
lokalnej konfiguracji CLI i zbierać także stderr partclone/dd. Linie `[ERROR]`
traktuje jako błąd także przy kodzie 0. Skrypt zwraca błąd po nieudanej partycji.
Uruchamiaj **jeden worker** uvicorn; blokada pliku w `/data` chroni przed przypadkowym
uruchomieniem drugiej instancji na tych samych danych.

Testy nie skanują ani nie otwierają prawdziwych dysków. Atrapa silnika jest wskazana
przez `CYC_CLONER_BIN` wyłącznie w testach:

```bash
python3 -m venv .venv-web
.venv-web/bin/pip install -r web/requirements-test.txt
.venv-web/bin/python -m pytest web/tests -q
for script in cyc-cloner.sh install.sh deploy/*.sh tests/*.sh; do bash -n "$script"; done
bash tests/parsing.sh && bash tests/engine-web.sh
# Jeśli zainstalowany:
shellcheck -S warning cyc-cloner.sh install.sh deploy/*.sh tests/*.sh
```

Budowę obrazu i próbę sprzętową wykonaj na przeznaczonej do klonowania stacji.
