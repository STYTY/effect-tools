"""导入工具核心（无 Qt、无模型）。

覆盖需求里逐条列出的行为：三种来源的入口检测、压缩包只有一个顶层目录的规则、多个候选时
返回候选而不是乱猜、空来源的拒绝理由、清单往返、SHA-256、目录合并（含移除）以及坏清单只
报告不崩溃。
"""

from __future__ import annotations

import hashlib
import json
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

from effect_tools.catalog import IMPORTED_CATEGORY, TOOLS
from effect_tools.toolkit import (
    AmbiguousEntryError,
    Candidate,
    DetectionError,
    ManifestError,
    ToolImportError,
    ToolManifest,
    ToolRoot,
    detect_source,
    discover_imported_tools,
    import_tool,
    launch_command,
    merge_tools,
    read_manifest,
    remove_tool,
    sha256_file,
)

_NOW = datetime(2026, 10, 19, 6, 0, 0, tzinfo=timezone.utc)


def _make_zip(path: Path, entries: dict[str, bytes | str]) -> Path:
    with zipfile.ZipFile(path, "w") as bundle:
        for name, payload in entries.items():
            bundle.writestr(name, payload)
    return path


def _discover(tools_dir: Path):
    return discover_imported_tools([ToolRoot(Path(tools_dir), "local")])


def _folder_with_exe(tmp_path: Path, name: str, payload: bytes = b"MZ demo") -> Path:
    folder = tmp_path / name
    folder.mkdir()
    (folder / f"{name}.exe").write_bytes(payload)
    return folder


# ------------------------------------------------------------------------------- detection
def test_exe_source_uses_the_executable_as_entry(tmp_path: Path) -> None:
    source = tmp_path / "hello.exe"
    source.write_bytes(b"MZ demo")

    detection = detect_source(source)

    assert detection.source_kind == "exe"
    assert detection.candidates == (Candidate("hello.exe", "exe"),)

    imported = import_tool(source, tmp_path / "tools", now=_NOW)

    assert imported.name == "hello"
    assert imported.manifest is not None
    assert imported.manifest.entry == "hello.exe"
    assert imported.manifest.workdir == "."
    assert imported.manifest.kind == "exe"
    assert imported.manifest.sha256 == hashlib.sha256(b"MZ demo").hexdigest()
    assert imported.entry_path == imported.tool_dir / "hello.exe"
    assert imported.entry_path.read_bytes() == b"MZ demo"


def test_zip_with_one_top_level_directory_uses_it_as_root(tmp_path: Path) -> None:
    archive = _make_zip(
        tmp_path / "bundle.zip",
        {
            "bundle/run.exe": b"run",
            "bundle/data/sample.txt": "hello",
            "bundle/README.md": "docs",
        },
    )

    detection = detect_source(archive)

    assert detection.source_kind == "zip"
    assert detection.top_level == "bundle"
    assert [candidate.entry for candidate in detection.candidates] == ["run.exe"]

    imported = import_tool(archive, tmp_path / "tools", now=_NOW)

    assert imported.name == "bundle"
    assert imported.manifest is not None
    assert imported.manifest.entry == "run.exe"
    assert imported.entry_path.read_bytes() == b"run"
    assert (imported.tool_dir / "data" / "sample.txt").read_text(encoding="utf-8") == "hello"
    # 顶层目录本身被“提升”为工具根目录，不再多套一层。
    assert not (imported.tool_dir / "bundle").exists()


def test_zip_without_wrapper_directory_extracts_flat(tmp_path: Path) -> None:
    archive = _make_zip(
        tmp_path / "flat.zip",
        {"run.exe": b"run", "lib.dll": b"dll"},
    )

    detection = detect_source(archive)
    assert detection.top_level is None
    assert [candidate.entry for candidate in detection.candidates] == ["run.exe"]

    imported = import_tool(archive, tmp_path / "tools", now=_NOW)
    assert imported.entry_path.read_bytes() == b"run"
    assert (imported.tool_dir / "lib.dll").read_bytes() == b"dll"


def test_folder_with_main_py_is_a_python_tool(tmp_path: Path) -> None:
    folder = tmp_path / "py-tool"
    folder.mkdir()
    (folder / "__main__.py").write_text("print('hi')\n", encoding="utf-8")

    detection = detect_source(folder)

    assert detection.source_kind == "folder"
    assert detection.candidates == (Candidate("__main__.py", "python"),)

    imported = import_tool(folder, tmp_path / "tools", now=_NOW)

    assert imported.name == "py-tool"
    assert imported.manifest is not None
    assert imported.manifest.kind == "python"
    assert imported.manifest.entry == "__main__.py"
    assert imported.entry_path.is_file()


def test_folder_prefers_an_exe_over_main_py(tmp_path: Path) -> None:
    folder = tmp_path / "mixed"
    folder.mkdir()
    (folder / "tool.exe").write_bytes(b"MZ")
    (folder / "__main__.py").write_text("print('hi')\n", encoding="utf-8")

    detection = detect_source(folder)

    assert [candidate.entry for candidate in detection.candidates] == ["tool.exe"]
    assert detection.candidates[0].kind == "exe"


def test_multiple_candidates_are_returned_instead_of_guessed(tmp_path: Path) -> None:
    folder = tmp_path / "two-exes"
    folder.mkdir()
    (folder / "alpha.exe").write_bytes(b"a")
    (folder / "beta.exe").write_bytes(b"b")

    detection = detect_source(folder)
    assert [candidate.entry for candidate in detection.candidates] == ["alpha.exe", "beta.exe"]

    tools_dir = tmp_path / "tools"
    with pytest.raises(AmbiguousEntryError) as raised:
        import_tool(folder, tools_dir)

    assert [candidate.entry for candidate in raised.value.candidates] == [
        "alpha.exe",
        "beta.exe",
    ]
    # 没有替用户选，也没有留下半个工具目录。
    assert not tools_dir.exists() or not list(tools_dir.iterdir())


def test_explicit_entry_resolves_an_ambiguous_source(tmp_path: Path) -> None:
    folder = tmp_path / "two-exes"
    folder.mkdir()
    (folder / "alpha.exe").write_bytes(b"a")
    (folder / "beta.exe").write_bytes(b"b")

    imported = import_tool(folder, tmp_path / "tools", entry="beta.exe", now=_NOW)

    assert imported.manifest is not None
    assert imported.manifest.entry == "beta.exe"
    assert imported.entry_path.read_bytes() == b"b"


def test_empty_folder_is_rejected_with_the_searched_locations(tmp_path: Path) -> None:
    folder = tmp_path / "empty"
    folder.mkdir()

    with pytest.raises(DetectionError) as raised:
        detect_source(folder)

    message = str(raised.value)
    assert "*.exe" in message
    assert "__main__.py" in message
    assert str(folder) in message
    assert raised.value.searched


def test_zip_without_any_entry_point_is_rejected(tmp_path: Path) -> None:
    archive = _make_zip(tmp_path / "docs.zip", {"README.txt": "nothing to run"})

    with pytest.raises(DetectionError) as raised:
        detect_source(archive)

    message = str(raised.value)
    assert "*.exe" in message
    assert "__main__.py" in message
    assert str(archive) in message


def test_two_top_level_directories_are_not_collapsed(tmp_path: Path) -> None:
    """只有一个顶层目录才提升为根；两个顶层目录时根目录的 ``*.exe`` 仍为空。"""
    archive = _make_zip(
        tmp_path / "two-roots.zip",
        {"one/run.exe": b"a", "two/run.exe": b"b"},
    )

    with pytest.raises(DetectionError) as raised:
        detect_source(archive)

    assert "*.exe" in str(raised.value)


# --------------------------------------------------------------------------------- manifest
def _sample_manifest() -> ToolManifest:
    return ToolManifest(
        name="demo",
        entry="bin/run.exe",
        workdir=".",
        kind="exe",
        icon=None,
        args=("--flag", "值"),
        sha256="a" * 64,
        imported_at="2026-10-19T06:00:00+00:00",
        source=r"C:\downloads\demo.exe",
    )


def test_manifest_round_trip_keeps_every_field(tmp_path: Path) -> None:
    manifest = _sample_manifest()

    restored = ToolManifest.from_json(manifest.to_json())

    assert restored == manifest
    payload = json.loads(manifest.to_json())
    assert set(payload) == {
        "name",
        "entry",
        "workdir",
        "kind",
        "icon",
        "args",
        "sha256",
        "imported_at",
        "source",
    }
    assert payload["args"] == ["--flag", "值"]

    destination = tmp_path / "tool.json"
    manifest.write(destination)
    assert ToolManifest.load(destination) == manifest


def test_manifest_rejects_an_absolute_entry() -> None:
    payload = json.loads(_sample_manifest().to_json())
    payload["entry"] = r"C:\Windows\evil.exe"

    with pytest.raises(ManifestError):
        ToolManifest.from_dict(payload)


def test_manifest_rejects_a_parent_traversal_entry() -> None:
    payload = json.loads(_sample_manifest().to_json())
    payload["entry"] = "../evil.exe"

    with pytest.raises(ManifestError):
        ToolManifest.from_dict(payload)


def test_sha256_is_recorded_for_the_entry_file(tmp_path: Path) -> None:
    folder = tmp_path / "hashed"
    folder.mkdir()
    (folder / "app.exe").write_bytes(b"original")

    imported = import_tool(folder, tmp_path / "tools", now=_NOW)

    manifest = read_manifest(imported.tool_dir)
    assert manifest.sha256 == hashlib.sha256(b"original").hexdigest()
    assert manifest.sha256 == sha256_file(imported.entry_path)

    imported.entry_path.write_bytes(b"tampered")
    assert sha256_file(imported.entry_path) != manifest.sha256


# -------------------------------------------------------------------------------- discovery
def test_catalogue_merge_includes_imported_tools_and_drops_removed_ones(tmp_path: Path) -> None:
    tools_dir = tmp_path / "tools"
    alpha = _folder_with_exe(tmp_path, "alpha")
    beta = _folder_with_exe(tmp_path, "beta")
    first = import_tool(alpha, tools_dir, now=_NOW)
    import_tool(beta, tools_dir, now=_NOW)

    merged = merge_tools(TOOLS, _discover(tools_dir))

    assert [tool.name for tool in merged[: len(TOOLS)]] == [tool.name for tool in TOOLS]
    names = {tool.name for tool in merged}
    assert {"alpha", "beta"} <= names
    card = next(tool for tool in merged if tool.name == "alpha")
    assert card.imported is True
    assert card.category == IMPORTED_CATEGORY
    assert card.sha256 == first.manifest.sha256  # type: ignore[union-attr]
    assert Path(card.executable).is_file()

    remove_tool(first.tool_dir, tools_dir)

    after = merge_tools(TOOLS, _discover(tools_dir))
    after_names = {tool.name for tool in after}
    assert "alpha" not in after_names
    assert "beta" in after_names
    assert not first.tool_dir.exists()


def test_directory_without_a_manifest_is_ignored(tmp_path: Path) -> None:
    tools_dir = tmp_path / "tools"
    (tools_dir / "erofs_parser").mkdir(parents=True)  # source-tree style, no tool.json
    _folder_with_exe(tmp_path, "real")
    import_tool(tmp_path / "real", tools_dir, now=_NOW)

    found = _discover(tools_dir)

    assert [tool.name for tool in found] == ["real"]


def test_missing_entry_is_reported_instead_of_raising(tmp_path: Path) -> None:
    tools_dir = tmp_path / "tools"
    broken = tools_dir / "broken"
    broken.mkdir(parents=True)
    ToolManifest(
        name="broken",
        entry="missing.exe",
        workdir=".",
        kind="exe",
        icon=None,
        args=(),
        sha256="0" * 64,
        imported_at="2026-10-19T06:00:00+00:00",
        source="original",
    ).write(broken / "tool.json")

    found = _discover(tools_dir)

    assert len(found) == 1
    assert found[0].problem is not None
    assert "入口文件缺失" in found[0].problem

    card = merge_tools(TOOLS, found)[-1]
    assert card.status.startswith("不可用")
    assert card.executable == ""
    assert card.imported is True


def test_malformed_manifest_is_reported_instead_of_raising(tmp_path: Path) -> None:
    tools_dir = tmp_path / "tools"
    bad = tools_dir / "bad"
    bad.mkdir(parents=True)
    (bad / "tool.json").write_text("{not json", encoding="utf-8")

    found = _discover(tools_dir)

    assert len(found) == 1
    assert found[0].manifest is None
    assert found[0].problem is not None
    assert "tool.json 无效" in found[0].problem
    assert merge_tools(TOOLS, found)[-1].status.startswith("不可用")


def test_duplicate_name_is_refused_without_overwriting(tmp_path: Path) -> None:
    source = tmp_path / "same.exe"
    source.write_bytes(b"first")
    tools_dir = tmp_path / "tools"
    import_tool(source, tools_dir, now=_NOW)

    with pytest.raises(ToolImportError, match="已经存在"):
        import_tool(source, tools_dir, now=_NOW)

    assert read_manifest(tools_dir / "same").sha256 == hashlib.sha256(b"first").hexdigest()


def test_zip_slip_entry_is_refused_and_nothing_is_left_behind(tmp_path: Path) -> None:
    archive = _make_zip(
        tmp_path / "slip.zip",
        {"run.exe": b"run", "../evil.txt": b"escaped"},
    )
    tools_dir = tmp_path / "tools"

    with pytest.raises(ToolImportError, match="非法路径"):
        import_tool(archive, tools_dir)

    assert not (tmp_path / "evil.txt").exists()
    assert not (tools_dir / "slip").exists()
    assert [item.name for item in tools_dir.iterdir()] == []


# ----------------------------------------------------------------------------------- launch
def test_launch_command_runs_exe_directly(tmp_path: Path) -> None:
    entry = tmp_path / "run.exe"
    entry.write_bytes(b"MZ")

    assert launch_command(entry, "exe", ("--flag",)) == [str(entry), "--flag"]


def test_launch_command_uses_the_python_interpreter_for_python_tools(tmp_path: Path) -> None:
    entry = tmp_path / "__main__.py"
    entry.write_text("print('hi')\n", encoding="utf-8")

    command = launch_command(entry, "python")

    assert command[0] == sys.executable
    assert command[1] == str(entry)
