"""Native review-engine contract and an equivalent standalone Git entry point."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time

from . import NAME, VERSION
from .ci import assess
from .engine import ReviewConfig
from .impact import review, search_head
from .provider import ChatProvider, ModelOutputError, ProviderError, structured_enabled
from .repo import load_change
from .standard import decision, public_comment, safe_text, summary


def read_text(path, budget=12000, *, strict=False):
    if not path:
        return ""
    with Path(path).open("rb") as stream:
        data = stream.read(budget + 1)
    if len(data) > budget and strict:
        raise ValueError("Input exceeds its configured limit")
    text = data[:budget].decode("utf-8", errors="replace")
    return text + ("\n[Excerpt ends here.]" if len(data) > budget else "")


def save(path, data):
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w", dir=out.parent, encoding="utf-8", delete=False
    ) as f:
        name = f.name
        try:
            json.dump(data, f, ensure_ascii=True, allow_nan=False)
            f.write("\n")
        except BaseException:
            os.unlink(name)
            raise
    try:
        os.replace(name, out)
    finally:
        Path(name).unlink(missing_ok=True)


def rules_for(q):
    spec = q.get("rules") or {}
    texts = [read_text(path, 256000) for path in spec.get("guides", [])]
    learned = spec.get("learned")
    if learned and Path(learned).is_file():
        data = json.loads(read_text(learned, 512000, strict=True))
        selected = [
            {"scope": r.get("path", ""), "rule": r.get("rule", "")}
            for r in data.get("rules", [])
            if isinstance(r, dict)
            and (r.get("status") == "promoted" or spec.get("learned_trial") is True)
        ]
        texts.append(json.dumps(selected))
    return "\n".join(texts)


def fingerprint(q):
    digest = hashlib.sha256()
    for f in sorted(Path(__file__).parent.glob("*.py")):
        digest.update(f.name.encode() + b"\0" + f.read_bytes())
    spec = q.get("rules") or {}
    # Include complete input content even when only an excerpt fits in a model call.
    paths = list(spec.get("guides", [])) + [
        spec.get("learned"),
        q.get("plan_file"),
        q.get("background"),
    ]
    for path in paths:
        if path and Path(path).is_file():
            with Path(path).open("rb") as stream:
                for block in iter(lambda: stream.read(65536), b""):
                    digest.update(block)
        digest.update(b"\0")
    names = (
        "SF_MODEL",
        "SF_MODEL_BASE_URL",
        "SF_MODEL_MAX_OUTPUT_TOKENS",
        "SF_MODEL_JSON_MODE",
        "SF_MODEL_THINKING",
        "SF_MODEL_TOKEN_PARAMETER",
        "SF_MODEL_TEMPERATURE",
        "SF_REVIEW_CALLS",
        "SF_REVIEW_VERIFY",
        "SF_REVIEW_SECONDS",
        "SF_REVIEW_CHUNK_CHARS",
        "SF_REVIEW_READS",
        "SF_REVIEW_GUIDANCE_CHARS",
        "SF_MODEL_STRUCTURED",
        "SF_REVIEW_RECONSIDER",
    )
    values = {k: os.environ.get(k) for k in names}
    values.update(
        rules=rules_for(q),
        effort=q.get("effort"),
        exclude=q.get("exclude", []),
        background=read_text(q.get("background")),
        plan=read_text(q.get("plan_file")),
        ci_only=bool(q.get("ci_only")),
    )
    digest.update(json.dumps(values, sort_keys=True).encode())
    return digest.hexdigest()


def cfg(q):
    return ReviewConfig(
        max_calls=int(os.getenv("SF_REVIEW_CALLS", "48")),
        max_seconds=min(
            float(os.getenv("SF_REVIEW_SECONDS", "300")),
            float(q.get("timeout_sec", 300)),
        ),
        chunk_chars=int(os.getenv("SF_REVIEW_CHUNK_CHARS", "6500")),
        guidance_chars=int(os.getenv("SF_REVIEW_GUIDANCE_CHARS", "16000")),
        max_reads=int(os.getenv("SF_REVIEW_READS", "3")),
        reconsider=os.getenv("SF_REVIEW_RECONSIDER", "off").lower()
        in {"on", "1", "true"},
        verify=os.getenv("SF_REVIEW_VERIFY", "1").lower() not in {"0", "off", "false"},
    )


def envelope(model):
    return {
        "version": 1,
        "engine": {"name": NAME, "version": VERSION},
        "status": "partial",
        "comments": [],
        "summary": "",
        "usage": {
            "model": model,
            "input_tokens": None,
            "output_tokens": None,
            "cost_usd": None,
        },
        "skipped": [],
        "error": None,
    }


def run_request(q, *, provider=None, diagnostics=None, change=None):
    provider = provider if provider is not None else ChatProvider.from_env()
    model = getattr(provider, "model", os.getenv("SF_MODEL", ""))
    if q.get("version") != 1:
        raise ValueError("Unsupported request version")
    config = cfg(q)
    start = time.monotonic()
    metrics = {"provider_calls": 0, "input_tokens": 0, "output_tokens": 0}

    def measured(system, payload, timeout):
        metrics["provider_calls"] += 1
        try:
            answer = provider(system, payload, timeout)
        except ModelOutputError as exc:
            for key in ("input_tokens", "output_tokens"):
                n = (exc.usage or {}).get(key)
                metrics[key] = (
                    metrics[key] + n
                    if type(n) is int and metrics[key] is not None
                    else None
                )
            raise
        except Exception:
            metrics.update(input_tokens=None, output_tokens=None)
            raise
        for k in ("input_tokens", "output_tokens"):
            n = answer.get("usage", {}).get(k)
            metrics[k] = (
                metrics[k] + n if type(n) is int and metrics[k] is not None else None
            )
        return answer

    def event(item):
        if diagnostics is not None:
            with (diagnostics / "events.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(item, ensure_ascii=True) + "\n")

    if diagnostics is not None:
        diagnostics.mkdir(parents=True, exist_ok=True)
        (diagnostics / "events.jsonl").write_text("")
    out = envelope(model)
    origin, tip = q["range"]["from"], q["range"]["to"]
    head = q["head"]
    excluded = set(q.get("exclude", []))
    code = None
    if not q.get("ci_only"):
        if change is None:
            change = load_change(q["checkout"], origin, tip, three_dot=False)
        # A factory request can add background material on top of the real PR head.
        if tip != head:
            overlay = load_change(q["checkout"], head, tip, three_dot=False)
            if any(
                f.path not in excluded or (f.old_path and f.old_path not in excluded)
                for f in overlay.files
            ):
                raise ValueError(
                    "The requested tip differs from the PR head outside the excluded paths"
                )
        files = [f for f in change.files if f.path not in excluded and f.old_path not in excluded]
        ctx = q.get("context") or {}
        parts = [read_text(q.get("background"))]
        for label in ("history", "changemap", "failing_checks"):
            if ctx.get(label):
                parts.append(label + "\n" + read_text(ctx[label], 4000))
        related = [path for path in change.related_paths() if path not in excluded]

        def context_file(path, *args, **kwargs):
            if path in excluded:
                raise ValueError("Excluded path")
            return change.read_context(path, *args, **kwargs)

        code = review(
            files,
            provider=measured,
            read_file=context_file,
            related_paths=related,
            search=lambda term: search_head(change, term, excluded),
            instructions=rules_for(q),
            plan=read_text(q.get("plan_file")),
            reference_context="\n".join(s for s in parts if s),
            config=config,
            on_event=event,
        )
        out["status"] = "partial" if code["status"] == "failed" else code["status"]
        if not files and out["status"] == "complete":
            out["status"] = "nothing_to_review"
        out["error"] = code.get("error") if code["status"] == "failed" else None
        out["skipped"] = list(code.get("skipped", []))
        for finding in code["findings"]:
            f = dict(finding, suggestion=finding.get("suggestion"))
            # Left-hand line numbers in an incremental range can refer to a different base.
            if f.get("side") == "LEFT" and origin != q.get("base", {}).get(
                "commit", origin
            ):
                f["start_line"] = f["end_line"] = None
            out["comments"].append(public_comment(f))
        out["summary"] = (
            f"{len(out['comments'])} finding(s). Review status: {out['status']}."
        )
    ci_path = (q.get("context") or {}).get("ci")
    if q.get("ci_only") or ci_path:
        try:
            remaining = config.max_seconds - (time.monotonic() - start)
            if (
                not ci_path
                or remaining <= 0
                or metrics["provider_calls"] >= config.max_calls
            ):
                raise ValueError("CI evidence or review budget unavailable")
            event({"stage": "ci", "event": "start"})
            try:
                out["ci"], _ = assess(
                    ci_path, head, measured, min(remaining, config.call_timeout)
                )
            except ModelOutputError:
                remaining = config.max_seconds - (time.monotonic() - start)
                if (
                    not structured_enabled()
                    or remaining <= 0
                    or metrics["provider_calls"] >= config.max_calls
                ):
                    raise
                event({"stage": "ci", "event": "schema_retry"})
                out["ci"], _ = assess(
                    ci_path,
                    head,
                    measured,
                    min(remaining, config.call_timeout),
                    correction=True,
                )
            event({"stage": "ci", "event": "complete"})
            if q.get("ci_only"):
                out.update(
                    status="nothing_to_review",
                    summary="Assessed the supplied CI checks.",
                )
        except (ValueError, KeyError, OSError, ProviderError) as exc:
            event({"stage": "ci", "event": "failed"})
            out["ci"] = {"status": "failed", "reason": str(exc)[:200]}
            out["status"] = "partial"
            out["skipped"].append("CI assessment incomplete")
            if q.get("ci_only"):
                out["error"] = "CI assessment failed"
    out["usage"].update(
        input_tokens=metrics["input_tokens"], output_tokens=metrics["output_tokens"]
    )
    out["coverage"] = {
        "state": out["status"],
        "tool_calls": {"total": metrics["provider_calls"]},
    }
    if code is not None:
        out["coverage"]["files_reviewed"] = code["metrics"]["files_reviewed"]
    if out.get("ci") and out["ci"].get("status") == "ok":
        for item in out["ci"]["items"]:
            for key in ("cause", "check"):
                item[key] = safe_text(item[key])
    editorial = decision(out, code, head=head, base=origin, verified=config.verify,
                         ci_only=bool(q.get("ci_only")))
    out["summary"] = summary(editorial)
    pr_base = (q.get("base") or {}).get("commit", origin)
    editorial.update(pull_request_base=pr_base, scope="ci_only" if q.get("ci_only") else
                     "incremental" if origin != pr_base else "requested_range")
    out["editorial"] = editorial
    if diagnostics is not None:
        save(diagnostics / "editorial.json", editorial)
        report = dict(code or {})
        report.update(
            request_head=head,
            range_from=origin,
            range_to=tip,
            model=model,
            total=metrics,
            elapsed_seconds=round(time.monotonic() - start, 3),
            version=VERSION,
        )
        save(diagnostics / "review.json", report)
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description="Review a committed Git change.")
    parser.add_argument("request", nargs="?")
    parser.add_argument("--describe", action="store_true")
    parser.add_argument("--fingerprint", action="store_true")
    parser.add_argument("--repo")
    parser.add_argument("--base")
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--plan")
    parser.add_argument("--output")
    parser.add_argument("--probes")
    a = parser.parse_args(argv)
    if a.describe:
        print(json.dumps({"name": NAME, "version": VERSION}))
        return 0
    q = {}
    change = None
    try:
        if a.request:
            q = json.loads(Path(a.request).read_text(encoding="utf-8"))
            if not isinstance(q, dict):
                raise ValueError("Request must be an object")
        else:
            if not a.repo or not a.base:
                parser.error("supply a request file or --repo and --base")
            change = load_change(a.repo, a.base, a.head)
            q = {
                "version": 1,
                "checkout": a.repo,
                "head": change.head,
                "base": {"commit": change.start},
                "range": {"from": change.start, "to": change.head},
                "plan_file": a.plan,
                "result": a.output,
            }
        if a.fingerprint:
            print(fingerprint(q))
            return 0
        folder = a.probes or q.get("scratch")
        dest = Path(folder) if folder else None
        out = run_request(q, diagnostics=dest, change=change)
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        RuntimeError,
        ProviderError,
    ) as exc:
        if a.fingerprint:
            print("Fingerprint unavailable", file=sys.stderr)
            return 1
        out = envelope(os.getenv("SF_MODEL", ""))
        out["error"] = f"{type(exc).__name__}: {str(exc)[:240]}"
    result_path = q.get("result") if isinstance(q, dict) else None
    if result_path:
        save(result_path, out)
    else:
        print(json.dumps(out, ensure_ascii=True))
    return int(bool(out.get("error")))
