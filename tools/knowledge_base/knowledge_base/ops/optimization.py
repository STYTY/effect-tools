"""The optimisation-suggestion loop: the agent's advice, reviewed before it is recorded.

The feature exists because a code agent that has read ``GET /v1/implementation`` is the party best
placed to notice what the knowledge base is missing - but it must never be able to change the
library by saying so. The rule is therefore the same one the rest of the agent surface follows:

* ``submit_optimization_suggestion`` only **stages** the item (``staged_changes``,
  ``kind = 'suggestion'``). No live row is written.
* accepting a staged suggestion writes exactly one row to ``optimization_suggestions``; rejecting
  one writes nothing and is remembered by the staging fingerprint, so a re-sent suggestion is not
  proposed again.
* ``implemented`` is a later state of an accepted row, set by the user after the change actually
  lands. It is not a second review step and it never writes anything else.

Why the suggestion is staged in ``staged_changes`` rather than in a private table: the review gate
is the property, not the table. Keeping one staging area means the same 待审核变更 surface, the
same fingerprint memory and the same accept/reject code apply, and the 优化建议 dialog is a
purpose-built view over the same rows rather than a second workflow with its own edge cases.

Cost classes: every operation here is **light**. Staging is one INSERT and (at most) one batch
INSERT; accepting one suggestion writes one row on a small table; there is no model and no scan.
A batch of suggestions accepted at once is still a handful of single-row writes - the heavy thread
exists for imports, analysis and content proposals, not for this.
"""

from __future__ import annotations

import json
import threading

from knowledge_base.ops.registry import Progress, op

#: The ``staged_changes.kind`` this module owns. Accepting one of these writes a live row.
SUGGESTION_KIND = "suggestion"

#: Field caps. They are enforced here, not only in the HTTP layer, because the same operations are
#: reachable from the UI and from a test without an HTTP request in between.
MAX_AREA_CHARS = 40
MAX_TITLE_CHARS = 200
MAX_TEXT_CHARS = 2_000

#: ``severity`` is a three-value scale rather than free text: the dialog sorts by it and the API
#: documents it, and an unrecognised word would only ever be displayed, never acted on.
SEVERITIES = ("low", "medium", "high")
SEVERITY_LABELS = {"low": "低", "medium": "中", "high": "高"}

#: The states the review surface distinguishes. ``pending`` and ``rejected`` come from the staging
#: table (no live row exists); ``accepted`` and ``implemented`` come from the live table.
SUGGESTION_STATUSES = ("pending", "accepted", "rejected", "implemented")


def clean_field(value: object, limit: int) -> str:
    """One suggestion field: stripped, ``\\r\\n`` normalised, and capped.

    Newlines are kept because ``detail`` and ``evidence`` read as prose; the cap is what stops one
    request from turning a review row into an unbounded blob.
    """
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    return text[: int(limit)]


def clean_severity(value: object) -> str:
    """``low``/``medium``/``high``; anything else becomes ``medium``, never a silent drop."""
    text = str(value or "").strip().lower()
    return text if text in SEVERITIES else "medium"


def _payload_dict(raw: object) -> dict:
    """The staged ``payload`` JSON as a dict; a corrupt value degrades to ``{}``."""
    if isinstance(raw, dict):
        return raw
    text = str(raw or "").strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


class OptimizationOps:
    """Stage, list, accept, reject and mark-implemented the agent's suggestions."""

    # ------------------------------------------------------------------ helpers

    def _suggestion_staged_rows(
        self, *, states: list[str] | None = None, limit: int = 500
    ) -> list[dict]:
        """Every staged suggestion in the requested states, newest first."""
        wanted = states if states is not None else ["pending"]
        rows = [
            row
            for row in self.db.staged_items(states=wanted)
            if str(row["kind"]) == SUGGESTION_KIND
        ]
        rows.sort(key=lambda row: int(row["id"]), reverse=True)
        return [dict(row) for row in rows[: int(limit)]]

    @staticmethod
    def _suggestion_item(row: dict) -> dict:
        """One suggestion as the API and the dialog read it, whichever table it came from."""
        staged = "doc_id" in row or "fingerprint" in row
        if staged:
            payload = _payload_dict(row.get("payload"))
            status = str(row.get("state") or "pending")
            return {
                "id": int(row["id"]),
                "staged_id": int(row["id"]),
                "live_id": None,
                "area": str(row.get("dimension") or ""),
                "title": str(row.get("value") or ""),
                "detail": str(payload.get("detail") or ""),
                "evidence": str(payload.get("evidence") or ""),
                "expected_effect": str(payload.get("expected_effect") or ""),
                "severity": clean_severity(payload.get("severity")),
                "severity_label": SEVERITY_LABELS[clean_severity(payload.get("severity"))],
                "status": status,
                "status_label": {
                    "pending": "待确认",
                    "accepted": "已接受",
                    "rejected": "已拒绝",
                }.get(status, status),
                "source": "agent",
                "created_at": str(row.get("created_at") or ""),
                "reviewed_at": "",
                "fingerprint": str(row.get("fingerprint") or ""),
                "actions": ["accept", "reject"] if status == "pending" else [],
            }
        status = str(row.get("status") or "accepted")
        return {
            "id": int(row["id"]),
            "staged_id": None,
            "live_id": int(row["id"]),
            "area": str(row.get("area") or ""),
            "title": str(row.get("title") or ""),
            "detail": str(row.get("detail") or ""),
            "evidence": str(row.get("evidence") or ""),
            "expected_effect": "",
            "severity": clean_severity(row.get("severity")),
            "severity_label": SEVERITY_LABELS[clean_severity(row.get("severity"))],
            "status": status,
            "status_label": {"accepted": "已接受", "implemented": "已实现"}.get(status, status),
            "source": str(row.get("source") or "agent"),
            "created_at": str(row.get("created_at") or ""),
            "reviewed_at": str(row.get("reviewed_at") or ""),
            "fingerprint": "",
            "actions": ["implement"] if status == "accepted" else [],
        }

    def _suggestion_counts(self) -> dict[str, int]:
        """The four states, each read from the table that actually holds it."""
        staged = self.db.staged_state_counts()
        live = self.db.optimization_suggestion_counts()
        return {
            "pending": int(staged.get(f"{SUGGESTION_KIND}:pending", 0)),
            "rejected": int(staged.get(f"{SUGGESTION_KIND}:rejected", 0)),
            "accepted": int(live.get("accepted", 0)),
            "implemented": int(live.get("implemented", 0)),
        }

    def _accepted_expected_effects(self) -> dict[tuple[str, str], str]:
        """``(area, title) -> expected_effect`` for accepted suggestions, from their staging row.

        ``optimization_suggestions`` has no ``expected_effect`` column (its shape is fixed by the
        feature contract), but the staged row that was accepted still carries the whole payload.
        The staging identity is (kind, area, title), so the lookup is exact: one accepted staged
        row per accepted live row - which is what lets the dialog show the expected effect for an
        accepted suggestion instead of losing it at the moment of acceptance.
        """
        effects: dict[tuple[str, str], str] = {}
        for row in self.db.staged_items(states=["accepted"]):
            if str(row["kind"]) != SUGGESTION_KIND:
                continue
            payload = _payload_dict(dict(row).get("payload"))
            effects[(str(row["dimension"]), str(row["value"]))] = str(
                payload.get("expected_effect") or ""
            )
        return effects

    def _suggestion_list_payload(self, status: str = "pending") -> dict:
        """The list every operation in this module returns, so a caller never re-queries."""
        wanted = str(status or "pending").strip().lower()
        if wanted not in SUGGESTION_STATUSES + ("all",):
            wanted = "pending"
        if wanted == "all":
            staged = self._suggestion_staged_rows(states=["pending", "rejected"])
            live = [dict(row) for row in self.db.optimization_suggestions(limit=500)]
            items = [self._suggestion_item(row) for row in staged + live]
            order = {key: index for index, key in enumerate(SUGGESTION_STATUSES)}
            items.sort(
                key=lambda item: (
                    order.get(item["status"], len(order)),
                    -int(item["live_id"] or item["staged_id"] or 0),
                )
            )
        elif wanted in ("pending", "rejected"):
            items = [
                self._suggestion_item(row)
                for row in self._suggestion_staged_rows(states=[wanted])
            ]
        else:
            items = [
                self._suggestion_item(dict(row))
                for row in self.db.optimization_suggestions(status=wanted)
            ]
        if wanted in ("accepted", "implemented", "all"):
            effects = self._accepted_expected_effects()
            for item in items:
                if item.get("live_id"):
                    item["expected_effect"] = effects.get(
                        (item["area"], item["title"]), item.get("expected_effect") or ""
                    )
        counts = self._suggestion_counts()
        return {
            "status": wanted,
            "suggestions": items,
            "items": items,
            "count": len(items),
            "counts": counts,
            "total": sum(counts.values()),
            "severities": [
                {"key": key, "label": SEVERITY_LABELS[key]} for key in SEVERITIES
            ],
            "statuses": [
                {"key": key, "label": label}
                for key, label in (
                    ("pending", "待确认"),
                    ("accepted", "已接受"),
                    ("rejected", "已拒绝"),
                    ("implemented", "已实现"),
                )
            ],
        }

    # ------------------------------------------------------------------ reads

    @op("optimization_suggestions")
    def _op_optimization_suggestions(
        self, args: dict, progress: Progress, cancel: threading.Event
    ) -> dict:
        """The list, by status: pending/rejected from staging, accepted/implemented from the table."""
        del progress, cancel
        return self._suggestion_list_payload(str(args.get("status") or "pending"))

    @op("optimization_counts")
    def _op_optimization_counts(
        self, args: dict, progress: Progress, cancel: threading.Event
    ) -> dict:
        """Just the numbers, for the toolbar counter and the dialog header."""
        del args, progress, cancel
        counts = self._suggestion_counts()
        return {
            "counts": counts,
            # The button's number is the actionable one: things still waiting for a decision.
            "pending": counts["pending"],
            "total": sum(counts.values()),
        }

    # ------------------------------------------------------------------ writes

    @op("submit_optimization_suggestion")
    def _op_submit_optimization_suggestion(
        self, args: dict, progress: Progress, cancel: threading.Event
    ) -> dict:
        """Stage one suggestion. **No live row is written here.**

        The staging batch is named after the stable fingerprint rather than after the HTTP request:
        re-sending the same suggestion (same area + title) reuses its batch and, thanks to the
        staging UNIQUE key, does not create a second row. A previously rejected suggestion is
        returned as ``remembered`` and never staged again - that is the whole point of remembering
        the refusal.
        """
        del progress, cancel
        area = clean_field(args.get("area"), MAX_AREA_CHARS)
        title = clean_field(args.get("title"), MAX_TITLE_CHARS)
        if not area:
            raise ValueError("area is required")
        if not title:
            raise ValueError("title is required")
        severity = clean_severity(args.get("severity"))
        detail = clean_field(args.get("detail"), MAX_TEXT_CHARS)
        evidence = clean_field(args.get("evidence"), MAX_TEXT_CHARS)
        expected_effect = clean_field(args.get("expected_effect"), MAX_TEXT_CHARS)

        fingerprint = self.db.staged_fingerprint(0, 0, SUGGESTION_KIND, area, title)
        batch_id = int(self.db.staged_batch(f"suggestion-{fingerprint[:12]}", source="agent"))
        result = self.db.stage_change(
            batch_id=batch_id,
            doc_id=0,
            chunk_id=0,
            kind=SUGGESTION_KIND,
            dimension=area,
            value=title,
            payload={
                "detail": detail,
                "evidence": evidence,
                "severity": severity,
                "expected_effect": expected_effect,
            },
        )
        # Read the row back rather than guessing: an ``INSERT OR IGNORE`` of an item that is
        # already staged reports "staged" from the store, and the caller deserves the real state.
        candidates = [
            row
            for row in self.db.staged_items(states=None)
            if int(row["batch_id"]) == batch_id and str(row["kind"]) == SUGGESTION_KIND
        ]
        suggestion = (
            self._suggestion_item(dict(candidates[0]))
            if result == "staged" and candidates
            else None
        )
        payload = self._suggestion_list_payload("pending")
        return {
            "staged": result == "staged" and suggestion is not None,
            "result": result,
            "fingerprint": fingerprint,
            "batch_id": batch_id,
            "suggestion": suggestion,
            **payload,
        }

    @op("optimization_accept")
    def _op_optimization_accept(
        self, args: dict, progress: Progress, cancel: threading.Event
    ) -> dict:
        """Accept staged suggestions: one live ``optimization_suggestions`` row per item.

        The write itself goes through the same per-item path as 待审核变更
        (:meth:`StagingOps._apply_item`), so accepting here and accepting there cannot diverge.
        Only a still-``pending`` row is applied, which is what makes a double accept a no-op.
        """
        del progress, cancel
        wanted = [int(item) for item in (args.get("ids") or [])]
        rows = [
            row
            for row in self._suggestion_staged_rows(states=["pending"])
            if not wanted or int(row["id"]) in set(wanted)
        ]
        accepted = 0
        failed = 0
        failures: list[str] = []
        for row in rows:
            item = self._staged_payload(row)
            outcome, detail = self._apply_item(item)
            if outcome == "accepted":
                self.db.set_staged_state([item["id"]], "accepted")
                accepted += 1
            elif outcome == "already":
                self.db.set_staged_state([item["id"]], "already_present")
            else:
                failed += 1
                failures.append(f"{item['value']}：{detail}")
            self.db.close_batch_if_reviewed(item["batch_id"])
        return {
            "accepted": accepted,
            "failed": failed,
            "failures": failures,
            **self._suggestion_list_payload("all"),
        }

    @op("optimization_reject")
    def _op_optimization_reject(
        self, args: dict, progress: Progress, cancel: threading.Event
    ) -> dict:
        """Refuse staged suggestions: nothing is written, the refusal is remembered."""
        del progress, cancel
        wanted = [int(item) for item in (args.get("ids") or [])]
        rows = [
            row
            for row in self._suggestion_staged_rows(states=["pending"])
            if not wanted or int(row["id"]) in set(wanted)
        ]
        rejected = 0
        for row in rows:
            item = self._staged_payload(row)
            self.db.remember_rejection(item["fingerprint"], reason="review-rejected")
            self.db.set_staged_state([item["id"]], "rejected")
            self.db.close_batch_if_reviewed(item["batch_id"])
            rejected += 1
        return {"rejected": rejected, **self._suggestion_list_payload("all")}

    @op("optimization_implement")
    def _op_optimization_implement(
        self, args: dict, progress: Progress, cancel: threading.Event
    ) -> dict:
        """Mark one accepted suggestion ``implemented``. Only ``accepted`` rows may move."""
        del progress, cancel
        suggestion_id = int(args.get("id") or 0)
        row = self.db.optimization_suggestion(suggestion_id) if suggestion_id else None
        changed = 0
        if row is not None and str(row["status"]) == "accepted":
            changed = self.db.set_optimization_status(suggestion_id, "implemented")
        return {
            "implemented": bool(changed),
            "id": suggestion_id,
            **self._suggestion_list_payload("all"),
        }
