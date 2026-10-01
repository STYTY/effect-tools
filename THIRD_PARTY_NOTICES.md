# Third-Party Notices

This application bundles third-party open source runtime files for the EROFS parser tool. Commercial use is allowed by these licenses, but redistribution is subject to the license obligations below. Keep this notice and the license texts with redistributed copies.

## erofs-utils / fsck.erofs

- Component: `fsck.erofs.exe`
- Upstream project: erofs-utils
- Source project used for Windows/Cygwin binary: https://github.com/affggh/erofs-utils-cygwin
- Release used: https://github.com/affggh/erofs-utils-cygwin/releases/tag/1.4-dirty
- Bundled asset: `erofs-utils_affggh_cygwin64_withlzma_dynamic.zip`
- License: GPL-2.0 family, as provided in `licenses/erofs-utils-cygwin-COPYING.txt`

GPL licenses allow commercial use and distribution, but when redistributing GPL binaries you must provide the license text and the corresponding source code or a valid written/source offer as required by the GPL.

## Cygwin runtime libraries

- Components: `cygwin1.dll`, `cygc++-1.dll`, `cygc++abi-1.dll`, `cyggcc_s-seh-1.dll`, `cygpcre-1.dll`, `cygunwind-1.dll`
- Upstream project: Cygwin
- Runtime licensing information: https://cygwin.com/licensing.html
- License text included: `licenses/cygwin-COPYING.LIB.txt`

Cygwin runtime libraries are open source and can be used commercially, but redistribution must comply with the applicable GPL/LGPL/Cygwin licensing terms.

## Knowledge Base tool: Python dependencies

Every dependency below permits commercial use. License texts are collected in `licenses/` next to each package name.

| Component | Version | License | Notes |
| --- | --- | --- | --- |
| fastembed | 0.8.1 | Apache-2.0 | local ONNX embedding runtime |
| onnxruntime | 1.30.0 | MIT | executes the model in-process |
| sqlite-vec | 0.1.9 | MIT OR Apache-2.0 | vector search inside SQLite |
| numpy | 2.5.3 | BSD-3-Clause (and 0BSD/MIT/Zlib/CC0-1.0 components) | |
| tokenizers | 0.23.2 | Apache-2.0 | |
| huggingface_hub | 1.33.0 | Apache-2.0 | only used to fetch the model |
| hf-xet | 1.6.0 | Apache-2.0 | |
| markdown-it-py | 4.2.0 | MIT | Markdown parsing |
| PyYAML | 6.0.3 | MIT | front matter parsing |
| loguru | 0.7.3 | MIT | |
| pillow | 12.3.0 | MIT-CMU | |
| protobuf | 7.36.2 | BSD-3-Clause | |
| flatbuffers | 25.12.19 | Apache-2.0 | |
| requests / urllib3 / certifi / charset-normalizer / idna | 2.34.2 / 2.8.0 / 2026.7.22 / 3.5.1 / 3.20 | Apache-2.0 / MIT / MPL-2.0 / MIT / BSD-3-Clause | certifi is MPL-2.0: file-level copyleft only |
| httpx / httpcore / h11 / anyio | 0.28.1 / 1.0.9 / 0.16.0 / 4.15.1 | BSD-3-Clause / BSD-3-Clause / MIT / MIT | |
| click | 8.5.0 | BSD-3-Clause | |
| tqdm | 4.70.1 | MPL-2.0 AND MIT | |
| mmh3 | 5.3.0 | MIT | |
| py-rust-stemmers | 0.1.8 | MIT | |
| fsspec | 2026.9.0 | BSD-3-Clause | |
| filelock | 4.0.6 | MIT | |
| win32-setctime | 1.2.0 | MIT | |
| typing_extensions | 4.16.0 | PSF-2.0 | |
| mdurl | 0.1.2 | MIT | |

Obligations that follow from these licenses: keep this file and the corresponding
`licenses/*` texts with any redistribution (Apache-2.0 and MIT), and keep the notices for
the MPL-2.0 components (`certifi`, `tqdm`) which stay file-level copyleft.

## Knowledge Base tool: embedding model (downloaded on demand)

The model is **not** bundled in the installer. It is downloaded once, on first use, into the
user's model directory, and all inference then happens locally.

| Model | License | Size | Notes |
| --- | --- | --- | --- |
| `BAAI/bge-small-zh-v1.5` (distributed as the ONNX repack `Qdrant/bge-small-zh-v1.5`) | MIT | ~90 MB | default model, strongest Chinese option |
| `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` | Apache-2.0 | ~220 MB | selectable alternative |
| `minishlab/potion-multilingual-128M` | MIT | ~510 MB | selectable alternative, fastest CPU option |

License texts and the model card are kept in `licenses/bge-small-zh-v1.5-MODEL-CARD.md`.

**Models that must not be added:** `jinaai/jina-embeddings-v3` is CC-BY-NC-4.0 and therefore
forbidden for commercial use. Only add models whose license permits commercial use.

## Application framework notes

- **PySide6** (Qt for Python) is dual/tri-licensed LGPL-3.0 / GPL-2.0 / GPL-3.0, with a
  commercial license available from Qt. Commercial distribution is permitted under the LGPL
  option provided the LGPL obligations are met: keep the license notices, ship the Qt
  libraries as separate dynamically linked components (this build does), and allow the user
  to replace them. License texts: `licenses/PySide6-LicenseRef-Qt-Commercial.txt` and the
  other `licenses/PySide6-*` / `licenses/shiboken6-*` files.
- **PyInstaller** is GPL-2.0 **with the Bootloader Exception**, which explicitly permits
  distributing bundled applications under any license, including commercial ones. See
  `licenses/pyinstaller-COPYING.txt`.

## effect-tools application code

The effect-tools application code added in this repository is licensed under the MIT License. See `LICENSE`.
