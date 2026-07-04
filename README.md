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

## Instalacja i start (2 minuty)

```powershell
pip install "git+https://github.com/open-dev-mind/memguard.git"   # raz, globalnie
cd C:\sciezka\do\projektu
memguard init .        # tworzy .memguard/ + rejestruje MCP i hooki (nie-destrukcyjnie)
```

Zrestartuj sesję Claude Code w tym folderze — i tyle. `init` jest **idempotentny**
i **nie nadpisuje** niczego: scala `.mcp.json`, `.claude/settings.json`, `.gitignore`
i wstawia krótki blok do `CLAUDE.md` między markerami.

Bez żadnego klucza API wszystko działa (wyszukiwanie pełnotekstowe FTS5).
Z darmowym `NVIDIA_API_KEY` w `.env` dochodzi wyszukiwanie semantyczne.

## Jak pamięć trafia do agenta (ekonomia tokenów)

| Kanał | Kiedy | Koszt |
|---|---|---|
| **Mikro-indeks** (hook `SessionStart`) | start sesji / po `/clear` | ~250 tokenów, nie cały zrzut |
| **Auto-recall** (hook `UserPromptSubmit`) | przy każdym promptcie: Twój prompt jest zapytaniem, lokalny FTS dokleja top-3 trafienia | ≤500 tokenów, $0, cisza gdy brak trafień |
| **Na żądanie** (MCP `memory_search` / `memory_context`) | gdy agent czegoś potrzebuje | tyle, ile faktycznie pobierze |

Zapis: agent woła MCP `memory_add` po każdej decyzji (instrukcja jest w opisie
narzędzia i w bloku `CLAUDE.md`), a Ty możesz ręcznie:

```powershell
memguard add "Auth przez JWT, nie sesje" --type=decision
memguard add --from-file PLAN.md          # zrzut stanu przed /clear
memguard search "auth" ; memguard stats ; memguard gc --older-than=90d
```

## Reguły (`.memguard/rules.yaml`)

| Typ | Co robi | Przykład |
|---|---|---|
| `block_paths` | blokuje edycję plików | sekrety: `.env`, `*.pem` |
| `block_commands` | blokuje komendy (regex) | `git push --force`, `rm -rf /` |
| `protect_branch` | blokuje commit/push na gałęzi | `main`, `master` |
| `run_after_edit` | komenda po edycji pliku | `ruff format {file}` |
| `require_before_stop` | agent nie skończy, póki nie przejdzie | `python -m pytest -q` |

Zmiany w `rules.yaml` działają od następnego wywołania narzędzia — bez re-initu.
Podgląd: `memguard rules show`, walidacja: `memguard rules check`.
Reguły commitujesz do repo — obowiązują każdego (i każde AI) w projekcie.

## Inne CLI niż Claude Code

- **MCP** działa wszędzie: dodaj do konfiguracji MCP danego narzędzia
  `command: python`, `args: ["-m", "memguard", "serve"]` (Claude Code dostaje to
  automatycznie przez `.mcp.json`).
- Hooki `SessionStart`/`UserPromptSubmit`/`PreToolUse` są dziś podpinane dla Claude
  Code; adaptery dla innych CLI — w miarę jak wystawiają zdarzenia hooków.

## Rozwój

```powershell
pip install -e ".[dev]"
python -m pytest -q     # testy w pełni offline, bez kluczy
python -m ruff check .
```

Konwencje: linia ≤100 znaków, type hints, hooki zawsze fail-open (błąd MemGuarda
nigdy nie może zepsuć Twojej sesji), sieć tylko przez seam `_http_post_json`.

*MemGuard — pamięta za Ciebie, pilnuje za model.*
