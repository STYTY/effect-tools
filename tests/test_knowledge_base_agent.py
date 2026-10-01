"""Tests for the agent bridge, including the exact OpenCode response contract.

No agent CLI is installed on the build machine, so the bridge is verified against a stub that
behaves like ``opencode -p <prompt> -f json -q``: it takes the prompt as an argument, prints
``{"response": "<json string>"}`` and adds log noise on stderr. Anything that speaks that
contract works with the real tool.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "knowledge_base"))

from knowledge_base import agent  # noqa: E402

STUB = r'''
import json, sys, re

# Emulates: opencode -p "<prompt>" -f json -q
argv = sys.argv[1:]
prompt = ""
if "-p" in argv:
    prompt = argv[argv.index("-p") + 1]
elif "--prompt" in argv:
    prompt = argv[argv.index("--prompt") + 1]
elif "run" in argv:
    prompt = argv[argv.index("run") + 1]

json_output = "-f" in argv and argv[argv.index("-f") + 1] == "json"
ids = [int(m) for m in re.findall(r"### DOCUMENT id=(\d+)", prompt)]
labels = []
if "Candidate labels:" in prompt:
    labels = [item.strip() for item in prompt.split("Candidate labels:")[1].splitlines()[0].split(",")]

documents = [
    {
        "id": identifier,
        "summary": f"stub summary for {identifier}",
        "tags": ["stub", "knowledge"],
        "entities": [{"label": "系统", "value": "effect-tools"}],
        "labels": [{"label": labels[0], "score": 0.91}] if labels else [],
    }
    for identifier in ids
]
payload = json.dumps({"documents": documents}, ensure_ascii=False)
sys.stderr.write("stub: thinking...\n")
if json_output:
    print(json.dumps({"response": payload}, ensure_ascii=False))
else:
    print("Here you go:\n```json\n" + payload + "\n```")
'''


def _stub_command(tmp_path: Path, *, json_output: bool = True) -> str:
    script = tmp_path / "stub_opencode.py"
    script.write_text(STUB, encoding="utf-8")
    flags = " -f json -q" if json_output else " -q"
    return f'"{sys.executable}" "{script}" -p {{prompt}}{flags}'


def test_preset_includes_opencode_with_the_documented_flags() -> None:
    presets = {label: command for label, command, _mode in agent.PRESETS}
    assert "OpenCode" in presets
    assert "-p {prompt}" in presets["OpenCode"]
    assert "-f json" in presets["OpenCode"]
    assert "-q" in presets["OpenCode"], "quiet mode keeps the spinner out of stdout"


def test_delivery_mode_detects_the_placeholder() -> None:
    assert agent.delivery_mode("opencode -p {prompt}") == "prompt"
    assert agent.delivery_mode("my-agent") == "stdin"


def test_prompt_contains_ids_labels_and_the_schema() -> None:
    prompt = agent.build_prompt([{"id": 7, "text": "hello"}], labels=["运维", "前端"])
    assert "### DOCUMENT id=7" in prompt
    assert "hello" in prompt
    assert "运维, 前端" in prompt
    assert "documents" in prompt and "labels" in prompt
    assert "no code fences" in prompt


def test_parse_unwraps_the_opencode_response_object() -> None:
    inner = json.dumps({"documents": [{"id": 1, "summary": "s"}]})
    outer = json.dumps({"response": inner})
    parsed, reason = agent.parse_response(outer)
    assert parsed is not None, reason
    assert parsed["documents"][0]["id"] == 1


def test_parse_handles_fences_chatter_and_ansi() -> None:
    noisy = (
        "\x1b[32mthinking...\x1b[0m\nSure! Here is the JSON:\n```json\n"
        '{"documents": [{"id": 2}]}\n```\nDone.'
    )
    parsed, reason = agent.parse_response(noisy)
    assert parsed is not None, reason
    assert parsed["documents"][0]["id"] == 2


def test_parse_reports_a_useful_reason_when_there_is_no_json() -> None:
    parsed, reason = agent.parse_response("I could not do that.")
    assert parsed is None
    assert "JSON" in reason


def test_run_against_an_opencode_like_stub(tmp_path: Path) -> None:
    """End-to-end through a real subprocess: prompt in argv, JSON out on stdout."""
    result = agent.run(
        _stub_command(tmp_path),
        [{"id": 11, "text": "文档内容"}, {"id": 12, "text": "另一篇"}],
        labels=["运维", "前端"],
        timeout=60,
    )
    assert result.ok, result.reason
    assert set(result.documents) == {11, 12}
    assert result.documents[11]["summary"].startswith("stub summary")
    assert result.documents[11]["labels"][0]["label"] == "运维"
    assert result.seconds > 0


def test_run_against_a_plain_text_stub(tmp_path: Path) -> None:
    """The same stub without -f json, to prove the fenced-block path works."""
    result = agent.run(_stub_command(tmp_path, json_output=False), [{"id": 3, "text": "x"}], timeout=60)
    assert result.ok, result.reason
    assert 3 in result.documents


def test_run_reports_a_nonzero_exit(tmp_path: Path) -> None:
    script = tmp_path / "failing.py"
    script.write_text("import sys; sys.stderr.write('boom\\n'); sys.exit(2)", encoding="utf-8")
    result = agent.run(f'"{sys.executable}" "{script}" -p {{prompt}}', [{"id": 1, "text": "x"}], timeout=30)
    assert result.ok is False
    assert "退出码 2" in result.reason
    assert "boom" in result.reason


def test_run_times_out_without_hanging(tmp_path: Path) -> None:
    script = tmp_path / "slow.py"
    script.write_text("import time; time.sleep(30)", encoding="utf-8")
    result = agent.run(f'"{sys.executable}" "{script}" -p {{prompt}}', [{"id": 1, "text": "x"}], timeout=2)
    assert result.ok is False
    assert "超时" in result.reason


def test_run_without_a_command_is_reported_clearly() -> None:
    result = agent.run("", [{"id": 1, "text": "x"}])
    assert result.ok is False
    assert "未配置" in result.reason


def test_normalize_keeps_only_known_labels_and_shapes_facets() -> None:
    entry = {
        "id": 1,
        "summary": "一句话摘要",
        "tags": ["增量", "同步"],
        "entities": [{"label": "版本", "value": "v1.2.0"}, {"label": "", "value": "x"}],
        "labels": [{"label": "运维", "score": 0.8}, {"label": "不存在", "score": 0.9}, "前端"],
    }
    normalized = agent.normalize(entry, ["运维", "前端"])
    dimensions = {facet[0] for facet in normalized["facets"]}
    assert {"summary", "tag", "entity:版本"} <= dimensions
    assert len([facet for facet in normalized["facets"] if facet[0] == "tag"]) == 2
    labels = dict(normalized["labels"])
    assert labels == {"运维": 0.8, "前端": 1.0}, "an undeclared label must be dropped"


def test_status_lists_presets_and_contract() -> None:
    info = agent.status("opencode -p {prompt} -f json -q")
    assert info["configured"] is True
    assert info["mode"] == "prompt"
    assert info["presets"]
    assert "prompt" in agent.describe_contract()
