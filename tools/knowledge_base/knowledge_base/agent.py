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
                    "enrich": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {"title": {"type": "string"}, "text": {"type": "string"}},
                            "required": ["text"],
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


def child_environment() -> dict:
    """Environment for the agent subprocess.

    A prompt full of Chinese is passed on the command line, and the agent writes Chinese back.
    On Windows the child's standard streams default to the console code page, so a Python-based
    bridge dies with ``UnicodeEncodeError: 'charmap' codec can't encode ...`` before it can
    answer - which is exactly how the CI pipeline went red. Asking children to speak UTF-8 is
    harmless for CLIs that are not Python, and the parent decodes as UTF-8.
    """
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env.setdefault("PYTHONUTF8", "1")
    return env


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
        "enrich carries *suggested extra content* for a document - one object per addition, with",
        "a short title and the text itself. Never use enrich to rewrite or correct the document:",
        'it is a proposal the user reviews, e.g. {"id": 12, "enrich": [{"title": "补充说明",',
        '"text": "…"}]}.',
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
    child_env = child_environment()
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
                env=child_env,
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
                env=child_env,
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
    # The agent's own classification is kept as a facet so the filing stage can use it: it is a
    # real judgement about the document, not just another tag.
    for label, score in label_scores:
        facets.append((f"label:{label}"[:60], f"{score:.4f}", score, "agent", -1, -1))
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
        "首选方式（文件收件箱，不依赖任何 CLI 参数）：\n"
        "  程序把任务写成目录，agent 按目录里的 README.md 处理，把结果写到同目录的 out/result.json，\n"
        "  程序下次运行时自动吸收。OpenCode 改命令行也不影响，人手写 JSON 也行。\n"
        "命令方式（可选，方便一键跑）：opencode -p {prompt} -f json -q ／ 其他 CLI 用 {prompt} 占位。\n"
        "结果格式：{\"documents\":[{\"id\":1,\"summary\":\"…\",\"tags\":[\"…\"],"
        "\"entities\":[{\"label\":\"…\",\"value\":\"…\"}],\"labels\":[{\"label\":\"运维\",\"score\":0.9}]}]}\n"
        "想提议补充正文时用 enrich："
        "{\"documents\":[{\"id\":12,\"enrich\":[{\"title\":\"补充说明\",\"text\":\"…\"}]}]}"
        "——它不会直接改写文档，而是变成一条由用户审阅的「变更提案」。"
    )


# ------------------------------------------------------- file inbox protocol


QUEUE_DIRNAME = "agent-queue"
RESULT_DIRNAME = "out"
RESULT_FILENAME = "result.json"
PROCESSED_DIRNAME = "processed"
PENDING_DIRNAME = "pending"


def queue_root(base: Path | None = None) -> Path:
    """Where task packages live: user data by default, never the install directory."""
    if base is not None:
        return Path(base)
    configured = os.environ.get("KB_AGENT_QUEUE")
    if configured:
        return Path(configured)
    local = os.environ.get("LOCALAPPDATA")
    root = Path(local) if local else Path.home() / ".effect-tools"
    return root / "effect-tools" / QUEUE_DIRNAME


def task_id() -> str:
    return time.strftime("task-%Y%m%d-%H%M%S") + f"-{os.getpid() % 10000:04d}"


def _task_readme(task: str, labels: list[str], document_ids: list[int], output: Path) -> str:
    """Instructions an agent (or a person) can follow without knowing our code."""
    return f"""# 知识库智能梳理任务 {task}

你是本地知识库的归档助手。请阅读 `documents/` 里的每一篇 Markdown，然后**写出一个 JSON 文件**到：

    {output}

## 输出格式

```json
{{
  "documents": [
    {{
      "id": 123,
      "summary": "一句话摘要",
      "tags": ["主题关键词", "另一个关键词"],
      "entities": [{{"label": "系统", "value": "effect-tools"}}, {{"label": "版本", "value": "v1.2.0"}}],
      "labels": [{{"label": "{labels[0] if labels else '分类名'}", "score": 0.9}}],
      "enrich": [{{"title": "补充说明", "text": "你建议补充进这篇文档的正文内容……"}}]
    }}
  ]
}}
```

## 规则

- `id` 必须使用输入文档的编号（目录里的文件名就是编号）：{", ".join(str(item) for item in document_ids[:12])}{" …" if len(document_ids) > 12 else ""}
- `summary` 一句话；`tags` 3–6 个短关键词；`entities` 填具体事实（系统、版本、文件、日期、人名）
- `labels` **只能从下面这个候选列表里选**，`score` 取 0–1：
{chr(10).join("  - " + label for label in labels) if labels else "  （本次没有候选分类，可省略 labels 字段）"}
- `enrich` 用来**提议补充正文**，每条一个 `{{"title", "text"}}`。它**不会直接改写文档**：
  会变成一条「变更提案」，由用户在界面里逐条审阅，接受后才写入并锁定，拒绝则什么都不会发生。
  例：`{{"documents": [{{"id": 12, "enrich": [{{"title": "补充说明", "text": "…"}}]}}]}}`
  请只写你确实有把握的补充；不要用 `enrich` 删改原文。
- 填不出来的字段就省略，不要编造
- 直接写 JSON 文件即可；也可以在 `{RESULT_DIRNAME}/` 下按文档编号分别写 `<id>.json`（程序两种都接受）

## 怎么执行

用你手上任何工具都行，例如：

```
opencode            # 然后在会话里说：读取 {Path(output).parent.parent} 的任务并按要求写出结果
```

程序不知道也不需要知道你用了什么命令，它只读取 `{RESULT_FILENAME}`。
"""


def export_task(
    base: Path | None = None,
    *,
    documents: list[dict],
    labels: list[str] | None = None,
    identifier: str | None = None,
) -> dict:
    """Write one task package and return where it went.

    Layout::

        pending/<task>/README.md          instructions, including the exact output path
        pending/<task>/task.json          machine-readable metadata
        pending/<task>/documents/<id>.md  one file per document
        pending/<task>/out/               the agent writes result.json here
    """
    root = queue_root(base)
    task = identifier or task_id()
    folder = root / PENDING_DIRNAME / task
    documents_dir = folder / "documents"
    output_dir = folder / RESULT_DIRNAME
    documents_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)

    labels = [label for label in (labels or []) if label]
    written: list[int] = []
    for document in documents:
        try:
            identifier_int = int(document.get("id"))
        except (TypeError, ValueError):
            continue
        text = str(document.get("text") or "")
        (documents_dir / f"{identifier_int}.md").write_text(text, encoding="utf-8")
        written.append(identifier_int)

    (folder / "README.md").write_text(
        _task_readme(task, labels, written, output_dir / RESULT_FILENAME), encoding="utf-8"
    )
    (folder / "task.json").write_text(
        json.dumps(
            {
                "task": task,
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "labels": labels,
                "document_ids": written,
                "output": str((output_dir / RESULT_FILENAME).resolve()),
                "schema": RESPONSE_SCHEMA,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return {"task": task, "folder": str(folder), "output": str(output_dir / RESULT_FILENAME), "documents": written}


def pending_tasks(base: Path | None = None) -> list[Path]:
    root = queue_root(base) / PENDING_DIRNAME
    if not root.exists():
        return []
    return sorted((item for item in root.iterdir() if item.is_dir()), key=lambda item: item.name)


def read_results(task_folder: Path) -> tuple[list[dict], str]:
    """Read a finished task's output.

    Accepts one ``out/result.json`` (the documented shape) or one ``out/<id>.json`` per document,
    which is what an agent naturally does when it processes files one by one.
    """
    output_dir = task_folder / RESULT_DIRNAME
    combined: list[dict] = []
    single = output_dir / RESULT_FILENAME
    if single.exists():
        parsed, reason = parse_response(single.read_text(encoding="utf-8", errors="replace"))
        if parsed is None:
            return [], f"{task_folder.name}: {reason}"
        combined.extend(item for item in parsed.get("documents") or [] if isinstance(item, dict))
    else:
        for path in sorted(output_dir.glob("*.json")):
            if path.name == RESULT_FILENAME:
                continue
            raw = _ANSI.sub("", path.read_text(encoding="utf-8", errors="replace")).strip()
            # A per-document file holds one plain document object, so it is parsed directly
            # rather than through parse_response (which expects the {"documents": [...]} shape).
            try:
                single_entry = json.loads(raw)
            except ValueError:
                single_entry = None
            if isinstance(single_entry, dict):
                if "documents" in single_entry:
                    combined.extend(item for item in single_entry["documents"] or [] if isinstance(item, dict))
                elif "id" in single_entry:
                    combined.append(single_entry)
                continue
            parsed, _reason = parse_response(raw)
            if parsed is not None:
                combined.extend(item for item in parsed.get("documents") or [] if isinstance(item, dict))
    if not combined:
        return [], f"{task_folder.name}: 没有可用的结果文件"
    return combined, ""


def result_scanner_snippet() -> str:
    """Shown in settings: what the queue looks like on disk."""
    root = queue_root()
    return (
        f"任务目录：{root}\n"
        f"  待处理：{root / PENDING_DIRNAME}\\<任务>\\  （agent 读 documents/，写 out/{RESULT_FILENAME}）\n"
        f"  已吸收：{root / PROCESSED_DIRNAME}\\\n"
        "程序启动、刷新或点击「吸收智能体结果」时扫描一次，吸收后任务移到 processed 作为审计记录。"
    )
