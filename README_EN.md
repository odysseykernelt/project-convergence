# project-convergence

[中文](README.md)

A long-term memory system for DeepSeek Harness (DSH): per-conversation working memory, shared project memory bound to project folders, and importable persona memory — with a plain-language settings panel.

Two DSH plugins plus the memory core:

- **`dsh-convergence-memory`** — memory stores: one working memory per conversation, one shared project memory per project folder, and one global persona memory.
- **`dsh-convergence-tuner`** — DSH Settings → **Memory Tuning**: a memory-store map (double-click a store name to rename it), project-folder binding, Markdown persona-folder import, and 23 plain-language knobs.
- **`runtime/` + `core/`** — stdlib-only storage and tuning logic.

## Install (DSH)

1. Put this repository somewhere you like.
2. Install both plugin packages from DSH (plugin manager or `plugin_manager`):

   ```text
   plugin_manager action:"install_bundle" target:"<repo>/dsh-convergence-memory"
   plugin_manager action:"install_bundle" target:"<repo>/dsh-convergence-tuner"
   ```

3. Refresh DSH and open **Settings → Memory Tuning**.
4. In **Connection Settings**, make sure Program Folder points at this repository (the folder containing `runtime/memory_stores.py`).

## What the panel does

- **Memory map** — purple: persona memory; blue: project memory; green: this conversation. Double-click a node or name to rename it (content, id and sharing relationships stay the same).
- **Project folder** — enter a folder path to bind it to an existing shared project store or create one. Conversations and subagents under that folder share it automatically.
- **Persona folder** — enter a folder containing `.md` files to merge and import them as persona memory. It is injected into every conversation on the next turn.
- **Number settings** — 23 knobs in three groups: turning chats into memories, how much is remembered and where, and forgetting over time. Changes are logged and apply on the next use without restarting.

## Storage

Default memory root: `~/.dsh/convergence-memory`.

```text
<memoryRoot>/
  registry.json
  stores/<id>/persona/persona.md
  stores/<id>/agent_memory/     project memory: L2_long_term.json + L3_core.json
  stores/<id>/working/          working memory: L0_events.jsonl + L1_working.json
```

Project sharing is by canonical working directory (longest prefix). Renaming only changes the display name in `registry.json`; the store id and directory never change.

## Tools and commands

- Tool `memory_store`: `status` / `list` / `rename` / `remember` / `recall` / `read`.
- Slash command `/memory-store`: `list | rename <name> | remember <text> | recall <query>`.
- Persona import, folder binding and sliders live in the settings panel.

## Config

`<DSH_HOME>/convergence-memory.json` and `<DSH_HOME>/convergence-tuner.json` (default `~/.dsh`). See the plugin READMEs for fields. If `repoDir` is empty, plugins first look next to their own folder (the parent of `dsh-convergence-memory/` when shipped inside the repo), then search upward from the current working directory for `runtime/memory_stores.py`.

## Tests

```text
python -m unittest tests.test_memory_stores -v
python -m unittest tests.test_tuning -v
python -m unittest dsh-convergence-memory.tests.test_bridge -v
node dsh-convergence-memory/tests/memory.test.mjs
node dsh-convergence-tuner/tests/tuner.test.mjs
```

## License

MPL-2.0, see [LICENSE](LICENSE).
