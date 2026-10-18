# EROFS Parser

Standalone PySide6 helper for extracting EROFS IMG files with `fsck.erofs`.

Drag one or more `.img`/`.erofs` files (or a folder containing them) onto the window to start
parsing; multiple images are queued and parsed one at a time, with `1/3`-style progress and a
summary that names any failures.

Put these runtime binaries next to `erofs-parser.exe`, or in this folder's `bin` directory while developing:

- `fsck.erofs.exe` or `fsck.erofs`
- `cygwin.dll` or `cygwin1.dll`

The tool runs:

```powershell
fsck.erofs --extract=<output_dir> <image.img>
```
