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

## Web GUI (docker compose)

Stacja **Ubuntu 26.04, amd64**, Docker Engine + Compose v2. Panel działa jako root
w kontenerze `ubuntu:26.04`. Instalacja Dockera z oficjalnego repozytorium
([instrukcja Docker dla Ubuntu](https://docs.docker.com/engine/install/ubuntu/)):

```bash
sudo apt update
sudo apt install -y ca-certificates curl
sudo install -m 0755 -d /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
sudo chmod a+r /etc/apt/keyrings/docker.asc
sudo tee /etc/apt/sources.list.d/docker.sources >/dev/null <<EOF_DOCKER
Types: deb
URIs: https://download.docker.com/linux/ubuntu
Suites: resolute
Components: stable
Architectures: amd64
Signed-By: /etc/apt/keyrings/docker.asc
EOF_DOCKER
sudo apt update
sudo apt install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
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
  około 5 s, bez globalnego `partprobe`. `CYC_SMART=true` włącza `smartctl -H`
  z cache 5 minut; część mostków USB nie udostępnia SMART.
- Nazwa sdX służy wyświetlaniu. Rezerwacje używają WWN albo serialu. Dysk bez obu
  identyfikatorów lub ze zduplikowanym identyfikatorem jest widoczny, ale zablokowany.
  W kolejce dysk może zmienić sdX; w trakcie pracy zniknięcie, podmiana lub zmiana
  ścieżki kończy zadanie błędem. Odczyt co 2 s zostawia krótkie okno detekcji:
  **nie wyjmuj aktywnych dysków**, hot-swap wykonuj po zakończeniu zadania.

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
nie jest dostępny do wgrania. Tworzenie przez GUI zostawia znacznik
`.<nazwa>.cyc-incomplete` obok katalogu obrazu aż do poprawnego zakończenia;
przerwane kopie pozostają niedostępne także po wyczyszczeniu historii.
Panel nie weryfikuje sum kontrolnych całego obrazu.
Nie uruchamiaj równolegle niezależnych operacji CLI ani automatycznego montowania
dysków na stacji — blokady panelu obejmują tylko jego własne zadania. Anulowanie
w trakcie bootloadera może pozostawić montowania wewnątrz kontenera; przed ponowną
próbą zrestartuj kontener i sprawdź stan dysku.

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
walidowana i wymaga nieistniejącego katalogu. Jedyna dodatkowa zmiana silnika to
`CYC_SKIP_GLOBAL_REFRESH=true`: pomija globalny rescan/partprobe w procesach
uruchamianych przez GUI; odświeżanie własnego celu pozostaje aktywne. GUI używa
`CYC_CONFIG=/dev/null`, `BACKUP_DIR=/images` i `LOG_FILE=/dev/stderr`, aby nie czytać
lokalnej konfiguracji CLI i zbierać także stderr partclone/dd. Linie `[ERROR]`
traktuje jako błąd nawet przy kodzie 0 (obecny `clone` może tak zakończyć pracę).
Uruchamiaj **jeden worker** uvicorn; blokada pliku w `/data` chroni przed przypadkowym
uruchomieniem drugiej instancji na tych samych danych.

Testy nie skanują ani nie otwierają prawdziwych dysków. Atrapa silnika jest wskazana
przez `CYC_CLONER_BIN` wyłącznie w testach:

```bash
python3 -m venv .venv-web
.venv-web/bin/pip install -r web/requirements-test.txt
.venv-web/bin/python -m pytest web/tests -q
bash -n cyc-cloner.sh install.sh
# Jeśli zainstalowany:
shellcheck cyc-cloner.sh install.sh
```

Budowę obrazu i próbę sprzętową wykonaj na przeznaczonej do klonowania stacji.
