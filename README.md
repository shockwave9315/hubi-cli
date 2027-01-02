# Hubi

Menu po SSH do pracy z agentami w repozytoriach. Uruchamia Claude Code, Codexa
i zwykłe terminale tak, żeby przeżywały rozłączenie: każda sesja działa we
własnym scope `systemd --user` i własnej sesji tmux, a SSH i samo menu można w
każdej chwili zamknąć.

```text
 HUBI v8  ● runtime OK                                      00:24

 AGENCI I TERMINALE  3
 1  ✳  claude/1          hubi-cli        pracuje ◐         18 min
       Poprawka menu
 2  >_ codex/cp5         praca           czeka             2 h 05
 3  $  terminal/1        praca           działa             6 min

 REPOZYTORIA  7
 ·  hubi-cli              main             ✳ 1
 ·  praca                 cp5-timer-trip   >_ cp5  $ 1
 ───────────────────────────────────────────────────────────────
 1-9 wejdź  l Claude  c Codex  t terminal  d zatrzymaj
 i szczegóły  r repo  g GitHub  ? pomoc  q shell  x rozłącz
```

Aktualna wersja to **v8**: Python 3.11+, sama biblioteka standardowa. Pakiet,
katalogi i usługi nazywają się dalej `hubi6`. Skrypt `hubi` w katalogu głównym to poprzednia wersja v5 w Bashu,
zostawiona na wypadek wycofania zmian ([opis v5](docs/v5/README.md)).

## Co potrafi

- Sesje przeżywają zerwanie SSH, zamknięcie menu i odpięcie klienta tmux.
- Jeden klawisz na akcję, bez Entera. Mieści się na ekranie telefonu (65 kolumn).
- Lista pokazuje, który agent pracuje, a który czeka, razem z tematem rozmowy.
  „pyta Cię” znaczy, że Claude stoi na swoim oknie wyboru (np. jak wznowić
  długą rozmowę) i czeka na Twoją decyzję; Hubi nie odpowiada za Ciebie.
- Pliki tworzone w sesji dostają takie uprawnienia jak w shellu, z którego ją
  uruchomiono (ten sam `umask`).
- Zatrzymanie sesji kończy cały jej cgroup, więc nie zostają procesy potomne.
- Po `exit` albo `/exit` wracasz do menu. Terminal po `exit` sprząta się sam,
  z dowolnym kodem wyjścia (menu podaje kod, jeśli nie był 0). Agent zakończony
  błędem zostaje do obejrzenia, tak samo jak terminal zabity sygnałem albo taki,
  który padł już przy starcie.
- Lista repozytoriów z GitHuba z klonowaniem.
- Terminal albo agent poza repozytorium, w katalogu domowym (`h`): trwała
  powłoka do zwykłej pracy na devboksie, do której wracasz jak do każdej sesji.
- Strażnik limitu Codexa widoczny i sterowany bez agenta (`s`, `hubi guard`):
  stan, CP, cel, progi, wersja, log; zmiana CP, celu, progów i wersji jednym
  poleceniem. Sam strażnik jest w repozytorium (`guard/`, instalacja
  `bash guard/install.sh`).

Restart maszyny kończy sesje. Po `hubi restore on` wracają same, każda do swojej
rozmowy; bez tego rozmowę wznowisz klawiszem `r` przy starcie.

## Wymagania

- Linux z `systemd --user` i włączonym linger: `sudo loginctl enable-linger $USER`
  (raz; to jedyny krok z sudo)
- Python 3.11 lub nowszy (Debian 12 i Ubuntu 24.04 mają; Ubuntu 22.04 ma za stary),
  tmux jako `/usr/bin/tmux`, `git`, `make`
- zalogowany `claude` albo `codex` w PATH; wystarczy jeden z nich
- `node` i `npm`, jeśli używasz Codexa: Hubi aktualizuje go przez `npm install -g`.
  Musi się to udawać bez sudo, czyli npm z nvm albo z własnym katalogiem
  (`npm config set prefix ~/.npm-global` i `~/.npm-global/bin` w PATH)
- PATH do `claude`, `codex` i `node` wpisany w `~/.profile`, nie w `~/.bashrc` (nvm
  dopisuje się do `~/.bashrc`, więc przenieś jego linie). Inaczej sesje nie wrócą po
  restarcie. Sprawdzenie: `bash -lc 'command -v claude codex node'`
- `gh` z zalogowanym kontem, jeśli chcesz listę z GitHuba i nowe repo z menu

Używane na co dzień na Debianie 13 z tmux 3.7, Claude Code 2.1.358 i Codexem 0.180.
Na starszych Claude Code i Codexie mogą nie działać flagi, z którymi Hubi je uruchamia.

> **Uprawnienia.** Hubi uruchamia Claude z `--permission-mode bypassPermissions`:
> Claude wykonuje polecenia i zmienia pliki **bez pytania**, z prawami Twojego konta.
> To wygodne na osobnej maszynie do pracy, a ryzykowne na komputerze z prywatnymi
> danymi. Jeśli wolisz, żeby pytał, zapisz po instalacji, a przed pierwszą sesją, w
> `~/.config/hubi6/config.toml`:
>
> ```toml
> [agents]
> claude = ["claude"]
> ```

## Instalacja

Jako zwykły użytkownik (instalatora nie uruchamiaj przez sudo):

```console
git clone https://github.com/shockwave9315/hubi-cli ~/repos/hubi-cli
cd ~/repos/hubi-cli
make build
python3 dist/hubi6/install.py install --as-hubi
```

Wyloguj się i zaloguj ponownie: na świeżym koncie `~/.local/bin` trafia do PATH
dopiero wtedy. Zaloguj się wprost przez SSH; po `su` i `sudo -u` nie ma sesji
systemd. Potem sprawdź:

```console
hubi doctor
```

Ma pokazać `PASS`. Brak drugiego agenta i `gh` nie przeszkadza.

Po instalacji warto włączyć (każde osobno, wszystko jest domyślnie wyłączone):

```console
hubi restore on              # sesje wracają same po restarcie hosta
hubi codex-resume on         # tylko z Codexem: rusza sam po odnowieniu limitu
hubi codex-update timer on   # tylko z Codexem: aktualizuje się; bez tego zostaje na starej wersji
```

Instalator zakłada:

| Co | Gdzie |
|---|---|
| polecenia `hubi` i `hubi6` | `~/.local/bin` |
| pakiet | `~/.local/lib/hubi6` |
| konfiguracja tmux | `~/.config/hubi6/tmux.conf` |
| usługa | `hubi6-tmux.service` (użytkownika) |

Bez `--as-hubi` powstaje tylko polecenie `hubi6`. Instalator odmawia, gdy bundle
zbudowano z niezacommitowanych zmian, gdy działa jeszcze v5 albo gdy istnieje
jakakolwiek sesja Hubi.

### Aktualizacja

```console
hubi update
```

Albo `u` w menu, które samo pokaże, że na GitHubie jest nowsza wersja. (Hubi
starsze niż 8.1 nie zna tego polecenia; ostatni raz: `cd ~/repos/hubi-cli && git pull && make upgrade`.)

Hubi pobierze najnowszą wersję z GitHuba, zatrzyma sesje, wgra ją i uruchomi każdą z powrotem w jej
rozmowie; terminale startują od nowa. Gdy któraś sesja pracuje, czeka na Twój wybór
albo ma coś uruchomionego w tle, nic się nie zatrzyma i zobaczysz jej nazwę.
Tekst wpisany i niewysłany przepada, tak samo budziki i czekania ustawione przez
sesję (np. „sprawdź za godzinę”): tego Hubi nie widzi, więc przypomnij jej o nich.

- `hubi update --now`: nie czekaj na pracujące sesje, ich bieżąca praca się urwie
- `hubi update --back`: wróć do wersji sprzed ostatniej aktualizacji (`--back --now`: bez czekania)

Nic nie wgrywa się samo. Otwarte menu co kilka godzin pyta GitHuba o numer
najnowszej wersji i niczego przy tym nie wysyła. Własne zmiany w kodzie Hubi
wgrywa `make upgrade` w katalogu repozytorium; `hubi update` odmówi, gdy wgrana
wersja ma zmiany, których nie ma na GitHubie.

Nieudana instalacja sama przywraca poprzednią wersję. Przebieg: `~/.cache/hubi6/upgrade/log`.

### Odinstalowanie

```console
python3 ~/.local/lib/hubi6/install.py uninstall
```

Też wymaga zatrzymanych sesji. Usuwa pakiet, usługi i timery, konfigurację i stan Hubi,
a jeśli instalator zastąpił wcześniejsze `hubi`, przywraca je. Repozytoriów nie
rusza.

### Menu od razu po zalogowaniu przez SSH

Dopisz zawartość [`config/hubi6-autologin.sh`](config/hubi6-autologin.sh) na
**końcu `~/.profile`**. Nie do `~/.bashrc`, bo sesje dostałyby niepełny PATH.
Gdy masz `~/.bash_profile` albo `~/.bash_login`, bash nie czyta `~/.profile`:
dopisz to wtedy tam. Działa tylko w bashu.
Wtedy `q` wychodzi do powłoki, a `x` kończy połączenie.

Ominięcie menu: `ssh -t HOST 'HUBI_NOAUTO=1 bash -il'`.

## Menu

| Klawisz | Działanie |
|---|---|
| `1`-`9` | wejdź do sesji |
| `l` `c` `t` | nowa sesja: Claude / Codex / terminal, potem numer repo albo `h` |
| `h` | katalog domowy `~`: sesje poza repozytorium |
| `d` | zatrzymaj: numer sesji, potem `q` potwierdza |
| `i` | szczegóły sesji: podgląd, współdzielenie, przejęcie, naprawa |
| `r` | widok repozytorium i `git status` |
| `n` | nowe repo: na GitHubie i w katalogu roboczym |
| `g` | repozytoria na GitHubie, klonowanie |
| `k` | w widoku repo (`r`): skasuj je do kosza Hubi; z GitHuba tylko po przepisaniu nazwy |
| `u` | wgraj najnowsze Hubi z GitHuba, sesje wracają same |
| `s` | strażnik limitu Codexa (tylko gdy jest skonfigurowany) |
| `?` | pomoc |
| `q` / `x` | powłoka / rozłącz (`x` tylko po autologinie) |
| `0`, Esc | wróć |

`l`, `c` i `t` zawsze startują nową sesję. Do działającej wchodzisz cyfrą.
Sesje danego typu w repo dostają numery: `codex/1`, `codex/2`, `codex/3`.
Numer nie oznacza ważności. Sesji z rolą daj nazwę (`n`), np. `claude/rev`.

Każda nazwa sesji Claude i Codexa ma swoją rozmowę, a „wznów” wraca dokładnie
do niej, nie do innej. Co pracowało w `claude/rev`, po restarcie wraca do
`claude/rev`, a `codex/1` do swojej rozmowy z `codex/1`. Gdy w repo jest kilka
zatrzymanych sesji z rozmowami, menu pyta, którą wznowić (po nazwie, bez
domyślnej). Lista rozmów agenta pojawia się tylko dla nazwy, która nie ma jeszcze
zapisanej rozmowy.

Starszą rozmowę wybierasz w samym agencie (`/resume` w Claude albo w Codexie) albo
pod nową nazwą (`hubi claude REPO stara --resume` pokaże listę). Po `/clear`,
`/new` czy wyborze z listy Hubi przepina nazwę na bieżącą rozmowę, gdy wychodzisz
z sesji do menu (`Ctrl-b d`), gdy ją zatrzymujesz i gdy narzędzie wysyła do niej
przez `hubi send`. Po zakończeniu agenta przez `/exit` Hubi tej zmiany nie zdąży
odczytać. Jedna rozmowa należy do jednej nazwy. Nowa rozmowa od razu zastępuje
zapisaną. Claude dostaje jej identyfikator przy starcie, Codex dopiero przy
pierwszej wiadomości; jeśli Codex skończy się, zanim Hubi go odczyta, „wznów”
pokaże listę, nigdy starszej rozmowy.

Przy wyborze repo:

| Klawisz | Działanie |
|---|---|
| `r` | przełącza między nową rozmową a wznowieniem rozmowy tej sesji |
| `n` | własna nazwa sesji zamiast automatycznej, np. `codex/cp5` |

W sesji:

| Klawisz | Działanie |
|---|---|
| `Ctrl-b d` | wróć do menu, sesja działa dalej |
| `Ctrl-b )` / `Ctrl-b (` | następna / poprzednia sesja |
| `Ctrl-b L` | ostatnio oglądana sesja |

## Polecenia

```console
hubi                          # menu
hubi claude REPO [NAZWA]      # uruchom w razie potrzeby i wejdź
hubi codex REPO --resume      # to samo dla Codexa, ze wznowieniem rozmowy
hubi terminal REPO            # terminal w repo
hubi terminal                 # trwały terminal w katalogu domowym, bez repo
hubi claude ~ [NAZWA]         # agent w katalogu domowym
hubi list                     # sesje i ich ID
hubi stop ID                  # zatrzymaj sesję
hubi inspect ID               # szczegóły (JSON)
hubi send TYP REPO [NAZWA] -m TEKST  # wyślij wiadomość do sesji po nazwie
hubi pane TYP REPO [NAZWA]    # panel tmux działającej sesji, np. %14
hubi new NAZWA                # nowe repo na GitHubie i w ~/repos (prywatne; --public = publiczne)
hubi delete NAZWA             # repo do kosza Hubi (--undo cofa, --list pokazuje, --github kasuje też na GitHubie)
hubi github list              # repozytoria na GitHubie
hubi search TEKST             # szukaj w dawnych rozmowach Claude i Codexa
hubi usage                    # która sesja ile zużywa i na co (--days N)
hubi guard status             # strażnik limitu Codexa (szczegóły niżej)
hubi update                   # wgraj najnowsze Hubi z GitHuba
hubi doctor                   # diagnostyka
hubi --classic                # starsze menu liniowe, awaryjne
```

`REPO` to nazwa katalogu w `~/repos` albo ścieżka; `~` oznacza katalog domowy.
Brak `REPO` oznacza katalog domowy tylko w `hubi terminal`: agent (`claude`,
`codex`) działa tam na całym katalogu domowym, więc wymaga jawnego `~`, a puste
`$REPO` w skrypcie kończy się błędem. Opcje każdego polecenia
pokazuje `hubi POLECENIE --help`.

### Kasowanie repo

`hubi delete NAZWA` albo `k` w widoku repo przenosi katalog do kosza
`~/repos/.hubi6-kosz`, razem z niezacommitowanymi zmianami i plikami pomijanymi
przez Gita. Przed pytaniem widać, czego nie ma na GitHubie (pomijany katalog, np.
`node_modules`, liczy się jako jeden). Hubi odmawia, gdy w
repo jest otwarta sesja. `hubi delete --undo NAZWA` przywraca repo na miejsce.
Kosza Hubi nigdy nie opróżnia i zajmuje on miejsce na dysku: gdy go nie
potrzebujesz, usuń ten katalog sam.

Na GitHubie repo zostaje, dopóki nie przepiszesz jego pełnej nazwy (pytanie w menu
albo `--github`). Tego możesz nie cofnąć: znikną też issues, PR i commity, których tu
nie pobrano, a przy prywatnym repo także jego forki. `gh` potrzebuje do tego osobnego prawa,
które dostaje potem każdy program na tym koncie: `gh auth refresh -s delete_repo`.
Kasowanie wymaga człowieka przy terminalu: skrypt ani agent bez terminala go nie zrobi.

### Sesje Claude: nazwa, rola i rozmowy bez wklejania

Hubi uruchamia Claude z nazwą `<repo>-<nazwa sesji>`, np. `praca-master`,
`tv-rev-tv`, `hubi-cli-1` (dla sesji w katalogu domowym: `home-1`). Pod tą
nazwą sesję widać w Claude Code (`ListAgents`, Remote Control) i pod
nią inne sesje Claude piszą do niej narzędziem `SendMessage`. Wiadomość
przychodzi przez lokalne gniazdo Claude Code, budzi bezczynną sesję, a zajętej
czeka w kolejce. Nic nie jest wklejane do panelu ani nie naciska Entera.
`hubi send` zostaje do sesji Codexa, który `SendMessage` nie ma.

Dwie działające sesje Claude nie mogą mieć tej samej nazwy (np. repo `a` z
sesją `b-c` i repo `a-b` z sesją `c`): start drugiej jest odrzucany z prośbą o
inną nazwę sesji. Wznowienie (`r`) nadaje rozmowie nazwę z Hubi, także starym
rozmowom z automatycznym tytułem.

Przy starcie, wznowieniu, `/clear`, kompakcji i forku Claude Code uruchamia
hook Hubi (`hubi6/role_hook.py`, podany przez `--settings`, globalne
ustawienia Claude zostają nietknięte). Jego tekst trafia do rozmowy:

1. zasady rozmów (adres sesji, `SendMessage` zamiast `hubi send`, zgodę
   właściciela daje tylko właściciel, zadania od mastera w ramach roli);
2. karta roli z `~/.config/hubi6/roles/<repo>/<nazwa sesji>.md`, np.
   `~/.config/hubi6/roles/praca/master.md` — kilka linii: kim sesja jest, kto
   jest masterem, do kogo pisze, czego nie robi;
3. decyzje właściciela z `~/.config/hubi6/roles/<repo>/_DECYZJE.md`,
   najnowsze na górze (podkreślnik: nazwa sesji nie może się od niego zaczynać,
   więc żadna karta nie zajmie tego pliku).

Całość ma najwyżej 9000 znaków (dłuższy tekst Claude Code odkłada do pliku).
Przy braku miejsca zostają zasady i karta, a odpadają najstarsze decyzje.
Brak karty albo błąd w pliku nie blokuje startu: sesja dostaje same zasady i
ścieżkę, gdzie kartę zapisać. Kartę dostaje tylko proces Claude, który
uruchomiło Hubi (`HUBI6_PID`). Kopia z `/fork` albo sesja przeniesiona do tła
dostaje przy każdym zdarzeniu, także po kompakcji i `/clear`, informację, że
jest kopią i nie pełni roli oryginału. Subagent ani `claude -p` uruchomione z
sesji nic nie dostają. Folder kart Hubi podaje hookowi w poleceniu, więc własne
`XDG_CONFIG_HOME` działa tak samo w Hubi i w sesji.
Plik karty zmieniony w trakcie pracy działa od następnego `/clear`.

Nazwa i hook przeżywają restart Claude w miejscu (aktualizacja `/restart`):
`--settings` zostaje w jego poleceniu, a nazwa w transkrypcie.

Ten sam hook pilnuje pamięci sesji:

- Przed kompakcją (streszczeniem długiej rozmowy) podaje Claude, co musi
  zostać: słowa właściciela dosłownie, otwarte sprawy, co sprawdzone, ważne
  miejsca w plikach, własne pomyłki.
- Po kompakcji zapisuje streszczenie w
  `~/.local/state/hubi6/summaries/` (tylko dla właściciela konta).
- Po `/clear` i w nowej rozmowie podaje jednym zdaniem, gdzie jest poprzednia
  rozmowa i jej ostatnie streszczenie. Samo niczego nie wczytuje.

Nie przełączaj w oknie sesji na inną rozmowę z listy `/resume`: Claude może
wtedy przyjąć nazwę tamtej rozmowy, a hook dalej poda nazwę z Hubi. Inną
rozmowę otwieraj osobną sesją Hubi, a do swojej wracaj przez `r` w Hubi.

### Lekkie sesje: mniej limitu na czytanie tego samego

Claude wysyła przy każdym kroku całą rozmowę, więc długa rozmowa zużywa limit
nawet przy drobnym pytaniu. Hubi podaje każdej swojej sesji Claude oszczędne
ustawienia (przez `--settings`, globalne ustawienia Claude zostają nietknięte).
Działają od następnego startu sesji. Zmienia je opcjonalny plik
`~/.config/hubi6/lekko.toml`:

| Klucz | Domyślnie | Znaczenie |
|---|---|---|
| `enabled` | `true` | `false` wyłącza wszystko poniżej |
| `window` | `280000` | rozmowa jest streszczana ok. 33 tys. tokenów przed tym progiem (bez Hubi: ok. 367 tys.) |
| `background_summary` | `false` | `true` = streszczenie pisane z wyprzedzeniem: bez czekania, ale po nim zostaje ok. 106 zamiast 62 tys. tokenów |
| `descriptions` | `100` | ile znaków opisu każdego skilla widzi Claude; wszystkie skille działają dalej |
| `connectors` | `true` | `false` wyłącza łączniki z claude.ai (Docs, Fleets, Gmail, Kalendarz, Dysk), jeśli ich nie używasz; pamięć, artefakty i własne serwery MCP działają bez nich |
| `model`, `effort` | puste | model i wysiłek każdej sesji Claude; puste = to, co wybrano w Claude (`/model`, `/effort`) |
| `[sessions."NAZWA"]` | brak | `model` i `effort` tylko dla sesji o tej nazwie (`<repo>-<nazwa>`, `*` zastępuje dowolny tekst) |
| `[plugins]` | `"dart-flutter@dart-flutter" = "pubspec.yaml"` | wtyczka działa tylko w repo z tym plikiem (w głównym katalogu albo poziom niżej) |

Błąd w tym pliku nie blokuje startu: działają wartości domyślne, a `hubi list`
pokazuje, co poprawić. Ile zajmuje rozmowa, pokazuje w sesji `/context`.

Przykład: recenzenci na tańszym modelu, reszta bez zmian. Gdy pasuje kilka
wpisów, wygrywa późniejszy w pliku. `/model` i `/effort` wpisane w sesji działają
do jej następnego startu, potem znów obowiązuje plik. Dotyczy tylko sesji Claude,
ich nazwy pokazuje `hubi usage`. Starsze Hubi (po `hubi update --back`) nie
zna `model`, `effort` ani `sessions` i pomija wtedy cały plik, także
`connectors = false`: usuń te klucze, a reszta znów zadziała.

```toml
[sessions."*-rev*"]              # np. praca-rev, tv-rev-tv
model = "sonnet"
effort = "high"
```

### Zużycie (`hubi usage`)

```bash
hubi usage                # ostatnie 7 dni
hubi usage --days 1       # od wczoraj
hubi usage --json
```

Pokazuje, ile zużyła każda sesja Claude i na co: nową treść, ponowne czytanie
rozmowy czy odpowiedzi. Liczy to z zapisów rozmów w `~/.claude/projects`; nic nie
wysyła i niczego nie zapisuje. Miarą jest cennik API, bo Anthropic nie podaje, jak
liczy limit w planie: nadaje się do porównań, to nie rachunek ani procent limitu.

### Szukanie w dawnych rozmowach (`hubi search`)

Przeszukuje wszystkie rozmowy Claude i Codexa z tego konta, także dawno zamknięte.
Korzystasz z tego Ty i same sesje: zanim zapytają o coś, co już ustaliłeś, mogą
to znaleźć.

```console
hubi search --on                      # raz: pobiera program i buduje spis (ok. 1 min, ok. 1 GB)
hubi search "limit Codexa"            # dokładny tekst na górze, potem najnowsze
hubi search --mine "wgraj"            # tylko to, co wpisano do sesji Claude
hubi search --repo tv --since 14d "remote control"
hubi search --show ID:NUMER           # rozmowa w tym miejscu (ID:NUMER z wyniku)
hubi search --all "LAB GREEN"         # także wyniki narzędzi i wiadomości systemowe
hubi search --off                     # wyłącz i usuń spis; rozmowy zostają
```

- Szuka [agentsview](https://github.com/kenn-io/agentsview) (licencja MIT), w wersji
  zapisanej w Hubi i sprawdzanej sumą kontrolną. Działa tylko na czas szukania
  (ok. pół sekundy), więc między szukaniami nie zajmuje pamięci.
- Nic nie wychodzi z hosta: program słucha tylko na 127.0.0.1, z tokenem, a wyjście
  do internetu ma zamknięte.
- Spis leży w `~/.cache/hubi6/search` (tylko dla właściciela konta). Zawiera treść
  rozmów, więc także to, co w nich wklejono. W wynikach szukania agentsview
  zasłania rozpoznane hasła i klucze, `--show` pokazuje tekst w całości.
- „wpisane” to wiadomości wpisane do sesji: Twoje, ale też teksty wklejone i wysłane
  przez `hubi send`. `--mine` pomija Codexa i wiadomości, po których widać, że wysłała
  je inna sesja albo automat; reszty nie da się odróżnić, więc sprawdź przez `--show`.
- Wielkość liter nie ma znaczenia, z jednym wyjątkiem: gdy tylko część słów zaczyna
  się wielką polską literą („żółty Łoś”), wpisz je dokładnie tak samo.
- Sesje Claude dostają zasadę o szukaniu od następnego startu.

### Codex rusza sam po limicie

`hubi codex-resume on` włącza prostego następcę strażnika. Co minutę Hubi
sprawdza każdego działającego Codexa, w każdym repo, bez podawania CP. Gdy
Codex stanął na limicie (sam zapisuje to w pliku rozmowy), Hubi co 5 minut pyta
o limit, a po odnowieniu raz wysyła „kontynuuj”. Tak samo po błędzie „model at
capacity”, po 5 minutach.

- Nic nie wysyła, gdy Codex już ruszył, gdy właśnie w nim piszesz i gdy działa
  stary strażnik.
- Wysyła tylko w puste pole Codexa. Gdy jest tam zaczęty tekst albo okno
  wyboru, nic nie wpisuje, mówi o tym w menu i raz przez ntfy.
- Rusza **każdego** Codexa stojącego na limicie, także takiego, którego chcesz
  zostawić. Wtedy zamknij go albo wyłącz całość: `hubi codex-resume off`.
- Pomija postoje sprzed włączenia.
- Po 3 wznowieniach w 2 godziny próbuje najwyżej co 30 minut. O tym i o
  Codexie, który nie ruszył po wiadomości, mówi przez ntfy, jeśli jest ustawione.
- Codex nie dostaje ostrzeżenia przed limitem: staje w trakcie tury. Pliki
  i rozmowa zostają, ale bez commita.

Stan: `hubi codex-resume`, menu i `hubi list`. Stary strażnik (`hubi guard`)
zostaje do ręcznego użycia; obu naraz nie da się włączyć.

### Pytanie sesji na telefon (ntfy)

Gdy Claude otworzy okno z pytaniem albo prośbą o zgodę, Hubi wysyła treść na
Twój temat ntfy, z nazwą sesji w tytule. Gdy właśnie piszesz w tej sesji, Hubi
czeka, aż przez minutę nie naciśniesz klawisza, i wysyła tylko wtedy, gdy okno
nadal czeka.

Sesja może też sama wysłać `hubi notify -m "pytanie"`. Sesje Claude dostają tę
zasadę przy starcie; Codexowi trzeba o niej napisać. Polecenie nie wysyła, gdy
pisałeś w tej sesji w ostatnich 25 sekundach.

Gdy sesja ma Remote Control (`/remote-control` albo `[claude] remote_control`),
dotknięcie powiadomienia otwiera jej rozmowę na claude.ai/code i tam możesz
odpisać z telefonu, bez terminala. Hubi celowo nie przyjmuje odpowiedzi przez
sam temat ntfy: kto może do niego pisać, mógłby wydawać polecenia sesjom.

Ustawienia to osobny plik `~/.config/hubi6/ntfy.toml`; bez niego funkcja jest
wyłączona. Działa w sesjach uruchomionych po jego zapisaniu:

```toml
url = "https://ntfy.example.org"
topic = "alarmy"
```

Token jest wymagany: bez pliku z tokenem Hubi nic nie wysyła. Załóż taki, który może tylko pisać i tylko do tego
tematu (każda sesja działa na Twoim koncie i może go odczytać), i zapisz go w `~/.config/hubi6/ntfy.token`
(prawa 0600), zanim utworzysz `ntfy.toml`. Serwer bez logowania: dopisz
`token = "none"`. Gdy serwer odmówi (401, 403, 404), wszystkie sesje milkną na
godzinę albo do zmiany któregoś z tych plików. Hubi musi mieć dostęp do serwera bez logowania w przeglądarce:
przekierowanie Cloudflare Access traktuje jako odmowę.

### Rozmowa po `/clear` i po nagłym restarcie

Hook Hubi zapisuje rozmowę sesji Claude od razu po `/clear` (i po wybraniu
innej rozmowy z `/resume`), a menu co 30 s sprawdza też Codexa (`/new`). Po
nagłym restarcie hosta sesja wraca więc do rozmowy, którą pokazywała, a nie do
tej sprzed `/clear`. Kopia z `/fork` nic nie zapisuje.

### Sesje wracają po restarcie hosta

Hubi pamięta, które sesje mają działać: każdy start (z menu, `hubi claude …`,
`hubi start …`) dopisuje sesję do listy, a `hubi stop` i zatrzymanie w menu ją
usuwają. Tmux zapisuje czyste zakończenie także wtedy, gdy menu jest zamknięte.
Dotyczy to agenta, który po `/exit` zwrócił kod 0, oraz terminala zamkniętego
przez `exit`. Sesja, która padła albo została ubita, zostaje na liście i wraca.
Podczas wyłączania hosta automatyczne usuwanie wpisów jest wstrzymane, ponieważ
systemd kończy wtedy wszystkie sesje.

Przy starcie menedżera systemd użytkownika, np. po restarcie hosta lub całego
kontenera LXC, usługa `hubi6-restore` czeka na serwer tmux Hubi i uruchamia
brakujące sesje z listy. Claude i Codex wracają do swoich rozmów, a terminal
zaczyna od nowa. Wznowienie można też wywołać ręcznie w każdej chwili.

```bash
hubi restore on      # włącz po restarcie hosta
hubi restore         # co wróci po restarcie
hubi restore now     # wznów teraz to, czego brakuje
hubi restore off     # wyłącz (lista zostaje)
```

Usługa uruchamia Hubi przez nieinteraktywną powłokę logowania (`bash -l`),
więc sesje dostają Twój pełny PATH z `~/.profile` z chwili restartu, także po
zmianie wersji node albo Codexa. `hubi restore on` sprawdza, że w tym PATH są
Hubi i agenci, których używasz; bez tego odmawia. Wystarczy sam Claude albo
sam Codex. Wznowione sesje wstają bezczynne: nic do nich nie jest
wysyłane, więc nie zużywają limitu, dopóki ktoś nie da im pracy. Przy starcie
menedżera systemd użytkownika usługa robi jedną próbę wznowienia. Po restarcie
samej usługi tmuksa można wywołać próbę przez `hubi restore now`.

`hubi list` pokazuje w ostatnim wierszu, czy sesje wrócą same. Sesja, której
katalogu już nie ma, wypada z listy z komunikatem w dzienniku usługi
(`journalctl --user -u hubi6-restore`). Sesja, która nie wystartowała, zostaje
na liście do następnego restartu albo `hubi restore now`. Sesję, która po
wznowieniu stoi na oknie Claude (np. „Resume from summary / full session”),
usługa wypisuje jako „czeka na Twój wybór”; tak samo `hubi list`. Claude wraca do
rozmowy, ale sam nie kontynuuje przerwanej pracy: dostaje ją od właściciela
albo od mastera.

Claude łączy się z serwerami MCP tylko na starcie, a po błędzie 404 nie próbuje
ponownie. Gdy taka usługa (np. Home Assistant na tym samym hoście) wstaje wolniej
niż sesje, podaj jej adres w osobnym pliku `~/.config/hubi6/restore.toml`:

```toml
wait_for = ["http://192.168.1.10:8123/api/mcp"]
limit = 180    # najdłuższe czekanie w sekundach, domyślnie 180
settle = 30    # tyle sekund adres ma odpowiadać bez przerwy, domyślnie 30
```

Po restarcie hosta Codex i terminale wracają od razu, a sesje Claude dopiero, gdy
wszystkie adresy odpowiadają, najpóźniej po limicie. Hubi wysyła samo GET, bez
tokenu i z pominięciem proxy: brak połączenia, 404 i 5xx znaczą „jeszcze nie”,
każda inna odpowiedź (też 401 i 405) „gotowe”. Adres ma jeszcze odpowiadać przez
`settle`, bo Home Assistant udostępnia go, zanim wczyta integracje, które dają
narzędzia. Tylko gdy host działa już ponad 10 min i wszystko odpowiada od razu,
Hubi nie czeka wcale. Czekanie i usługę, która nie wstała, widać w
menu i w `hubi list`. Bez pliku nic się nie zmienia; z błędem w pliku Hubi nie
czeka, a `hubi restore` podaje powód. Sesję Claude można w tym czasie uruchomić ręcznie.

### Sesje rozmawiają ze sobą po nazwie (`hubi send`)

Sesję wskazuje się nazwą: rodzaj, repozytorium i nazwa sesji, np. `claude praca`
albo `claude hubi-cli 2`. Numer panelu tmux (`%14`) nie jest adresem: zmienia
się przy każdym zatrzymaniu i starcie, a po restarcie serwera tmux numeracja
zaczyna się od nowa, więc stary numer może wskazać już inną sesję.

```console
hubi send claude praca -m 'CP17 pauza: co zrobione, co dalej'
echo "$raport" | hubi send codex praca      # treść ze standardowego wejścia
```

`hubi send` za każdym razem sam ustala, gdzie sesja jest teraz, wkleja tekst
jako jedną wiadomość i naciska Enter (`--no-enter` tylko wkleja). Restart
odbiorcy niczego więc nie psuje. Kod wyjścia 4 znaczy, że tej sesji teraz nie
ma, nie działa albo nie przyjmie wiadomości (okno wyboru, a w Codexie także
zaczęty tekst); nic nie wysłano, można ponowić później. 2 to każdy inny błąd.

Odpowiedź Codexa wraca sama. Gdy sesja Hubi napisze do Codexa przez
`hubi send codex …`, wiadomość dostaje numer zlecenia, a Hubi zapamiętuje, kto
pytał i w której rozmowie. Gdy Codex skończy, Hubi w ciągu około minuty zapisuje
jego całą końcową odpowiedź do pliku (`~/.local/state/hubi6/replies/`, 7 dni) i
wpisuje pytającej sesji jedną linię ze ścieżką. Robi to ten sam timer co
`hubi codex-resume on`; gdy jest wyłączony, Codex dostaje w wiadomości gotowe
polecenie do odesłania.

- Postój na limicie nie kończy zlecenia, Codex rusza dalej sam. Gdy przerwiesz
  jego pracę, pytający się o tym dowie, a odpowiedź dostanie tylko wtedy, gdy
  Codex dokończy to zlecenie. Twoja własna rozmowa z Codexem nie trafia do
  pytającego: gdy piszesz w tej samej turze, Hubi oddaje odpowiedź tylko wtedy,
  gdy Codex podpisał ją numerem zlecenia.
- Linia trafia tylko do rozmowy, która pytała. Po `/clear` albo w nowej sesji o
  tej samej nazwie Hubi nic nie wpisuje, tylko raz daje Ci znać, gdzie jest plik.
- Hubi wpisuje ją tylko w puste pole, nigdy w zaczęty tekst ani w okno
  wyboru, i nie wtedy, gdy właśnie w tej sesji piszesz. Próbuje co minutę, a po
  10 minutach daje raz znać przez ntfy, jeśli jest ustawione.
- Gdy wiadomość nie weszła do rozmowy Codexa, pytający też się o tym dowie.
- `--no-reply` wysyła bez zlecenia. Wiadomości spoza sesji Hubi i z kopii
  `/fork` też go nie dostają.
- Ile odpowiedzi jest w toku, pokazuje `hubi codex-resume`.

Każda sesja zna swoją nazwę ze zmiennych `HUBI6_TYPE`, `HUBI6_REPO` i
`HUBI6_NAME`, więc agent może napisać innym, jak mu odpowiedzieć:
`hubi send $HUBI6_TYPE $HUBI6_REPO $HUBI6_NAME`. Agent widzi tę samą nazwę co
menu: domyślna sesja to `1` (w JSON pole `name`; pole `instance` ma stałe
`primary`).

Nazwij sesję tak, jak jej rola, np. `hubi claude praca rev` dla review. Inne
sesje zobaczą ją w `hubi list` jako `claude/rev` i napiszą do niej
`hubi send claude praca rev -m '…'`. Co ma robić, mówisz jej w pierwszej
wiadomości.

Skrypt, który musi zrobić z panelem coś więcej (np. odczytać ekran), pyta o
niego tuż przed użyciem, nigdy go nie zapamiętuje:

```console
pane=$(hubi pane codex praca) || exit 1
tmux -N -S /run/user/$(id -u)/hubi6/tmux.sock capture-pane -p -t "$pane"
```

`hubi pane` niczego nie zmienia i odmawia, gdy sesja nie działa (np. jest
zakończona albo osierocona). `hubi pane ... --json` podaje też gniazdo tmux, a
`hubi list --json` pole `key` (stałe dla rodzaju, repo i nazwy) oraz `pane`,
które jest puste, gdy sesja nie działa.

### Procesy pomocnicze

Każda sesja ma własny cgroup systemd. `hubi stop` zabija go w całości, razem
ze wszystkim, co agent uruchomił, także przez `setsid`, `nohup` albo `disown`.
To zamierzone: zatrzymana sesja nie zostawia procesów. Taki pomocnik trzyma też
sesję przy życiu po wyjściu agenta (np. `/exit`), więc zamiast zniknąć jest
ona osierocona (ORPHANED) do czasu `hubi stop`.

Proces, który ma przeżyć agenta, uruchom jako osobną jednostkę użytkownika:

```console
systemd-run --user --same-dir --collect --setenv=PATH="$PATH" --unit=praca-straznik -- ./watchdog.sh
systemctl --user status praca-straznik    # stan
systemctl --user stop praca-straznik      # zatrzymanie
```

Taka jednostka dostaje środowisko menedżera systemd, a nie agenta. Bez
`--setenv=PATH="$PATH"` nie znajdzie `hubi` w `~/.local/bin`; inne potrzebne
zmienne też przekaż przez `--setenv=`.

### Strażnik limitu Codexa

Strażnik pilnuje limitów Codexa: przy niskim limicie każe mu zrobić pauzę, po
odnowieniu wysyła „wznów”. To skrypt w bashu, bez AI. Jego pliki są w katalogu
[`guard/`](guard/README.md): skrypt i jego wersje, odczyt limitów, testy i pełny
opis działania. Instalacja do katalogu strażnika
(`~/.cache/praca/codex-watchdog`, jednostka `praca-codex-watchdog`):

```console
bash guard/install.sh     # kopiuje tylko brakujące pliki, inny plik o tej samej nazwie zatrzymuje instalację
hubi guard start CP1 codex/<repo> claude/<repo>
```

Hubi pokazuje strażnika i nim steruje, a sam skrypt zostaje bez zmian. Hubi
czyta jego pliki i jednostkę systemd, a uruchamia go tak, jak opisuje
`guard/README.md`.

Na ekranie głównym jest wiersz `STRAŻNIK`: czy działa, CP, stan (`RUNNING`,
`PAUSED_5H`…), godzina wznowienia w pauzie, wersja, cel i kontakt. Klawisz `s`
otwiera szczegóły z ostatnimi wpisami logu i klawiszami: `u` uruchom, `z`
zatrzymaj, `p` nowy CP, `w` Codex i kontakt, `g` progi, `v` wersja, `l` limity.
Godziny są w czasie polskim.

```console
hubi guard status [--limits]          # stan; --limits czyta też limity (5–20 s, najwyżej co 2 min)
hubi guard log [-n 20]                # ostatnie wpisy logu, czas polski
hubi guard cp CP21                    # ten sam Codex i kontakt, nowy CP
hubi guard who codex/praca claude/praca   # inny Codex i kontakt
hubi guard stop
hubi guard start [CP CODEX KONTAKT]   # bez argumentów: ostatnie ustawienie
hubi guard limits [7 1] [--idle 720] [--max-hours 48]   # progi; z liczbami: zmień i uruchom ponownie
hubi guard version [v4.8]             # lista wersji; z argumentem: przełącz i uruchom ponownie
```

Progi: pierwsza liczba to pauza 5 h (LIMIT-5, gdy limitu 5 h zostało tyle % albo
mniej), druga to stop tygodniowy (`WEEKLY_STOP` przy tylu % tygodnia). Wpisujesz
liczby całkowite 0–100 bez `%`. Zwykle stop tygodniowy jest niższy niż pauza 5 h;
odwrotne ustawienie przejdzie, ale z ostrzeżeniem. `--idle` to minuty
bezczynności Codexa do końca pracy strażnika (1–10080), `--max-hours` najdłuższy
czas jego pracy (1–720). Status pokazuje obecne progi. W menu: `g`, potem np.
`5 1` albo `5 1 720 48`.

Bezpieczniki:

- CP albo Codexa zmienisz tylko w stanie `RUNNING`. W pauzie strażnik trzyma
  stan pod nazwą CP, więc zmiana by go zgubiła i Codex nie dostałby „wznów”.
  Ponowny start z tym samym CP i Codexem, także z innym kontaktem, działa zawsze.
- Restart zachowuje `PATH`, wszystkie `WD_…` i opcje restartu z działającej
  jednostki. Bez `codex` w `PATH` start jest odrzucany.
- Nazwy sesji jak w Hubi (`codex/praca`, `claude/praca`, `codex/praca/temp-rev`);
  numery paneli (`%N`) nie przechodzą. `codex/praca/1` to to samo co `codex/praca`.
- Przy blokadzie tygodniowej (`WEEKLY_STOP`) start jest odrzucany z instrukcją
  ręcznego wznowienia. Hubi nie usuwa pliku stanu sam.
- `version` podmienia `watchdog.sh` na kopię `watchdog.vXX.sh` (nowy plik, nie
  nadpisanie w miejscu) i restartuje działającego strażnika. Odmawia, gdy
  `watchdog.sh` nie odpowiada żadnej zachowanej wersji, bo zmiana by przepadła.
- Gdy nowa wersja, CP albo cel nie wystartuje (np. v4.8 nie przyjmuje Codexa jako
  kontaktu), Hubi wraca do wersji i ustawienia, które przed chwilą działały, i mówi
  dlaczego. Strażnik nie zostaje wyłączony.
- Gdy Hubi nie zna poprzedniego ustawienia, start z nowym CP albo Codexem
  sprawdza wszystkie pliki `state.codex-*`: żaden Codex w pauzie nie zostanie bez „wznów”.
- Nowe progi: strażnik startuje ponownie z tym samym CP i celem, także w pauzie
  (stan wraca z pliku). W blokadzie tygodniowej zmiana jest odrzucana. Pozostałe
  `WD_…` i opcje restartu zostają. Zła liczba jest odrzucana, zanim strażnik się
  zatrzyma; gdy strażnik i tak odrzuci próg, wraca z poprzednimi progami. Gdy
  strażnik nie działa, progi zapisują się na następny start.
- W menu każdy restart (`p`, `w`, `g`, `v`) i zatrzymanie (`z`) potwierdzasz klawiszem `q`.
- Hubi nigdy nie tworzy `reset.armed`, nie uruchamia `reset_credit.py` i nie pisze
  do Codexa.

## Konfiguracja

Plik `~/.config/hubi6/config.toml` jest opcjonalny. Wzór z opisem:
[`config/hubi6.example.toml`](config/hubi6.example.toml).

| Klucz | Domyślnie | Znaczenie |
|---|---|---|
| `repos_root` | `~/repos` | gdzie szukać repozytoriów |
| `home_workspace` | `~` | katalog dla sesji poza repozytorium (sam `repos_root` albo miejsce poza nim); `""` wyłącza |
| `[agents] claude` | `["claude", "--permission-mode", "bypassPermissions"]` | polecenie Claude |
| `[agents] codex` | `["codex", "--no-daemon", "-c", "check_for_update_on_startup=false"]` | polecenie Codexa |
| `[ui] refresh` | `2` | odświeżanie listy w sekundach |
| `[ui] icons` | `true` | `false` = sam ASCII |
| `[guard] dir` | `~/.cache/praca/codex-watchdog` | katalog strażnika limitu Codexa; `""` ukrywa strażnika |
| `[guard] unit` | `praca-codex-watchdog` | jego jednostka systemd użytkownika (bez `.service`) |
| `[claude] names` | `true` | Claude dostaje nazwę `<repo>-<nazwa>` (`--name`) |
| `[claude] role_hook` | `true` | hook z zasadami, kartą roli i decyzjami (`--settings`) |
| `[claude] remote_control` | `false` | sesja widoczna na claude.ai/code i w aplikacji Claude (`--remote-control`); transkrypt jest wtedy przechowywany na serwerach Anthropic, a restart w miejscu jest blokowany, dopóki Remote Control jest połączony |

Codex startuje bez okna aktualizacji (`check_for_update_on_startup=false`). W tym
oknie domyślne jest „Update now”, więc każdy Enter, także z `hubi send` albo od
strażnika, instalował aktualizację i zamykał Codexa razem z sesją.

Aktualizuje go Hubi, gdy żaden Codex nie pracuje. Wolne sesje na chwilę zamyka i
przywraca w tych samych rozmowach:

```console
hubi codex-update              # stan: wersja, ostatnia próba, pominięte wersje
hubi codex-update now          # zaktualizuj teraz (odmawia, gdy Codex pracuje)
hubi codex-update back         # wróć do poprzedniej wersji; ta zostaje pominięta
hubi codex-update timer on     # o 4:00 czasu polskiego, potem co 10 min, aż się uda
hubi codex-update timer off
```

- `npm install -g` podmienia pliki, z których działający Codex korzysta, więc
  żaden nie może wtedy działać. Hubi zamyka swoje sesje Codexa tylko wtedy, gdy
  każda z nich jest wolna: nie pracuje, nic nie zostawiła w tle, nie ma zlecenia
  od innej sesji, nie stoi na limicie, ma puste pole i od 15 min nikt w niej nie
  pisał ani nie skończyła się tura (60 min, gdy jest otwarta w terminalu). Przy
  `now` wystarczą 1 i 10 min. Po `/new`, w którym jeszcze nic nie napisano, sesja
  wraca do poprzedniej rozmowy.
- Gdy choć jedna nie jest wolna albo Codex działa poza Hubi, nic nie jest
  zamykane. Menu podaje powód, a timer próbuje znowu co 10 min.
- Zamknięte sesje są zapisane, więc przerwane przywracanie kończy następne
  uruchomienie timera, a po restarcie hosta `hubi6-restore`. Gdy na nowej wersji
  któraś sesja od razu się kończy, Hubi wraca do starej i uruchamia je na niej.
  Jeśli ta sama sesja nie wstaje też na starej, winna jest sesja, nie wersja:
  Hubi próbuje aktualizacji znowu, a o sesji daje znać.
- Zlecenie przerwane w połowie zostaje otwarte do 3 dni i przez ten czas
  wstrzymuje aktualizację. Powód widać w menu.
- Start Codexa z Hubi czeka, aż trwająca instalacja się skończy (najwyżej
  15 min), i mówi „Trwa aktualizacja Codexa, czekam”. Codex uruchomiony ręcznie
  poza Hubi widać tylko w sprawdzeniu procesów kilka sekund przed instalacją.
  `hubi send codex` też czeka, aż aktualizacja się skończy.
- Po instalacji Hubi sprawdza wersję, flagi, z którymi uruchamia Codexa
  (`--help`), i to, czy binarka nadal zna `check_for_update_on_startup`. Przy
  błędzie (także przekroczonym czasie npm) wraca do poprzedniej wersji, a
  odrzuconą pomija, dopóki nie wyjdzie nowsza. Każda rozpoczęta instalacja
  kończy się aktualizacją, powrotem albo „może nie działać” z poleceniem naprawy.
- Przed instalacją Hubi zapisuje, z której wersji na którą przechodzi. Gdy
  instalację przerwie restart hosta albo zabity proces, następne uruchomienie
  zostawia nową wersję, jeśli działa, a w przeciwnym razie wraca do starej.
- `back` cofa tylko wersję z ostatniej aktualizacji. Gdy w międzyczasie
  zainstalowałeś ręcznie inną, odmawia.
- Menu i `hubi list` pokazują linię `CODEX`: zakończoną aktualizację (przez
  tydzień od instalacji, z poleceniem powrotu; z dopiskiem, gdy klucza nie dało
  się sprawdzić), oczekiwanie, przerwaną instalację, błąd, pominiętą wersję albo
  „może nie działać” z poleceniem naprawy, gdy nie udał się nawet powrót.
  Czekanie na wolnego Codexa nie jest błędem
  usługi (kod 3, `SuccessExitStatus=3`).
- Timer zapisuje PATH z chwili `timer on`, więc włączaj go z normalnej sesji
  SSH (tam są `npm`, `node` i `codex`).

Codex startuje z `--no-daemon` celowo. Bez tej flagi wszystkie sesje Codexa
dzielą jeden proces w tle, który siedzi w pierwszej z nich, i zatrzymanie jej
psuje pozostałe.

## Gdy coś nie działa

| Objaw | Co zrobić |
|---|---|
| nie wiadomo, czego brakuje | `hubi doctor` |
| menu się nie otwiera | `hubi --classic` |
| autologin blokuje logowanie | `ssh -t HOST 'HUBI_NOAUTO=1 bash -il'` |
| sesja w dziwnym stanie | `i` w menu i naprawa, albo `hubi reconcile ID` |
| potrzebny log | `~/.local/state/hubi6/hubi6.log` |

## Rozwój

```console
make test                           # testy jednostkowe
sudo -n python3 tools/test_v6.py    # pełny zestaw na jednorazowym użytkowniku
```

Testy runtime zakładają osobnego użytkownika systemowego i po sobie sprzątają.
Nie dotykają sesji na twoim koncie. Zasady przeglądu:
[`REVIEW_POLICY.md`](REVIEW_POLICY.md).

Więcej:

- [`docs/v6/README.md`](docs/v6/README.md): architektura, model własności,
  bezpieczeństwo wejścia
- [`docs/v6/CUTOVER.md`](docs/v6/CUTOVER.md): instalacja krok po kroku, przejście
  z v5, wycofanie

## Licencja

[MIT](LICENSE): możesz używać, zmieniać i rozdawać. Poprawki są mile widziane jako pull request.
