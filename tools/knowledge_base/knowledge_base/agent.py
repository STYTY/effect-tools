"""Bridge to an external coding agent (OpenCode and friends) for richer extraction.

The knowledge base never bundles an LLM. It delegates the "understanding" part to whatever agent
CLI the user already runs. The contract is deliberately small and matches how these tools
actually behave, verified against OpenCode's documented non-interactive mode
(https://mintlify.wiki/opencode-ai/opencode/usage/non-interactive-mode):

    opencode -p "<prompt>" -f json -q     ->     {"response": "<the model's answer>"}

Three things that shape this module:

* **The prompt is a command-line argument, not stdin.** Real agent CLIs take a prompt string
  (``-p``/``run``), so ``{prompt}`` in the command template is replaced by a shell-quoted prompt.
  That also means payloads must stay small - documents are batched one or two at a time.
* **The answer arrives wrapped.** With ``-f json`` OpenCode prints ``{"response": ...}``; the
  model may also wrap its JSON in a fenced block or add a sentence around it. All of those are
  unwrapped before parsing, and ``-q`` is used to keep the spinner out of stdout.
* **A partial answer is fine.** Agent output is merged with the local rule-based facets, so a
  missing field or a failed call degrades instead of breaking the analysis.

stdin delivery is still supported (``mode="stdin"``) for CLIs that read a payload that way.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

ENV_COMMAND = "KB_AGENT_COMMAND"
ENV_TIMEOUT = "KB_AGENT_TIMEOUT"

#: Presets shown in settings. The command is editable, so an unlisted agent works too.
PRESETS: tuple[tuple[str, str, str], ...] = (
    ("不使用（仅本地规则）", "", "stdin"),
    ("OpenCode", "opencode -p {prompt} -f json -q", "prompt"),
    ("OpenCode（纯文本输出）", "opencode -p {prompt} -q", "prompt"),
    ("Claude Code", "claude -p {prompt}", "prompt"),
    ("Codex CLI", "codex exec {prompt}", "prompt"),
    ("本地 Ollama", "ollama run qwen2.5:7b {prompt}", "prompt"),
    ("自定义命令（JSON 走标准输入）", "", "stdin"),
)

DEFAULT_TIMEOUT = 180

#: Characters per document sent to an agent; keeps command lines under the OS limit.
MAX_DOCUMENT_CHARS = 4000
#: Documents per invocation. Agent CLIs are slow, so this trades latency for a smaller payload.
DEFAULT_BATCH = 2

RESPONSE_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "documents": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "summary": {"type": "string"},
                    "tags": {"type": "array", "items": {"type": "string"}},
                    "entities": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {"label": {"type": "string"}, "value": {"type": "string"}},
                            "required": ["label", "value"],
                        },
                    },
                    "labels": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {"label": {"type": "string"}, "score": {"type": "number"}},
                            "required": ["label"],
                        },
                    },
                },
                "required": ["id"],
            },
        }
    },
    "required": ["documents"],
}

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


@dataclass
class AgentResult:
    ok: bool
    documents: dict[int, dict] = field(default_factory=dict)
    reason: str = ""
    seconds: float = 0.0
    raw: str = ""
    command: str = ""


def resolve_command(explicit: str | None = None) -> str:
    return (explicit or os.environ.get(ENV_COMMAND) or "").strip()


def is_configured(explicit: str | None = None) -> bool:
    return bool(resolve_command(explicit))


def delivery_mode(command: str) -> str:
    """``prompt`` when the template wants the prompt substituted, otherwise ``stdin``."""
    return "prompt" if "{prompt}" in (command or "") else "stdin"


def build_prompt(documents: list[dict], *, labels: list[str] | None = None) -> str:
    """Render the request as a prompt a coding agent can act on."""
    lines = [
        "You are a filing assistant for a local Markdown knowledge base.",
        "Reply with ONE JSON object and nothing else - no prose, no code fences.",
        "",
        "Required shape:",
        json.dumps(RESPONSE_SCHEMA, ensure_ascii=False),
        "",
        "Field rules: keep every document id from the input; summary is one sentence; tags are",
        "short topical keywords; entities are concrete facts (systems, versions, files, dates,",
        "people); labels MUST be chosen from the candidate list below with a score of 0..1.",
        "Omit any field you cannot fill.",
    ]
    if labels:
        lines.append("")
        lines.append("Candidate labels: " + ", ".join(labels))
    for document in documents:
        text = str(document.get("text") or "")[:MAX_DOCUMENT_CHARS]
        lines.append("")
        lines.append(f"### DOCUMENT id={document.get('id')}")
        lines.append(text)
    lines.append("")
    lines.append("Now reply with the JSON object only.")
    return "\n".join(lines)


def build_request(documents: list[dict], *, labels: list[str] | None = None) -> dict:
    """The stdin variant of the same request, for CLIs that read a payload."""
    return {
        "task": "analyze",
        "schema": RESPONSE_SCHEMA,
        "labels": list(labels or []),
        "documents": [
            {"id": item.get("id"), "text": str(item.get("text") or "")[:MAX_DOCUMENT_CHARS]}
            for item in documents
        ],
        "instructions": build_prompt([], labels=labels),
    }


def run(
    command: str,
    documents: list[dict],
    *,
    labels: list[str] | None = None,
    timeout: int | None = None,
    cwd: Path | None = None,
) -> AgentResult:
    """Send one batch to the agent and parse whatever comes back."""
    command = (command or "").strip()
    if not command:
        return AgentResult(ok=False, reason="未配置智能体命令")
    if not documents:
        return AgentResult(ok=True, documents={})

    limit = int(timeout or os.environ.get(ENV_TIMEOUT) or DEFAULT_TIMEOUT)
    prompt = build_prompt(documents, labels=labels)
    mode = delivery_mode(command)

    if mode == "prompt":
        # Shell-quote for both cmd.exe and POSIX shells: the prompt contains newlines and quotes.
        argv_line = command.replace("{prompt}", _quote(prompt))
        stdin_payload = ""
    else:
        argv_line = command
        stdin_payload = json.dumps(build_request(documents, labels=labels), ensure_ascii=False)

    started = time.monotonic()
    try:
        if mode == "stdin":
            completed = subprocess.run(
                argv_line,
                input=stdin_payload,
                capture_output=True,
                text=True,
                timeout=limit,
                shell=True,
                cwd=str(cwd) if cwd else None,
                encoding="utf-8",
                errors="replace",
            )
        else:
            # The prompt is already in the command line; give the child a closed stdin so a CLI
            # that also watches stdin (OpenCode does) cannot block waiting for input.
            completed = subprocess.run(
                argv_line,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=limit,
                shell=True,
                cwd=str(cwd) if cwd else None,
                encoding="utf-8",
                errors="replace",
            )
    except subprocess.TimeoutExpired:
        return AgentResult(ok=False, reason=f"智能体超时（{limit}s）", seconds=time.monotonic() - started, command=argv_line)
    except OSError as exc:
        return AgentResult(ok=False, reason=f"无法启动智能体：{exc}", seconds=time.monotonic() - started, command=argv_line)

    seconds = time.monotonic() - started
    stdout = completed.stdout or ""
    if completed.returncode != 0:
        tail = (completed.stderr or stdout).strip().splitlines()[-3:]
        return AgentResult(
            ok=False,
            reason=f"智能体退出码 {completed.returncode}：" + " / ".join(tail),
            seconds=seconds,
            raw=stdout,
            command=argv_line,
        )

    parsed, reason = parse_response(stdout)
    if parsed is None:
        return AgentResult(ok=False, reason=reason, seconds=seconds, raw=stdout, command=argv_line)

    documents_by_id: dict[int, dict] = {}
    for entry in parsed.get("documents") or []:
        if not isinstance(entry, dict):
            continue
        try:
            identifier = int(entry.get("id"))
        except (TypeError, ValueError):
            continue
        documents_by_id[identifier] = entry
    if not documents_by_id:
        return AgentResult(
            ok=False, reason="智能体没有返回任何文档结果", seconds=seconds, raw=stdout, command=argv_line
        )
    return AgentResult(
        ok=True, documents=documents_by_id, seconds=seconds, raw=stdout, command=argv_line
    )


def _quote(value: str) -> str:
    """Quote one argument for the platform shell.

    Windows uses ``cmd.exe`` semantics (double quotes, ``""`` inside), POSIX uses single quotes.
    The prompt is plain text with newlines, so this is enough.
    """
    if os.name == "nt":
        return '"' + value.replace('"', '""').replace("\r", "").replace("\n", " ") + '"'
    return shlex.quote(value)


def parse_response(stdout: str) -> tuple[dict | None, str]:
    """Find the JSON object in whatever the agent printed.

    Handles the ``{"response": "..."}`` wrapper OpenCode uses with ``-f json``, fenced code
    blocks, a JSON blob surrounded by chatter, and ANSI colour codes.
    """
    text = _ANSI.sub("", stdout or "").strip()
    if not text:
        return None, "智能体没有输出"

    def candidates(payload: str):
        yield payload
        if "```" in payload:
            for block in payload.split("```")[1::2]:
                yield block.strip().removeprefix("json").strip()
        start, end = payload.find("{"), payload.rfind("}")
        if start != -1 and end > start:
            yield payload[start : end + 1]

    seen: set[str] = set()
    queue = [text]
    while queue:
        payload = queue.pop(0)
        for candidate in candidates(payload):
            candidate = candidate.strip()
            if not candidate or candidate in seen:
                continue
            seen.add(candidate)
            try:
                parsed = json.loads(candidate)
            except ValueError:
                continue
            if not isinstance(parsed, dict):
                continue
            if "documents" in parsed:
                return parsed, ""
            # The wrapper case: dig into the string fields that may hold the real answer.
            for key in ("response", "result", "output", "text", "content", "message"):
                inner = parsed.get(key)
                if isinstance(inner, str) and "{" in inner:
                    queue.append(inner)
    preview = text[:160].replace("\n", " ")
    return None, f"未能从智能体输出中解析出 JSON（前 160 字符：{preview}）"


def normalize(entry: dict, labels: list[str]) -> dict:
    """Convert one agent document entry into facet rows the store accepts."""
    allowed = {label for label in labels}
    facets: list[tuple[str, str, float, str, int, int]] = []
    summary = str(entry.get("summary") or "").strip()
    if summary:
        facets.append(("summary", summary[:500], 1.0, "agent", -1, -1))
    for tag in entry.get("tags") or []:
        value = str(tag).strip()
        if value:
            facets.append(("tag", value[:80], 1.0, "agent", -1, -1))
    for entity in entry.get("entities") or []:
        if not isinstance(entity, dict):
            continue
        label = str(entity.get("label") or "").strip()
        value = str(entity.get("value") or "").strip()
        if label and value:
            facets.append((f"entity:{label}"[:60], value[:200], 1.0, "agent", -1, -1))
    label_scores: list[tuple[str, float]] = []
    for item in entry.get("labels") or []:
        if isinstance(item, str):
            item = {"label": item, "score": 1.0}
        if not isinstance(item, dict):
            continue
        label = str(item.get("label") or "").strip()
        if not label or (allowed and label not in allowed):
            continue  # never file a label the user did not define
        try:
            score = float(item.get("score", 1.0))
        except (TypeError, ValueError):
            score = 1.0
        label_scores.append((label, max(0.0, min(score, 1.0))))
    return {"facets": facets, "labels": label_scores}


def status(explicit: str | None = None) -> dict:
    command = resolve_command(explicit)
    return {
        "configured": bool(command),
        "command": command,
        "mode": delivery_mode(command) if command else "stdin",
        "timeout": int(os.environ.get(ENV_TIMEOUT) or DEFAULT_TIMEOUT),
        "batch": DEFAULT_BATCH,
        "presets": [{"label": label, "command": cmd, "mode": mode} for label, cmd, mode in PRESETS],
    }


def describe_contract() -> str:
    return (
        "OpenCode：opencode -p {prompt} -f json -q（推荐，输出 {\"response\": \"...\"} 会被自动拆包）\n"
        "其他 agent：把 {prompt} 放在命令里作为提示词参数；不写 {prompt} 时改为把 JSON 请求写到标准输入。\n"
        "要求：命令最后把 JSON 输出到标准输出，形如 "
        '{"documents":[{"id":1,"summary":"…","tags":["…"],"entities":[{"label":"…","value":"…"}],'
        '"labels":[{"label":"运维","score":0.9}]}]}\n'
        "程序会自动忽略日志与代码围栏，只挑出 JSON。"
    )
