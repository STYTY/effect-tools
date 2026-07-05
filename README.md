# effect-tools

A PySide6 desktop toolbox inspired by the compact Chinese utility-suite style: category navigation on the left, tool cards in the main area, and a clear status strip for quick operations.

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

The executable is written to `dist/effect-tools.exe`.

## Current scope

This is an initial scaffold. The app includes placeholder tool cards for system, storage, network, effects, and settings workflows so real tools can be wired in later.
