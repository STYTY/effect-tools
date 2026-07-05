# EROFS Parser

Standalone PySide6 helper for extracting EROFS IMG files with `fsck.erofs`.

Put these runtime binaries next to `erofs-parser.exe`, or in this folder's `bin` directory while developing:

- `fsck.erofs.exe` or `fsck.erofs`
- `cygwin.dll` or `cygwin1.dll`

The tool runs:

```powershell
fsck.erofs --extract=<output_dir> <image.img>
```
