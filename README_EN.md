# project-convergence

[中文](README.md) | [Archived Original README_EN](docs/README_EN.md)

A tiered long-term memory kernel (`core/`) and a conversational agent runtime (`coc_pc_napcat.py` + `runtime/`). The repository contains two main components:

1. **`core/` + `spec/`**: A standalone memory kernel and specification written against the Python 3.8+ standard library, with no messaging transport dependencies or LLM calls.
2. **`coc_pc_napcat.py` + `runtime/`**: A full agent runtime supporting QQ (NapCat / OneBot v11 reverse WebSocket) and Feishu/Lark (`lark-oapi` long connection), implementing tiered memory consolidation, markdown notes, a domain-loaded Function Calling loop, hallucination/citation guards, web search/fetch, vision and image/file inbox, Feishu workspace tools, a CoC 7e TRPG mode, and a local HTTP control API.

---

## Repository Layout

| Path | Description |
|---|---|
| `core/` | Standalone memory kernel: hash-chained L0 event log (`EventLog`), budgeted L1 summary store (`SummaryStore`), rewrite-only L3 slot (`CoreSlot`), salience rules, proposal & constraint ledgers (`ProposalStore` / `ConstraintLayer`), lexicon autonomy (`LexiconTable` / `LexiconAutonomy`), and five interface ports (`Ports`). |
| `spec/` | Kernel specification documents (`01`–`06`) defining schemas, invariants, and `AC-xx` acceptance criteria. |
| `tests/` | Unit tests (126 cases) covering `core/`, `runtime/persona.py`, and persona wiring checks against parts of `runtime/`. |
| `coc_pc_napcat.py` | Main runtime entrypoint: starts the OneBot reverse WebSocket server, Feishu gateway, localhost HTTP control server (`127.0.0.1:8081`), and background loops. |
| `runtime/` | Runtime modules (multi-provider LLM fallback, tool-calling loop, tiered memory consolidation, notes & indexing, persona config, Feishu gateway & workspace tools, inbox, document text extraction, SSRF-guarded web fetch, private space, TTS, etc.). |
| `init_data.py` | Data directory initialization script for first-time deployment (creates missing files/directories without overwriting existing data). |
| `source_ledger.py` | External API call ledger (`source_ledger.jsonl`) recording success/failure of vision and text-game calls for prompt injection and diagnostics. |
| `backup_store.py` / `restore_store.py` | Encrypted local backup and manual rollback scripts (Windows-oriented, invoking `7z.exe` with local paths). |
| `docs/` | Archived documentation and code audit reports. |

---

## 1. Memory Kernel (`core/`)

### Overview

- **L0 (`core/l0.py`)**: Append-only JSONL event log with stable IDs and a `prev_hash` / `hash` chain, supporting filtering by field, tags, and time range, as well as chain verification.
- **L1 (`core/l1.py`)**: Budgeted rolling summaries keyed by `(date, slot)`, enforcing character limits, verbatim `quotes` verification, and L0 `refs` checks for `open_items`, with superseded entries retained in a history file.
- **L3 (`core/core_slot.py`)**: Capacity-bounded, `rewrite-only` core slot that archives prior versions and checks `base_version` conflicts before overwriting.
- **Constraints & Lexicon Autonomy (`core/proposals.py`, `core/constraints.py`, `core/lexicon.py`)**: Separates proposal submission, mechanical validation, constraint approval, and execution; caps the lexicon table at 8 blocks with create/rename/merge alias tracking.
- **Ports (`core/ports.py`)**: Exposes `EventsPort`, `StatePort`, `ProposalsPort`, `ConstraintPort`, and `MetricsPort` with versioned (`schema_version`) outputs.

### Running Kernel Tests

From the repository root:

```bash
python -m unittest discover -s tests -v
```

Only the Python 3.8+ standard library is required. Expected output: `Ran 126 tests ... OK` (a few persona wiring checks skip automatically if runtime third-party packages are not installed).

### Minimal Kernel Example

```python
from core import EventLog

log = EventLog("persona.jsonl", "persona")
rec = log.append("message", "recorded an event", actor="user")
print(rec["id"])
print(log.verify())  # None means the hash chain is intact
```

See [spec/README.md](spec/README.md) for the specification index and rules.

---

## 2. Agent Runtime (`coc_pc_napcat.py` + `runtime/`)

### Capabilities

- **Messaging Channels**:
  - **QQ (OneBot v11)**: `coc_pc_napcat.py`, `runtime/router.py`, and `runtime/onebot.py` handle reverse WebSocket transport, offline message recovery, retry queues, and account allowlisting (`WHITELIST_QQS`), supporting both general QA and CoC 7e RP modes.
  - **Feishu / Lark**: `runtime/lark_gateway.py`, `runtime/lark_bridge.py`, and `runtime/feishu_work.py` provide WebSocket long-connection handling (text, images, files, interactive cards) and tools for Docs, Drive, Sheets, Bitable, and Calendar.
- **LLM Routing (`runtime/llm.py`)**: Falls back in order across `Gemini -> DeepSeek -> Backup APIs (GLM / Kimi) -> local Ollama`, with multi-key rotation and cooldowns on the primary cloud providers.
- **Tiered Memory & Notes (`runtime/tiered.py`, `runtime/diary.py`, `runtime/notes.py`, `runtime/ledger_anchor.py`)**: Appends turns to `L0_ledger.jsonl` (mirrored to hash-chained `L0_events.jsonl` via `runtime/conv_core.py`) and `qa_memory`; consolidates into L2 long-term entries, L3 core facts, rolling daily summaries (`qa_rolling.txt`), and raw session archives (`sessions.jsonl`). Personal notes and important events live in `agent_notes.md` with an anchor-verified index (`agent_notes.index.json`).
- **Persona Configuration (`runtime/persona.py`)**: Names, forms of address, notebook labels, topic tables, and reply templates are stored in `<DATA_ROOT>/personas/<name>/persona.json`, rendered from `{{TOKEN}}` placeholders, and switchable at runtime via `POST /persona`.
- **Tool Dispatch & Guards (`runtime/ops.py`, `runtime/chatloop.py`, `runtime/guards.py`)**: Always-on core tools plus domain-mounted toolsets (`memory`, `game`, `media`, `bili`, `feishu`, `admin`), paired with post-generation art-ID and date/citation grounding checks.
- **Additional Modules**: `runtime/webfetch.py` (Tavily search and SSRF-guarded URL fetching), `runtime/vision.py` (multimodal image recognition), `runtime/inbox.py` (image archive & lookup), `runtime/docs.py` (`.docx`/`.xlsx`/`.pdf`/plain-text extraction), `runtime/space.py` (private space window/paper/door/p5 art), `runtime/text_game.py` (text-game runner), `runtime/tts.py` (`edge-tts`), and `runtime/http_cmd.py` (`127.0.0.1:8081` HTTP API).

### Setup

1. Install runtime dependencies: `requests`, `websockets`, `Pillow` (core runtime), plus optional packages as needed: `lark-oapi` (Feishu), `python-docx`, `openpyxl`, `pypdf` (document parsing), `trafilatura` (HTML extraction), `edge-tts` (TTS), `yt-dlp`, `faster-whisper` (video analysis).
2. Copy `.env.example` to `.env` and configure model API keys (e.g., `DEEPSEEK_KEY` / `GEMINI_API_KEYS`), `AGENT_WHITELIST_QQ`, `AGENT_BOT_QQ`, and `AGENT_DATA_DIR`. To enable Feishu, place `lark_config.json` (`app_id`, `app_secret`, `allowed_open_ids`, etc.) in the project root.
3. Scaffold the data directory:

```bash
python init_data.py
```

4. Start the runtime:

```bash
python coc_pc_napcat.py
```

---

## Known Boundaries & Current Status

- **Unimplemented / Provisional Parts in `core/`**: L2 (on-demand retrieval) is not implemented in `core/`; `core` is a provisional package name; the kernel makes no guarantees around concurrency, scale, or multi-instance leasing.
- **Kernel-Runtime Wiring**: The runtime uses `runtime/conv_core.py` for L0 event mirroring and tail guarding, but has not migrated its L1/L3 storage or governance loops to `core.SummaryStore`, `core.CoreSlot`, or `core.Ports`.
- **Test Coverage**: `tests/` does not currently cover `coc_pc_napcat.py`, Feishu modules, or `runtime/chatloop.py`. Known bugs and edge cases from recent runtime changes are documented in [docs/code-audit-2026-12-26.md](docs/code-audit-2026-12-26.md).
- **External / Unbundled Dependencies**: `draw_art` requires an external `space_render.py` script not included in this repository; Bilibili tools require an optional external `bili` package; `backup_store.py` / `restore_store.py` assume Windows paths and local `7z.exe`.

## License

MPL-2.0, see [LICENSE](LICENSE).
