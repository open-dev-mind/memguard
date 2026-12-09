[English](README.md) | **Polski**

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
pip install memguard-mcp

# sprawdź:
memguard --version        # gdyby PATH nie widział komendy: python -m memguard --version
```

Aktualizacja: `pip install -U memguard-mcp`. Pakiet na PyPI nazywa się `memguard-mcp`;
komenda i pakiet importowany to `memguard` (`memguard` na PyPI to inny, obcy projekt).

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

Embeddingi offline (bez internetu): `provider: local` + `pip install "memguard-mcp[local-embeddings]"`.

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

Pełna lista zmian wersja po wersji: [CHANGELOG.md](CHANGELOG.md).

---

*MemGuard — pamięta za Ciebie, pilnuje za model.*
