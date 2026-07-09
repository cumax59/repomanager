# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Overview

This repo currently contains a single-file Tkinter desktop app, `repomanager.py` ("GeminiRepo Studio" / 綜合整合管理端). It is a manual, multi-stage tool for synchronizing two large file trees (e.g. local disk → external/portable backup drive) using content hashing instead of relying on filesystem timestamps alone, plus a duplicate-file finder built on the same snapshot format. There is no package manifest, build system, or test suite — it's a standalone script run directly with Python 3.

## Running

```
python repomanager.py
```

Requires only the standard library (`tkinter` must be available in the Python install — on this Mac the pyenv default lacks `_tkinter`; use `/usr/local/bin/python3`). No `requirements.txt` exists yet — if dependencies are added, create one.

There are no lint/test/build commands configured in this repo.

## Architecture

The app is one `GeminiRepoStudio` class driving a `ttk.Notebook` with four tabs. The first three stages are meant to be run in order, with JSON files as the hand-off format between them; the fourth tab is a standalone consumer of a snapshot:

1. **快照生成與校驗 (Snapshot Generator & Integrity Checker)** — `_run_snapshot_logic` walks a target directory and writes a `repo_snapshot.json` containing per-file `blake2b` hashes (`HASH_SIZE = 32` bytes / 256-bit, `CHUNK_SIZE = 65536`), size, and mtime. Supports incremental mode: if an old snapshot exists and a file's `mtime`+`size` are unchanged, its hash is reused instead of recomputed (`force_full` toggle bypasses this); only files needing a fresh hash are sent through `_hash_paths_concurrently`. The same tab also runs `_run_integrity_logic`, which re-reads a snapshot and re-hashes files on disk (also concurrently) to detect corruption/missing files.

2. **差異比對分析器 (Sync Analyzer)** — `_run_analyzer_logic` takes a source snapshot JSON and a destination snapshot JSON and diffs them by content hash (not path) to build a `sync_plan.json` with categories: `folder_move`, `file_move`, `add`, `update`, `delete`, `unchanged_count`. Files present in both with matching paths but different hashes become `update`. Files unique to source/destination are matched against each other by hash to detect renames/moves rather than treating them as delete+add. Move detection groups per-file moves that share an old parent directory and map 1:1 to a single new parent into a single `folder_move` (directory rename) instead of many individual `file_move` entries — this is the "conservative aggregation" optimization mentioned in the UI.

3. **實體同步執行器 (Physical Sync Executor)** — `_run_executor_logic` reads a `sync_plan.json` and a source/destination root, then actually applies the plan: moves folders/files, copies adds/updates (`shutil.copy2`), and moves deletions into a timestamped `.trash_bin/<timestamp>/` under the destination root rather than deleting outright. Defaults to dry-run (`exe_dry_run = True`); disabling dry-run requires an explicit confirmation dialog since this stage performs real, destructive filesystem writes. Before writing, it checks free disk space via `GetDiskFreeSpaceExW` (Windows) or `os.statvfs` (POSIX) against the total bytes needed for adds/updates, and aborts if insufficient. Logging in this tab goes through Python's `logging` module (not just the in-UI redirector) via `TkLoggingHandler`, and is duplicated to `gemini_sync.log` on disk.

4. **搜尋重覆檔案 (Duplicate File Finder)** — `_run_dedupe_logic` loads an existing snapshot's `files` dict and inverts it into a hash → snapshot-paths index, then walks a (typically different) source directory looking for files whose content hash already exists in that index. Files are pre-filtered by size against the set of sizes present in the snapshot before hashing, so only real size-collision candidates go through `_hash_paths_concurrently`; this is a one-way "does this file already exist somewhere in the snapshot" check, not a full diff. Results (`duplicate_result.json`) list each duplicate found on disk alongside every snapshot path sharing its hash. A second button, `_run_dedupe_delete_logic`, re-reads that same result JSON and deletes (`Path.unlink`, no trash bin) each listed `file` path under the source directory — the snapshot-side paths are never touched, since they're the copies being kept. Gated by a confirmation dialog (`messagebox.askyesno`) on the main thread before the worker thread starts, same pattern as the executor's dry-run-off confirmation.

### Cross-cutting patterns

- All four "go" buttons launch their logic in a daemon `threading.Thread` so the Tkinter mainloop stays responsive; `is_running` is a single shared flag gating all four tabs (only one operation can run at a time across the whole app).
- `_hash_paths_concurrently` (shared by the snapshot generator, integrity checker, and dedupe finder) hashes a batch of `(key, path)` pairs on a `ThreadPoolExecutor`, yielding results via `as_completed`. Worker threads only do file I/O + hashing; the caller — running on the single background thread already in use for that operation — is the only one touching the logger/Tkinter widgets or shared accumulators, so no locking is needed. Worker count is user-configurable in the snapshot tab (`snap_workers_var`, default `min(8, os.cpu_count() or 4)`); the dedupe tab hardcodes the same formula. The analyzer and executor stages don't hash files, so they don't use this helper.
- `TextRedirector` is the bridge from background-thread logging into the `ScrolledText` widgets; it special-cases `\r` to overwrite the current line (used for progress counters like "已掃描 N 個項目...").
- Snapshot/plan JSON files are the only contract between stages — there's no in-memory hand-off. When modifying one stage's output schema, check all consumers (`files` dict shape is consumed by the integrity checker, analyzer, and dedupe finder; `plan` dict shape consumed by the executor).
- Sync correctness relies on content hashing (blake2b) to identify identical files across paths, not on filenames or mtimes — keep this when adding new diff/move/dedupe logic.
- Zero-byte files are never hashed; they're assigned the sentinel hash `"empty_file"` directly (in both the snapshot generator and dedupe finder) so all empty files collide on lookup.
- **Cross-platform path contract**: all relative paths written into JSONs are POSIX-style (`.as_posix()`) and NFC Unicode-normalized; every JSON *load* site runs keys/paths through `norm_rel_path()`, which also converts legacy Windows backslash paths — so snapshots/plans/results created by the old Windows-only version remain usable (including incremental hash reuse). Keep both halves of this contract when touching any stage's I/O. The two walk loops (snapshot, dedupe) skip OS noise via `is_ignored_file()` (`.DS_Store`, `Thumbs.db`, `._*` AppleDouble) and prune `IGNORED_DIR_NAMES` (`.trash_bin`).
- **macOS UI quirks**: macOS Aqua ignores `bg=` on `tk.Button` but still applies `fg=`, so all button color options go through `button_opts()`, which strips `bg`/`fg` when `IS_MAC` — state changes on macOS rely on text changes and native disabled-graying instead. Log consoles use `MONO_FONT` (Menlo on macOS, Consolas elsewhere). Never pass `bg`/`fg` to a button directly.
