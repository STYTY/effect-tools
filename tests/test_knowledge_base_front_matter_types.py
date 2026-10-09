"""Front matter that YAML types as something other than a string must not break an import.

Regression: ``store.insert_document`` did ``json.dumps(front_matter, ...)`` on whatever PyYAML
returned. YAML resolves an unquoted ``date: 2026-10-08`` to a ``datetime.date``, and ``json.dumps``
has no encoder for that, so the document raised ``TypeError: Object of type date is not JSON
serializable`` and the whole import failed. Any file with a dated front matter - which is most
notes - could not be ingested at all.

Why the existing tests missed it: they asserted on ``split_front_matter`` (the parse) and on
``front_matter={}`` (the store) separately. Nothing imported a file whose front matter contained a
value that is not a string, which is exactly the seam between the two.
"""
from __future__ import annotations

import datetime
import pathlib
import sys
import threading
from pathlib import Path
from typing import Iterator

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools" / "knowledge_base"))

from knowledge_base.chunker import split_front_matter  # noqa: E402
from knowledge_base.service import BackendService  # noqa: E402

#: Unquoted, so YAML types it as a date - the case that used to raise.
DATED = """---
title: 网络变更
date: 2026-10-08
tags: [network, ops]
count: 3
ratio: 0.75
draft: false
---

# 网络变更

正文内容。
"""

QUOTED = """---
title: 网络变更
date: "2026-10-08"
---

# 网络变更

正文内容。
"""

NESTED = """---
title: 嵌套元数据
owner:
  name: 张伟
  since: 2026-01-15
tags: [a, b]
---

# 嵌套元数据

正文内容。
"""


def _run(service: BackendService, op: str, **args):
    return service.dispatch(op, args, lambda *_: None, threading.Event())


@pytest.fixture()
def env(tmp_path: Path) -> Iterator[tuple[BackendService, Path]]:
    docs = tmp_path / "docs"
    docs.mkdir(parents=True)
    service = BackendService(str(tmp_path / "fm.db"))
    service.db.set_meta("agent_queue", str(tmp_path / "queue"))
    try:
        yield service, docs
    finally:
        service.close()


def test_yaml_really_does_produce_a_date_object() -> None:
    """Pin the premise, so this test fails loudly if a YAML change makes the case moot."""
    metadata, _body, _consumed = split_front_matter(DATED)
    assert isinstance(metadata["date"], datetime.date), (
        f"expected a date object, got {type(metadata['date'])!r} - if PyYAML stopped resolving "
        f"timestamps, this bug class is gone and the encoder below can be reconsidered"
    )
    assert isinstance(metadata["count"], int)
    assert isinstance(metadata["draft"], bool)


def test_a_dated_front_matter_imports(env) -> None:
    """The regression itself: this used to raise instead of indexing the document."""
    service, docs = env
    (docs / "dated.md").write_text(DATED, encoding="utf-8", newline="\n")

    result = _run(service, "import", roots=[str(docs)], no_embed=True)

    assert result.get("totals", {}).get("added") == 1, result
    documents = service.db.all_documents()
    assert len(documents) == 1


def test_the_stored_metadata_is_json_and_readable(env) -> None:
    """The blob has to stay valid JSON: ``_tags_from_front_matter`` parses it back."""
    service, docs = env
    (docs / "dated.md").write_text(DATED, encoding="utf-8", newline="\n")
    _run(service, "import", roots=[str(docs)], no_embed=True)

    row = service.db.query("SELECT front_matter FROM documents")[0]

    import json

    parsed = json.loads(row["front_matter"])
    assert parsed["title"] == "网络变更"
    # the date survives as text, in its original form rather than a re-formatted one
    assert parsed["date"] == "2026-10-08", parsed
    assert parsed["tags"] == ["network", "ops"]
    assert parsed["count"] == 3
    assert parsed["ratio"] == 0.75
    assert parsed["draft"] is False


def test_a_quoted_date_still_reads_as_a_string(env) -> None:
    """Quoting is the author's way of saying "this is text"; it must not be re-typed."""
    service, docs = env
    (docs / "quoted.md").write_text(QUOTED, encoding="utf-8", newline="\n")
    _run(service, "import", roots=[str(docs)], no_embed=True)

    import json

    row = service.db.query("SELECT front_matter FROM documents")[0]
    assert json.loads(row["front_matter"])["date"] == "2026-10-08"


def test_nested_metadata_with_a_date_imports(env) -> None:
    """A date nested one level down went through the same encoder."""
    service, docs = env
    (docs / "nested.md").write_text(NESTED, encoding="utf-8", newline="\n")

    result = _run(service, "import", roots=[str(docs)], no_embed=True)

    assert result.get("totals", {}).get("added") == 1, result
    import json

    row = service.db.query("SELECT front_matter FROM documents")[0]
    parsed = json.loads(row["front_matter"])
    assert parsed["owner"]["since"] == "2026-01-15", parsed


def test_the_document_body_is_intact_after_a_typed_front_matter(env) -> None:
    """The fix must not eat content: the body is what gets indexed and exported."""
    service, docs = env
    (docs / "dated.md").write_text(DATED, encoding="utf-8", newline="\n")
    _run(service, "import", roots=[str(docs)], no_embed=True)

    chunks = service.db.chunks_for_document(service.db.all_documents()[0].id)
    text = "\n".join(chunk.body for chunk in chunks)
    assert "正文内容" in text
    assert "title: 网络变更" not in text, "the front matter leaked into the indexed body"
