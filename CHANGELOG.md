# Historia wersji

### 0.13.0 — 2026-12-08
Open-source release & first-class OpenAI Codex CLI support.

- **OpenAI Codex CLI wiring**: `memguard init` and `memguard doctor --fix` now
  create/merge project-level `.codex/config.toml` (`[mcp_servers.memguard]`),
  preserving existing TOML settings idempotently, and report `Codex CLI` in
  `memguard doctor` and the Capability Matrix.
- **Offline test isolation**: `test_cli_calibrate_requires_provider` now isolates
  cwd and embedding provider so `pytest` stays 100% offline even when a local
  `.env` has `NVIDIA_API_KEY`.
- **Open-source documentation & packaging**: English `README.md` (with Polish
  guide preserved in `README.pl.md`), `SECURITY.md`, `CONTRIBUTING.md`, full
  `pyproject.toml` metadata, and sanitized repo configs.

### 0.12.1 — 2026-11-12
Poprawki po przeglądzie 0.12.0.

- **`SubagentStart` faktycznie dociera do subagenta**: blok jedzie jako JSON
  `hookSpecificOutput.additionalContext`; zwykły stdout z tego zdarzenia Claude
  Code modelowi nie pokazuje, więc w 0.12.0 funkcja była martwa.
- **Blok `SubagentStart` niesie całe konwencje**: konwencja mieszcząca się w
  połowie budżetu wchodzi w pełnej treści (subagent bez narzędzi MCP nie ma jak
  rozwinąć wskaźnika), reszta zostaje wskaźnikami. Dwa najczęściej używane
  wpisy `failure` mają zarezerwowane miejsce, więc konwencje ich nie wypychają.
  Budżet ma własny klucz `session_start.subagent_budget_tokens` (domyślnie 600,
  wcześniej sztywne 200), a cel z `handoff` jest przycinany na granicy słowa do
  200 znaków.
- **Circuit breaker** liczy blokady tej samej pary `(tool, target)` z ostatnich
  10 minut; niezwiązane wywołania wplecione między próby nie zerują licznika.
- **Provider `local/`**: `MEMGUARD_LOCAL_N_CTX` i zmienne środowiskowe w nazwie
  modelu działają zgodnie z opisem; nieistniejąca ścieżka `C:\...` nie jest już
  brana za repozytorium Hugging Face; extra `memguard[local-llm]`.
- **`doctor` / `foreign mcp`**: sekrety także w `args`, runnery `uvx` i `bunx`,
  koniec fałszywych alarmów na argumentach przekazywanych serwerowi.
- **Import `shared.jsonl`**: treść jest redagowana przy imporcie (linia z
  sekretem nie dubluje się już przy każdym imporcie), a pole złego typu w jednej
  linii nie wycofuje całego importu.
- **Szybszy hook**: `python -m memguard hook <zdarzenie>` omija `click` i całe
  drzewo komend, a `urllib` ładuje się dopiero przy faktycznym żądaniu HTTP;
  zimne wywołanie `pre-tool-use` spadło z ok. 240 ms do ok. 170 ms.
- **Higiena**: jednorazowe czyszczenie `action_log` przeniesione z każdego
  połączenia z bazą do `memguard gc`; CI (ruff + pytest, Ubuntu i Windows).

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
  na tej samej parze `(tool, target)` w `action_log` w ciągu 10 minut komunikat
  blokady eskaluje, nakazując przerwanie ponawiania identycznego wywołania.
  Liczą się tylko wpisy tej samej pary, więc cudze albo niezwiązane wywołania
  wplecione między próby nie zerują licznika.
- **Kontekst startowy dla subagentów (`SubagentStart`)**: siódmy hook w
  `.claude/settings.json` (`hooks.subagent_index`) wstrzykuje świeżo powołanemu
  subagentowi cel z `handoff` oraz najważniejsze aktywne wskaźniki `convention`
  i `failure` (do 200 tokenów), nie przesuwając `session_watermark` sesji głównej.
  Blok jedzie jako JSON `hookSpecificOutput.additionalContext`, bo zwykłego
  stdout z tego zdarzenia Claude Code modelowi nie pokazuje.
- **Lokalny provider GGUF (`local/<ścieżka-lub-ENV>`)**: `llm.consult_one`
  obsługuje lokalne modele przez opcjonalny `llama-cpp-python`
  (`pip install "memguard[local-llm]"`, pod `consult` i `memguard contrast --judge`),
  utrzymując załadowany model w pamięci procesu pod blokadą wątkową. Model to
  ścieżka do pliku, `owner/repo:glob` z Hugging Face albo zmienna środowiskowa
  (`local/MEMGUARD_LOCAL_GGUF`, `local/$MEMGUARD_LOCAL_GGUF`); okno kontekstu
  ustawia `MEMGUARD_LOCAL_N_CTX` (domyślnie 4096).
- **Audyt obcych serwerów MCP w `doctor`**: kontrola `foreign mcp` skanuje
  zewnętrzne wpisy `mcpServers` w `.mcp.json`, `.gemini/settings.json` i
  `.kimi-code/mcp.json` pod kątem jawnie wpisanych sekretów w `env`/`args` oraz
  nieprzypiętych wersji pakietów w wywołaniach `npx`/`bunx`/`uvx` (oceniany jest
  sam pakiet, nie argumenty przekazywane serwerowi).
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
