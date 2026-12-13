# EROFS 运行库

把 fsck.erofs.exe 与 Cygwin 运行库（cygwin1.dll 等）放在这个目录。
打包时它们会被复制到安装目录下的 bin\ ；开发时程序也会直接从这里查找。

可用 scripts\fetch_erofs_runtime.ps1 自动下载：
  gh release download 1.4-dirty -R affggh/erofs-utils-cygwin --dir resources\bin --clobber
