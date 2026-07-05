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

Install the build dependencies:

```powershell
pip install -e ".[build]" pytest
```

Run validation:

```powershell
python scripts/validate.py
```

Build the Windows executable. This script always runs validation before PyInstaller:

```powershell
python scripts/build_exe.py
```

The main executable is written to `dist/effect-tools.exe`.
The EROFS parser executable is written to `tools/erofs_parser/dist/erofs-parser.exe`.

For the EROFS parser, place `fsck.erofs.exe` or `fsck.erofs` and `cygwin.dll` or `cygwin1.dll` next to `erofs-parser.exe`, or in `tools/erofs_parser/bin` during development. The parser runs `fsck.erofs --extract=<output_dir> <image.img>`.

## Current scope

Current tool:

- File Parsing / EROFS Parser: launches a standalone PySide6 tool for extracting EROFS IMG files through `fsck.erofs`.
