Testy panelu
===========

`python -m pytest` sprawdza m.in. publiczne zasoby, strukturę tabel, logo,
favicon i zgodność HTML z CSP. Użyj środowiska opisanego w głównym README:

```sh
.venv-web/bin/python -m pytest -q
```

Testy zachowania interfejsu uruchamiają prawdziwy Chromium z produkcyjnymi
plikami statycznymi i CSP. API jest symulowane: testy nie dotykają dysków.
Obejmują sortowanie, stany, postęp, wybór dysków, wymianę urządzenia,
przewijanie, fokus i rozwinięcia podczas odświeżania co 2 s, potwierdzenie
TAK, kopiowanie SERIAL, logowanie i istniejące operacje API.

Potrzebne są Node.js >= 20, Playwright i Chromium. Zależności testowe można
zainstalować poza repozytorium (frontend nadal nie ma zależności ani budowania):

```sh
npm install --prefix /tmp/cyccloner-frontend-tests playwright
/tmp/cyccloner-frontend-tests/node_modules/.bin/playwright install chromium
NODE_PATH=/tmp/cyccloner-frontend-tests/node_modules node --test web/tests/frontend.test.cjs
```

Na minimalnym Linuksie potrzebne są też biblioteki systemowe przeglądarki
(`playwright install-deps chromium`). Zmienna `CYC_TEST_CHROMIUM` pozwala
wskazać już zainstalowany plik wykonywalny Chromium. Opcjonalne
`CYC_TEST_SCREENSHOTS=/tmp/cyccloner-panel` zapisuje zrzuty widoku o szerokości
390, 1366 i 1920 px. Żaden test nie wymaga Dockera.
