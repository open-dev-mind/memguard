# MemGuard 🧠🛡️

**Wspólna pamięć projektu dla agentów AI + twarde egzekwowanie reguł.**
Jedno narzędzie, dwie warstwy, zero SaaS:

1. **Pamięć** — jeden plik SQLite na projekt, współdzielony przez **wszystkie** CLI AI
   (Claude Code, Gemini CLI / Antigravity, Codex, …) przez **MCP**. Agent sam zapisuje
   decyzje i sam je odnajduje — a wstrzykiwanie kontekstu jest **budżetowane tokenowo**,
   więc pamięć nie zjada okna kontekstu.
2. **Reguły** — deklaratywny `rules.yaml` egzekwowany **hookami, poza modelem**.
   Reguły w `CLAUDE.md` są przestrzegane w ~70–90% i rozmywają się przy kompakcji
   kontekstu; hooki działają deterministycznie w 100% przypadków, zawsze.

> Szukasz szerszego wprowadzenia (jak to działa pod spodem, przykłady zastosowania,
> playbook „jak w pełni wykorzystać")? Zobacz [docs/OVERVIEW.md](docs/OVERVIEW.md).

```
┌────────────────────────── projekt ──────────────────────────┐
│  .memguard/                                                  │
│    memory.db      ← pamięć (SQLite+FTS5+wektory, WAL)        │
│    rules.yaml     ← twarde reguły (edytuj kiedy chcesz)      │
│    config.yaml    ← budżety tokenów, embeddingi              │
├──────────────────────────────────────────────────────────────┤
│  MCP (memory_search/add/context)  ←  Claude Code, Gemini,    │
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
  - [Codex CLI i inne narzędzia MCP](#4-codex-cli-i-inne-narzędzia-mcp)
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
- agent ma narzędzia `memory_search` / `memory_add` / `memory_context` i instrukcję,
  by zapisywać decyzje bez proszenia,
- reguły z `.memguard/rules.yaml` są egzekwowane na każdym wywołaniu narzędzia.

Przy pierwszym użyciu MCP Claude Code zapyta o zgodę na serwer `memguard` — zatwierdź.

**Test w 30 sekund** (w sesji Claude Code):
1. Napisz: *"Zapamiętaj: auth robimy przez JWT, nie sesje"* → agent zawoła `memory_add`.
2. `/clear`, potem: *"jak robimy auth?"* → odpowiedź przyjdzie z pamięci (recall/`memory_search`).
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

Wpis dostaje `autoApprove` dla narzędzi tylko-do-odczytu (`memory_search`,
`memory_context`); `memory_add` wymaga zatwierdzenia. Instrukcje projektowe
lądują w `.clinerules` (albo `.clinerules/memguard.md`, gdy masz katalog) —
w tym wskazówka, by agent podawał `project_dir`, bo serwer globalny nie zna
katalogu roboczego. Po init przeładuj okno VS Code. Gdy Cline nie jest
zainstalowany, init pomija ten krok (`skip Cline`), a `.clinerules` i tak
powstaje — przyda się członkom zespołu używającym Cline.

### 4. Codex CLI i inne narzędzia MCP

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
| `.claude/settings.json` | dokłada 5 hooków (`SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `Stop`) obok Twoich |
| `.gemini/settings.json` | dokłada serwer `memguard` obok Twoich (Gemini CLI czyta ten plik) |
| Globalne ustawienia Cline | dokłada serwer `memguard` do `cline_mcp_settings.json` (tylko gdy Cline jest zainstalowany; plik jest per-użytkownik, poza projektem) |
| `CLAUDE.md` | wstawia blok między `<!-- MEMGUARD:START/END -->` (aktualizuje tylko ten blok): kiedy szukać, kiedy zapisywać |
| `GEMINI.md` | jw. dla Gemini CLI / Antigravity + instrukcja ręcznego egzekwowania `rules.yaml` (brak hooków w tych CLI) |
| `.clinerules` | jw. dla Cline + instrukcja podawania `project_dir` (serwer globalny); gdy `.clinerules` jest katalogiem, powstaje `memguard.md` w środku |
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
memguard context --budget=1500 --query="baza danych"        # blok do wklejenia
memguard stats                                              # ile pamiętamy
memguard report                                             # co się zapisuje, co wraca, które reguły biją
memguard roi                                                # ROI recallu: co wstrzyknięte vs realnie użyte
memguard bench benchmarks/recall.yaml                       # zmierz jakość recallu (hit-rate, MRR)
memguard gc --older-than=90d                                # podgląd staroci
memguard gc --older-than=90d --commit                       # …i kasacja
```

Typy wspomnień: `architecture` · `decision` · `convention` · `bugfix` · `pattern` · `preference`.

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
| Mikro-indeks (`SessionStart`) | start sesji / po `/clear` | ~250 tokenów |
| Auto-recall (`UserPromptSubmit`) | każdy prompt; wektorowo z progiem pewności (z kluczem) albo lokalny FTS | zwykle cisza; trafienie = wskaźnik ~15 tokenów |
| Na żądanie (MCP `memory_search`/`memory_get`/`memory_context`) | gdy agent potrzebuje | tyle, ile pobierze |

Auto-recall jest projektowany pod **precyzję, nie pokrycie** — wszystko, co
wstrzyknie, zostaje w rozmowie i jest odsyłane z każdym kolejnym promptem sesji,
więc: (1) w trybie wektorowym wstrzykuje tylko trafienia powyżej
`recall.min_score`, inaczej milczy; (2) domyślnie wstrzykuje **wskaźnik**
(id + urywek, np. `-> memory_get(12)`), a pełną treść agent dociąga narzędziem
`memory_get` tylko gdy jej potrzebuje; (3) w obrębie jednej sesji ten sam wpis
nie wchodzi drugi raz (dedup po `session_id`).

**Pętla ROI — recall, który sam się stroi.** MemGuard jako jedyny system pamięci
sprawdza, *co się stało* z wstrzykniętym wpisem: offline'owy, bezmodelowy skan
transkryptów Claude Code (`~/.claude/projects/…`, przyrostowo na starcie sesji)
atrybuuje każde wstrzyknięcie i szuka sygnałów użycia — wywołania `memory_get`
(mocny) albo pokrycia charakterystycznych tokenów w odpowiedziach (słaby).
Wpis wstrzykiwany wielokrotnie i nigdy nieużyty dostaje karę: musi przebić
`min_score + roi.penalty`, więc przestaje zaśmiecać kontekst. Podgląd:
`memguard roi` (co zmarnowane, co pracuje) i sekcja w `memguard report`.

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
      - "git push[^|;&]*--force(?!-with-lease)"
      - "rm\\s+-rf\\s+[/~]"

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
  model: nvidia/nv-embedqa-e5-v5
  dim: 1024
recall:
  enabled: true
  mode: auto            # auto = wektorowo gdy działa embedding, inaczej FTS; vector | fts
  min_score: 0.35       # próg pewności (cosine); poniżej — cisza. Kalibracja: bench --calibrate
  style: pointer        # pointer = id + urywek (agent dociąga memory_get) | full
  dedup: true           # ten sam wpis nie wchodzi 2x do jednej sesji
  budget_tokens: 500    # górny limit doklejki per prompt
  limit: 3              # max trafień
session_start:
  enabled: true
  budget_tokens: 250
  top: 5
context:
  default_budget: 1500
roi:
  enabled: true
  auto_scan: true       # przyrostowy skan transkryptów na starcie sesji
  penalty: 0.05         # wpis o zerowym ROI musi przebić min_score+penalty
  min_injections: 3     # nie oceniaj wpisu przed tyloma wstrzyknięciami
precompact:
  enabled: true         # snapshot stanu pracy do handoffu przed kompakcją
```

Embeddingi offline (bez internetu): `provider: local` + `pip install "memguard[local-embeddings]"`.

---

## Praca zespołowa

- **Commituj:** `.memguard/rules.yaml`, `.memguard/config.yaml`, `.mcp.json`,
  `.claude/settings.json`, `.gemini/settings.json`, bloki w `CLAUDE.md` i
  `GEMINI.md` — reguły i integracja obowiązują każdego klona repo od pierwszej
  sesji.
- **Nie commituj:** `.memguard/memory.db*` (jest w `.gitignore`) — pamięć jest lokalna.
  Chcesz współdzielić pamięć zespołowo? Na dziś: eksport przez
  `memguard context --budget=5000 > MEMORY_SNAPSHOT.md` i commit snapshotu.

---

## FAQ i rozwiązywanie problemów

**Zacznij od `memguard doctor`.** Jedna komenda diagnostyczna sprawdza wszystkie
ciche punkty awarii naraz — parsowalność `config.yaml`, ważność klucza (robi
jedno realne wywołanie embeddingu, więc łapie martwy klucz i model po EOL:
HTTP 401/410), pokrycie embeddingów, rejestrację serwera MCP w `.mcp.json`,
`.gemini/settings.json`, globalnym Cline i wszystkich wariantach Antigravity,
hooki w `.claude/settings.json`, integralność bazy (`PRAGMA quick_check`) i
walidację `rules.yaml`. Wynik to tabela OK/WARN/FAIL + kod wyjścia (1 przy FAIL).
`memguard doctor --fix` naprawia rejestracje MCP/hooków (te scalane przez
`init`); `--no-probe` pomija wywołanie sieciowe.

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
domyślne reguły nie dają agentowi prawa edycji `.memguard/`… chyba że mu je nadasz.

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
python -m pytest -q     # 283 testy, w pełni offline, bez kluczy
python -m ruff check .
```

Konwencje: linia ≤100 znaków, type hints, hooki zawsze fail-open, sieć wyłącznie przez
seam `_http_post_json` (testy podmieniają — zero sieci w testach).

---

## Historia wersji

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
  N% identical to #X". Pasmo podpowiedzi supersede: 0.90–0.97.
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
  trafienia ≥ `recall.min_score` (default 0.35, skalibrowany dla
  nv-embedqa-e5-v5); poniżej progu — cisza. Bez klucza/offline — dotychczasowy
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
