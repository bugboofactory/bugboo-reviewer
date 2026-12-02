"""Compare local native reports when an author disputes a review finding."""

import argparse
import hashlib
import json
import os
import re
import stat
import sys


REVISION = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
FINDING = re.compile(r"[0-9a-f]{20}\Z")
CONTENT = ("kind", "path", "side", "line", "end_line", "severity", "title", "body")
REPORT_LIMIT = 8 * 1024 * 1024
EVIDENCE_LIMIT = 64 * 1024
RESPONSES = {
    "prior_finding_missing_or_ambiguous": "The earlier report needs a unique matching finding before the dispute can be resolved.",
    "different_review_bases": "The reports use different bases. A reviewer needs to reconcile the change ranges.",
    "explicit_retraction_as_invalid": "The supplied human decision withdraws the finding as invalid for the cited revision.",
    "incomplete_or_unverified_review": "One report has insufficient coverage for a decision. A reviewer should assess the submitted evidence.",
    "fresh_review_unconfirmed_on_same_revision": "Both reports cite the same revision. A reviewer should assess the submitted evidence.",
    "current_finding_absent_or_ambiguous": "A reviewer should check whether the finding moved, was fixed, or was incorrect.",
    "finding_lacks_verified_anchored_evidence": "A reviewer should inspect the underlying evidence and anchor.",
    "finding_content_or_anchor_changed": "The two findings differ. A reviewer should compare what each one establishes.",
    "same_verified_finding_at_current_revision": "The current review verified the same finding at the same anchor. The author's evidence is available for human assessment.",
}


class InputError(ValueError):
    """An unusable local input. Messages may be displayed without revealing file contents."""


def _read(path, limit, label):
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise InputError(f"{label} must be a local regular file")
            data = stream.read(limit + 1)
    except OSError:
        raise InputError(f"could not read {label}") from None
    if len(data) > limit or not data.strip():
        raise InputError(f"{label} is empty or exceeds its byte limit")
    return data


def _unique_keys(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise InputError("duplicate keys in JSON input")
    return obj


def _object(data, label):
    try:
        obj = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_keys)
    except (ValueError, UnicodeError, RecursionError):
        raise InputError(f"invalid {label} JSON") from None
    if not isinstance(obj, dict):
        raise InputError(f"{label} must be a JSON object")
    return obj


def _report(data):
    report = _object(data, "report")
    ed = report.get("editorial")
    if not isinstance(ed, dict) or not isinstance(ed.get("findings"), list):
        raise InputError("report lacks native editorial findings")
    for key in ("revision", "base"):
        if not isinstance(ed.get(key), str) or not REVISION.fullmatch(ed[key]):
            raise InputError("report lacks a full Git revision or base")
    if any(not isinstance(row, dict) for row in ed["findings"]):
        raise InputError("invalid report finding")
    return report, ed


def _complete(report, editorial):
    coverage = report.get("coverage")
    return (report.get("status") == "complete"
            and isinstance(coverage, dict) and coverage.get("state") == "complete"
            and editorial.get("coverage", "complete") == "complete"
            and not report.get("error") and not report.get("skipped")
            and editorial.get("recommendation") in ("request_changes", "comment", "no_objection_in_reviewed_scope"))


def _verified(row):
    line, end = row.get("line"), row.get("end_line", row.get("line"))
    return (row.get("kind") == "defect" and row.get("evidence") == "reviewed_against_change"
            and row.get("disposition") in ("address_before_merge", "review_requested")
            and row.get("side") in ("LEFT", "RIGHT")
            and type(line) is int and type(end) is int and 1 <= line <= end
            and row.get("severity") in ("critical", "high", "medium", "low")
            and row.get("title") != "Review sensitive material privately"
            and all(isinstance(row.get(k), str) and row[k].strip() for k in ("title", "body", "path")))


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def compare(previous, current, finding, evidence, human_decision=None):
    """Compare two supplied JSON reports. Evidence is opaque and its contents stay private."""
    if not isinstance(finding, str) or not FINDING.fullmatch(finding):
        raise InputError("finding must be a native 20-character lowercase hexadecimal ID")
    if not isinstance(evidence, bytes) or not evidence.strip() or len(evidence) > EVIDENCE_LIMIT:
        raise InputError("evidence is empty or exceeds its byte limit")
    prior_report, prior = _report(previous)
    latest_report, latest = _report(current)
    binding = {"finding": finding, "base": prior["base"], "previous_revision": prior["revision"],
               "current_revision": latest["revision"], "previous_report_sha256": _digest(previous),
               "current_report_sha256": _digest(current), "evidence_sha256": _digest(evidence)}
    receipt = {"version": 1, **binding, "current_base": latest["base"],
               "disposition": "needs_human_recheck", "basis": "report_comparison",
               "author_evidence": "received_for_human_review"}
    before = [row for row in prior["findings"] if row.get("id") == finding]
    after = [row for row in latest["findings"] if row.get("id") == finding]

    if human_decision is not None:
        record = _object(human_decision, "decision")
        if (record.get("version") != 1 or type(record.get("version")) is not int
                or record.get("decision") != "retract_as_invalid"
                or not isinstance(record.get("reason"), str) or not record["reason"].strip()
                or any(record.get(k) != v for k, v in binding.items())):
            raise InputError("decision lacks an explicit retraction, reason, or matching evidence and report bindings")
    if len(before) != 1:
        receipt["reason"] = "prior_finding_missing_or_ambiguous"
    elif prior["base"] != latest["base"]:
        receipt["reason"] = "different_review_bases"
    elif human_decision is not None:
        receipt.update(disposition="retracted", basis="supplied_human_decision", reason="explicit_retraction_as_invalid",
                       author_evidence="addressed_by_supplied_decision", decision_sha256=_digest(human_decision))
    elif not (_complete(prior_report, prior) and _complete(latest_report, latest)):
        receipt["reason"] = "incomplete_or_unverified_review"
    elif prior["revision"] == latest["revision"]:
        receipt["reason"] = "fresh_review_unconfirmed_on_same_revision"
    elif len(after) != 1:
        receipt["reason"] = "current_finding_absent_or_ambiguous"
    elif not (_verified(before[0]) and _verified(after[0])):
        receipt["reason"] = "finding_lacks_verified_anchored_evidence"
    elif any(before[0].get(k) != after[0].get(k) for k in CONTENT):
        receipt["reason"] = "finding_content_or_anchor_changed"
    else:
        receipt.update(disposition="retained", reason="same_verified_finding_at_current_revision")
    receipt["response"] = RESPONSES[receipt["reason"]]
    return receipt


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, epilog=(
        "An optional local human decision is a JSON object with version 1, decision "
        "'retract_as_invalid', a nonempty reason, and these exact fields copied from a comparison receipt: "
        "finding, base, previous_revision, current_revision, previous_report_sha256, "
        "current_report_sha256, evidence_sha256. It records an explicit decision without authenticating a reviewer."))
    parser.add_argument("--previous", required=True, help="previous native standalone report JSON")
    parser.add_argument("--current", required=True, help="current native standalone report JSON")
    parser.add_argument("--finding", required=True, help="finding ID from the previous report")
    parser.add_argument("--evidence", required=True, help="local author submission, up to 64 KiB")
    parser.add_argument("--decision", help="separate, explicitly supplied local human decision JSON")
    args = parser.parse_args(argv)
    try:
        result = compare(_read(args.previous, REPORT_LIMIT, "previous report"),
                         _read(args.current, REPORT_LIMIT, "current report"), args.finding,
                         _read(args.evidence, EVIDENCE_LIMIT, "evidence"),
                         _read(args.decision, 16384, "decision") if args.decision else None)
    except InputError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

