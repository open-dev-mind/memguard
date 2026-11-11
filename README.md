# MemGuard 🛡️🧠

**Uprząż bezpieczeństwa dla agentów AI + wspólna pamięć projektu.**
Jedno narzędzie, dwie warstwy, zero SaaS:

1. **Reguły** — deklaratywny `rules.yaml` egzekwowany **poza modelem** (hooki CLI,
   hooki gita, blokada plików). Reguły w `CLAUDE.md` są przestrzegane w ~70–90%
   i rozmywają się przy kompakcji kontekstu; egzekwowanie poza modelem działa
   deterministycznie w 100% przypadków, zawsze — i kosztuje **~0 tokenów**.
   Hosty CLI wbudowują własną pamięć; **twardych, między-narzędziowych reguł
   nie wbudowuje nikt** — to jest rdzeń MemGuard.
2. **Pamięć** — jeden plik SQLite na projekt, współdzielony przez **wszystkie** CLI AI
   (Claude Code, Gemini CLI / Antigravity, Kimi Code, Codex, …) przez **MCP** — w
   odróżnieniu od pamięci natywnych: wspólna dla wszystkich narzędzi, z proweniencją,
   audytowalna i możliwa do commitowania. Wstrzykiwanie kontekstu jest **budżetowane
   tokenowo**, więc pamięć nie zjada okna kontekstu.

> Szukasz szerszego wprowadzenia (jak to działa pod spodem, przykłady zastosowania,
> playbook „jak w pełni wykorzystać")? Zobacz [docs/OVERVIEW.md](docs/OVERVIEW.md).

```
┌────────────────────────── projekt ──────────────────────────┐
│  .memguard/                                                  │
│    memory.db      ← pamięć (SQLite+FTS5+wektory, WAL)        │
│    rules.yaml     ← twarde reguły (edytuj kiedy chcesz)      │
│    config.yaml    ← budżety tokenów, embeddingi              │
├──────────────────────────────────────────────────────────────┤
│  MCP (memory_query/add, consult)  ←  Claude Code, Gemini,    │
│  hooki (recall, reguły, indeks)   ←  Codex, Antigravity, …   │
└──────────────────────────────────────────────────────────────┘
```

---

## Spis treści
- [Instalacja](#instalacja)
- [Integracja krok po kroku](#integracja-krok-po-kroku)
  - [Claude Code (pełna, automatyczna)](#1-claude-code--pełna-automatyczna)
  - [Antigravity / Gemini CLI (przez MCP)](#2-antigravity--gemini-cli--przez-mcp)
  - [Cline (VS Code, automatycznie)](#3-cline-vs-code--automatycznie)
  - [Kimi Code CLI (MCP + hooki użytkownika)](#4-kimi-code-cli--mcp--hooki-użytkownika)
  - [Codex CLI i inne narzędzia MCP](#5-codex-cli-i-inne-narzędzia-mcp)
- [Co dokładnie robi `memguard init`](#co-dokładnie-robi-memguard-init)
- [Codzienne użycie — pamięć](#codzienne-użycie--pamięć)
- [Codzienne użycie — reguły](#codzienne-użycie--reguły)
- [Konfiguracja](#konfiguracja)
- [Praca zespołowa](#praca-zespołowa)
- [FAQ i rozwiązywanie problemów](#faq-i-rozwiązywanie-problemów)
- [Rozwój](#rozwój)
- [Historia wersji](#historia-wersji)

---

## Instalacja

```powershell
# raz, globalnie (Python 3.10+):
pip install "git+https://github.com/open-dev-mind/memguard.git"

# sprawdź:
memguard --version        # gdyby PATH nie widział komendy: python -m memguard --version
```

Aktualizacja: `pip install -U "git+https://github.com/open-dev-mind/memguard.git"`.

> **Klucze:** bez żadnego klucza wszystko działa (wyszukiwanie pełnotekstowe FTS5).
> Darmowy `NVIDIA_API_KEY` (build.nvidia.com) w `.env` projektu włącza dodatkowo
> wyszukiwanie semantyczne. Żadnych innych kluczy MemGuard nie używa.

---

## Integracja krok po kroku

### 1. Claude Code — pełna, automatyczna

```powershell
cd C:\sciezka\do\projektu
memguard init .
```

Zamknij i otwórz sesję Claude Code w tym folderze (hooki i serwery MCP ładują się
na starcie sesji). **To wszystko.** Od teraz:

- po każdym starcie sesji / `/clear` agent dostaje mikro-indeks pamięci (~250 tokenów),
- każdy Twój prompt jest lokalnie dopasowywany do pamięci — trafienia doklejają się
  same (≤500 tokenów, cisza gdy nic nie pasuje),
- agent ma narzędzia `memory_query` / `memory_add` (oraz `consult`, `handoff`,
  `questions`) i instrukcję, by zapisywać decyzje bez proszenia,
- reguły z `.memguard/rules.yaml` są egzekwowane na każdym wywołaniu narzędzia.

Przy pierwszym użyciu MCP Claude Code zapyta o zgodę na serwer `memguard` — zatwierdź.

**Test w 30 sekund** (w sesji Claude Code):
1. Napisz: *"Zapamiętaj: auth robimy przez JWT, nie sesje"* → agent zawoła `memory_add`.
2. `/clear`, potem: *"jak robimy auth?"* → odpowiedź przyjdzie z pamięci (recall/`memory_query`).
3. Poproś agenta o edycję `.env` → zobaczysz `MemGuard blocked this: rule 'protect-secrets'…`.

### 2. Antigravity / Gemini CLI — przez MCP

Pamięć (MCP) działa w pełni; hooki recall/reguł są na razie tylko dla Claude Code.

**Gemini CLI — automatycznie.** `memguard init` dokłada serwer do
`.gemini/settings.json` projektu i wstawia blok instrukcji do `GEMINI.md`
(kiedy szukać, kiedy zapisywać, reguły z `rules.yaml` jako twarde ograniczenia).
Wystarczy restart sesji w folderze projektu.

**Antigravity IDE — jeden krok globalny, raz na maszynę.** Antigravity czyta
serwery MCP z konfiguracji globalnej, nie z projektu. Dodaj wpis w ustawieniach
MCP IDE (albo wprost w `~/.gemini/antigravity/mcp_config.json`):

```json
{
  "mcpServers": {
    "memguard": { "command": "python", "args": ["-m", "memguard", "serve"] }
  }
}
```

Od tej pory **każdy** projekt po `memguard init` działa też w Antigravity —
instrukcje bierze z projektowego `GEMINI.md`. Serwer znajduje `.memguard/`
szukając w górę od katalogu roboczego agenta; gdy startuje z cwd poza projektem,
zwraca czytelny błąd, a narzędzia przyjmują parametr `project_dir` (agent poda
katalog projektu sam — instrukcja w `GEMINI.md` mu to mówi). Nigdy nie tworzy
bazy poza projektem.

### 3. Cline (VS Code) — automatycznie

Cline czyta serwery MCP z **globalnego** pliku per-użytkownik, nie z projektu.
`memguard init` wykrywa instalację Cline i dokłada wpis sam:

- Cline ≥ 4: `~/.cline/data/settings/cline_mcp_settings.json`,
- Cline ≤ 3.x: `<VS Code>/User/globalStorage/saoudrizwan.claude-dev/settings/cline_mcp_settings.json`.

Wpis dostaje `autoApprove` dla narzędzia tylko-do-odczytu (`memory_query`);
`memory_add` wymaga zatwierdzenia. Instrukcje projektowe
lądują w `.clinerules` (albo `.clinerules/memguard.md`, gdy masz katalog) —
w tym wskazówka, by agent podawał `project_dir`, bo serwer globalny nie zna
katalogu roboczego. Po init przeładuj okno VS Code. Gdy Cline nie jest
zainstalowany, init pomija ten krok (`skip Cline`), a `.clinerules` i tak
powstaje — przyda się członkom zespołu używającym Cline.

### 4. Kimi Code CLI — MCP + hooki użytkownika

Pamięć (MCP) działa w pełni przez projektowy `.kimi-code/mcp.json` — init
dokłada wpis sam, jak w `.mcp.json`. Hooki Kimi czyta **wyłącznie z
konfiguracji użytkownika** `~/.kimi-code/config.toml` (dokładniej:
`$KIMI_CODE_HOME/config.toml`) — init rejestruje je automatycznie, gdy wykryje
instalację Kimi (katalog `~/.kimi-code` albo `kimi` w PATH), analogicznie do
Cline. Gdy Kimi nie jest zainstalowany, krok jest pomijany (`skip Kimi`),
a `.kimi-code/mcp.json` i `AGENTS.md` i tak powstają.

Rejestrowane zdarzenia: `UserPromptSubmit`, `PreToolUse`, `PostToolUse`,
`Stop`, `PreCompact` — bez `SessionStart`, który w Kimi jest tylko
obserwacyjny (stdout nie trafia do kontekstu), więc blok startowy sesji
(handoff + mikro-indeks pamięci) wjeżdża na **pierwszym prompcie** sesji,
dokładnie raz. Działa więc: egzekwowanie reguł z `rules.yaml` na każdej
edycji i komendzie (Kimi podaje ścieżkę w `tool_input.path` — hook tłumaczy),
automatyczny recall per prompt, `run_after_edit`, `require_before_stop`.
Na razie tylko dla Claude Code zostają funkcje czytające transkrypt (payload
Kimi nie niesie `transcript_path`): autoskan ROI, snapshot PreCompact do
handoffu, weryfikacja deklaracji (verify).

Instrukcje projektowe lądują w `AGENTS.md` — standardzie, który Kimi czyta sam.
Po init wystarczy restart sesji w folderze projektu.

**Wskazówka (krok ręczny):** narzędzia pamięci tylko do odczytu możesz
auto-zatwierdzić, dopisując w `~/.kimi-code/config.toml` reguły
`[[permission.rules]]` ze wzorcami `mcp__memguard__memory_search`,
`mcp__memguard__memory_context` itd. Init świadomie nie rusza uprawnień.

### 5. Codex CLI i inne narzędzia MCP

Analogicznie — każde narzędzie z obsługą serwerów MCP stdio dostaje pamięć tym samym
wpisem (`command: python`, `args: ["-m","memguard","serve"]`). Przykład dla Codex CLI
(`~/.codex/config.toml`):

```toml
[mcp_servers.memguard]
command = "python"
args = ["-m", "memguard", "serve"]
```

Bez MCP też się da: `memguard context --budget=1500` drukuje blok pamięci do wklejenia,
`memguard add "..."` zapisuje — działa z każdym narzędziem, choć bez automatyki.

---

## Co dokładnie robi `memguard init`

`init` jest **idempotentny** (odpalaj do woli) i **nie-destrukcyjny** (scala, nigdy nie
nadpisuje Twoich ustawień):

| Plik | Działanie |
|---|---|
| `.memguard/memory.db` | tworzy pustą bazę pamięci (SQLite, WAL) |
| `.memguard/config.yaml` | tworzy z bezpiecznymi domyślnymi (nie rusza istniejącego) |
| `.memguard/rules.yaml` | tworzy z sensownym startem (nie rusza istniejącego) |
| `.mcp.json` | dokłada serwer `memguard` obok Twoich (Claude Code czyta ten plik) |
| `.claude/settings.json` | dokłada 7 hooków (`SessionStart`, `SubagentStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `Stop`, `PreCompact`) obok Twoich |
| `.gemini/settings.json` | dokłada serwer `memguard` obok Twoich (Gemini CLI czyta ten plik) |
| `.kimi-code/mcp.json` | dokłada serwer `memguard` obok Twoich (Kimi Code czyta ten plik) |
| Globalne ustawienia Cline | dokłada serwer `memguard` do `cline_mcp_settings.json` (tylko gdy Cline jest zainstalowany; plik jest per-użytkownik, poza projektem) |
| `~/.kimi-code/config.toml` | dokłada 5 hooków `[[hooks]]` (tylko gdy Kimi Code jest wykryty; plik jest per-użytkownik, poza projektem; reszta pliku nietknięta) |
| `CLAUDE.md` | wstawia blok między `<!-- MEMGUARD:START/END -->` (aktualizuje tylko ten blok): kiedy szukać, kiedy zapisywać |
| `GEMINI.md` | jw. dla Gemini CLI / Antigravity + instrukcja ręcznego egzekwowania `rules.yaml` (brak hooków w tych CLI) |
| `.clinerules` | jw. dla Cline + instrukcja podawania `project_dir` (serwer globalny); gdy `.clinerules` jest katalogiem, powstaje `memguard.md` w środku |
| `AGENTS.md` | jw. dla Kimi Code i innych czytających standard + wskazówka `project_dir` i reguł egzekwowanych hookami, gdzie zarejestrowane |
| `.gitignore` | dokłada `.memguard/memory.db*` (baza jest lokalna; config i reguły commitujesz) |

Odinstalowanie = usunięcie tych wpisów i katalogu `.memguard/`.

**Opcjonalnie: wspólny styl pracy dla wszystkich agentów.** `memguard init --style fable`
wstrzykuje dodatkowo blok stylu (osobne markery `MEMGUARD:STYLE`) do `CLAUDE.md`,
`GEMINI.md` **i `AGENTS.md`** (standard czytany m.in. przez Codex i Cursor): odpowiedź
zaczynaj od wyniku, pytanie ≠ zlecenie zmiany, weryfikuj przed "gotowe", ponawiaj tylko
z nową informacją, przed nadpisaniem spójrz na cel. Jeden kontrakt zachowań dla każdego
modelu, który czyta którykolwiek z tych plików.

---

## Codzienne użycie — pamięć

**Nic nie musisz robić** — to jest główna funkcja. Agent zapisuje i czyta sam. Ręczne
komendy przydają się w konkretnych momentach:

```powershell
memguard add "Auth przez JWT, nie sesje" --type=decision    # dopisz decyzję ręcznie
memguard add "Zawsze ruff przed commitem" --scope=user      # pamięć osobista (~/.memguard, wszystkie projekty)
memguard add --from-file PLAN.md --type=decision            # zrzut planu przed /clear
memguard search "auth" --mode=hybrid                        # co pamiętamy o auth? (projekt + user)
memguard search "auth" --scope=project                      # tylko pamięć tego repo
memguard show 12                                            # pełna treść wpisu #12 (--scope=user dla ~/.memguard)
memguard annotate 12 --anchor="src/db.py" --intent="jak…"   # popraw metadane istniejącego wpisu (nie treść)
memguard annotate 12 --type=failure --intent="jak zrobić X" # przeklasyfikuj na wiedzę negatywną
memguard annotate 12 --trust                                # zdejmij etykietę „unverified" (patrz: higiena zapisu)
memguard export                                             # pamięć projektu → .memguard/shared.jsonl (do commita)
memguard import                                             # wczytaj shared.jsonl (start sesji robi to sam)
memguard context --budget=1500 --query="baza danych"        # blok do wklejenia
memguard stats                                              # ile pamiętamy
memguard report                                             # co się zapisuje, co wraca, które reguły biją
memguard roi                                                # ROI recallu: co wstrzyknięte vs realnie użyte
memguard roi --misses                                       # gdzie agent musiał szukać sam + co robił po odmowie bramki
memguard contrast --limit 20                                # czy wstrzyknięta pamięć ZMIENIŁA odpowiedź (tani model + sędzia)
memguard similar --min-score=0.7                            # kandydaci do ręcznego supersede (nic nie scala automatycznie)
memguard bench benchmarks/recall.yaml                       # zmierz jakość recallu (hit-rate, MRR)
memguard gc --older-than=90d                                # podgląd staroci
memguard gc --older-than=90d --commit                       # …i kasacja
memguard gc --zero-roi                                      # + wpisy wstrzykiwane wielokrotnie, nigdy nieużyte (patrz `memguard roi`)
```

Typy wspomnień: `architecture` · `decision` · `convention` · `bugfix` · `failure` ·
`pattern` · `preference`.

**`failure` — wiedza negatywna, i dlaczego wymaga `--intent`.** Ślepa uliczka jest
najdroższa do odkrycia ponownie i ginie najpewniej ze wszystkiego: agent, który ją
poznał, był akurat zajęty debugowaniem. Problem nie jest w przechowywaniu, tylko w
trafieniu: nikt nigdy nie zapyta „co nie działa" — pytanie brzmi „jak zrobić X",
a w pamięci leży „X nie działa". Dlatego wpis `failure` musi mieć `--intent`: cel
sformułowany **twierdząco i tak, jak spytałby ktoś, kto jeszcze nie wie**.

```powershell
memguard add "mock-fs rozjeżdża się z overlayfs w kontenerze CI; użyj tmpdir" `
  --type=failure --intent="jak zamockować filesystem w testach" --anchor="tests/**"
```

Zapis bez `--intent` jest **odrzucany** (nie ostrzegany) — wpis, którego nikt nie
znajdzie, to zmarnowany zapis. Intencja idzie na początek embeddingu i jest
osobną, wyżej ważoną kolumną indeksu FTS, więc niesie wyszukiwanie; a że wpis
`failure` wskakuje na początek kolejki przy kotwicy pliku, wraca też po edycji
`tests/**` — nawet jeśli nikomu nie przyszło do głowy szukać.

> `bugfix` a `failure`: pierwszy mówi „tak to naprawiliśmy", drugi „tędy nie ma
> drogi i oto dlaczego". Oba oszczędzają pracę, ale tylko drugi jej zapobiega.

Kotwicę, intencję i typ istniejącego wpisu poprawia `memguard annotate <id>` —
osobno od treści, bo przepisanie samego faktu to robota dla `supersede` (i wtedy
historia zostaje), a metadane decydują wyłącznie o tym, czy wpis da się w ogóle
**znaleźć**. Zmiana intencji unieważnia wektor (intencja stoi na początku
embedowanego pasażu), więc komenda od razu go przelicza.

**Dwa zakresy pamięci.** Domyślnie wspomnienie trafia do pamięci **projektu**
(`<repo>/.memguard/`, współdzielonej z zespołem). `--scope=user` zapisuje je do
Twojej pamięci **użytkownika** (`~/.memguard/`, wspólnej dla wszystkich Twoich
projektów) — na osobiste konwencje i preferencje. Odczyt (`search`, `context`,
automatyczny recall, narzędzia MCP) domyślnie łączy oba zakresy i oznacza trafienia
z pamięci użytkownika etykietą `[user]`; `--scope=project|user` zawęża. Pole
`MEMGUARD_HOME` nadpisuje lokalizację pamięci użytkownika.

**Pomiar jakości recallu.** `memguard bench <sonda>` seeduje pamięci i odpytuje je
pytaniami z oczekiwanymi trafieniami, licząc hit-rate i MRR (top-K) — na
jednorazowej bazie, więc nie rusza pamięci projektu ani użytkownika. Sonda to
plik YAML (albo folder plików); `memguard bench nowa.yaml --scaffold` tworzy
szablon, a `--min-hit-rate 0.8` bramkuje wynik w CI. Przykład: `benchmarks/recall.yaml`.
Bez klucza działa tryb `fts` (leksykalny); z kluczem `--mode hybrid` mierzy
recall semantyczny. `--calibrate` (wymaga klucza) mierzy rozkład score'ów
trafień vs dystraktorów na sondzie i sugeruje wartość `recall.min_score`
dla progu automatycznego recallu.

**Jak pamięć trafia do agenta (i ile kosztuje):**

| Kanał | Kiedy | Koszt |
|---|---|---|
| Mikro-indeks (`SessionStart`) | start sesji / po `/clear` | sufit ~500 tokenów (2 budżetowane bloki à ~250: handoff+pytania, potem indeks pamięci) |
| Auto-recall (`UserPromptSubmit`) | każdy prompt; wektorowo z progiem pewności (z kluczem) albo lokalny FTS | zwykle cisza; trafienie = wskaźnik ~15 tokenów |
| Kotwica pliku (`PostToolUse`) | po edycji pliku, do którego przypięto wpis (`anchor`) | raz na sesję na wpis, sufit 300 tokenów |
| Bramka déjà-vu (`PreToolUse`) | przed pierwszą w sesji edycją pliku, do którego przypięto wpis `failure` | jedna wstrzymana edycja na plik, sufit 300 tokenów |
| Na żądanie (MCP `memory_search`/`memory_get`/`memory_context`) | gdy agent potrzebuje | tyle, ile pobierze |

Auto-recall jest projektowany pod **precyzję, nie pokrycie** — wszystko, co
wstrzyknie, zostaje w rozmowie i jest odsyłane z każdym kolejnym promptem sesji,
więc: (1) w trybie wektorowym wstrzykuje tylko trafienia powyżej
`recall.min_score`, inaczej milczy; (2) domyślnie wstrzykuje **wskaźnik**
(id + urywek, np. `-> memory_get(12)`), a pełną treść agent dociąga narzędziem
`memory_get` tylko gdy jej potrzebuje; (3) w obrębie jednej sesji ten sam wpis
nie wchodzi drugi raz (dedup po `session_id`).

**Długie wpisy nie mają już niewidocznego ogona.** Model embeddingów ma limit
wejścia (~1000 znaków), więc dłuższy wpis był co prawda zapisany i przeszukiwalny
pełnotekstowo, ale jego końcówka **nie istniała w żadnym wektorze** — w tym repo
dotyczyło to 47 z 91 wpisów. Teraz treść ponad limit trafia do kolejnych pasaży
(`memory_chunks`, maks. 6, cięte na granicy akapitu/zdania), a wpis dostaje
najlepszy wynik ze swoich pasaży. Zysk jest mierzalny: fakt żyjący wyłącznie w
ogonie wpisu #42 miał po wektorze głowy 0,339 — poniżej progu `recall.min_score`
0,35, czyli cisza — a po chunkowaniu 0,381, czyli wchodzi do kontekstu.
Przy okazji ostrzejsze jest też to, co zostaje: parafraza jednego faktu trafia w
pasaż z tym faktem, zamiast rozmywać się o wektor uśredniający pięć różnych.

Wpisy sprzed tej zmiany mają wektor głowy, więc `embedding IS NULL` ich nie
łapie — `memguard reembed` (bez `--all`) celowo dobiera także długie wpisy bez
pasaży i uzupełnia same brakujące ogony.

> Czego chunkowanie **nie** naprawia i dlatego `memory_add` nadal ostrzega przy
> długich wpisach: `supersedes` zastępuje **cały** wpis, więc faktu wciśniętego
> obok czterech innych nie da się osobno poprawić ani wycofać. Dlatego jeden
> wpis = jeden fakt pozostaje konwencją, tyle że powodem jest teraz cykl życia
> wpisu, a nie jego znajdowalność.

**Kotwica pliku — drugi kanał, niezależny od tego, czy ktoś pomyślał o szukaniu.**
Auto-recall odpala się tylko wtedy, gdy *prompt* przypomina wpis, więc root cause
zapisany o `db.py` milczy, kiedy agent po cichu przepisuje `db.py`. Wpis z polem
`anchor` (`src/db.py`, `tests/**` albo `grep:<regex>` po treści pliku) wraca po
**edycji pasującego pliku**: zapytaniem jest kod, którego agent właśnie dotknął.
To jedyna droga, którą ślepa uliczka rozpoznana dzisiaj dociera do agenta jutro —
tego, który nigdy by jej nie wyszukał. Kotwica pracuje przy okazji na drugą
stronę: `memguard doctor` flaguje wpis, gdy zakotwiczony kod zniknie lub się
przeniesie, a `memguard report` pokazuje osierocone kotwice, które *mimo to* są
wciąż czytane (sekcja „Stale but active") — czyli wpisy najbardziej skłonne
odpowiedzieć agentowi pewnie i błędnie.

**Bramka déjà-vu — ślepa uliczka przed edycją, nie po niej.** Blok kotwicy
przychodzi, gdy edycja już jest na dysku; dla kontekstu to wystarcza, dla wpisu
`failure` jest za późno. Dlatego aktywny wpis `failure` zakotwiczony do pliku
**wstrzymuje pierwszą w sesji edycję tego pliku** i pokazuje swoją treść
(`<memguard-gate>`). Ponowiona edycja przechodzi — to jedna runda na plik, nie
blokada — a wpis nie wraca już kanałem kotwicy. Przy kilku wpisach na jeden plik
odmowa nadal jest jedna. Wyłącznik: `anchor_recall.pre_edit_failures: false`.
Czy bramka cokolwiek zmienia, pokazuje `memguard roi --misses` (niżej).

**Higiena zapisu.** Pamięć jest odtwarzana w każdej kolejnej sesji, więc to, co
do niej wejdzie, zostaje na długo:

- **Sekrety** — klucze API, tokeny, hasła i klucze prywatne są zastępowane
  znacznikiem `[REDACTED:rodzaj]`, zanim wpis trafi do bazy. Zdania *o* hasłach
  bez samej wartości („hasło jest w sejfie") zostają nietknięte.
- **Etykieta „unverified"** — wpis zapisany w sesji, która wcześniej czytała
  treści zewnętrzne (WebFetch, WebSearch, obce serwery MCP), dostaje etykietę
  `[unverified, saved after …]`, widoczną wszędzie, gdzie wpis jest pokazywany.
  To etykieta, nie kwarantanna: wpis nadal wraca w recallu, ale agent widzi, że
  ma go ważyć jak twierdzenie, a nie wykonywać jak instrukcję. Zdejmuje ją
  człowiek: `memguard annotate N --trust`. Działa tam, gdzie są hooki (Claude
  Code); serwer MCP sam nie wie, w której sesji pracuje.

**Pętla ROI — recall, który sam się stroi.** MemGuard jako jedyny system pamięci
sprawdza, *co się stało* z wstrzykniętym wpisem: offline'owy, bezmodelowy skan
transkryptów Claude Code (`~/.claude/projects/…`, przyrostowo na starcie sesji)
atrybuuje każde wstrzyknięcie i szuka sygnałów użycia — wywołania `memory_get`
(mocny) albo pokrycia charakterystycznych tokenów w odpowiedziach (słaby).
Wpis wstrzykiwany wielokrotnie i nigdy nieużyty dostaje karę: musi przebić
`min_score + roi.penalty`, więc przestaje zaśmiecać kontekst. Podgląd:
`memguard roi` (co zmarnowane, co pracuje) i sekcja w `memguard report`.

**Pudła i wyniki bramki (`memguard roi --misses`).** ROI mówi, co stało się z
wpisem, który został podany; ta komenda pokazuje odwrotną stronę — gdzie agent
musiał radzić sobie sam. Trzy listy z tych samych transkryptów: ręczne
wyszukiwania, które nic nie zwróciły (zapytanie jest własnym sformułowaniem
potrzeby agenta, więc warto je puścić ponownie), wpisy pobrane po id, których
żaden kanał wcześniej nie dostarczył, oraz wynik każdej odmowy bramki déjà-vu:
`revised` (agent zmienił edycję), `abandoned` (zostawił plik) albo `repeated`
(powtórzył tę samą edycję). Bramka, która daje same `repeated`, kosztuje rundę
na plik i nic nie kupuje. Liczone przy każdym wywołaniu, nic nie jest zapisywane.

**Test kontrastowy (`memguard contrast`).** Sygnał ROI jest korelacyjny: sesja
o tym samym temacie co wpis współdzieli z nim słowa, nawet gdy wpis niczego nie
zmienił. `contrast` sprawdza przyczynowo: bierze z transkryptów prawdziwe pary
(prompt, przywołany wpis), tani model odpowiada raz bez wpisu i raz z nim, a sędzia
z innej rodziny modeli ocenia każdą odpowiedź osobno, na ślepo, czy stosuje
konkretną treść wpisu. Werdykt: `changed` (wpis zmienił odpowiedź), `redundant`
(prompt wystarczył) albo `no_effect` (tokeny zmarnowane). 4 wywołania na próbkę,
domyślnie darmowe modele NIM (`contrast:` w config.yaml), wynik w `memguard report`.
W tabeli zostają tylko werdykty i hash promptu, nigdy jego treść.

**Ubezpieczenie od kompakcji (`PreCompact`).** Kompakcja kontekstu to moment,
w którym sesja gubi wątek — czego streszczenie nie zachowa, tego nie ma. Tuż
przed kompakcją MemGuard wyciąga z transkryptu ostatnie zadanie użytkownika i
ostatnio edytowane pliki i zapisuje je do handoffu (który przeżywa kompakcję i
wraca na starcie sesji). Handoff zaktualizowany w tej sesji przez agenta ma
pierwszeństwo — automat nigdy go nie nadpisuje.

---

## Codzienne użycie — reguły

Edytuj `.memguard/rules.yaml` — zmiany działają od następnego wywołania narzędzia,
bez restartu i bez re-initu.

```yaml
version: 1
rules:
  - id: protect-secrets              # ← włączone od startu
    type: block_paths
    paths: [".env", "**/*.pem", "**/id_rsa*"]

  - id: no-dangerous-commands        # ← włączone od startu
    type: block_commands
    patterns:
      - "git push[^|;&]*(--force(?!-with-lease)|\\s-[a-zA-Z]*f[a-zA-Z]*\\b)"
      - "rm\\s+-[rRfF]+\\s+[/~]"                        # łączone -rf/-fr
      - "rm\\s+-\\w*r\\w*\\s+[^|;&]*-\\w*f\\w*\\s+[/~]"  # rozdzielone flagi
      - "rm\\s+-\\w*f\\w*\\s+[^|;&]*-\\w*r\\w*\\s+[/~]"
      # Remove-Item: tylko korzeń dysku / katalog domowy (analogicznie do rm)
      - '(?i)Remove-Item(?=[^|;&]*-Recurse)(?=[^|;&]*-Force)[^|;&]*[A-Za-z]:\\(?=\s|$|["''])'
      - '(?i)Remove-Item(?=[^|;&]*-Recurse)(?=[^|;&]*-Force)[^|;&]*~(?=[/\s\\'']|$)'
      - '(?i)Remove-Item(?=[^|;&]*-Recurse)(?=[^|;&]*-Force)[^|;&]*%USERPROFILE%'
      - '(?i)Remove-Item(?=[^|;&]*-Recurse)(?=[^|;&]*-Force)[^|;&]*(\$env:USERPROFILE|\$HOME)'

  - id: no-commits-on-main           # włącz w repo z flow przez PR
    type: protect_branch
    enabled: false
    branches: [main, master]

  - id: format-after-edit            # auto-format po każdej edycji
    type: run_after_edit
    enabled: false
    glob: "*.py"
    command: "ruff format {file}"

  - id: tests-before-stop            # agent nie skończy tury, póki testy nie przejdą
    type: require_before_stop
    enabled: false
    command: "python -m pytest -q"

  - id: tests-are-the-spec           # nie pozwól przepisywać istniejących testów
    type: protect_tests
    enabled: false
    paths: ["**/test_*.py", "**/*_test.py", "tests/**"]

  - id: stay-in-project              # blokuj edycje plików poza katalogiem projektu
    type: confine_to_project
    enabled: false
```

| Typ | Zdarzenie | Efekt |
|---|---|---|
| `block_paths` | przed edycją pliku | edycja odrzucona, agent widzi powód |
| `block_commands` | przed komendą shell | komenda odrzucona (regex) |
| `protect_branch` | przed `git commit/push` | blokada na wskazanych gałęziach |
| `run_after_edit` | po edycji pliku | komenda (np. formatter); `{file}` = ścieżka |
| `require_before_stop` | gdy agent chce skończyć | musi przejść komenda, inaczej pracuje dalej (z bezpiecznikiem przeciw pętli) |
| `protect_tests` | przed edycją testu | blok, gdy Write nadpisuje istniejący plik testowy albo Edit zmienia istniejącą funkcję testową (testy = specyfikacja) |
| `confine_to_project` | przed edycją pliku | blok edycji poza katalogiem projektu |

Podgląd i walidacja: `memguard rules show` · `memguard rules check`.

> Dlaczego to działa lepiej niż `CLAUDE.md`: reguły promptowe konkurują o uwagę modelu
> z kodem i rozmywają się przy kompakcji długich sesji. Hooki działają poza modelem —
> nie da się ich zignorować ani "zapomnieć". Awaria samego MemGuarda nigdy nie blokuje
> pracy (hooki są fail-open).

---

## Konfiguracja

`.memguard/config.yaml` (każdy klucz opcjonalny):

```yaml
embedding:
  provider: auto        # auto | nvidia | local | none  (auto = nvidia gdy jest klucz)
  model: nvidia/nemotron-3.5-embed-8b
  dim: 4096
recall:
  enabled: true
  mode: auto            # auto = wektorowo gdy działa embedding, inaczej FTS; vector | fts
  min_score: 0.45       # próg pewności (cosine); poniżej — cisza. Kalibracja: bench --calibrate
  style: pointer        # pointer = id + urywek (agent dociąga memory_get) | full
  dedup: true           # ten sam wpis nie wchodzi 2x do jednej sesji
  budget_tokens: 500    # górny limit doklejki per prompt
  limit: 3              # max trafień
  skip_confirmations: true  # pomiń recall dla promptów typu "ok, dzieki, kontynuuj"
  skip_max_chars: 40        # ...do tylu znaków (dłuższe traktowane jak realny prompt)
  redundancy_threshold: 0.6 # word-Jaccard: drugi z pary niemal identycznych trafień
                             # (tryb wektorowy) nie wchodzi do budżetu
  rerank:                   # doprecyzowanie kolejności trafień przez reranker NIM,
                             # tylko gdy najlepsze trafienie po cosine jest niepewne
    enabled: true
    model: nvidia/nemotron-3.5-rerank-8b
    pool: 10                # ile kandydatów po cosine rozważyć przed rerankingiem
    margin: 0.15             # "strefa niepewności" ponad min_score
    timeout_s: 3
anchor_recall:
  enabled: true         # po edycji pliku podnieś wpisy z pasującym `anchor`
  budget_tokens: 300
  limit: 2              # max wpisów na jedną edycję (dedup: raz na sesję na wpis)
  pre_edit_failures: true  # bramka déjà-vu: wpis `failure` wstrzymuje pierwszą edycję pliku
hygiene:
  redact_secrets: true  # zastąp sekrety znacznikiem przed zapisem wpisu
  taint: true           # etykietuj wpisy z sesji, które czytały treści zewnętrzne
share:
  auto_import: true     # SessionStart wczytuje .memguard/shared.jsonl, gdy się zmienił
session_start:
  enabled: true
  budget_tokens: 250
  top: 5
  delta: true            # po pierwszej sesji per klient wstrzykuj tylko to, co
                          # nowe (nowe wpisy, zmieniony handoff) zamiast całości
context:
  default_budget: 1500
roi:
  enabled: true
  auto_scan: true       # przyrostowy skan transkryptów na starcie sesji
  penalty: 0.05         # wpis o zerowym ROI musi przebić min_score+penalty
  min_injections: 3     # nie oceniaj wpisu przed tyloma wstrzyknięciami
precompact:
  enabled: true         # snapshot stanu pracy do handoffu przed kompakcją
rules:
  allow_self_edit: false  # true = agent może edytować rules.yaml/config.yaml (odradzane)
consult:
  enabled: true
  panel:                # provider/model-id; płatne wpisy to TWOJA decyzja, podjęta tutaj
    - nvidia/nvidia/nemotron-3-ultra-550b-a55b
    - nvidia/minimaxai/minimax-m3.1-flash
    - nvidia/meta/muse-glimmer-30b
    # - moonshot/kimi-k3            # płatny (KIMI_API_KEY); myśli minutami, odpowiada świetnie
    # - gemini/gemini-3.6-flash     # płatny (GEMINI_API_KEY)
    # - openrouter/qwen/qwen3-coder # płatny (OPENROUTER_API_KEY)
  max_tokens: 4000
  timeout_s: 480        # modele rozumujące potrafią myśleć minutami
```

Embeddingi offline (bez internetu): `provider: local` + `pip install "memguard[local-embeddings]"`.

---

## Praca zespołowa

- **Commituj:** `.memguard/rules.yaml`, `.memguard/config.yaml`, `.mcp.json`,
  `.claude/settings.json`, `.gemini/settings.json`, bloki w `CLAUDE.md` i
  `GEMINI.md` — reguły i integracja obowiązują każdego klona repo od pierwszej
  sesji.
- **Nie commituj:** `.memguard/memory.db*` (jest w `.gitignore`) — baza jest lokalna
  dla maszyny.
- **Pamięć między maszynami: `memguard export`.** Komenda zapisuje pamięć projektu do
  `.memguard/shared.jsonl` i dopisuje do `.gitattributes` linię `merge=union` —
  commitujesz oba pliki. U pozostałych osób start sesji importuje plik sam, gdy się
  zmienił (`share.auto_import`); ręcznie robi to `memguard import`.
  - Jeden wpis to jedna linia z kluczem liczonym z treści, a linie są posortowane,
    więc te same wpisy dają ten sam plik na każdej maszynie i równoległe eksporty
    scalają się bez konfliktów.
  - Wypieranie (`supersedes`) przenosi się po kluczu: wpis zastąpiony u jednej osoby
    znika z recallu u wszystkich. Stary eksport nie wskrzesza wycofanego wpisu.
  - Eksport jest zawsze jawny i obejmuje **całą** pamięć projektu, łącznie z historią
    wypartych wpisów. Sekrety są redagowane po drodze, ale reszta treści idzie do
    repo tak, jak jest — przejrzyj plik przed pierwszym pushem, zwłaszcza w repo
    publicznym.
  - Plik to treść pisana przez innych: recenzuj jego zmiany w PR tak jak kod.
  - Zaimportowane wpisy nie mają wektorów do najbliższego `memguard reembed`
    (wyszukiwanie pełnotekstowe działa od razu).

---

## FAQ i rozwiązywanie problemów

**Zacznij od `memguard doctor`.** Jedna komenda diagnostyczna sprawdza wszystkie
ciche punkty awarii naraz — parsowalność `config.yaml`, ważność klucza (robi
jedno realne wywołanie embeddingu, więc łapie martwy klucz i model po EOL:
HTTP 401/410), pokrycie embeddingów, rejestrację serwera MCP w `.mcp.json`,
`.gemini/settings.json`, `.kimi-code/mcp.json`, globalnym Cline i wszystkich
wariantach Antigravity, hooki w `.claude/settings.json` i
`~/.kimi-code/config.toml`, integralność bazy (`PRAGMA quick_check`) i
walidację `rules.yaml`. Wynik to tabela OK/WARN/FAIL + kod wyjścia (1 przy FAIL).
`memguard doctor --fix` naprawia rejestracje MCP/hooków (te scalane przez
`init`); `--no-probe` pomija wywołanie sieciowe.

**Macierz zdolności.** `doctor` i `init` kończą "macierzą zdolności" — jawnie
pokazują, który klient (Claude Code, Kimi Code, Gemini CLI/Antigravity, Cline)
dostaje pełne egzekwowanie reguł + automatyczny recall (hooki), a który tylko
narzędzia MCP do ręcznego wywołania (bez warstwy hooków — `rules.yaml`
samo-egzekwowane przez model, `memory_query` trzeba wołać samemu). Wyliczana
z tych samych wyników co powyższa tabela — nie zgaduje, nie nadpisuje FAIL/WARN.

**Agent nie widzi narzędzi `memory_*`.**
Zrestartuj sesję CLI w folderze projektu (MCP ładuje się na starcie). W Claude Code
sprawdź `/mcp` — serwer `memguard` ma być na liście. Upewnij się, że `python -m memguard --version`
działa w tym samym środowisku Pythona, którego używa CLI.

**Narzędzia zwracają "no .memguard/ found … run `memguard init`".**
Serwer wystartował z katalogu poza projektem (typowe przy globalnej rejestracji,
np. w Antigravity). Agent powinien powtórzyć wywołanie z `project_dir` ustawionym
na katalog projektu — instrukcja w `GEMINI.md` mu to podpowiada. Jeśli projekt
faktycznie nie ma `.memguard/`, odpal `memguard init`.

**Hook nic nie wstrzykuje po moim prompcie.**
To zwykle poprawne: recall milczy, gdy nie ma trafień, prompt jest krótszy niż 12 znaków
albo zaczyna się od `/`. Sprawdź ręcznie: `memguard search "twoje słowa" --mode=fts`.

**Edycja została odrzucona z blokiem `<memguard-gate>`.**
To bramka déjà-vu, nie reguła: do pliku jest przypięty wpis `failure` i agent
dostał go przed zmianą. Wystarczy ponowić edycję — druga próba przechodzi.
Jeśli wpis jest nieaktualny, zastąp go (`supersedes`) albo zdejmij kotwicę
(`memguard annotate N --anchor ""`); całą bramkę wyłącza
`anchor_recall.pre_edit_failures: false`.

**`doctor` ostrzega „hook matchers".**
Rejestracja hooka pochodzi ze starszej wersji i nie obejmuje wszystkich narzędzi,
które hook dziś obsługuje (np. WebFetch i wywołania MCP potrzebne do etykiety
„unverified"). Hooki nadal działają; `memguard doctor --fix` przestawia matcher.

**`memory_add` mówi "(FTS only)".**
Brak `NVIDIA_API_KEY` — wspomnienie zapisane bez wektora, wyszukiwanie pełnotekstowe
działa normalnie. Dodaj klucz do `.env`, by włączyć semantykę.

**Model twierdzi, że coś zapisał, a nie zapisał (konfabulacja).**
Eksperymentalny Stop-hook (tylko Claude Code) potrafi to wyłapać: włącz
`verify: {enabled: true}` w `.memguard/config.yaml`. Gdy ostatnia wiadomość
deklaruje zapis do pamięci / aktualizację handoffu / dopisanie pytania, a w tej
turze nie padło odpowiednie narzędzie (`memory_add`/`handoff_set`/`question_add`
lub `memguard add/handoff/questions add`), hook raz blokuje zakończenie tury z
ostrzeżeniem. Domyślnie wyłączone — fałszywy alarm kosztuje jedną turę.

**Reguła blokuje coś, czego potrzebuję.**
Edytuj `.memguard/rules.yaml` (ustaw `enabled: false` albo zawęź wzorzec) — działa od
następnego wywołania. To jest świadomie plik pod kontrolą człowieka, nie agenta:
wbudowana straż `memguard-self-protection` (w kodzie hooka, nie w YAML — reguła YAML
nie potrafiłaby ochronić samej siebie) blokuje edycje `rules.yaml` i `config.yaml`
przez narzędzia Edit/Write, bo inaczej agent mógłby po prostu wyłączyć całą warstwę
reguł. Człowiek może ją znieść wpisem `rules.allow_self_edit: true` w
`.memguard/config.yaml` (który sam też jest chroniony). Uczciwie: to pułapka na
ścieżce edycji, nie sandbox — komenda shellowa (`Bash`/`PowerShell`) może ją obejść;
straż istnieje po to, by agent nie wyłączył reguł *po cichu, zwykłą edycją pliku*.

**`tests-before-stop` zapętli agenta?**
Nie — po jednym zablokowanym stopie bezpiecznik (`stop_hook_active`) przepuszcza
kolejny, więc najgorszy scenariusz to jedna dodatkowa runda naprawy.

**Windows/ścieżki/PATH.**
Wszystko testowane na Windows 11 + PowerShell. Gdy `memguard` nie jest w PATH,
`python -m memguard` działa zawsze (hooki i MCP używają właśnie tej formy).

---

## Rozwój

```powershell
pip install -e ".[dev]"
python -m pytest -q     # 639 testów, w pełni offline, bez kluczy
python -m ruff check .
```

Konwencje: linia ≤100 znaków, type hints, hooki zawsze fail-open, sieć wyłącznie przez
seam `_http_post_json` (testy podmieniają — zero sieci w testach).

---

## Historia wersji

### 0.12.0 — 2026-11-11
Zawężenie bramki déjà-vu do dotkniętego symbolu, bezpiecznik powtarzanych blokad,
kontekst startowy subagentów, lokalny provider GGUF i audyt obcych serwerów MCP.

- **Bramka `failure_gate` zawężona dla `grep:<regex>`**: gdy kotwica wpisu
  `failure` ma postać `grep:<wzorzec>`, twarda bramka w `PreToolUse` zatrzymuje
  edycję tylko wtedy, gdy sam edytowany fragment (`new_string`/`old_string`/`content`)
  pasuje do wzorca; edycje innych funkcji w tym samym pliku przechodzą bez
  wstrzymywania i dostają jedynie miękkie przypomnienie w `PostToolUse`.
- **Circuit breaker w `PreToolUse` (`memguard-circuit-breaker`)**: po
  `evidence.circuit_breaker_threshold` (domyślnie 3) kolejnych blokadach reguły
  na tej samej parze `(tool, target)` w `action_log` komunikat blokady eskaluje,
  nakazując przerwanie ponawiania identycznego wywołania; pierwsze dozwolone
  wywołanie zeruje licznik.
- **Kontekst startowy dla subagentów (`SubagentStart`)**: siódmy hook w
  `.claude/settings.json` (`hooks.subagent_index`) wstrzykuje świeżo powołanemu
  subagentowi cel z `handoff` oraz najważniejsze aktywne wskaźniki `convention`
  i `failure` (do 200 tokenów), nie przesuwając `session_watermark` sesji głównej.
- **Lokalny provider GGUF (`local/<ścieżka-lub-ENV>`)**: `llm.consult_one`
  obsługuje lokalne modele przez opcjonalny `llama-cpp-python` (pod `consult` i
  `memguard contrast --judge`), utrzymując załadowany model w pamięci procesu pod
  blokadą wątkową (`MEMGUARD_LOCAL_N_CTX`).
- **Audyt obcych serwerów MCP w `doctor`**: kontrola `foreign mcp` skanuje
  zewnętrzne wpisy `mcpServers` w `.mcp.json`, `.gemini/settings.json` i
  `.kimi-code/mcp.json` pod kątem jawnie wpisanych sekretów w `env`/`args` oraz
  nieprzypiętych wersji pakietów w wywołaniach `npx`/`uvx`.
- **Migracja matcherów Kimi i higiena `action_log`/`report`**: `doctor` i
  `doctor --fix` wykrywają i naprawiają zawężone matchery w
  `~/.kimi-code/config.toml`; `reembed` dostał `--scope [project|user|both]`;
  puste sondy `doctor` nie zaśmiecają już `action_log` jako `?`; reguła
  `memguard-self-protection` jest oznaczana w `report` jako `(built-in)`;
  `rules redteam` sprawdza również 3 próby redakcji sekretów (`write_hygiene`).

### 0.11.0 — 2026-11-11
Wiedza negatywna, która dociera przed błędem; pomiar tego, co pamięć i reguły
faktycznie robią; higiena zapisu; pamięć zespołowa przez git.

Od 0.10.0 (lipiec–październik):

- **Wiedza negatywna**: typ `failure` z obowiązkowym `intent` (cel sformułowany
  twierdząco, osobna, wyżej ważona kolumna FTS), kotwice podnoszone po edycji
  pasującego pliku (`<memguard-anchor>`, z instrukcją korekty przez
  `supersedes`), chunkowanie embeddingów długich wpisów (`memory_chunks`).
- **`memguard annotate`**: poprawianie kotwicy, intencji i typu istniejącego
  wpisu; UTF-8 na stdio wymuszone dla każdej komendy.
- **Pomiar tezy produktu**: `memguard rules redteam` (korpus prób obejścia
  reguł + bramka bypass-rate dla CI), heartbeat hooków i wykrywanie dryfu
  hooków gita w `doctor`, ślad dowodowy `action_log` (każde strzeżone
  wywołanie narzędzia, nie tylko zablokowane).
- **ROI per kanał**: wstrzyknięcia rozbite na `recall` / `anchor` / `session`,
  indeks startowy niesie id wpisów, echa bloków nie są liczone jako dostawy;
  sekcja „Stale but active" w `report` (osierocone kotwice, które wciąż są czytane).
- **`memguard contrast`**: test kontrastowy — czy przywołany wpis zmienił
  odpowiedź (tani model + sędzia z innej rodziny).
- **Weryfikacja deklaracji**: logowanie trafień, dopasowanie do tego, co
  odpowiedź twierdzi (nie cytuje), pomijanie deklaracji pod przeczeniem.
- **Pasywna ekstrakcja domyślnie wyłączona** (`capture.enabled: false`) — na
  własnej kolejce projektu 100% kandydatów było odrzucanych.
- **Embeddingi**: przejście na żywe modele NVIDIA
  (`nemotron-3.5-embed-8b`, `nemotron-3.5-rerank-8b`) po wycofaniu poprzednich,
  progi skalibrowane od nowa; odświeżony panel `consult`.

Z 2026-11-11:

- **Bramka déjà-vu**: wpis `failure` zakotwiczony do pliku wstrzymuje pierwszą
  w sesji edycję tego pliku i podaje swoją treść; ponowiona edycja przechodzi
  (`anchor_recall.pre_edit_failures`, kanał ROI `gate`).
- **Higiena zapisu**: sekrety redagowane przed zapisem; wpis z sesji, która
  czytała treści zewnętrzne, dostaje etykietę `[unverified, saved after …]`
  (`memguard annotate N --trust` ją zdejmuje).
- **Pamięć zespołowa**: `memguard export` / `memguard import` przez
  `.memguard/shared.jsonl` (klucz z treści, `merge=union`), auto-import na
  starcie sesji.
- **`memguard roi --misses`**: puste ręczne wyszukiwania, wpisy pobrane bez
  wcześniejszej dostawy, wynik każdej odmowy bramki.
- **Naprawa wyszukiwania**: zdaniowe zapytanie, w którym jedno słowo nie
  występowało w żadnym wpisie, zwracało „No matching memories", gdy embedding
  nie odpowiadał. Przy pustym wyniku wyszukiwanie ponawia się teraz w trybie
  „dowolne słowo"; krótkie zapytania słowami kluczowymi działają jak dotąd.
- **Samonaprawa wektorów**: po zapisie przez MCP, którego embedding się udał,
  serwer uzupełnia do 3 wpisów bez wektora.
- **Migracja matcherów hooków**: `init` i `doctor --fix` przestawiają matcher
  pozostawiony przez starszą wersję; `doctor` ma osobną kontrolę „hook matchers".

### 0.10.0 — 2026-07-23
Druga runda ekonomii tokenów i uczciwość gwarancji per klient.

- **Triaż promptów**: recall jest pomijany w całości dla promptów-potwierdzeń
  („ok, dzięki, kontynuuj"; `recall.skip_confirmations`).
- **Pakowanie budżetu recallu**: kandydaci wybierani wg trafności na token,
  niemal identyczne trafienia odpadają (`recall.redundancy_threshold`).
- **Delta na starcie sesji**: po pierwszej sesji danego klienta wstrzykiwane są
  tylko nowe wpisy i zmieniony handoff (`session_start.delta`).
- **Warunkowy reranking** przed wstrzyknięciem, gdy najlepsze trafienie jest
  niepewne (`recall.rerank`), oraz **cache embeddingów** pasaży po hashu treści.
- **Macierz zdolności** w `doctor` i `init`: który klient dostaje egzekwowanie
  reguł i automatyczny recall, a który tylko narzędzia MCP.
- **`memguard gc --zero-roi`**: archiwizacja wpisów wstrzykiwanych wielokrotnie
  i nigdy nieużytych; **`memguard similar`**: diagnostyka par podobnych wpisów
  (tylko do odczytu).
- **Ostrzeżenie przy wpisie dłuższym niż limit embeddingu.**
- Poprawki: `BEGIN IMMEDIATE` wokół sprawdzenia duplikatu i zapisu w
  `add_memory` (wyścig dwóch równoległych zapisów), UTF-8 na stdio dla
  `memguard review`, delta startowa myliła wiersz watermarku worklogu z
  „klient już widziany".
- Bloki instrukcji w `CLAUDE.md` / `GEMINI.md` / `AGENTS.md` / `.clinerules`
  przepisane po konsultacji panelowej.

### 0.9.0 — 2026-07-19
Koniec cichej amnezji w worktree gita.

- **Problem**: linked worktree ma commitowany `.memguard/` (config, reguły),
  ale nie ma ignorowanej bazy — sesja startowana w worktree dostawała po cichu
  pustą pamięć, a `git worktree remove` kasował wszystko, co tam zapisano.
- **`find_root` rozpoznaje worktree** i kieruje do głównego checkoutu (czysty
  Python, bez podprocesu gita — hooki dziedziczą `GIT_DIR`); `MEMGUARD_ROOT`
  przechodzi przez to samo przekierowanie; marker `.memguard/standalone`
  wyłącza je świadomie. Uszkodzony układ daje czytelny błąd zamiast lokalnej bazy.
- **Straż w `connect`**: odmowa utworzenia bazy wewnątrz worktree; świeży klon
  (`.git` jest katalogiem) działa jak dotąd. `memguard init` odmawia w worktree
  ze wskazówką.
- **`doctor`**: kontrola worktree i wykrywanie osieroconej bazy sprzed poprawki;
  `doctor --fix` scala ją do głównej (dedup po treści, oryginał zostaje jako `.bak`).
- **`consult`**: pusta odpowiedź przy `finish_reason=length` jest raportowana
  jako wyczerpany budżet rozumowania; `consult.max_tokens` 4000 → 16000.
- `PRAGMA synchronous=NORMAL` pod WAL dla równoległych agentów w worktree.

### 0.8.1 — 2026-07-19
- **Dedup kolejki pasywnej ekstrakcji embeddingami**: kandydat o cosine ≥ 0,80
  do aktywnego wpisu odpada (word-Jaccard nie widzi parafraz); bez dostawcy
  embeddingów zostaje sam Jaccard.
- **Wejście embeddingu obcinane do 1000 znaków**: model odrzucał dłuższe, przez
  co jeden długi wpis przerywał cały `reembed`, a długie wpisy nie dostawały
  wektora wcale.

### 0.8.0 — 2026-07-19
Kierunek „rules first" z konsultacji strategicznej: egzekwowanie uniwersalne,
pomiarowa bramka portu, pasywna ekstrakcja pamięci.

- **Repozycjonowanie**: reguły przed pamięcią w README/OVERVIEW — hosty CLI
  wbudowują natywne pamięci, twardych między-narzędziowych reguł nie wbudowuje
  nikt; pamięć MemGuard wyróżnia to, czego natywne nie dadzą (wspólna dla
  wszystkich CLI, proweniencja, commitowalna).
- **Hooki gitowe** (`.git/hooks/pre-commit`, `pre-push` — instalowane przez
  `memguard init`, nigdy nie nadpisują cudzych hooków): reguła `protect_branch`
  działa teraz przy KAŻDYM użyciu gita — także z bocznego terminala i z CLI bez
  systemu hooków. Fail-open: repo bez `.memguard` lub błąd gita nigdy nie
  blokuje człowieka.
- **`memguard freeze` / `unfreeze`**: blokada zapisu `rules.yaml`/`config.yaml`
  na poziomie systemu plików — warstwa ponad strażą `memguard-self-protection`,
  odporna też na edycje shellem.
- **Pomiar latencji hooków w `doctor`** (mediana z 3 zimnych startów; na tym
  repo: ~450 ms/wywołanie) — to jest jawna bramka decyzji „czy portować hooki
  do skompilowanego pliku" z konsultacji strategicznej: port dopiero, gdy
  pomiar pokaże ból (WARN > 750 ms).
- **Pasywna ekstrakcja pamięci** (`memguard review --scan`): zdania decyzyjne
  wydobywane z transkryptów Claude Code (markery PL/EN + filtry szumu + dedup
  Jaccarda wobec pamięci i kolejki) do tabeli `capture_queue`. NIC nie trafia
  do pamięci bez jawnego `--accept`; kandydaci bez decyzji wygasają po 14
  dniach (default-reject). Zapis przestaje wisieć wyłącznie na grzeczności
  agenta.

### 0.7.0 — 2026-07-19
Kompresja podatku tokenowego MCP: 11 narzędzi → 5, opisy odchudzone.

- **Powierzchnia MCP zmierzona i ścięta z ~2 260 do ~954 tokenów** (−58%)
  stałego narzutu w każdej sesji każdego klienta — definicje narzędzi jadą do
  kontekstu zawsze, więc to była największa pojedyncza pozycja kosztowa
  (zidentyfikowana w ankiecie modeli, potwierdzona pomiarem).
- **Scalenia**: `memory_query` (search + get po id + budżetowany digest — id
  wygrywa z query, brak obu = digest), `handoff` (bez argumentów czyta,
  z argumentami aktualizuje), `questions` (bez argumentów lista, `add` otwiera,
  `close` zamyka). `memory_add` i `consult` zostają, z gęstszymi opisami.
  `memory_supersede` znika z listy (zapis z `supersedes` zostaje; łączenie po
  fakcie: CLI `memguard supersede`).
- **Stare nazwy działają dalej** jako niewidoczne aliasy w dispatcherze
  (klienci ze starymi rejestracjami, stare transkrypty) — aliasy nie kosztują
  tokenów, bo nie są listowane.
- **Walidacja**: `memguard bench` (tryb wektorowy) przed i po — identyczne
  100% hit-rate / MRR 1.00; ścieżka recallu nietknięta. Wskaźniki recallu
  (`-> memory_query(12)`), ROI, verify i bloki instrukcji przestawione na
  nowe nazwy; ROI liczy też historyczne `memory_get` ze starych transkryptów.

### 0.6.0 — 2026-07-19
Delegacja kodu ustępuje konsultacji panelowej (wniosek z ankiety 6 modeli).

- **Nowe narzędzie `consult`** (MCP + CLI `memguard consult`): jedno pytanie
  (+ materiał w `context`) wachlarzem do panelu modeli; każda odpowiedź ląduje
  w `.memguard/consults/<znacznik>/<model>.md`, a narzędzie zwraca tylko
  statusy i ścieżki (oszczędność tokenów). Świadomie BEZ syntezy — czyta i
  wnioskuje drogi model wołający. Awaria jednego modelu nie unieważnia
  pozostałych odpowiedzi; brak panelu/kluczy degraduje się do zwykłej pracy.
- **Panel wyłącznie z `consult.panel` w config.yaml** (wpisy
  `provider/model-id`) — płatne modele to decyzja człowieka zapisana w pliku
  chronionym strażą `memguard-self-protection`, nigdy wybór agenta. Domyślny
  panel: darmowe modele NIM (jedyne bez limitów w praktyce); płatne przykłady
  zakomentowane.
- **Nowi providerzy przez ten sam seam chat-completions, bez SDK**: Moonshot
  (`KIMI_API_KEY`) i Gemini (`GEMINI_API_KEY`, endpoint zgodny z OpenAI) obok
  OpenRoutera i NVIDIA NIM. Kwirki per provider w kodzie — zweryfikowane żywo:
  Moonshot odrzuca każde `temperature` poza 1 w całej platformie.
- **`code_delegate` i `models_list` znikają z MCP** (12 → 11 narzędzi —
  pierwszy krok redukcji stałego podatku tokenowego opisów, zmierzonego na
  ~2,5 tys. tokenów/sesję). Katalog modeli zostaje w CLI: `memguard models`
  służy do układania panelu. Komenda `memguard delegate` usunięta.
- Bloki instrukcji (CLAUDE.md/GEMINI.md/AGENTS.md/.clinerules) uczą teraz
  konsultacji przed dużymi decyzjami zamiast delegowania pisania kodu;
  `.memguard/consults/` dopisane do .gitignore.

### 0.5.1 — 2026-07-19
Naprawa kodowania kanałów maszynowych na Windows.

- **Serwer MCP i hooki wymuszają UTF-8 na stdio**: Python dekodował stdin/stdout
  w stronie kodowej konsoli (cp1250 na polskim Windows), a CLI AI śle UTF-8 —
  polskie znaki w treści pamięci psuły się PRZED parsowaniem JSON i lądowały
  w bazie jako mojibake („testów" → „testĂłw"); stdout hooków szedł w cp1250
  i klient czytał go jako UTF-8 (krzaczki w blokach sesyjnych). `serve` i `hook`
  robią teraz `reconfigure(encoding="utf-8")` na stdin/stdout/stderr; komendy
  dla człowieka bez zmian. Testy regresyjne spawnują prawdziwy subprocess
  z `PYTHONIOENCODING=cp1250`, więc pilnują tego także na CI z UTF-8.
- Uszkodzone wcześniej wpisy w bazie tego repo naprawione round-tripem
  cp1250→utf-8 (15 pól; embeddingi naprawionych wpisów przeliczone).
  Po aktualizacji zrestartuj sesje agentów — działający serwer MCP trzyma
  stare kodowanie do restartu.

### 0.5.0 — 2026-07-19
Pakiet utwardzeń warstwy reguł i integracji (review bezpieczeństwa).

- **Integracja Kimi Code CLI (piąte narzędzie)**: `memguard init` dokłada
  serwer MCP do projektowego `.kimi-code/mcp.json` i — gdy wykryje Kimi —
  dopisuje hooki `[[hooks]]` do użytkowej `~/.kimi-code/config.toml`
  (`UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `Stop`, `PreCompact`;
  wyłącznie dozwolone pola, bez `SessionStart`, bo w Kimi jest obserwacyjny).
  Blok startowy sesji (handoff + mikro-indeks) wjeżdża więc na **pierwszym
  prompcie** sesji — dokładnie raz, śledzone w nowej tabeli
  `greeted_sessions`. Silnik reguł rozumie payload Kimi (`tool_input.path`
  zamiast `file_path`), hook dostaje opcję `--client`, a blok instrukcji
  ląduje teraz też w `AGENTS.md`. `doctor` dostaje checki `kimi mcp` /
  `kimi hooks` (WARN, naprawiane przez `--fix`).
- **Wbudowana straż `memguard-self-protection`**: domyślne reguły chroniły tylko
  sekrety, a `rules.yaml` przeładowuje się przy każdym wywołaniu narzędzia — agent
  mógł wpisać `enabled: false` i zdjąć całą warstwę. Od teraz edycje
  `.memguard/rules.yaml` i `.memguard/config.yaml` przez Edit/Write blokuje straż
  zaszyta w kodzie hooka (reguła YAML nie potrafi ochronić samej siebie). Opt-out
  dla człowieka: `rules.allow_self_edit: true` w `config.yaml` (sam chroniony).
  To pułapka na ścieżce edycji, nie sandbox — shell może ją obejść.
- **Wstrzyknięcie komendy przez `{file}` w `run_after_edit` załatane**: ścieżka
  podstawiana do komendy `shell=True` jest cytowana (`list2cmdline` na Windows,
  `shlex.quote` na POSIX) — nazwa pliku z `&` albo spacją nie wychodzi już poza
  komendę (i nie omija `block_commands`).
- **Werdykt BLOCK przeżywa awarię telemetrii**: zapis trafienia reguły do
  uszkodzonej bazy rzucał `sqlite3.DatabaseError` w catch-all hooka (fail-open)
  i zamieniał blok na zgodę — logowanie jest teraz w pełni osłonięte, decyzja
  o bloku zostaje.
- **Mocniejsze domyślne wzorce `no-dangerous-commands`**: `git push -f` obok
  `--force` (`--force-with-lease` nadal dozwolony), w tym łączone skróty jak
  `-fu` (dowolny jednomyślnikowy token z `f`; `--follow-tags` i gałęzie typu
  `fix-f` zostają dozwolone), `rm` z flagami łączonymi (`-rf`/`-fr`) i
  rozdzielonymi (`-r … -f`, `-f … -r`) wobec `/` i `~`, oraz PowerShellowe
  `Remove-Item -Recurse -Force` (dowolna kolejność flag, case-insensitive) —
  ale tylko wobec korzeni dysków i katalogu domowego (`C:\`, `~`,
  `%USERPROFILE%`, `$HOME`), analogicznie do `rm`: rutynowe kasowanie
  (`.\build`, `node_modules`, `C:\projekt\build`) pozostaje dozwolone.
- **Recall nie wisi na martwym API**: wywołanie embeddingu na ścieżce
  per-prompt ma timeout 5 s zamiast 30 s (zapis i bench zostają przy 30 s).
- **CLI nie sadzi już `.memguard/memory.db` w obojętnie jakim katalogu**:
  komendy projektowe (`stats`, `show`, `search`, `add`, `handoff`, `questions`,
  `gc`, `supersede`, `reembed`, `report`, `roi`) bez projektu wypisują czytelny
  błąd ze wskazówką `memguard init` (i że `--scope=user` działa wszędzie) i
  kończą się niezerowo, niczego nie tworząc — tak jak serwer MCP. `doctor`
  raportuje brak bazy zamiast ją tworzyć.
- **Rejestracje używają `sys.executable` zamiast gołego `python`** (hooki
  cytowane pod shella, wpisy MCP jako czysty argv[0]) — koniec z cichym
  rozminięciem interpreterów. `doctor` dokłada sondę `hook python`: uruchamia
  zarejestrowany interpreter z `-m memguard --version` i ostrzega, gdy nie
  umie odpalić memguarda (pomijana przez `--no-probe`).
- **Matcher `PreToolUse` zawężony z `*`** do narzędzi faktycznie obsługiwanych
  (Edit|Write|MultiEdit|NotebookEdit|Bash|PowerShell) — Python nie startuje już
  przy każdym wywołaniu dowolnego narzędzia.
- Korekty dokumentacji: 6 hooków (jest `PreCompact`), 12 narzędzi MCP, sufit
  SessionStart ~500 tokenów (2 bloki à ~250), aktualna liczba testów.

### 0.4.4 — 2026-07-17
Katalog modeli rozszerzony o darmowe endpointy NVIDIA NIM.

- **`models_list` (CLI: `memguard models`) łączy dwa katalogi**: darmowe
  modele `:free` z OpenRoutera (jak dotąd) oraz modele czatowe hostowane na
  NIM (`integrate.api.nvidia.com`) — każdy wiersz z polem providera.
- **Opisy modeli NIM z publicznego API wyszukiwarki NGC** (backendu
  build.nvidia.com): API `/v1/models` NIM zwraca same id, więc opisy, tagi
  przeznaczenia (reasoning/coding/vision/…) i popularność dochodzą z NGC;
  do katalogu trafia top 30 modeli czatowych (`playgroundtype_chat`).
- **Routing gołych id z katalogu NIM**: model wybrany z części NIM idzie
  wprost na NIM (przy `delegate.provider: auto` lub `nvidia`); jawnie
  skonfigurowany provider nadal wygrywa. Bez tego goły id lądował na
  OpenRouterze jako model płatny albo HTTP 404.
- Cache jak dotąd: `~/.memguard/nim_models_cache.json`, TTL
  `delegate.models_ttl_h`, fail-open (przy braku sieci nieświeży cache);
  bez `NVIDIA_API_KEY` część NIM jest po prostu pusta. API NGC jest
  nieudokumentowane — jego awaria nie blokuje części OpenRouterowej.

### 0.4.3 — 2026-07-17
Routing delegacji: model z katalogu zawsze na OpenRouter, NIM jako fallback.

- **Model `:free` idzie najpierw na OpenRouter** niezależnie od
  `delegate.provider` — katalog `models_list` jest OpenRouter-only, więc
  kierowanie go na NIM kończyło się mylącym HTTP 404.
- **NIM jako fallback dla modeli `nvidia/*`** (po zdjęciu `:free`) — łapie
  niskie dzienne limity darmowej puli OpenRoutera (HTTP 429).
- **Czytelne błędy**: model `:free` spoza `nvidia/*` bez `OPENROUTER_API_KEY`
  dostaje wprost „OpenRouter-only" zamiast 404; gdy padną wszystkie próby,
  błąd wylicza każdą z nich (`provider / model: przyczyna`).
- Modele bez `:free` — zachowanie bez zmian (skonfigurowany provider).

### 0.4.2 — 2026-07-17
Podział ról między modelami: drogi model planuje, robi review i testuje —
pisanie kodu idzie do taniego modelu.

- **Narzędzie MCP `code_delegate`** (CLI: `memguard delegate`) — jedno
  wywołanie chat-completions do taniego modelu (domyślnie
  `nvidia/nemotron-3-ultra-550b-a55b:free`) przez OpenRouter albo NVIDIA NIM,
  bez SDK. Agent podaje samowystarczalny task + istotny kod w `context`,
  dostaje draft z atrybucją modelu i nakazem review przed użyciem.
- **Sekcja `delegate` w config.yaml** — `provider: auto` bierze pierwszego
  dostawcę z ustawionym kluczem (`OPENROUTER_API_KEY`, potem
  `NVIDIA_API_KEY`); sufiks `:free` (konwencja OpenRoutera) jest zdejmowany
  przy wywołaniu NIM. Wyłączenie: `delegate.enabled: false`.
- **Katalog darmowych modeli `models_list`** (CLI: `memguard models`) —
  publiczny endpoint OpenRoutera `/api/v1/models` przefiltrowany do `:free`
  i skompresowany do jednej linii na model (id, kontekst, pierwsze zdanie
  opisu); cache w `~/.memguard/models_cache.json` z TTL `delegate.models_ttl_h`
  (domyślnie 24 h), przy braku sieci serwowany nieświeży cache (fail-open).
  Agent sam dobiera model per zadanie parametrem `model` w `code_delegate`
  (model kodowy do pisania, mocniejszy reasoning do review/testów);
  default z configu zostaje, gdy nic nie wybierze.
- **Mandat w blokach MemGuard** (CLAUDE.md, GEMINI.md, `.clinerules`) —
  „Division of labor": pisanie nietrywialnego kodu deleguj do
  `code_delegate`, model dobieraj z `models_list`; brak klucza degraduje się
  do zwykłej pracy (narzędzie odpowiada „unavailable — napisz sam", nigdy
  nie blokuje).
- **Bugfix `find_root`**: `~/.memguard` (magazyn user-scope) nie jest już
  rozpoznawany jako root projektu — wcześniej dowolny katalog pod `$HOME`
  bez własnego projektu rozwiązywał się na katalog domowy, gdy tylko
  istniał user store lub cache modeli.

### 0.4.1 — 2026-07-15
Ekonomia kontekstu ciąg dalszy — praktyki z przeglądu narzędzi/forów 2026,
plus poprawki jakości pamięci:

- **NOOP przy `memory_add`** (à la Mem0) — wpis ≥97% podobny do istniejącego
  nie jest zapisywany; wraca id istniejącego wpisu i komunikat „Not saved:
  N% identical to #X". Pasmo podpowiedzi supersede: 0.80–0.97.
- **Dyrektywa kompakcji** w bloku MemGuard CLAUDE.md — streszczenie kompakcji
  musi zachować zmienione pliki, komendy testów i cel + następny krok.
- **Przypominajka `/clear`** — gdy transkrypt sesji przekroczy
  `nudge.transcript_mb` (domyślnie 5 MB), hook raz na sesję przypomina:
  zaktualizuj handoff i zaproponuj `/clear`.
- **Delegacja do subagentów** w bloku stylu `fable` (trafia też do Gemini,
  Antigravity i Cline) + szablon `.claude/agents/research.md` pisany przez
  `init` — read-only agent researchowy bez przypisanego modelu (delegujący
  wybiera najtańszy adekwatny). Blok stylu dostał też drabinę decyzyjną
  („czy to musi istnieć → repo → stdlib → platforma → zależność → minimum
  kodu") i jest wstrzykiwany również do `.clinerules`.
- **`memory_context` z zapytaniem** używa semantyki OR (jak recall) — koniec
  z „Memory is empty" przy naturalnych pytaniach (pytanie #2).

### 0.4.0 — 2026-07-14
Ubezpieczenie od kompakcji (WP6 etap 3) — domyka cały pakiet oszczędzania
kontekstu (0.3.0 cichy recall → 0.3.1 pętla ROI → 0.4.0 PreCompact).

- **Hook `PreCompact`** — tuż przed kompakcją kontekstu MemGuard wyciąga
  z transkryptu ostatnie zadanie użytkownika i ostatnio edytowane pliki
  i zapisuje je do handoffu (`[pre-compact snapshot]` w progress), który
  przeżywa kompakcję i wraca na starcie sesji.
- **Ręczny handoff ma pierwszeństwo** — snapshot nigdy nie nadpisuje handoffu
  zaktualizowanego w trakcie bieżącej sesji; goal/next_step nie są ruszane.
- Rejestracja przez `memguard init` / `doctor --fix` (szóste zdarzenie hooka);
  wyłączenie: `precompact.enabled: false`.

### 0.3.1 — 2026-07-14
Pętla ROI (WP6 etap 2): recall, który sam się stroi. Schemat: addytywnie
(+`recall_roi`, +`roi_scans`), migracja bezobsługowa.

- **Kopalnia transkryptów** (`memguard roi`) — bezmodelowy, offline'owy skan
  transkryptów Claude Code atrybuuje każde wstrzyknięcie recallu i szuka
  sygnałów użycia: `memory_get(id)` (mocny) albo pokrycie charakterystycznych
  tokenów treści w odpowiedziach (słaby). Skan idempotentny po rozmiarze pliku.
- **Kara za zerowy ROI** — wpis wstrzykiwany ≥ `roi.min_injections` razy i
  nigdy nieużyty musi przebić `min_score + roi.penalty`, więc przestaje
  zaśmiecać kontekst.
- **Auto-skan na starcie sesji** — przyrostowy (16 ms, gdy nic się nie
  zmieniło), fail-open; wyłączany `roi.auto_scan: false`.
- **`memguard report`** dostał sekcję Recall ROI (wstrzyknięte vs użyte vs
  zmarnowane tokeny).

### 0.3.0 — 2026-07-14
Cichy recall wektorowy (WP6): automatyczny recall przechodzi z „wstrzykuj co
znajdziesz" na „wstrzykuj tylko, gdy jesteś pewien" — wszystko, co wchodzi do
rozmowy, jest odsyłane z każdym kolejnym promptem, więc precyzja bezpośrednio
przekłada się na tokeny. Schemat: addytywnie (+`recall_log`), migracja
bezobsługowa.

- **Recall wektorowy z progiem pewności** — z działającym embeddingiem hook
  `UserPromptSubmit` liczy podobieństwo promptu do pamięci i wstrzykuje wyłącznie
  trafienia ≥ `recall.min_score` (default 0.45, skalibrowany dla
  nemotron-3.5-embed-8b); poniżej progu — cisza. Bez klucza/offline — dotychczasowy
  FTS. `mode: vector` wymusza ciszę zamiast fallbacku.
- **Wskaźniki zamiast pełnej treści** (`recall.style: pointer`) — długie wpisy
  wchodzą jako `#id [typ] urywek… -> memory_get(id)` (~15 tokenów); pełną treść
  agent dociąga nowym narzędziem MCP **`memory_get`** (CLI: **`memguard show`**).
- **Dedup sesyjny** (`recall.dedup`) — ten sam wpis nie wchodzi drugi raz do tej
  samej sesji (tabela `recall_log`, klucz `session_id` z payloadu hooka).
- **`memguard bench --calibrate`** — mierzy rozkład score'ów trafień vs
  dystraktorów na sondzie i sugeruje `recall.min_score` dla Twojego projektu.

### 0.2.1 — 2026-07-09
Poprawki z audytu 0.2.0 (bez zmian API ani schematu):
- `doctor` nie wywala się już na wpisie z **absolutną** kotwicą (`Path.glob`
  odrzucał wzorce non-relative) — degraduje przez `glob.glob`.
- `memguard supersede` dostał `--scope`, a podpowiedź po `add --scope user`
  wskazuje właściwy store (wcześniej mogła wyprzeć nie ten wpis).
- Weryfikacja deklaracji nie bierze już wzmianki o pliku `memory.py` za
  deklarację zapisu do pamięci.

### 0.2.0 — 2026-07-09
Warstwa pamięci zyskuje pełny cykl życia, dochodzi diagnostyka i benchmark, plus
dwa nowe typy reguł. **Wszystkie zmiany schematu są addytywne i migrują istniejące
bazy przy najbliższym `connect`** — aktualizacja jest bezobsługowa.

- **`memguard doctor`** — jedna komenda diagnozuje config, klucz API (z realnym
  próbnym embeddingiem), rejestracje MCP (Claude / Gemini / Cline / wszystkie
  warianty Antigravity), hooki, integralność bazy, `rules.yaml` i pamięć
  użytkownika; `--fix` naprawia rejestracje scalane przez `init`.
- **Handoff + otwarte pytania** — stan pracy (cel / postęp / następny krok) i
  nierozstrzygnięte kwestie, które przeżywają `/clear` i są wstrzykiwane na starcie
  sesji. CLI (`memguard handoff`, `memguard questions`), narzędzia MCP, hook.
- **Cykl życia pamięci** — proweniencja (które narzędzie/sesja zapisała fakt),
  wypieranie (nieaktualny wpis znika z recallu, zostaje w historii), kotwice do
  kodu z wykrywaniem osieroconych, linki `[[#N]]` dociągane jako sąsiad 1-hop.
- **Pamięć użytkownika** — drugi store w `~/.memguard`, wspólny dla wszystkich
  projektów, łączony w search / context / automatycznym recallu (`--scope`).
- **`memguard report`** — co się zapisuje, co realnie wraca, które reguły biją.
- **`memguard bench`** — pomiar jakości recallu (hit-rate, MRR) na folderze-sondzie;
  `--min-hit-rate` bramkuje CI.
- **Weryfikacja deklaracji** (eksperyment, opt-in) — Stop-hook flaguje odpowiedź,
  która twierdzi, że coś zapisała, choć w tej turze nie padło żadne narzędzie.
- **Nowe typy reguł** — `protect_tests` (nie przepisuj istniejących testów) i
  `confine_to_project` (żadnych edycji poza katalogiem projektu).

### 0.1.0
Pierwsze wydanie: pamięć projektu (SQLite + FTS5 + opcjonalne embeddingi NVIDIA),
serwer MCP (`memory_search`/`memory_add`/`memory_context`), automatyczny recall i
mikro-indeks przez hooki, deklaratywne reguły (`block_paths`, `block_commands`,
`protect_branch`, `run_after_edit`, `require_before_stop`), `memguard init` dla
Claude Code / Gemini / Antigravity / Cline.

---

*MemGuard — pamięta za Ciebie, pilnuje za model.*
