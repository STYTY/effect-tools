"""导入外部工具的“无界面”核心。

启动器只知道 ``catalog.TOOLS`` 里的内置工具。这个模块负责另一半：把一个 ``.exe``、一个
``.zip`` 压缩包或一个文件夹变成磁盘上的一个工具目录，并让启动器在没有改源码的情况下发现它。：

    <data>/tools/<name>/tool.json     清单（见 ToolManifest）
    <data>/tools/<name>/<entry>       入口文件（.exe 或 __main__.py）

``<data>`` 由 :func:`default_data_dir` 决定：默认是 ``%LOCALAPPDATA%\\effect-tools``（与知识库
数据库、模型缓存同一处），可用环境变量 ``EFFECT_TOOLS_DATA`` 覆盖。安装版还会扫描安装目录下
的 ``tools``，因此随安装包分发的导入工具（构建脚本 ``-ExtraTools`` 打进去的那些）同样会被
发现——两处布局完全一致，启动器不区分来源。

这个模块刻意不导入 Qt：检测、解包、清单读写和目录合并都可以在普通单元测试里验证。界面部分
在 ``effect_tools.import_dialog``。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import uuid
import zipfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath

from effect_tools.catalog import IMPORTED_CATEGORY, ToolItem

#: 每个导入工具目录里的清单文件名。
MANIFEST_NAME = "tool.json"
#: 入口文件的两种类型：Windows 可执行文件 / 由 Python 解释器启动的 ``__main__.py``。
KIND_EXE = "exe"
KIND_PYTHON = "python"
KINDS = (KIND_EXE, KIND_PYTHON)
#: 打包版没有内置 Python 时，可以用这个环境变量指定解释器。
PYTHON_ENV = "EFFECT_TOOLS_PYTHON"
#: 覆盖 ``<data>`` 目录的环境变量（测试与便携场景用）。
DATA_ENV = "EFFECT_TOOLS_DATA"

#: 数据目录/安装目录里的工具都放在这个子目录下。
TOOLS_SUBDIR = "tools"
#: 导入时先写进这个前缀的临时目录，成功后再整体改名，避免半个工具被发现。
STAGING_PREFIX = ".import-"

#: Windows 不允许的文件名（不含扩展名时）会被加上后缀，而不是让 os 抛出看不懂的错误。
_WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_INVALID_NAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


class ToolkitError(Exception):
    """本模块所有可预期错误的基类；界面直接把 ``str(exc)`` 显示给用户。"""


class DetectionError(ToolkitError):
    """来源无法识别或找不到入口；``searched`` 列出实际查找过的位置。"""

    def __init__(self, message: str, searched: Sequence[str] = ()) -> None:
        super().__init__(message)
        self.searched: tuple[str, ...] = tuple(searched)


class AmbiguousEntryError(DetectionError):
    """入口不唯一。**不猜**：把候选交给界面让用户选。"""

    def __init__(self, candidates: Sequence["Candidate"]) -> None:
        self.candidates: tuple[Candidate, ...] = tuple(candidates)
        names = "、".join(candidate.entry for candidate in self.candidates)
        super().__init__(f"发现多个候选入口（{names}），请先选择其中一个。")
        self.searched = tuple(candidate.entry for candidate in self.candidates)


class ToolImportError(ToolkitError):
    """导入失败（重名、解包失败、路径越界等）。"""


class ManifestError(ToolkitError):
    """``tool.json`` 缺失字段、类型不对或路径不合法。"""


@dataclass(frozen=True)
class Candidate:
    """一个可能的入口，``entry`` 相对于工具目录。"""

    entry: str
    kind: str = KIND_EXE


@dataclass(frozen=True)
class Detection:
    """一次来源检测的结果。

    ``candidates`` 可能为空吗？不会：找不到入口时 :func:`detect_source` 会抛
    :class:`DetectionError`，因为“没有入口”是一个必须明确拒绝的结果，而不是一个空清单。
    """

    source: Path
    source_kind: str  # "exe" | "zip" | "folder"
    candidates: tuple[Candidate, ...]
    searched: tuple[str, ...] = ()
    #: 压缩包里唯一的顶层目录名（不含斜杠），没有则为 None。
    top_level: str | None = None
    #: 给界面看的补充说明（例如“压缩包只有一个顶层目录，已作为根目录”）。
    note: str = ""


@dataclass(frozen=True)
class ToolManifest:
    """``tool.json`` 的内容。

    ``entry`` 与 ``workdir`` 都相对于工具目录保存，而不是绝对路径：这样整个工具目录可以原样
    复制进安装包，重启或在别的机器上安装后仍然有效。``sha256`` 是入口文件本身的摘要。
    """

    name: str
    entry: str
    workdir: str
    kind: str
    icon: str | None
    args: tuple[str, ...]
    sha256: str
    imported_at: str
    source: str

    # ------------------------------------------------------------------ serialisation
    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "entry": self.entry,
            "workdir": self.workdir,
            "kind": self.kind,
            "icon": self.icon,
            "args": list(self.args),
            "sha256": self.sha256,
            "imported_at": self.imported_at,
            "source": self.source,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2) + "\n"

    def write(self, destination: Path) -> None:
        destination.write_text(self.to_json(), encoding="utf-8")

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> "ToolManifest":
        if not isinstance(data, Mapping):
            raise ManifestError("tool.json 的顶层必须是一个 JSON 对象。")

        def text(key: str, *, required: bool = True) -> str | None:
            value = data.get(key)
            if value is None:
                if required:
                    raise ManifestError(f"tool.json 缺少字段：{key}")
                return None
            if not isinstance(value, str) or not value.strip():
                raise ManifestError(f"tool.json 的 {key} 必须是非空字符串。")
            return value

        name = text("name")
        entry = normalize_relative(text("entry"), field="entry", allow_dot=False)
        workdir = normalize_relative(text("workdir"), field="workdir", allow_dot=True)
        kind = text("kind")
        if kind not in KINDS:
            raise ManifestError(f"tool.json 的 kind 必须是 {'/'.join(KINDS)}，实际是 {kind!r}。")

        icon = data.get("icon")
        if icon is not None and not isinstance(icon, str):
            raise ManifestError("tool.json 的 icon 必须是字符串或 null。")

        raw_args = data.get("args", [])
        if not isinstance(raw_args, list) or any(not isinstance(item, str) for item in raw_args):
            raise ManifestError("tool.json 的 args 必须是字符串数组。")

        sha256 = text("sha256")
        if not re.fullmatch(r"[0-9a-fA-F]{64}", sha256):
            raise ManifestError("tool.json 的 sha256 必须是 64 位十六进制摘要。")

        imported_at = text("imported_at")
        source = text("source")
        return cls(
            name=name,
            entry=entry,
            workdir=workdir,
            kind=kind,
            icon=icon,
            args=tuple(raw_args),
            sha256=sha256.lower(),
            imported_at=imported_at,
            source=source,
        )

    @classmethod
    def from_json(cls, payload: str) -> "ToolManifest":
        try:
            data = json.loads(payload)
        except json.JSONDecodeError as exc:
            raise ManifestError(f"tool.json 不是合法的 JSON：{exc}") from exc
        return cls.from_dict(data)

    @classmethod
    def load(cls, path: Path) -> "ToolManifest":
        try:
            payload = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ManifestError(f"无法读取 {path}：{exc}") from exc
        return cls.from_json(payload)


@dataclass(frozen=True)
class ToolRoot:
    """一个要被扫描的 ``tools`` 目录及其来源。

    ``origin`` 只影响能否从界面移除：``"payload"``（安装目录，随安装包分发）不可移除，
    ``"local"``（``<data>/tools``，用户自己导入的）可以移除。
    """

    path: Path
    origin: str = "local"


@dataclass(frozen=True)
class ImportedTool:
    """磁盘上的一个导入工具。

    ``manifest is None`` 或 ``problem`` 非空表示清单/入口有问题。启动器仍然会把这样的目录
    展示成一张“不可用”的卡片，而不是在读清单时崩溃。
    """

    name: str
    tool_dir: Path
    manifest: ToolManifest | None = None
    problem: str | None = None
    origin: str = "local"

    @property
    def entry_path(self) -> Path:
        if self.manifest is None:
            return self.tool_dir
        return self.tool_dir.joinpath(*PurePosixPath(self.manifest.entry).parts)

    @property
    def workdir_path(self) -> Path:
        if self.manifest is None:
            return self.tool_dir
        return self.tool_dir.joinpath(*PurePosixPath(self.manifest.workdir).parts)

    @property
    def removable(self) -> bool:
        return self.origin == "local"


# --------------------------------------------------------------------------- small helpers
def sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    """流式计算文件的 SHA-256（大文件不会一次性读进内存）。"""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def normalize_relative(value: str, *, field: str, allow_dot: bool) -> str:
    """把清单里的相对路径统一成 ``a/b`` 形式，并拒绝绝对路径与 ``..``。"""
    if not isinstance(value, str) or not value.strip():
        raise ManifestError(f"tool.json 的 {field} 必须是非空字符串。")
    pure = PureWindowsPath(value)
    if pure.is_absolute() or pure.drive:
        raise ManifestError(f"tool.json 的 {field} 必须是相对路径：{value!r}")
    parts = [part for part in pure.parts if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise ManifestError(f"tool.json 的 {field} 不能包含 '..'：{value!r}")
    if not parts:
        if allow_dot:
            return "."
        raise ManifestError(f"tool.json 的 {field} 不能指向目录本身。")
    return PurePosixPath(*parts).as_posix()


def default_data_dir() -> Path:
    """``<data>``：默认 ``%LOCALAPPDATA%\\effect-tools``，可用环境变量覆盖。"""
    override = os.environ.get(DATA_ENV)
    if override:
        return Path(override).expanduser()
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data) / "effect-tools"
    return Path.home() / ".effect-tools"


def default_payload_dir() -> Path:
    """安装/便携目录：打包版是可执行文件所在目录，开发时是 ``release/effect-tools``。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2] / "release" / "effect-tools"


def default_tool_roots(
    data_dir: Path | None = None, payload_dir: Path | None = None
) -> tuple[ToolRoot, ...]:
    """启动器要扫描的目录，顺序即优先级。

    先安装目录（随包分发的工具），再 ``<data>/tools``（用户自己导入的）。同名工具以先扫描到
    的为准，因此重装后用安装包里的版本，而不是可能残留的旧副本。
    """
    payload = Path(payload_dir) if payload_dir is not None else default_payload_dir()
    data = Path(data_dir) if data_dir is not None else default_data_dir()
    payload_tools = payload / TOOLS_SUBDIR
    data_tools = data / TOOLS_SUBDIR
    if payload_tools.resolve() == data_tools.resolve():
        return (ToolRoot(data_tools, "local"),)
    return (ToolRoot(payload_tools, "payload"), ToolRoot(data_tools, "local"))


# ------------------------------------------------------------------------------- detection
def detect_source(source: str | Path) -> Detection:
    """识别来源的入口。歧义时返回全部候选；找不到时抛 :class:`DetectionError`。

    规则（与 README 中写的一致）：

    * ``.exe``：可执行文件本身就是入口；
    * ``.zip``：压缩包内如果只有一个顶层目录，就以它为根，然后在**根**下找 ``*.exe``；
    * 文件夹：在**根**下找 ``*.exe``，没有则找 ``__main__.py``；
    * 多于一个候选：不猜，返回候选；
    * 什么也没有：拒绝，并在消息里列出查找过的位置。
    """
    path = Path(source).expanduser()
    try:
        path = path.resolve()
    except OSError:
        pass
    if not path.exists():
        raise DetectionError(f"路径不存在：{path}", (str(path),))

    suffix = path.suffix.lower()
    if path.is_file():
        if suffix == ".exe":
            candidate = Candidate(path.name, KIND_EXE)
            return Detection(
                source=path,
                source_kind="exe",
                candidates=(candidate,),
                searched=(str(path),),
                note="可执行文件本身就是入口，工作目录为它所在的文件夹。",
            )
        if suffix == ".zip":
            return _detect_zip(path)
        raise DetectionError(
            f"只支持 .exe、.zip 压缩包或文件夹，收到的是：{path}", (str(path),)
        )
    if path.is_dir():
        return _detect_folder(path)
    raise DetectionError(f"不支持的来源：{path}", (str(path),))


def _detect_folder(root: Path) -> Detection:
    searched = (str(root / "*.exe"), str(root / "__main__.py"))
    exes = sorted(
        entry.name
        for entry in root.iterdir()
        if entry.is_file() and entry.suffix.lower() == ".exe"
    )
    if exes:
        candidates = tuple(Candidate(name, KIND_EXE) for name in exes)
        return Detection(source=root, source_kind="folder", candidates=candidates, searched=searched)
    main_py = root / "__main__.py"
    if main_py.is_file():
        return Detection(
            source=root,
            source_kind="folder",
            candidates=(Candidate(main_py.name, KIND_PYTHON),),
            searched=searched,
        )
    raise DetectionError(_nothing_found_message(root, searched), searched)


def _detect_zip(archive: Path) -> Detection:
    try:
        with zipfile.ZipFile(archive) as bundle:
            names = [info.filename.replace("\\", "/") for info in bundle.infolist()]
    except (zipfile.BadZipFile, OSError) as exc:
        raise DetectionError(f"无法读取 zip 压缩包 {archive}：{exc}", (str(archive),)) from exc

    prefix = _single_top_level_prefix(names)
    root_label = f"{archive}（顶层目录 {prefix.rstrip('/')}）" if prefix else f"{archive}（压缩包根目录）"
    searched = (f"{root_label}/*.exe", f"{root_label}/__main__.py")

    exes: list[str] = []
    has_main = False
    for raw in names:
        name = raw.replace("\\", "/")
        if not name or name.endswith("/"):
            continue
        if prefix:
            if not name.startswith(prefix):
                continue
            relative = name[len(prefix) :]
        else:
            relative = name
        if not relative or "/" in relative:
            continue
        if relative.lower().endswith(".exe"):
            exes.append(relative)
        elif relative == "__main__.py":
            has_main = True

    note = ""
    if prefix:
        note = f"压缩包只有一个顶层目录「{prefix.rstrip('/')}」，已把它作为工具根目录。"
    if exes:
        candidates = tuple(Candidate(name, KIND_EXE) for name in sorted(set(exes)))
        return Detection(
            source=archive,
            source_kind="zip",
            candidates=candidates,
            searched=searched,
            top_level=prefix.rstrip("/") if prefix else None,
            note=note,
        )
    if has_main:
        return Detection(
            source=archive,
            source_kind="zip",
            candidates=(Candidate("__main__.py", KIND_PYTHON),),
            searched=searched,
            top_level=prefix.rstrip("/") if prefix else None,
            note=note,
        )
    raise DetectionError(_nothing_found_message(archive, searched), searched)


def _single_top_level_prefix(names: Sequence[str]) -> str | None:
    """如果所有条目都在同一个顶层目录下，返回 ``"<dir>/"``，否则返回 ``None``。

    压缩包里只要有任何一个文件直接在根上（哪怕只有 ``readme.txt``），就不算“只有一个顶层
    目录”——这条规则刻意保守：错误的根目录会把入口找错位置。
    """
    top_levels: set[str] = set()
    for raw in names:
        name = raw.replace("\\", "/")
        stripped = name.strip("/")
        if not stripped:
            continue
        parts = stripped.split("/")
        if len(parts) == 1 and not name.endswith("/"):
            return None  # 根上直接有文件
        top_levels.add(parts[0])
    if len(top_levels) == 1:
        return f"{next(iter(top_levels))}/"
    return None


def _nothing_found_message(source: Path, searched: Sequence[str]) -> str:
    locations = "、".join(str(item) for item in searched)
    return f"在 {source} 中没有找到入口文件。已查找：{locations}"


# --------------------------------------------------------------------------------- import
def _safe_name(raw: str) -> str:
    cleaned = _INVALID_NAME_CHARS.sub("_", raw).strip(" .")
    if not cleaned or cleaned in {".", ".."}:
        cleaned = "tool"
    if cleaned.upper().split(".")[0] in _WINDOWS_RESERVED_NAMES:
        cleaned = f"{cleaned}_tool"
    return cleaned[:80]


def derive_tool_name(detection: Detection) -> str:
    """``.exe``/``.zip`` 去掉扩展名，文件夹用目录名，然后清洗成 Windows 合法目录名。"""
    source = detection.source
    raw = source.stem if detection.source_kind in {"exe", "zip"} else source.name
    return _safe_name(raw)


def import_tool(
    source: str | Path,
    tools_dir: str | Path,
    *,
    entry: str | None = None,
    name: str | None = None,
    reserved_names: Iterable[str] = (),
    now: datetime | None = None,
) -> ImportedTool:
    """把来源复制/解包到 ``tools_dir/<name>/`` 并写入 ``tool.json``。

    ``entry`` 只在检测到多个候选时使用（就是用户从列表里选的那个）。不传又存在多个候选时抛
    :class:`AmbiguousEntryError`，绝不替用户挑一个。
    """
    tools_dir = Path(tools_dir)
    detection = detect_source(source)
    candidate = _select_candidate(detection, entry)

    destination_name = _safe_name(name if name is not None else derive_tool_name(detection))
    reserved = {item.casefold() for item in reserved_names}
    destination = tools_dir / destination_name
    if destination_name.casefold() in reserved or destination.exists():
        raise ToolImportError(f"已经存在名为「{destination_name}」的工具，请换一个名字或先移除它。")

    tools_dir.mkdir(parents=True, exist_ok=True)
    staging = tools_dir / f"{STAGING_PREFIX}{uuid.uuid4().hex}"
    try:
        staging.mkdir()
        if detection.source_kind == "exe":
            shutil.copy2(detection.source, staging / detection.source.name)
        elif detection.source_kind == "folder":
            shutil.copytree(detection.source, staging, dirs_exist_ok=True)
        elif detection.source_kind == "zip":
            _extract_zip(detection.source, staging, detection.top_level)
        else:  # pragma: no cover - detect_source 不会产生别的值
            raise ToolImportError(f"不支持的来源类型：{detection.source_kind}")

        staged_entry = staging.joinpath(*PurePosixPath(candidate.entry).parts)
        if not staged_entry.is_file():
            raise ToolImportError(f"解包后没有找到入口文件：{candidate.entry}")

        timestamp = (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")
        manifest = ToolManifest(
            name=destination_name,
            entry=candidate.entry,
            workdir=".",
            kind=candidate.kind,
            icon=None,
            args=(),
            sha256=sha256_file(staged_entry),
            imported_at=timestamp,
            source=str(detection.source),
        )
        manifest.write(staging / MANIFEST_NAME)
        os.replace(staging, destination)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return ImportedTool(
        name=destination_name,
        tool_dir=destination,
        manifest=manifest,
        origin="local",
    )


def _select_candidate(detection: Detection, entry: str | None) -> Candidate:
    if entry is None:
        if len(detection.candidates) == 1:
            return detection.candidates[0]
        raise AmbiguousEntryError(detection.candidates)
    for candidate in detection.candidates:
        if candidate.entry.casefold() == entry.casefold():
            return candidate
    available = "、".join(item.entry for item in detection.candidates)
    raise ToolImportError(f"入口「{entry}」不在候选列表里。可选：{available}")


def _extract_zip(archive: Path, destination: Path, top_level: str | None) -> None:
    prefix = f"{top_level}/" if top_level else ""
    try:
        with zipfile.ZipFile(archive) as bundle:
            for info in bundle.infolist():
                name = info.filename.replace("\\", "/")
                if not name or name.endswith("/"):
                    continue
                if prefix:
                    if not name.startswith(prefix):
                        continue
                    relative = name[len(prefix) :]
                else:
                    relative = name
                target = _safe_destination(destination, relative)
                target.parent.mkdir(parents=True, exist_ok=True)
                with bundle.open(info) as source_handle, open(target, "wb") as target_handle:
                    shutil.copyfileobj(source_handle, target_handle)
    except (zipfile.BadZipFile, OSError) as exc:
        raise ToolImportError(f"解包 {archive} 失败：{exc}") from exc


def _safe_destination(destination: Path, relative: str) -> Path:
    pure = PurePosixPath(relative)
    parts = [part for part in pure.parts if part not in ("", ".")]
    if pure.is_absolute() or not parts or any(part == ".." for part in parts):
        raise ToolImportError(f"压缩包中包含非法路径：{relative}")
    return destination.joinpath(*parts)


# ------------------------------------------------------------------------------ discovery
def discover_imported_tools(roots: Iterable[ToolRoot]) -> tuple[ImportedTool, ...]:
    """读取所有 ``<root>/<name>/tool.json``。

    没有 ``tool.json`` 的目录（例如本仓库源码里的 ``tools/erofs_parser``）直接跳过；有清单但
    清单损坏、或入口文件缺失的目录会作为一个带 ``problem`` 的 :class:`ImportedTool` 返回，
    由界面显示“不可用”，而不是抛异常让启动器起不来。
    """
    found: list[ImportedTool] = []
    seen: set[str] = set()
    for root in roots:
        root_path = Path(root.path)
        if not root_path.is_dir():
            continue
        children = sorted(root_path.iterdir(), key=lambda item: item.name.casefold())
        for child in children:
            if not child.is_dir() or child.name.startswith("."):
                continue
            manifest_path = child / MANIFEST_NAME
            if not manifest_path.is_file():
                continue
            manifest: ToolManifest | None
            problem: str | None
            try:
                manifest = ToolManifest.load(manifest_path)
            except (ManifestError, OSError, UnicodeDecodeError) as exc:
                manifest = None
                problem = f"tool.json 无效：{exc}"
            else:
                problem = _entry_problem(child, manifest)
            key = (manifest.name if manifest is not None else child.name).casefold()
            if key in seen:
                continue
            seen.add(key)
            found.append(
                ImportedTool(
                    name=manifest.name if manifest is not None else child.name,
                    tool_dir=child,
                    manifest=manifest,
                    problem=problem,
                    origin=root.origin,
                )
            )
    return tuple(found)


def _entry_problem(tool_dir: Path, manifest: ToolManifest) -> str | None:
    target = tool_dir.joinpath(*PurePosixPath(manifest.entry).parts)
    try:
        resolved = target.resolve()
        root = tool_dir.resolve()
    except OSError:
        resolved, root = target, tool_dir
    if resolved != root and root not in resolved.parents:
        return f"入口路径越界：{manifest.entry}"
    if not resolved.is_file():
        return f"入口文件缺失：{target}"
    return None


def read_manifest(tool_dir: str | Path) -> ToolManifest:
    """读取单个工具目录的清单（测试与排查用）。"""
    return ToolManifest.load(Path(tool_dir) / MANIFEST_NAME)


def remove_tool(tool_dir: str | Path, tools_dir: str | Path) -> None:
    """删除一个**本地导入**的工具目录。

    只允许删除 ``tools_dir`` 的直接子目录，并且目录名必须与清单里的 ``name`` 一致，避免把一个
    指错路径的调用变成删除任意目录。随安装包分发的工具不在这个目录下，因此删不到。
    """
    target = Path(tool_dir).resolve()
    root = Path(tools_dir).resolve()
    if target.parent != root:
        raise ToolImportError(f"只能移除 {root} 下的导入工具：{target}")
    manifest = read_manifest(target)
    if manifest.name.casefold() != target.name.casefold():
        raise ToolImportError(
            f"目录名与清单不一致（目录 {target.name}，清单 {manifest.name}），拒绝删除。"
        )
    shutil.rmtree(target)


# -------------------------------------------------------------------------------- catalogue
def merge_tools(
    builtin: Iterable[ToolItem], imported: Iterable[ImportedTool]
) -> tuple[ToolItem, ...]:
    """把内置工具与磁盘上的导入工具合成启动器使用的列表。

    同名时内置工具优先，其次按 ``roots`` 的顺序；导入工具归入「导入工具」分类。带 ``problem``
    的工具仍然出现在列表里，但状态写成「不可用：…」，启动前会被拦下。
    """
    merged = list(builtin)
    names = {tool.name.casefold() for tool in merged}
    for tool in imported:
        if tool.name.casefold() in names:
            continue
        names.add(tool.name.casefold())
        if tool.manifest is None or tool.problem:
            reason = tool.problem or "tool.json 无效"
            merged.append(
                ToolItem(
                    name=tool.name,
                    description=f"导入的工具无法使用：{reason}",
                    category=IMPORTED_CATEGORY,
                    executable="",
                    status=f"不可用：{reason}",
                    imported=True,
                    tool_dir=str(tool.tool_dir),
                    removable=tool.removable,
                )
            )
            continue
        merged.append(
            ToolItem(
                name=tool.name,
                description=f"导入的 {tool.manifest.kind} 工具 · 来源：{tool.manifest.source}",
                category=IMPORTED_CATEGORY,
                executable=str(tool.entry_path),
                status="已导入",
                kind=tool.manifest.kind,
                workdir=str(tool.workdir_path),
                args=tool.manifest.args,
                sha256=tool.manifest.sha256,
                imported=True,
                tool_dir=str(tool.tool_dir),
                removable=tool.removable,
            )
        )
    return tuple(merged)


# ---------------------------------------------------------------------------------- launch
def python_interpreter(app_dir: Path | None = None) -> Path:
    """返回运行 ``__main__.py`` 工具的解释器。

    开发环境直接用当前解释器。打包版（PyInstaller onedir）默认不带 ``python.exe``，因此按顺序
    找：环境变量 ``EFFECT_TOOLS_PYTHON``、程序目录下的 ``python.exe``、``runtime\\python.exe``。
    都找不到时给出明确错误，而不是拿 ``effect-tools.exe`` 去执行脚本、结果又启动一个启动器。
    """
    override = os.environ.get(PYTHON_ENV)
    if override:
        candidate = Path(override).expanduser()
        if candidate.is_file():
            return candidate
        raise ToolkitError(f"{PYTHON_ENV} 指向的解释器不存在：{candidate}")
    if not getattr(sys, "frozen", False):
        return Path(sys.executable)
    base = Path(app_dir) if app_dir is not None else Path(sys.executable).resolve().parent
    for relative in ("python.exe", "runtime/python.exe", "python/python.exe", "_internal/python.exe"):
        candidate = base.joinpath(*PurePosixPath(relative).parts)
        if candidate.is_file():
            return candidate
    raise ToolkitError(
        "打包版没有内置 Python 解释器，无法启动 .py 工具。"
        f"请把 python.exe 放到程序目录下的 runtime\\ 里，或设置环境变量 {PYTHON_ENV}。"
    )


def launch_command(
    entry: Path,
    kind: str,
    args: Sequence[str] = (),
    *,
    app_dir: Path | None = None,
) -> list[str]:
    """构造启动命令。``exe`` 直接执行；``python`` 用解释器执行入口脚本。"""
    if kind == KIND_EXE:
        return [str(entry), *args]
    if kind == KIND_PYTHON:
        return [str(python_interpreter(app_dir)), str(entry), *args]
    raise ToolkitError(f"未知的工具类型：{kind!r}")
