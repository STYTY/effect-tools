# effect-tools

A PySide6 desktop toolbox for Windows, in the compact Chinese utility-suite style: tool cards in the main area, a category menu on the right, and each tool launched as its own standalone program (`启动` starts it). The launcher is deliberately thin — it locates an executable next to itself, starts it in its own process, and stays out of the way. The heavier workflows (EROFS image extraction, tray reminders, a local Markdown knowledge base) live in the sub-tools, not in the launcher.

## What is in the box

| Tool | What it does | Started as |
| --- | --- | --- |
| Launcher | Tool cards by category (`全部 / 文件解析 / 提醒 / 知识库`), launches each tool as a separate process | `effect-tools.exe` |
| EROFS 解析器 | Unpacks EROFS `.img` images through `fsck.erofs` plus the bundled Cygwin runtime | `tools/erofs_parser/erofs-parser.exe` |
| 提醒工具 | Stores multiple reminders, individual complete/reopen/delete, flashes the tray icon when due, exits from the window or the tray menu | `tools/reminder/reminder-tool.exe` |
| 知识库 | Indexes Markdown locally and searches it by keyword, by meaning, or both; browses and reads documents; categories, review-gated content, agent inbox | `tools/knowledge_base/knowledge-base.exe` |

The four executables ship as one portable tree: the launcher is the only `.exe` in the tree root, and each tool sits in its own folder under `tools/`. That layout is also what the launcher looks for, so a copied folder keeps working.

## Status and requirements

Windows. The Python package declares `requires-python = ">=3.10"` and depends on `PySide6>=6.7` ([pyproject.toml](pyproject.toml)); CI builds and tests on Python 3.12. Building the installers additionally needs PyInstaller (`pip install -e ".[build]"`) and, for the installer step, [NSIS](https://nsis.sourceforge.io/) (`makensis.exe` on `PATH` or in the default install locations). The repository's working environment is pinned in [requirements.txt](requirements.txt).

There are **220 tests** in this checkout (`pytest tests -q` → `220 passed`).

## Run from source

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e .
effect-tools
```

`pip install -e .` installs the launcher only, and gives you the `effect-tools` console script (entry point `effect-tools = "effect_tools.main:main"`). Equivalent without installing:

```powershell
python -m effect_tools
```

The launcher starts a tool by looking for its executable relative to the launcher: inside the frozen app it looks next to `effect-tools.exe`, and from a checkout it looks in `release/effect-tools/`, at the repository root, and in `tools/<name>/dist/`. Run the sub-tools directly while developing — the sub-tools are not installed as packages, so put their directory on `PYTHONPATH`:

```powershell
$env:PYTHONPATH = "tools\erofs_parser"
python -m erofs_parser

$env:PYTHONPATH = "tools\reminder"
python -m reminder_tool

$env:PYTHONPATH = "tools\knowledge_base"
python -m knowledge_base
```

The knowledge base also has a headless CLI and a packaged-build self-test:

```powershell
$env:PYTHONPATH = "tools\knowledge_base"
python -m knowledge_base.cli --db D:\kb\knowledge.db import D:\docs
python -m knowledge_base.cli --db D:\kb\knowledge.db search "增量同步" --mode hybrid
python -m knowledge_base.cli --db D:\kb\knowledge.db stats
python -m knowledge_base.cli maintain --vacuum
```

Global options (`--db`, `--model`, `--model-cache`, `--offline`) come **before** the subcommand. `import` accepts `--force`, `--no-embed`, `--purge`; `search` accepts `--limit` and `--mode {hybrid,fts,vector}`. Re-importing an unchanged tree performs no database writes. `--selftest <report.json>` (with optional `--corpus <dir>`, `--db`, `--model-cache`) exercises the whole split pipeline — worker process, model load, import, review gate, agent inbox, rendering, Chinese search, cancel — and writes a JSON report; it is the intended check for an installed build:

```powershell
& "$env:ProgramFiles\effect-tools\tools\knowledge_base\knowledge-base.exe" `
    --selftest "$env:TEMP\kb-selftest.json" --corpus D:\docs
```

## Install

Releases carry two NSIS installers; pick one:

| Installer | Size | Pick it when |
| --- | --- | --- |
| `effect-tools-setup.exe` | 61.63 MB | Normal case. The knowledge base downloads the ~90 MB embedding model on first use, then works offline. |
| `effect-tools-setup-with-model.exe` | 102.89 MB | The target machine has **no internet access**: the ONNX model is already inside the payload. |

Both contain the identical portable tree (four onedir apps, payload 397.1 MB on disk after pruning); the difference is the model folder only. Each release asset has a sibling `.sha256`.

What the installer does (per [installer/effect-tools.nsi](installer/effect-tools.nsi)):

- Installs to `$PROGRAMFILES64\effect-tools` as administrator (`RequestExecutionLevel admin`), remembered in `HKLM\Software\STYTY\effect-tools\InstallDir`.
- Shows an NSIS wizard: welcome → the [LICENSE](LICENSE) page → directory → components → install → finish, and offers to run `effect-tools.exe` when it finishes.
- Adds a Start menu folder with the app shortcut and an uninstall shortcut; the desktop shortcut is an optional component (unchecked by default).
- Registers a standard uninstaller at `$INSTDIR\Uninstall.exe` (also listed in Windows "Apps & features" with version, publisher and icon).
- Uninstalling removes the desktop shortcut, the Start menu folder, the install directory and both registry keys. It does not touch your knowledge base database or downloaded models, which live under `%LOCALAPPDATA%\effect-tools\`.

## The knowledge base

Import `.md` / `.markdown` files or whole folders and search them. Everything runs on the machine: the text index is SQLite FTS5 with CJK bigram pre-processing, the vector index is `sqlite-vec`, and results from the two are merged with reciprocal-rank fusion. Embeddings run in-process through onnxruntime, so no document text leaves the machine. Documents are chunked along Markdown structure — code fences, tables, lists and block quotes are kept as whole slices and never split — and every hit reports its file and line number. Incremental import is real: unchanged files are skipped, an edited file only rewrites the changed paragraphs, and a renamed file is recognised as a move.

Beyond search it is a reading and filing tool: Notion-style Markdown rendering with one-click `复制代码` for code blocks, a browsing mode that needs no query, a category tree where a document can belong to several categories, and seed-based filing suggestions (you give a category 2–5 example lines via right-click → `添加种子文本…`, then `智能梳理` scores documents against them). Suggestions are only ever suggestions — they are applied when you accept them.

### The model is optional

The default embedding model is `BAAI/bge-small-zh-v1.5` (MIT, 512-dim, 90.4 MB, distributed as the ONNX repack `Qdrant/bge-small-zh-v1.5`). It is downloaded on demand into the model directory (settings → `更改模型目录…`, `%LOCALAPPDATA%\effect-tools\models` by default) with hf-mirror.com as the source, resumable ranged downloads, and offline model packs supported. The preset-model installer already contains it.

**Without the model the knowledge base still works**: full-text search, browsing, categories and reading are all available, and only the semantic half of hybrid search stays empty. Loading it adds meaning-based retrieval (`--mode hybrid` or `vector`) and better filing suggestions. Two alternative models are selectable; only models whose license permits commercial use are offered (see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)).

The database defaults to `%LOCALAPPDATA%\effect-tools\knowledge.db` and can be changed from the toolbar or with `--db`. Only index and extracted results are stored — your Markdown files stay where they are.

The window's heavy work runs in a separate backend process: the UI stays responsive during imports (measured: 20 ms heartbeat, worst gap 172 ms, zero stalls) and `取消` always completes (a 20 s watchdog restarts the worker if it does not answer).

## Agent integration

The knowledge base never bundles an LLM. It can hand the "understanding" part to an agent you already run, and it does it through a **file inbox**, so no CLI dependency is required — OpenCode works, and so does anything that can read and write a directory (a person with a text editor included).

Outline of the protocol:

1. You export task packages (`导出任务包` in the settings dialog, or `export_agent_tasks`). Each task is a directory under the queue root, `%LOCALAPPDATA%\effect-tools\agent-queue` by default (`KB_AGENT_QUEUE` overrides it):

   ```text
   pending/<task>/README.md          instructions, including the exact output path
   pending/<task>/task.json          document ids, candidate labels, JSON schema
   pending/<task>/documents/<id>.md  one file per document
   pending/<task>/out/               where the agent writes its answer
   ```

2. The agent reads `documents/` and writes one JSON object to `out/result.json`:

   ```json
   {"documents": [{"id": 12, "summary": "…", "tags": ["…"],
                   "entities": [{"label": "系统", "value": "effect-tools"}],
                   "labels": [{"label": "运维", "score": 0.9}],
                   "enrich": [{"title": "补充说明", "text": "…"}]}]}
   ```

   One `out/<id>.json` per document is accepted as well. `README.md` in the task folder carries the same contract in Chinese, with the exact ids and the candidate label list, so an agent needs no knowledge of this codebase. Labels are never invented into the library: a label outside your candidate list is dropped.

3. Back in the app, `吸收智能体结果` absorbs whatever is waiting. The app scans on start, on refresh, and on that button; each task is moved to `processed/` afterwards as an audit record.

**The review gate makes agent output a proposal, not an edit.** `enrich` text does not rewrite a document: it becomes a `变更提案` (change proposal), shown side by side against the current content for you to accept or reject. The same gate protects content you have approved by hand — once you mark a chunk `锁定检阅` (locking it at its content hash), a later re-import or agent run never silently overwrites it; the difference is queued as a proposal and the library keeps the version you approved until you accept the change.

### Reviewing content (`锁定检阅`)

Locking a chunk records its content hash, and from then on a re-import or an agent run may not overwrite it — the difference becomes a proposal instead. Three things make that practical rather than a hidden switch:

- **The selection decides the chunk.** `lock_at` takes the text the reader selected and locks the chunk that contains it, instead of acting on whatever chunk the pane happened to be showing. A lock always covers a whole chunk, because that is the unit the sync gate compares, so a partial selection is reported as `exact: false` and the selected text is stored as the lock's note — the record of what was actually read rather than an implication that the whole paragraph was.
- **The result is visible.** `list_locks` answers with `details`: every locked chunk in reading order, with its heading, an excerpt, the time it was reviewed and what reviewed it (人工检阅 / 增量同步 / 智能体). The pane can mark each reviewed paragraph rather than showing one aggregate count.
- **Proposals arrive with their diff.** Each proposal carries `diff`, a line-level `equal`/`insert`/`delete`/`skip` breakdown with context, so a side-by-side view can highlight the change instead of making the reader compare two panes by eye. `accept_proposals`/`reject_proposals` already take a list of ids — an empty list means "everything pending" — so batch accept/reject needs no new endpoint.

### Watch folder (投递文件夹)

The inbox above is for tasks the app hands *out*. The watch folder is the other direction: point it at a directory and anything dropped in gets indexed without a click. It is configured in **设置 → 定时扫描 → 投递文件夹** — that is the only entry point — and it is **off until a folder is chosen**.

```text
<watch root>/
  inbox/       ← drop .md / .markdown / .txt / .json here
  documents/   ← generated Markdown; this is what gets indexed
  processed/   ← the original is moved here, so it is never ingested twice
```

- The extension list is configurable (default `.md .markdown .txt .json`). Text and JSON are wrapped into a Markdown document — JSON inside a fenced block, so its braces cannot be read as structure.
- A file whose mtime is younger than ~3 s waits for the next pass, so a half-written drop is never indexed.
- The periodic scan digests it automatically; `立即消化` (`watch_ingest`) does it on demand instead of waiting for the timer.
- The original **always leaves `inbox/`** — that move is what marks it handled. With `archive` on it is kept under `processed/`; with `archive` off it is deleted once indexed. Both beat re-ingesting the same drop under a `-2` name and indexing a duplicate.
- Drops are filed into a collection named after the directory, the way an ordinary import does it. Without that step the documents exist but belong to no collection, so nothing shows up in the left-hand tree and a working feature looks broken.

### 知识树 (knowledge tree)

The toolbar's 知识树 button opens a menu of five shapes, in two granularities:

| View | Skeleton | Answers |
| --- | --- | --- |
| **按知识主题（全库）** | dimension → value (most-shared first) → documents | "what is this library about?" — the default |
| **按归档分类** | collection → document → dimension → value | "what has accumulated under this category?" |
| 按标题层级 | source → document → H1/H2/H3 | a document's outline |
| 按目录结构 | source → directory → document | where the content lives on disk |
| 按梳理结果 | source → document → dimension → value | what each document yielded |

The two library-wide shapes are why this is not just a file outline: a value found in twelve documents is **one** node carrying `docs=12` with those documents as its leaves, instead of twelve nodes scattered under twelve files. Values carried by a single document are counted but folded away (`hidden_singletons` reports how many), because one document does not make a theme.

Everything renders through the same Markdown pipeline the documents use, so the tree is searchable with `Ctrl+F` and copyable, and `knowledge_tree` never touches the model — it can be opened while an import or an analysis is running. The topic values come from 智能梳理, so the library-wide views are empty until that has run at least once; the empty state says so and names the button.

### Export as one organised Markdown file (导出整理稿)

The tree answers "what is in this library?" on screen; `kb_export` (the toolbar's **导出整理稿** button) answers it on paper — one file with a table of contents, an aggregate summary, and every document placed under the section its organisation gives it.

Three organisation schemes: **按归档分类** (the default — the collections become the sections, with nested collections reading as `父 / 子`), **按来源目录**, or **不分组** (a flat list). Scope is the whole library or one collection subtree. The summary, the table of contents and the per-document source path are each switchable; the path switch exists so an export can be handed to someone outside without leaking internal layout.

The heading hierarchy is the part that needed care. Two levels are reserved — `#` for a section, `##` for a document — so a document's own headings are **normalised** so that the shallowest one lands on `###`. Normalised rather than simply pushed down: a document written entirely in `##` has to move *less* than one starting at `#`, and one starting at `###` has to move *up*, or its own title ends up beside the export's entry for it and the file reads as two documents. `#` inside a fenced code block is a shell comment, not a heading, and is left alone.

Also: a document whose source file has been deleted still exists in the index, so its section says `⚠ 内容缺失` and the reply names the path — an export that quietly omits three documents is worse than one that admits it. And with no 智能梳理 run yet the 知识汇总 section still appears, explaining that there is nothing to aggregate rather than vanishing.

## Build from source

Two scripts, both wrappers around PyInstaller and NSIS. They derive every path from their own location, so they run from any checkout.

```powershell
# 1. Portable tree: four onedir apps assembled into release\effect-tools
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\build_portable.ps1

# 2. Installer built from that tree
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\build_installer.ps1
```

`build_portable.ps1` needs a Python with PyInstaller: it probes `.venv\Scripts\python.exe`, then `$env:PYTHON`, then `python` on `PATH`, then `py -3`, and fails with a readable message if none of them can `import PyInstaller`.

Switches:

| Switch | Effect |
| --- | --- |
| `-Only <names>` | Rebuild only the named tools. Names: `effect-tools`, `erofs-parser`, `reminder-tool`, `knowledge-base`, comma-separated. |
| `-SkipVerify` | Skip the WMI launch checks. Iteration and CI use this: the checks open real windows on the desktop. |
| `-Clean` | Wipe the stage and pass `--clean` to PyInstaller. Slow; use it for a shipping build. |

| Switch | Effect |
| --- | --- |
| `-BundleModel` | Stage the preset ONNX model into the payload and produce `effect-tools-setup-with-model.exe`. |
| `-Fast` | zlib instead of solid LZMA compression in NSIS. Faster build, larger installer — testing only, never ship it. |
| `-MakeNsisPath <path>` | Explicit `makensis.exe`, if it is not on `PATH` and not in the default locations. |
| `-ModelCache <dir>`, `-ModelRepo <name>` | Where the preset model is read from (defaults `%LOCALAPPDATA%\effect-tools\models`, `models--Qdrant--bge-small-zh-v1.5`). |

The build is cached per tool by a hash of that tool's sources: a plain re-run rebuilds nothing and finishes in about a second. Rebuild only what you touched:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\build_portable.ps1 -Only knowledge-base -SkipVerify
```

Timing on the development machine (from the build's own `build\last-build.json`): a full payload rebuild is ~202 s (launcher 37 s, EROFS 38 s, reminder 38 s, knowledge base 85 s); the slim installer takes ~79 s, the preset-model installer ~168 s, and a no-change rebuild ~1 s.

The payload is pruned after assembly — 167.9 MB (−29.7%, 412 files) removed from a 564.9 MB tree, bringing it to 397.1 MB — by dropping Qt plugin groups the apps never import (software OpenGL rasteriser, QML/Quick engine, virtual keyboard, unused platform plugins, translation catalogues other than the Chinese and English ones). `qwindows.dll`, the styles plugin, the image-format plugins, the EROFS runtime and the licence texts are deliberately kept. Both installers contain **zero `.onnx`** files unless `-BundleModel` was used.

`release\effect-tools` and `installer\output\` are build outputs and are not committed.

### Elevation and code signing

The installer carries `RequestExecutionLevel admin`, so Windows raises the UAC prompt when it is opened — it writes to `$PROGRAMFILES64` and to `HKLM`. Without that line the extraction fails later with an access-denied write instead of failing up front. The script also declares `ManifestSupportedOS all` and `ManifestDPIAware true` (without the first, Windows 8.1+ reports a faked version to the process; without the second, the window is bitmap-scaled and blurry at 125%/150% scaling), and embeds a version resource so the file's Properties tab and the UAC prompt show the product and vendor rather than nothing.

**`RequestExecutionLevel` does not remove the "unknown publisher" warning.** That warning comes from the file being unsigned, and only an Authenticode signature changes it. A code-signing certificate has to be issued by a trusted CA to a verified identity, so it cannot live in this repository — what is here is the wiring:

```powershell
# once a certificate exists (either form works)
.\scripts\sign_artefacts.ps1 -PfxPath C:\secrets\codesign.pfx -PfxPassword $env:ET_SIGN_PFX_PASSWORD
.\scripts\sign_artefacts.ps1 -Thumbprint 0123456789ABCDEF...

# or let the installer build sign whatever it produced
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\build_installer.ps1 -Sign
```

| Environment variable | Meaning |
| --- | --- |
| `ET_SIGN_PFX` | Path to a `.pfx`; honoured automatically by `build_installer.ps1`, no switch needed |
| `ET_SIGN_PFX_PASSWORD` | Its password |
| `ET_SIGN_THUMBPRINT` | Certificate thumbprint from the Windows store (no password on the command line) |
| `ET_SIGN_TIMESTAMP` | Timestamp server (default `http://timestamp.digicert.com`) |

`sign_artefacts.ps1` signs with SHA-256 and an RFC 3161 timestamp so the signature outlives the certificate, then verifies each file with `Get-AuthenticodeSignature`. With no certificate configured it explains what is missing and exits 0, so an unsigned build still works; `-Require` (or `-RequireSign` on the installer build) turns that into a failure instead, because a release must not ship unsigned by accident.

Note that signing fixes the publisher name; **SmartScreen reputation is a separate thing** and builds up over time (or immediately, with an EV certificate).

## Project layout

```text
src/effect_tools/                 launcher: catalog, cards, icons, notices
tools/erofs_parser/               EROFS parser (erofs_parser) + bin/ Cygwin runtime
tools/reminder/                   reminder tool (reminder_tool)
tools/knowledge_base/knowledge_base/
  cli.py main.py                  headless CLI and the GUI entry point
  service.py worker.py client.py  split backend: ops, worker process, Qt client
  ops/                            agent, analysis, browse, library, maintenance, model, review
  ui/                             window and panels, all render-only
  store.py search.py sync.py      SQLite + sqlite-vec schema, fusion search, incremental sync
  model_store.py embed.py         model download/caching and onnxruntime embedding
scripts/build_portable.ps1        PyInstaller onedir build, assembly, prune, verification
scripts/build_installer.ps1       NSIS wrapper for both installers
scripts/validate.py               compile check + pytest (what CI runs)
installer/effect-tools.nsi        the installer definition
tests/                            pytest suite
```

## Testing and CI

```powershell
python scripts/validate.py    # byte-compiles src/ and tools/, then runs pytest tests
pytest tests -q               # tests only
```

The suite is headless and currently reports **413 passed**.

### Running the whole suite locally

Two of its parts only run when the machine has something CI does not always have, so a bare `pytest tests` quietly does less than it appears to:

| Requirement | What it unlocks | Why it is not in the repo |
| --- | --- | --- |
| `tools/erofs_parser/bin/` | `test_erofs_parser_core.py` | The Cygwin runtime is fetched by CI, not committed (`.gitignore` covers the directory) |
| A **writable** model cache containing the ONNX file | the two model-backed tests in `test_knowledge_base_retrieval_quality.py` | The model is 90 MB |

Both are found automatically when present: the EROFS test looks in `tools/erofs_parser/bin/`, and the benchmark asks `knowledge_base.embed.default_cache_dir()` and skips itself if the file is missing. The cache must be *writable* as well as present, because the loader writes a snapshot directory even for a cached model — a read-only cache fails with `模型缓存目录不可写`, which looks like a missing model but is not.

CI installs the pinned `requirements.txt` and `-e .`. Reproducing that locally in a venv is the reliable way to test, since the bundled interpreter can drift from those pins. Note that `pypi.org` is not always reachable while the regional mirrors are; `-i https://pypi.tuna.tsinghua.edu.cn/simple` works.

`.github/workflows/ci.yml` (`Main Branch CI`) runs on pull requests against `main`, pushes to `main`, and manual dispatch, on `windows-latest` with Python 3.12: it installs `requirements.txt` and `-e .`, downloads the pinned EROFS runtime (`affggh/erofs-utils-cygwin` release `1.4-dirty`), and runs `python scripts/validate.py`.

`.github/workflows/release.yml` (`Build and Release`) runs when `Main Branch CI` completes successfully for a push to `main`, or on manual dispatch — **not on every push**. It checks out the validated commit, installs the same pinned environment, builds the portable payload with `-Clean -SkipVerify`, installs NSIS, builds the slim installer, downloads the embedding model through the project's own downloader, and builds the preset-model installer. Both installers are published to the GitHub release (tag `main-<run number>-<short sha>`) together with a `.sha256` for each, and uploaded as workflow artifacts. The model download step is `continue-on-error` so a flaky network cannot cost the slim installer, but a final step fails the job loudly if the preset-model installer is missing.

The parts of a release that are not derived from the commit are cached, so a re-run does not pay for them again:

| cache | key | what it saves |
| --- | --- | --- |
| pip wheels (`cache: pip` on `setup-python`) | `requirements.txt` hash | the ~285 MB PySide6/onnxruntime wheel set is reused instead of downloaded |
| EROFS runtime (`tools/erofs_parser/bin`) | pinned release `1.4-dirty` | the third-party release download on every run |
| embedding model (`model-cache`) | `bge-small-zh-v1.5-v1` | the ~91 MB ONNX download; the downloader skips files whose size already matches the remote |

The PyInstaller payload is deliberately **not** cached: a release is built with `-Clean` so the runner never reuses stale work, and the four PyInstaller runs are the measured bulk of the job (about 190 s of a ~11 min build). The model cache key carries a manual `-v1` suffix because a cache hit and a correct download are indistinguishable — bump it to force the weights to be fetched again.

Releases are serialised per commit: `concurrency` on the release workflow is keyed by the validated sha with `cancel-in-progress: true`, so a second `workflow_run` for the same commit (this repository can emit two pushes for one sha) is cancelled instead of racing the first one — measured on `a78a01e`, where the duplicate died with `HTTP 403: Resource not accessible by integration` from the release API mid-build. `gh release create` additionally retries and treats an existing tag as success, so a race or a transient API failure cannot redden a release whose installers already exist.

For the EROFS parser, `fsck.erofs.exe` and the Cygwin DLLs are expected in `tools/erofs_parser/bin` (downloaded there by CI) or next to `erofs-parser.exe`. The tool runs `fsck.erofs --extract=<output_dir> <image.img>`; when you pick an IMG, the output folder defaults to a sibling named after the image stem plus `_output` (`system.img` → `system_output`). Development notes for that tool are in [tools/erofs_parser/README.md](tools/erofs_parser/README.md).

## Known limitations

- At the knowledge base's minimum window size (1240×760) the reading column gives about 28.8 CJK glyphs per line, below the comfortable band. Collapsing a side column is planned, not implemented.
- The review gate pairs a locked chunk with an incoming edit by that chunk's stored ordinal when the text was rewritten. A rewrite that also moves the chunk can pair the wrong rows.
- UI verification screenshots taken on a headless setup render Chinese as boxes: the offscreen Qt platform in that environment has no CJK font.
- The date extractor reads `CHG-2026-0417` as `2026-04`, because a change number can contain a `YYYY-MM` substring. The path extractor stops at a backtick and does not recognise `%VAR%` prefixes. Both are pinned by tests in `tests/test_knowledge_base_samples.py` and documented in [samples/README.md](samples/README.md) rather than left as surprises.
- The knowledge tree's topic values come from the keyword extractor, which scores **consecutive CJK runs as overlapping bigrams** because the runtime has no segmenter. A term like 增量同步 therefore appears as 增量 and 同步 rather than as one node. Documented rather than hidden: merging adjacent bigrams in the display was rejected because it also merges unrelated pairs (数据 + 据库).
- **The review-gate's remaining Qt work is still outstanding.** `lock_at`, `list_locks`'s `details` and the per-proposal `diff` are implemented, tested, and reachable (the lock button takes the reading pane's selection; the lock label's tooltip lists what has been reviewed), but two things are not wired: inline lock markers drawn next to each reviewed paragraph, and pre-ticking rows in the 变更提案 dialog from the `diff`.

## Licensing

The effect-tools application code is MIT licensed (see [LICENSE](LICENSE)) and can be used commercially.

The bundled EROFS extraction runtime is third-party open source: `fsck.erofs.exe` from `erofs-utils-cygwin` (GPL-2.0 family) and `cygwin1.dll` with the related Cygwin runtime DLLs (GPL/LGPL/Cygwin runtime terms). Commercial use and paid distribution are allowed by these licenses, but redistribution must keep the notices and license texts and satisfy the GPL/LGPL source and redistribution obligations. The knowledge base's Python dependencies are all commercially usable (Apache-2.0, MIT, BSD, MPL-2.0 file-level copyleft for `certifi` and `tqdm`).

The embedding model `BAAI/bge-small-zh-v1.5` is MIT licensed; its model card is kept at [licenses/bge-small-zh-v1.5-MODEL-CARD.md](licenses/bge-small-zh-v1.5-MODEL-CARD.md). Only models whose license permits commercial use are selectable.

Everything is itemised in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md), with the license texts collected in [licenses/](licenses/).
