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

import itertools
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

#: Sections (chunks) sent per document, and how much of each section's text is sent. A section is
#: the unit a "一句话主题" is attached to, so it has to carry its ``chunk_id``: that id is the only
#: thing that lets the answer be stored against the right row. Both caps exist because a long
#: document can have hundreds of chunks and a task package has to stay small enough to be read.
MAX_SECTIONS = 40
MAX_SECTION_CHARS = 1200
#: How much section text may go into a *command-line* prompt per document. The prompt is an argv
#: argument, not a file, so the section budget is smaller than what the inbox writes to disk.
PROMPT_SECTION_BUDGET = 4000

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
                    # Section-level understanding, attributed to one chunk. Optional: an answer
                    # without ``sections`` is absorbed exactly like it was before this field existed.
                    "sections": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "chunk_id": {"type": "integer"},
                                "topic": {"type": "string"},
                                "labels": {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "label": {"type": "string"},
                                            "score": {"type": "number"},
                                        },
                                        "required": ["label"],
                                    },
                                },
                            },
                            "required": ["chunk_id"],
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
                    # Free-form category proposals, used when the library has no user categories yet
                    # (only import-mirror "source" collections). They are reviewed before anything
                    # is created: an agent naming a taxonomy is a suggestion, not a write.
                    "suggested_categories": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "reason": {"type": "string"},
                            },
                            "required": ["name"],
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


def section_entries(chunks, *, limit: int = MAX_SECTIONS, chars: int = MAX_SECTION_CHARS) -> list[dict]:
    """Turn a document's chunks into the wire form of its sections.

    ``chunks`` is anything with ``id``, ``heading_path`` and ``body`` (``store.ChunkRow``). The
    result is what both delivery paths and the task package use::

        [{"chunk_id": 456, "heading_path": "运维 > 回滚", "text": "第一步……"}]

    ``chunk_id`` travels with the section because it is the address the answer is stored against:
    without it, a section topic could only be attached to the document as a whole, which is the
    defect this feature exists to fix. Capped in both directions (sections per document, characters
    per section) so a long book does not produce a task package measured in megabytes.
    """
    entries: list[dict] = []
    for chunk in list(chunks)[: max(int(limit), 0)]:
        body = str(getattr(chunk, "body", "") or "").strip()
        try:
            chunk_id = int(getattr(chunk, "id"))
        except (TypeError, ValueError):
            continue
        if not body:
            continue
        entries.append(
            {
                "chunk_id": chunk_id,
                "heading_path": str(getattr(chunk, "heading_path", "") or ""),
                "text": body[: max(int(chars), 0)],
            }
        )
    return entries


def _prompt_sections(document: dict, budget: int = PROMPT_SECTION_BUDGET) -> list[dict]:
    """The sections of one document as they fit in a command-line prompt."""
    sections = [
        item for item in (document.get("sections") or []) if isinstance(item, dict)
    ][:MAX_SECTIONS]
    kept: list[dict] = []
    remaining = max(int(budget), 0)
    for section in sections:
        text = str(section.get("text") or "")
        if not text.strip() or remaining <= 0:
            continue
        text = text[: min(MAX_SECTION_CHARS, remaining)]
        remaining -= len(text)
        kept.append(
            {
                "chunk_id": section.get("chunk_id"),
                "heading_path": section.get("heading_path") or "",
                "text": text,
            }
        )
    return kept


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
        '"sections" is optional: one entry per SECTION block below, keyed by its chunk_id, with a',
        'one-sentence Chinese "topic" and labels from the same candidate list. Omit a section you',
        "cannot judge; omitting sections entirely is fine.",
        'When no candidate labels are given, propose 2-5 short Chinese category names in',
        '"suggested_categories" (e.g. 运维 / 编码规范); the app records them for the user to review.',
        "enrich carries *suggested extra content* for a document - one object per addition, with",
        "a short title and the text itself. Never use enrich to rewrite or correct the document:",
        'it is a proposal the user reviews, e.g. {"id": 12, "enrich": [{"title": "补充说明",',
        '"text": "…"}]}.',
        "Omit any field you cannot fill.",
    ]
    if labels:
        lines.append("")
        lines.append("Candidate labels: " + ", ".join(labels))
    else:
        lines.append("")
        lines.append(
            "There are NO candidate labels yet (the library has no user categories): propose "
            "category names in suggested_categories instead."
        )
    for document in documents:
        text = str(document.get("text") or "")[:MAX_DOCUMENT_CHARS]
        lines.append("")
        lines.append(f"### DOCUMENT id={document.get('id')}")
        lines.append(text)
        for section in _prompt_sections(document):
            heading = str(section.get("heading_path") or "").strip()
            lines.append("")
            lines.append(
                f"#### SECTION chunk_id={section.get('chunk_id')}"
                + (f" heading={heading}" if heading else "")
            )
            lines.append(str(section.get("text") or ""))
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
            {
                "id": item.get("id"),
                "text": str(item.get("text") or "")[:MAX_DOCUMENT_CHARS],
                "sections": [
                    {
                        "chunk_id": section.get("chunk_id"),
                        "heading_path": str(section.get("heading_path") or "")[:200],
                        "text": str(section.get("text") or "")[:MAX_SECTION_CHARS],
                    }
                    for section in (item.get("sections") or [])
                    if isinstance(section, dict)
                ][:MAX_SECTIONS],
            }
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
    """Convert one agent document entry into facet rows the store accepts.

    Returns::

        {
          "facets": [row, ...],           # document-level rows; the caller writes them to chunk 0
          "labels": [(label, score), ...],
          "sections": [{"chunk_id": 456, "facets": [row, ...]}, ...],
        }

    The section rows are kept separate from the document rows on purpose: a section topic belongs
    to *its* chunk, and a caller that only knows about document facets must not accidentally paint
    every section's topic onto the first chunk. ``sections`` is empty for an answer that does not
    mention it, so an old agent's output normalizes exactly as before.
    """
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

    def label_rows(items) -> list[tuple[str, str, float, str, int, int]]:
        """Allowed labels with their best score, in the store's row shape.

        The row is ``("label", <name>, <score>)``: the **label name lives in ``value``** and the
        confidence in the numeric ``score`` column. An earlier shape put the formatted score in
        ``value`` and the name in the dimension (``label:运维`` / ``value='0.9000'``), which made
        every consumer parse the score back out of a string and made "group by label" impossible
        without string surgery on the dimension.
        """
        best: dict[str, float] = {}
        for item in items or []:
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
            score = max(0.0, min(score, 1.0))
            best[label] = max(best.get(label, 0.0), score)
        # The agent's own classification is kept as a facet so the filing stage can use it: it is a
        # real judgement about the document (or the section), not just another tag.
        return [
            ("label", label[:60], score, "agent", -1, -1) for label, score in best.items()
        ]

    label_rows_document = label_rows(entry.get("labels"))
    facets.extend(label_rows_document)
    label_scores = sorted(
        ((row[1], row[2]) for row in label_rows_document), key=lambda item: (-item[1], item[0])
    )

    sections: list[dict] = []
    for section in entry.get("sections") or []:
        if not isinstance(section, dict):
            continue
        try:
            chunk_id = int(section.get("chunk_id"))
        except (TypeError, ValueError):
            continue
        if chunk_id <= 0:
            continue
        rows: list[tuple[str, str, float, str, int, int]] = []
        topic = str(section.get("topic") or "").strip()
        if topic:
            rows.append(("topic", topic[:500], 1.0, "agent", -1, -1))
        rows.extend(label_rows(section.get("labels")))
        if rows:
            sections.append({"chunk_id": chunk_id, "facets": rows})

    suggested: list[dict] = []
    for item in entry.get("suggested_categories") or []:
        if isinstance(item, str):
            item = {"name": item}
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name or len(name) > 40:
            continue
        suggested.append(
            {"name": name, "reason": str(item.get("reason") or "").strip()[:200]}
        )
    return {
        "facets": facets,
        "labels": label_scores,
        "sections": sections,
        "suggested_categories": suggested,
    }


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
        "  程序下次运行时把它收进「待审核变更」，逐条接受后才写入。OpenCode 改命令行也不影响，人手写 JSON 也行。\n"
        "命令方式（可选，方便一键跑）：opencode -p {prompt} -f json -q ／ 其他 CLI 用 {prompt} 占位。\n"
        "结果格式：{\"documents\":[{\"id\":1,\"summary\":\"…\",\"tags\":[\"…\"],"
        "\"entities\":[{\"label\":\"…\",\"value\":\"…\"}],\"labels\":[{\"label\":\"运维\",\"score\":0.9}]}]}\n"
        "小节主题（可选，向后兼容）：在文档条目里加 sections，用输入里的 chunk_id 归属到具体小节：\n"
        "{\"documents\":[{\"id\":12,\"sections\":[{\"chunk_id\":456,\"topic\":\"一句话主题\","
        "\"labels\":[{\"label\":\"运维\",\"score\":0.9}]}]}]}——省略 sections 与旧格式完全一样。\n"
        "空库时（还没有你自己建的分类）：不要把「来源」目录当成分类，改用 "
        "{\"suggested_categories\":[{\"name\":\"运维\",\"reason\":\"讲部署与回滚\"}]} 自由提议，"
        "程序只记录为待确认建议，确认后才建分类。\n"
        "想提议补充正文时用 enrich："
        "{\"documents\":[{\"id\":12,\"enrich\":[{\"title\":\"补充说明\",\"text\":\"…\"}]}]}"
        "——它不会直接改写文档，而是变成一条由用户审阅的「变更提案」。"
    )


def task_prompt(folder: Path) -> str:
    """The one-line instruction to hand an agent for one task package.

    The queue surface's 「复制提示词」 puts this on the clipboard; it names the folder and the exact
    output file, so pasting it into any agent is enough.
    """
    folder = Path(folder)
    return (
        f"读取目录 {folder} 的 README.md，按说明处理 documents/ 里的 Markdown，"
        f"把结果写到 {folder / RESULT_DIRNAME / RESULT_FILENAME}；只写这个 JSON 文件，不要改其它文件。"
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


#: Monotonic suffix for task ids. ``time.strftime`` has one-second resolution and several packages
#: are exported in one loop (``batch=1`` over three documents), so the old id - second + pid - was
#: the *same string* for every package in that second and each export overwrote the previous folder.
_TASK_SEQUENCE = itertools.count(1)


def task_id() -> str:
    return (
        time.strftime("task-%Y%m%d-%H%M%S")
        + f"-{os.getpid() % 10000:04d}-{next(_TASK_SEQUENCE):03d}"
    )


def _task_readme(
    task: str,
    labels: list[str],
    document_ids: list[int],
    output: Path,
    sections: dict[int, list[dict]] | None = None,
    api_url: str | None = None,
) -> str:
    """Instructions an agent (or a person) can follow without knowing our code."""
    sections = sections or {}
    example_ids = ""
    for document_id in document_ids[:3]:
        entries = sections.get(int(document_id)) or []
        if entries:
            example_ids = ", ".join(str(item.get("chunk_id")) for item in entries[:4])
            break
    if example_ids:
        section_rule = (
            f"- `sections` 是**按小节**给的主题，可选。`chunk_id` 必须取自 `sections.json` 里"
            f"对应文档的编号（例如 {example_ids}），`topic` 一句话，`labels` 同样只能从候选列表里选。\n"
            "  例：`{\"id\": 12, \"sections\": [{\"chunk_id\": 456, \"topic\": \"回滚步骤与校验点\", "
            "\"labels\": [{\"label\": \"" + (labels[0] if labels else "分类名") + "\", \"score\": 0.9}]}]}`\n"
            "  只写有把握的小节；省略 `sections` 与旧格式完全一样。"
        )
    else:
        section_rule = "- `sections` 可选（本次任务里没有小节编号，可省略）"
    if labels:
        category_rule = (
            "- `labels` **只能从下面这个候选列表里选**，`score` 取 0–1：\n"
            + chr(10).join("  - " + label for label in labels)
        )
    else:
        category_rule = (
            "- 本次**没有候选分类**：导入目录自动生成的「来源」分类不算你的分类，所以不要硬套。\n"
            "  请改用 `suggested_categories` 自由提议 2–5 个中文分类名：\n"
            '  `{{"suggested_categories": [{{"name": "运维", "reason": "这一节讲部署与回滚"}}]}}`\n'
            "  程序只把建议记下来，等你在界面里确认后才创建分类，不会自动改库。省略 `labels`。"
        )

    # The optional live-API section.  Kept out of the f-string below so its JSON/urllib braces need
    # no doubling.  It deliberately names *where* the credential comes from and never carries one:
    # a task package can be copied, emailed or archived, so a token in it would outlive its
    # revocation.  ``api_url`` is the only dynamic part, and it is a URL, not a secret.
    api_address_bullet = (
        f"- 本次导出时的地址：`{api_url}`。\n" if api_url else ""
    )
    api_section = (
        "## 本机 API（可选）\n"
        "\n"
        "**第一步：调用 `GET /v1/contract`**（可加 `?format=markdown`），按它返回的端点、"
        "参数、回复结构、错误码和推荐调用顺序操作；下面的内容只是这份 README 里的备份摘要。\n"
        "\n"
        "如果用户另外给了你一个访问令牌（token），你可以直接读取**实时**数据库，"
        "而不只是这份任务包：\n"
        "\n"
        "- 地址写在数据库文件旁边的 `api.json` 里（数据库是 `knowledge.db` 时，"
        "说明文件就是同目录的 `api.json`，其中 `url` 形如 `http://127.0.0.1:53194`）。"
        "端口每次启动可能不同，**以 `api.json` 里的 `url` 为准**。\n"
        f"{api_address_bullet}"
        "- 每个请求都要带 `Authorization: Bearer <token>` 头。令牌由用户在"
        "「设置 → 智能体访问」里创建，**不在本任务包里**，本文件也不会写入它。\n"
        "- 只读接口：`/v1/contract`（先读）、`/v1/whoami`、`/v1/taxonomy`、`/v1/vocabulary`、"
        "`/v1/documents`、`/v1/documents/<id>`、`/v1/documents/<id>/related`、"
        "`/v1/search?q=...`、`/v1/facets`。\n"
        "- **写入不是即时生效**：智能体写出的内容会先进入「待审核变更」，由用户在界面里"
        "逐条接受后才落到数据库，不会自动改库。\n"
        "- 本阶段批注接口尚未开放：`POST /v1/annotations` 现在返回 **501**；"
        "任何权限的令牌都不能直接改正文（内容变更始终走「变更提案」审阅）。\n"
        "- 没有令牌、令牌已吊销或已过期时，这些接口一律返回 401。\n"
        "- 如果 `api.json` 不存在或其中的 `url` 连不上，说明用户没有开启本机 API，"
        "按本任务包处理即可。\n"
        "\n"
        "把 `<url>` 和 `<token>` 换成实际值：\n"
        "\n"
        "```bash\n"
        'curl -H "Authorization: Bearer <token>" <url>/v1/contract\n'
        'curl -H "Authorization: Bearer <token>" <url>/v1/whoami\n'
        "```\n"
        "\n"
        "```python\n"
        "import json, urllib.request\n"
        'req = urllib.request.Request("<url>/v1/contract", '
        'headers={"Authorization": "Bearer <token>"})\n'
        "print(json.load(urllib.request.urlopen(req)))\n"
        "```\n"
        "\n"
    )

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
      "sections": [{{"chunk_id": 456, "topic": "这一小节的一句话主题", "labels": [{{"label": "{labels[0] if labels else '分类名'}", "score": 0.9}}]}}],
      "enrich": [{{"title": "补充说明", "text": "你建议补充进这篇文档的正文内容……"}}]
    }}
  ]
}}
```

## 小节编号（sections.json）

每个文档的小节（`chunk_id` / 标题路径 / 正文）写在同目录的 `sections.json` 里：

```json
{{"documents": {{"123": [{{"chunk_id": 456, "heading_path": "运维 > 回滚", "text": "正文……"}}]}}}}
```

## 规则

- `id` 必须使用输入文档的编号（目录里的文件名就是编号）：{", ".join(str(item) for item in document_ids[:12])}{" …" if len(document_ids) > 12 else ""}
- `summary` 一句话；`tags` 3–6 个短关键词；`entities` 填具体事实（系统、版本、文件、日期、人名）
{category_rule}
{section_rule}
- `enrich` 用来**提议补充正文**，每条一个 `{{"title", "text"}}`。它**不会直接改写文档**：
  会变成一条「变更提案」，由用户在界面里逐条审阅，接受后才写入并锁定，拒绝则什么都不会发生。
  例：`{{"documents": [{{"id": 12, "enrich": [{{"title": "补充说明", "text": "…"}}]}}]}}`
  请只写你确实有把握的补充；不要用 `enrich` 删改原文。
- 填不出来的字段就省略，不要编造
- 直接写 JSON 文件即可；也可以在 `{RESULT_DIRNAME}/` 下按文档编号分别写 `<id>.json`（程序两种都接受）

{api_section}## 怎么执行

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
    api_url: str | None = None,
) -> dict:
    """Write one task package and return where it went.

    Layout::

        pending/<task>/README.md          instructions, including the exact output path
        pending/<task>/task.json          machine-readable metadata
        pending/<task>/documents/<id>.md  one file per document
        pending/<task>/sections.json      per-document sections (chunk_id / heading / text)
        pending/<task>/out/               the agent writes result.json here

    A document dict may carry ``sections`` (see :func:`section_entries`). ``documents/<id>.md`` is
    still exactly the document text - the sections go to their own file so an agent that only reads
    the document is never confused by duplicated prose, and a human can still write results by hand
    without opening a second file.

    ``api_url`` is optional and is written to ``README.md`` / ``task.json`` as a URL only.  A token
    is never passed here and never written to the package: the user hands the credential over
    separately, so an archived task cannot outlive a revoked token.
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
    sections_by_document: dict[int, list[dict]] = {}
    for document in documents:
        try:
            identifier_int = int(document.get("id"))
        except (TypeError, ValueError):
            continue
        text = str(document.get("text") or "")
        (documents_dir / f"{identifier_int}.md").write_text(text, encoding="utf-8")
        written.append(identifier_int)
        entries = [
            {
                "chunk_id": int(section.get("chunk_id")),
                "heading_path": str(section.get("heading_path") or ""),
                "text": str(section.get("text") or "")[:MAX_SECTION_CHARS],
            }
            for section in (document.get("sections") or [])
            if isinstance(section, dict) and section.get("chunk_id") is not None
        ][:MAX_SECTIONS]
        if entries:
            sections_by_document[identifier_int] = entries

    if sections_by_document:
        (folder / "sections.json").write_text(
            json.dumps({"documents": sections_by_document}, ensure_ascii=False, indent=1),
            encoding="utf-8",
        )

    (folder / "README.md").write_text(
        _task_readme(
            task,
            labels,
            written,
            output_dir / RESULT_FILENAME,
            sections_by_document,
            api_url=api_url,
        ),
        encoding="utf-8",
    )
    (folder / "task.json").write_text(
        json.dumps(
            {
                "task": task,
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "labels": labels,
                "document_ids": written,
                "output": str((output_dir / RESULT_FILENAME).resolve()),
                # The live API's base URL, when it was running - never a token.  An agent can use
                # it to read the database over HTTP; the credential is supplied by the user.
                "api_url": api_url,
                # Machine-readable section ids only (no text): enough for a tool to validate a
                # section answer without duplicating sections.json.
                "sections": {
                    str(document_id): [
                        {"chunk_id": item["chunk_id"], "heading_path": item["heading_path"]}
                        for item in entries
                    ]
                    for document_id, entries in sections_by_document.items()
                },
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


def result_files(task_folder: Path) -> list[str]:
    """The JSON files an agent has written for a task (empty means "still waiting")."""
    output_dir = Path(task_folder) / RESULT_DIRNAME
    if not output_dir.is_dir():
        return []
    return [str(path) for path in sorted(output_dir.glob("*.json")) if path.is_file()]


def result_scanner_snippet() -> str:
    """Shown in settings: what the queue looks like on disk."""
    root = queue_root()
    return (
        f"任务目录：{root}\n"
        f"  待处理：{root / PENDING_DIRNAME}\\<任务>\\  （agent 读 documents/，写 out/{RESULT_FILENAME}）\n"
        f"  已吸收：{root / PROCESSED_DIRNAME}\\\n"
        "程序启动、刷新或点击「吸收智能体结果」时扫描一次：吸收只暂存条目，任务移到 processed 作为审计记录，接受后才写入知识库。"
    )
