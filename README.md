# effect-tools

A PySide6 desktop toolbox inspired by the compact Chinese utility-suite style: tool cards in the main area, a right-side category menu, and standalone sub-tools for heavier workflows.

## Quick start

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e .
effect-tools
```

Or run directly:

```powershell
python -m effect_tools
```

## Validate and build

Install the pinned Python dependencies:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
pip install -e .
```

Run validation:

```powershell
python scripts/validate.py
```

Build the Windows executable. This script always runs validation before PyInstaller:

```powershell
python scripts/build_exe.py
```

The build script always runs validation first. If validation fails, PyInstaller
will not run.

The build assembles a runnable folder at `release/effect-tools`.

```text
release/effect-tools/
  effect-tools.exe
  tools/
    erofs_parser/
      erofs-parser.exe
      bin/
        fsck.erofs.exe
        mkfs.erofs.exe
        cygwin1.dll
        *.dll
    reminder/
      reminder-tool.exe
```

The main executable is also written to `dist/effect-tools.exe`.
The EROFS parser executable is also written to `tools/erofs_parser/dist/erofs-parser.exe`.

To build the Windows installer after assembling the release folder, install
NSIS and run:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\build_installer.ps1
```

The installer is written to `installer/output/effect-tools-setup.exe` and adds
Start menu and optional desktop shortcuts plus a standard Windows uninstaller.

## Continuous integration and releases

Pull requests targeting `main`, pushes to `main`, and manual runs start the
`Main Branch CI` workflow on Windows. It installs the pinned dependencies and
downloads the fixed EROFS runtime version documented below, then runs
`python scripts/validate.py`.

After `Main Branch CI` succeeds for a commit pushed to `main`, the separate
`Build and Release` workflow checks out that exact validated commit, builds the
Windows release and NSIS installer, and publishes the installer with its
SHA-256 checksum as a GitHub Release. The release workflow can also be started
manually when needed.

For the EROFS parser, place `fsck.erofs.exe` or `fsck.erofs` and `cygwin.dll` or `cygwin1.dll` next to `erofs-parser.exe`, or in `tools/erofs_parser/bin` during development. The parser runs `fsck.erofs --extract=<output_dir> <image.img>`.

When an IMG file is selected, the output folder defaults to a sibling folder
named after the image stem with `_output` appended. For example,
`system.img` extracts to `system_output`.

## Dependency freeze

`requirements.txt` is generated from the working build environment and pins the
Python packages used for validation and PyInstaller packaging. Reinstalling from
this file avoids resolving newer dependency versions during future builds.

## Current scope

Current tools:

- File Parsing / EROFS Parser: launches a standalone PySide6 tool for extracting EROFS IMG files through `fsck.erofs`.
- Reminders / Reminder Tool: persists multiple reminders, supports individual
  completion, reopening, and deletion, flashes the tray icon when due, and can
  be exited from either the window or tray menu.
- Knowledge / Knowledge Base: indexes Markdown into a local SQLite database and searches
  it by keyword or meaning. Imports are incremental — unchanged files are skipped
  entirely, an edited file only rewrites the paragraphs that changed, and a renamed file
  is recognised as a move instead of a delete plus insert.

## Knowledge Base

Import `.md` / `.markdown` files or whole folders and search them. Everything runs locally:
the text index is SQLite FTS5 and the embedding model is executed in-process by
onnxruntime, so no document text leaves the machine. Documents are chunked along Markdown
structure (code fences, tables and lists are never split) and every hit reports its file and
line number.

The database defaults to `%LOCALAPPDATA%\effect-tools\knowledge.db` and can be changed from
the toolbar. The embedding model is downloaded once into the model directory (pick it with
the "模型目录…" button); afterwards the tool works fully offline. Only models whose license
permits commercial use are selectable, and their licenses plus those of all dependencies are
listed in `THIRD_PARTY_NOTICES.md`.

A headless interface exists for scripting and bulk imports:

```powershell
$env:PYTHONPATH = "tools\knowledge_base"
python -m knowledge_base.cli import D:\docs
python -m knowledge_base.cli search "增量同步" --mode hybrid
python -m knowledge_base.cli stats
```

Re-importing an unchanged tree performs no database writes at all.

## Licensing and commercial use

The effect-tools application code is MIT licensed and can be used commercially.

The bundled EROFS extraction runtime contains third-party open source
components:

- `fsck.erofs.exe` from `erofs-utils-cygwin`, GPL-2.0 family
- `cygwin1.dll` and related Cygwin runtime DLLs, GPL/LGPL/Cygwin runtime terms

Commercial use and paid distribution are allowed by these licenses, but
redistribution must keep the notices/license texts and satisfy GPL/LGPL source
and redistribution obligations. See `THIRD_PARTY_NOTICES.md` and `licenses/`.
