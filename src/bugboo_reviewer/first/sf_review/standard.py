"""Produce revision-bound, advisory review decisions and reader-facing feedback."""

import hashlib
import json
import re


RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3}
SENSITIVE = re.compile(
    r"-----BEGIN (?:[A-Z ]+ )?PRIVATE KEY-----|"
    r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[A-Z0-9]{16})\b|"
    r"\b(?:api[_-]?key|access[_-]?token|password|secret)\s*[=:]\s*['\"][^'\"]{8,}['\"]|"
    r"\bBearer\s+[a-z0-9._~+/=-]{12,}", re.I
)


def safe_text(value):
    """Prevent involuntary mentions, conceal recognized credentials and remove UI control characters."""
    value = str(value)
    if SENSITIVE.search(value):
        return "[Sensitive material withheld for private review.]"
    value = re.sub(r"[\x00-\x08\x0b-\x1f\x7f\u202a-\u202e\u2066-\u2069]", "", value)
    value = re.sub(r"!\[([^\]]*)\]\([^\n]+?\)", r"[image omitted: \1]", value)
    value = re.sub(r"<(?=/?(?:img|iframe|script|object|embed)\b)", "&lt;", value, flags=re.I)
    return re.sub(r"(?<![\w.])@(?=[\w-])", "@\u200b", value)


def public_comment(item):
    safe = dict(item)
    if any(SENSITIVE.search(str(safe.get(key, ""))) for key in ("title", "body", "suggestion")):
        safe.update(title="Review sensitive material privately",
                    body="Inspect the cited change through the repository’s private reporting channel.",
                    suggestion=None)
    else:
        for key in ("title", "body", "suggestion"):
            if isinstance(safe.get(key), str):
                safe[key] = safe_text(safe[key])
    return safe


def decision(out, code, *, head, base, verified, ci_only=False):
    """A model assessment cannot authenticate a repository permission or execute an action."""
    findings = []
    for c in out["comments"]:
        item = {key: c.get(key) for key in ("path", "side", "severity", "title", "body")}
        item.update(kind="defect", line=c.get("start_line"), end_line=c.get("end_line"))
        encoded = json.dumps(item, sort_keys=True, ensure_ascii=True).encode()
        item["id"] = hashlib.sha256(encoded).hexdigest()[:20]
        item["evidence"] = "reviewed_against_change" if verified else "unverified_candidate"
        item["disposition"] = (
            "address_before_merge" if verified and item["severity"] in {"critical", "high"}
            else "review_requested" if verified else "needs_verification"
        )
        findings.append(item)
    findings.sort(key=lambda f: (RANK.get(f["severity"], 9), f["path"], f["line"] or 0))
    notes = []
    for note in (code or {}).get("notes", ()):
        if SENSITIVE.search(note["quote"]) or SENSITIVE.search(note["text"]):
            continue
        notes.append({**note, "text": safe_text(note["text"]), "quote": safe_text(note["quote"]),
                      "disposition": "non_blocking", "evidence": "anchored_observation"})
    state = out["status"]
    if any(f["disposition"] == "address_before_merge" for f in findings):
        rec = "request_changes"
    elif out.get("error") or state == "partial":
        rec = "incomplete"
    elif ci_only:
        rec = "ci_assessment_only"
    elif state == "nothing_to_review":
        rec = "no_change"
    elif not verified:
        rec = "needs_verification"
    elif findings:
        rec = "comment"
    else:
        rec = "no_objection_in_reviewed_scope"
    return {"standard_version": 1, "revision": head, "base": base, "coverage": state,
            "recommendation": rec, "findings": findings, "notes": notes}


LABEL = {"request_changes": "Changes requested", "incomplete": "Review incomplete",
         "ci_assessment_only": "CI evidence assessed", "no_change": "No reviewable change",
         "needs_verification": "Verification needed", "comment": "Comments for the author",
         "no_objection_in_reviewed_scope": "No objection in the reviewed scope"}


def summary(editorial):
    parts = [LABEL[editorial["recommendation"]] + "."]
    n = len(editorial["findings"])
    if n:
        parts.append(f"{n} finding{'s' if n != 1 else ''}.")
    if editorial["coverage"] == "partial" and editorial["recommendation"] != "incomplete":
        parts.append("Part of the change still needs review.")
    for note in editorial["notes"]:
        path = safe_text(note["path"])
        # Quote file names as plain text and keep all feedback within the summary.
        ref = json.dumps(path, ensure_ascii=False)
        parts.append(f"{note['kind'].capitalize()} ({ref}, {note['side']} line {note['line']}): {note['text']}")
    return "\n\n".join(parts)
