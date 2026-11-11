# MemGuard — przegląd: jak działa, do czego jest, jak wycisnąć maksimum

## Problem, który rozwiązuje

Agenci AI (Claude Code, Antigravity, Cline, Kimi Code, Codex…) mają **rozmywającą się
dyscyplinę** i **amnezję między sesjami**. Dyscyplina jest groźniejsza: natywne pamięci
hosty CLI właśnie wbudowują, ale twardych, między-narzędziowych reguł nie egzekwuje
żaden — a jedna niezablokowana katastrofa (force-push, skasowane testy, wyciek sekretu)
kosztuje więcej niż miesiące pracy pamięci. Po `/clear` albo po przekroczeniu okna kontekstu
znika wszystko: podjęte decyzje architektoniczne, konwencje projektu, dlaczego coś
zrobiono tak a nie inaczej. A reguły wpisane do `CLAUDE.md` model traktuje jak
sugestię — stosuje się do nich w ~70–90% przypadków i „zapomina" je przy kompakcji
długich sesji.

MemGuard atakuje oba problemy dwiema warstwami:

- **Pamięć** — trwały, współdzielony magazyn wiedzy o projekcie, dostępny dla
  **każdego** narzędzia AI przez MCP, plus automatyczne dostrzykiwanie do kontekstu.
- **Reguły** — twarde ograniczenia egzekwowane **poza modelem** (przez hooki), więc
  compliance jest 100% z definicji, a nie „jak model łaska".

Kluczowa cecha: pamięć i reguły są **współdzielone przez wszystkie narzędzia**
pracujące nad projektem. Claude zapisze decyzję, Antigravity ją odczyta.

---

## Model mentalny: dwie warstwy

### Warstwa 1 — pamięć
Jeden plik SQLite na projekt (`.memguard/memory.db`), znajdowany jak `.git` — przez
chodzenie w górę katalogów. W środku:
- **FTS5** (pełnotekstowe, zawsze działa, offline, bez kluczy)
- **opcjonalne embeddingi** (NVIDIA NIM albo lokalne sentence-transformers) —
  wyszukiwanie semantyczne
- **hybryda** — fuzja obu przez RRF (reciprocal-rank fusion)

Bez klucza API wszystko działa w trybie FTS-only — po prostu bez semantyki.

### Warstwa 2 — reguły
Deklaratywny `.memguard/rules.yaml` egzekwowany deterministycznie przez hooki Claude
Code. To jest to, czego `CLAUDE.md` nie da: prompt konkuruje o uwagę modelu z kodem
i znika przy kompakcji; hook działa poza modelem — nie da się go zignorować ani
„zapomnieć". A awaria samego MemGuarda nigdy nie blokuje pracy (hooki są
**fail-open**).

---

## Jak to działa pod spodem

**Serwer MCP (stdio, JSON-RPC 2.0)** — brama do pamięci dla każdego narzędzia MCP.
Bez SDK, bez zależności — mały serwer to niezawodny serwer. Udostępnia 5 narzędzi
(memory_query, memory_add, consult, handoff, questions — ~954 tokeny definicji na sesję, po kompresji z 11 narzędzi/2,3k w 0.7.0). Opisy narzędzi pełnią rolę „standing instructions" —
to właśnie one sprawiają, że agent **sam** zapisuje i przywołuje pamięć, bez
proszenia przez dewelopera.

**Hooki Claude Code** (rejestrowane w `.claude/settings.json`) — sześć zdarzeń:

| Hook | Kiedy | Co robi |
|---|---|---|
| `SessionStart` | start sesji / po `/clear` | wstrzykuje blok handoff+pytania + mikro-indeks pamięci (~250 tok.); po drodze przyrostowy skan ROI transkryptów (co wstrzyknięto vs użyto) |
| `UserPromptSubmit` | każdy prompt | automatyczny recall: wektorowo z progiem pewności (`recall.min_score`, poniżej — cisza), wstrzykuje wskaźniki `-> memory_get(id)` zamiast pełnej treści, dedup per sesja; bez embeddingów spada do lokalnego FTS (**$0**) |
| `PreToolUse` | przed każdym narzędziem | egzekwuje reguły blokujące (edycje, komendy); bramka déjà-vu: wpis `failure` zakotwiczony do pliku wstrzymuje pierwszą edycję tego pliku w sesji i podaje swoją treść, ponowiona edycja przechodzi |
| `PostToolUse` | po edycji | uruchamia komendy (np. formatter) |
| `Stop` | gdy agent chce skończyć | `require_before_stop` + eksperymentalna weryfikacja deklaracji |
| `PreCompact` | tuż przed kompakcją kontekstu | snapshot stanu pracy (ostatnie zadanie + edytowane pliki) do handoffu; nigdy nie nadpisuje handoffu zaktualizowanego w tej sesji |

**Migracje bazy są addytywne** — nowe kolumny/tabele dokładają się same przy
`connect` (`CREATE TABLE IF NOT EXISTS` + `ALTER ADD COLUMN`), więc upgrade jest
bezobsługowy.

---

## Dwa zakresy pamięci

To ważne dla „pełnego wykorzystania":

- **Projekt** (`<repo>/.memguard/`) — współdzielony z zespołem, konwencje i decyzje
  tego repo.
- **Użytkownik** (`~/.memguard/`) — Twój prywatny, **wspólny dla wszystkich
  projektów**: osobiste preferencje, nawyki, lekcje cross-project.

Odczyt (`search`, `context`, auto-recall, MCP) domyślnie **łączy oba** i oznacza
trafienia z pamięci użytkownika etykietą `[user]`. Zapis kierujesz flagą
`--scope user`.

```bash
memguard add "Auth przez JWT, nie sesje" --type=decision        # → pamięć projektu
memguard add "Zawsze ruff format przed commitem" --scope=user   # → ~/.memguard (wszędzie)
```

---

## Cykl życia pamięci (to odróżnia MemGuard od „notatnika")

Pamięć nie jest płaską stertą, która puchnie w nieskończoność:

- **Proweniencja** — każdy wpis wie, które narzędzie/sesja go zapisała
  (`source_tool`, `session`).
- **Wypieranie** — gdy decyzja się zmienia, nowy wpis **wypiera** stary:
  `memguard supersede NEW OLD`. Stary znika z recallu, ale **zostaje w historii**.
  Przy zapisie podobnego wpisu MemGuard sam podpowiada „92% podobne do #5" (reużywa
  policzonego wektora, bez podwójnego embeddowania).
- **Kotwice** — przypinasz wpis do kodu (`--anchor "src/auth/*.py"` albo
  `grep:JWT_SECRET`); `doctor` flaguje **osierocone** kotwice (kod zniknął → pamięć
  nieaktualna).
- **Linki** — `[[#12]]` w treści wpisu → `memory_context` dociąga sąsiada 1-hop
  w ramach budżetu tokenów.

Typy wspomnień: `architecture` · `decision` · `convention` · `bugfix` · `failure` ·
`pattern` · `preference`.

### Higiena zapisu

- **Sekrety** — klucze API, tokeny, hasła i klucze prywatne są zastępowane znacznikiem
  `[REDACTED:rodzaj]` zanim wpis trafi do bazy (`hygiene.redact_secrets`).
- **Etykieta „unverified"** — wpis zapisany w sesji, która wcześniej czytała treści
  zewnętrzne (WebFetch, WebSearch, obce serwery MCP), dostaje etykietę
  `[unverified, saved after …]` widoczną wszędzie, gdzie wpis jest pokazywany. To
  etykieta, nie kwarantanna: wpis nadal wraca w recallu. Zdejmuje ją człowiek:
  `memguard annotate N --trust`.

### Pamięć zespołowa przez git

`memguard export` zapisuje pamięć projektu do `.memguard/shared.jsonl` (jeden wpis na
linię, klucz = hash treści, sekrety zredagowane) i dopisuje do `.gitattributes`
`merge=union`, więc równoległe eksporty scalają się bez konfliktów. Plik commitujesz
jak kod — i tak samo go recenzujesz w PR. U pozostałych osób SessionStart importuje
go automatycznie, gdy się zmienił (`share.auto_import`); ręcznie: `memguard import`.
Wypieranie przenosi się po kluczu, więc wpis zastąpiony u jednej osoby znika z recallu
u wszystkich.

---

## Reguły — siedem typów, egzekwowanych twardo

```yaml
# .memguard/rules.yaml — zmiany działają od następnego wywołania, bez restartu
rules:
  - id: protect-secrets          # <- ON od startu
    type: block_paths
    paths: [".env", "**/*.pem", "**/id_rsa*"]

  - id: no-dangerous-commands    # <- ON od startu
    type: block_commands
    patterns: ["git push[^|;&]*(--force(?!-with-lease)|\\s-[a-zA-Z]*f[a-zA-Z]*\\b)",
               "rm\\s+-[rRfF]+\\s+[/~]", ...]  # + Remove-Item -Recurse -Force wobec C:\ i ~
```

| Typ | Zdarzenie | Efekt |
|---|---|---|
| `block_paths` | przed edycją | odrzuca edycję plików pasujących do wzorca (sekrety, generowane) |
| `block_commands` | przed shellem | odrzuca komendy pasujące do regexa (force-push, `rm -rf /`) |
| `protect_branch` | przed `git commit/push` | blokada na wskazanych gałęziach (wymusza PR flow) |
| `run_after_edit` | po edycji | uruchamia komendę, np. `ruff format {file}` |
| `require_before_stop` | gdy agent kończy | musi przejść komenda (np. testy), inaczej pracuje dalej |
| `protect_tests` | przed edycją testu | blok przepisywania istniejących testów („testy = specyfikacja") |
| `confine_to_project` | przed edycją | blok edycji plików poza katalogiem projektu |

Dwa ostatnie to „twarda wersja" reguł stylu — to, co zwykle jest prozą w
`CLAUDE.md`, staje się nieomijalnym hookiem. Domyślnie wyłączone (jak większość
przykładów).

---

## Integracja — jedna komenda, pięć narzędzi

```bash
memguard init .
```

`memguard init` jest **idempotentny i nie nadpisuje** Twoich plików. Wykrywa
zainstalowane narzędzia i podpina się do każdego:
- **Claude Code** — `.mcp.json` (serwer MCP) + `.claude/settings.json` (hooki) —
  pełna automatyka.
- **Gemini CLI / Antigravity** — `.gemini/settings.json` + globalne warianty
  `~/.gemini/{config,antigravity,antigravity-ide}/mcp_config.json`.
- **Cline** — globalne `~/.cline/data/settings/` (Cline 4.x) i storage VS Code
  (Cline 3.x).
- **Kimi Code** — projektowe `.kimi-code/mcp.json` (MCP) + hooki w użytkowej
  `~/.kimi-code/config.toml` (gdy Kimi wykryty).
- **Codex i inne MCP** — wskazujesz `python -m memguard serve` w ich configu.

Dokłada też blok do `CLAUDE.md`/`GEMINI.md`/`AGENTS.md`/`.clinerules`
(instrukcje jak używać pamięci) i rozszerza `.gitignore` (baza jest ignorowana —
commituje się config i reguły, nie binarka).

Opcjonalnie `--style fable` wstrzykuje wspólny blok stylu pracy do
`CLAUDE.md`/`GEMINI.md`/`AGENTS.md`.

---

## Handoff i otwarte pytania — stan pracy, który przeżywa `/clear`

To mechanizuje dwie rzeczy, których markdown nie umiał wyegzekwować:

- **Handoff** — jeden nadpisywany obiekt na projekt: cel / postęp / następny krok.
  Kolejna sesja (albo inne narzędzie) podnosi robotę dokładnie tam, gdzie poprzednia
  ją zostawiła.
- **Otwarte pytania** — nierozstrzygnięta kwestia **nie znika** z raportów, dopóki
  jej jawnie nie zamkniesz.

Oba są wstrzykiwane na starcie sesji. To dosłownie niemożliwe, żeby agent „zgubił"
otwarte pytanie.

```bash
memguard handoff --goal "Migracja auth na OAuth" --next "Dokończyć callback handler"
memguard handoff                          # pokaż aktualny stan
memguard questions add "Refresh tokeny w cookie czy w bazie?"
memguard questions                        # lista otwartych
memguard questions close 1
```

---

## Diagnostyka i jakość

**`memguard doctor`** — jedna komenda diagnozuje całe okablowanie: parsowalność
configu, ważność klucza (realny próbny embedding łapie 401/410), rejestracje MCP we
wszystkich pięciu narzędziach, hooki, integralność bazy, `rules.yaml`, pamięć
użytkownika. `--fix` naprawia rejestracje. Wykrywa 5 znanych „cichych awarii",
w których agent po prostu **milcząco działa bez pamięci**.

```
[ OK ] config.yaml         parses cleanly
[WARN] embedding key       no provider - FTS-only
[ OK ] claude mcp          .mcp.json registers memguard
[ OK ] anchors             1 anchored memory(ies) resolve
0 fail, 1 warn, 9 ok
```

**`memguard report`** — czy pamięć zarabia na utrzymanie: co zapisano (wg typu, wg
narzędzia), co realnie wraca (recall vs martwe wpisy), które reguły biją; z
danymi ROI także co zostało wstrzyknięte a nigdy nieużyte (`memguard roi`).

**`memguard roi --misses`** — gdzie agent musiał szukać sam: ręczne wyszukiwania bez
wyników, wpisy pobrane po id, których żaden kanał nie dostarczył, oraz co stało się po
każdej odmowie bramki déjà-vu (edycja powtórzona bez zmian, zmieniona, porzucona).

**`memguard bench`** — mierzy **jakość recallu**. Sonda YAML seeduje pamięci i zadaje
pytania z oczekiwanymi trafieniami; bench liczy hit-rate i MRR na jednorazowej bazie
(nie rusza Twojej pamięci). `--min-hit-rate 0.8` bramkuje CI — regresja recallu
zatrzymuje pipeline.

**Weryfikacja deklaracji** (eksperyment, opt-in) — Stop-hook flaguje odpowiedź,
która twierdzi „zapisałem do pamięci", choć w tej turze nie padło żadne narzędzie.
Łapie konfabulacje.

---

## Przykłady zastosowania

1. **Onboarding nowego agenta do istniejącego projektu.** Zamiast tłumaczyć od zera:
   `memguard init`, a potem każdy agent na starcie sesji dostaje mikro-indeks pamięci
   i przy pytaniu o auth — automatyczny recall decyzji „Auth przez JWT". Zero
   powtarzania.
2. **Ciągłość przez `/clear`.** Przed wyczyszczeniem kontekstu:
   `memguard handoff --next "…"`. Po `/clear` nowa sesja wie, co dalej. Otwarte
   pytanie o architekturę wisi w każdym raporcie, aż podejmiesz decyzję.
3. **Zespół + wiele narzędzi.** Deweloper A używa Claude Code, B używa Cline. Decyzja
   zapisana przez jedno narzędzie jest natychmiast widoczna dla drugiego na tej samej
   maszynie; między maszynami pamięć przenosi `memguard export` + git
   (`.memguard/shared.jsonl`), a baza zostaje lokalna.
4. **Ochrona przed samostrzałem agenta.** `protect-secrets` + `no-dangerous-commands`
   włączone od startu — agent fizycznie nie zedytuje `.env` ani nie zrobi
   `git push --force`. Włącz `protect_tests`, żeby nie przepisywał testów „pod swoją
   implementację".
5. **Wiedza osobista cross-project.** `memguard add "Preferuję pytest" --scope=user` —
   ta preferencja wyskakuje w recallu w **każdym** Twoim projekcie.
6. **CI jako strażnik jakości pamięci.**
   `memguard bench benchmarks/recall.yaml --min-hit-rate 0.8` w pipeline. Gdy ktoś
   zmieni model embeddingu i recall się posypie — build czerwony.

---

## Jak w pełni wykorzystać — playbook

1. **Zainstaluj i zweryfikuj.** `pip install -e .` -> `memguard init` ->
   **`memguard doctor`**. Nie zakładaj, że działa — doctor to potwierdzi (albo wskaże
   cichą awarię).
2. **Dodaj klucz embeddingu.** `NVIDIA_API_KEY` w `.env` włącza wyszukiwanie
   semantyczne (hybrid). Bez niego masz tylko FTS — dobre, ale gorsze przy pytaniach
   naturalnych.
3. **Włącz właściwe reguły.** Domyślnie ON są tylko sekrety i groźne komendy. Rozważ
   `protect_branch` (jeśli PR flow), `tests-before-stop`, `tests-are-the-spec`,
   `stay-in-project` — dopasuj do dyscypliny, jakiej oczekujesz.
4. **Ucz agentów zapisywać.** Bloki wstrzyknięte przez `init` już to robią, ale
   wzmacniaj: „zapisz tę decyzję do pamięci" po każdym istotnym wyborze. Reguła: jeden
   zwięzły fakt na wpis, tylko to, czego kod/git już nie pokazuje.
5. **Używaj handoffu religijnie przed `/clear`** i otwartych pytań na nierozstrzygnięte
   kwestie — to jest ta część, którą modele łamały mimo najlepszych chęci.
6. **Rozdziel zakresy.** Fakty o projekcie -> projekt. Twoje nawyki i preferencje ->
   `--scope user`.
7. **Higiena pamięci.** Okresowo `memguard report` (co jest martwe),
   `memguard gc --older-than=90d` (przytnij nieprzywoływane), `supersede` zamiast
   piętrzenia sprzecznych wpisów, kotwice do kluczowego kodu (doctor je pilnuje).
8. **Zmierz i broń jakości.** Napisz własną sondę `benchmarks/*.yaml` z realnymi
   pytaniami Twojego zespołu i wepnij `bench --min-hit-rate` do CI.

---

## W skrócie

MemGuard daje agentom AI **trwałą, współdzieloną pamięć** i **nieomijalne reguły** —
dwie rzeczy, których pojedynczy `CLAUDE.md` nie zapewni, bo pamięć ginie z kontekstem,
a reguły promptowe model ignoruje pod presją. Działa offline i bez kluczy (FTS-only),
skaluje się do tysięcy wspomnień, integruje się jedną komendą z czterema rodzinami
narzędzi, i sam siebie diagnozuje (`doctor`), raportuje (`report`) oraz benchmarkuje
(`bench`).

*„Pamięta za Ciebie, pilnuje za model."*
