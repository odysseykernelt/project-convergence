# project-convergence

[中文](README.md)

A long-term memory system for agents: remember a person over time — what was said, what rules were set, what is still unfinished.

Two parts:

- **`runtime/` + `coc_pc_napcat.py`** — a complete, working agent, in daily use. The memory system plus the conversation loop: event log, tiered memory, notes, recall, scheduled consolidation, persona anchors.
- **`core/`** — a **standalone memory kernel** extracted from it. No host binding, no model calls, Python standard library only, with 6 spec documents (`spec/`) and 126 tests. If you want this kind of memory for your own agent, reuse this layer directly.

## Layout

| Path | What it is | Status |
|---|---|---|
| `coc_pc_napcat.py` + `runtime/` | A complete agent: memory system + conversation loop | **Mature, running daily** |
| `core/` | Memory kernel: event log (L0), summaries (L1), core slot (L3), salience, proposal/constraint ledgers, lexicon autonomy | Reusable standalone; productization ports ready, host wiring pending |
| `spec/` | 6 kernel spec documents | Spec wins over code on conflict |
| `tests/` | 126 acceptance tests | All green |
| `init_data.py` | First-deploy data directory scaffolding (fills gaps, never overwrites) | |
| `backup_store.py` / `restore_store.py` | Encrypted backup / restore | |
| `source_ledger.py` | Outbound memory ledger (source accounting before upload) | |

## Run the kernel tests

```
python -m unittest discover -s tests -v
```

Expect `Ran 126 tests ... OK`. Standard library only, Python 3.8+, nothing to install (a few tests that wire the reference runtime skip automatically when third-party deps are missing).

## Using the kernel (core)

```python
from core import EventLog

log = EventLog("persona.jsonl", "persona")
rec = log.append("message", "talked about memory layering today", actor="user")
print(rec["id"])       # stable ID, survives restarts
print(log.verify())    # None = hash chain intact, nothing was altered
```

See [`spec/README.md`](spec/README.md) for the rules.

## Deploying the reference implementation (runtime)

1. Prepare a messaging channel: a protocol endpoint plus WebSocket; see `.env.example`.
2. Copy `.env.example` to `.env`; fill in the model API key and channel settings.
3. `python init_data.py` to scaffold the data directory.
4. `python coc_pc_napcat.py` to start.

The persona is not hardcoded: name, forms of address, notebook name, topic vocabulary and tone all live in `personas/<name>/persona.json`; missing fields fall back to the neutral defaults in `runtime/persona.py`, and switching at runtime is supported (`POST /persona`). The repo contains no real names, accounts or secrets — those live only in your local `.env` and persona directory.

## Known limits

- L2 (on-demand retrieval layer) of `core` is not built yet.
- No claims about performance, scale, concurrency, or multi-instance leasing.
- The package name `core` is a placeholder; it will be renamed before a proper release.
- `coc_pc_napcat.py` needs `.env` and a messaging channel configured first; it will not start without them.

## License

MPL-2.0, see [LICENSE](LICENSE).
