"""Read immutable Git changes and line anchors without checking out or executing PR code."""
from __future__ import annotations

from dataclasses import dataclass
import heapq
import os
from pathlib import Path
import re
import subprocess


class GitInputError(ValueError):
    """The requested review input cannot be read faithfully."""


class _NonUtf8(GitInputError):
    """A text input cannot be represented without changing its contents."""


def _git(repo: Path, *args: str, stdin: bytes | None = None, attr_source: str | None = None, ok=(0,)) -> bytes:
    env = {"PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C",
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1", "GIT_ATTR_NOSYSTEM": "1",
           "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"}
    command = ["git", "-c", f"safe.directory={repo}", "-c", "core.fsmonitor=false",
               "-c", f"core.attributesFile={os.devnull}", "-C", str(repo)]
    if attr_source:
        command.append(f"--attr-source={attr_source}")
    command.extend(args)
    try:
        result = subprocess.run(command, input=stdin, capture_output=True,
                                env=env, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitInputError(f"git {args[0]} could not complete") from exc
    if result.returncode not in ok:
        detail = result.stderr.decode("utf-8", "replace").strip()[:300]
        raise GitInputError(f"git {args[0]} failed: {detail}")
    return result.stdout


def _commit(repo: Path, revision: str) -> str:
    if not isinstance(revision, str) or not revision or "\x00" in revision:
        raise GitInputError("a nonempty commit revision is required")
    sha = _git(repo, "rev-parse", "--verify", "--end-of-options", revision + "^{commit}").strip()
    if not re.fullmatch(rb"(?:[0-9a-f]{40}|[0-9a-f]{64})", sha):
        raise GitInputError("Git did not resolve the revision to a commit")
    return sha.decode("ascii")


def _path_ok(path: str) -> bool:
    return (isinstance(path, str) and bool(path) and "\x00" not in path
            and "\\" not in path and not path.startswith("/")
            and all(part not in {"", ".", ".."} for part in path.split("/")))


@dataclass(frozen=True)
class DiffLine:
    kind: str
    old: int | None
    new: int | None
    text: str


@dataclass(frozen=True)
class Hunk:
    header: str
    lines: tuple[DiffLine, ...]


@dataclass(frozen=True)
class FileChange:
    path: str
    old_path: str | None
    new_path: str | None
    kind: str
    binary: bool
    skip_reason: str | None
    hunks: tuple[Hunk, ...]
    additions: int
    deletions: int
    old_mode: str
    new_mode: str

    def anchor(self, start_line: int, end_line: int, side: str = "RIGHT") -> bool:
        """The span is on one side of a visible hunk and touches at least one changed line."""
        if (side not in {"LEFT", "RIGHT"} or type(start_line) is not int
                or type(end_line) is not int or not 1 <= start_line <= end_line):
            return False
        right = side == "RIGHT"
        for hunk in self.hunks:
            first = last = None
            touched = False
            for item in hunk.lines:
                n = item.new if right else item.old
                if n is None:
                    continue
                if first is None:
                    first = n
                last = n
                if start_line <= n <= end_line and item.kind == ("+" if right else "-"):
                    touched = True
            if touched and first <= start_line and end_line <= last:
                return True
        return False


@dataclass(frozen=True)
class Change:
    repo: Path
    base: str
    start: str
    head: str
    files: tuple[FileChange, ...]
    max_blob_bytes: int

    def related_paths(self, max_paths: int = 120) -> tuple[str, ...]:
        """Nearby unchanged, regular files tracked at this exact head, prioritized by affinity."""
        if type(max_paths) is not int or max_paths < 0:
            raise GitInputError("the related-file count must be a nonnegative integer")
        if not max_paths or not self.files:
            return ()
        changed = {p for f in self.files for p in (f.old_path, f.new_path) if p}
        directories = {p.rpartition("/")[0] for p in changed}
        prefixes = {s for d in directories for s in _directory_prefixes(d)}
        stems = {p.rsplit("/", 1)[-1].split(".", 1)[0].casefold() for p in changed}
        raw = _git(self.repo, "ls-tree", "-r", "-z", "--full-tree", self.head)

        def candidates():
            # Track offsets to avoid copying the entire path inventory into a second list.
            start = 0
            while start < len(raw):
                stop = raw.index(b"\0", start)
                meta, raw_name = raw[start:stop].split(b"\t", 1)
                start = stop + 1
                if meta.split(None, 1)[0] not in {b"100644", b"100755"}:
                    continue
                name = os.fsdecode(raw_name)
                if name in changed or not _path_ok(name):
                    continue
                directory, _, leaf = name.rpartition("/")
                depth = sum(prefix in prefixes for prefix in _directory_prefixes(directory))
                same_stem = leaf.split(".", 1)[0].casefold() in stems
                yield (directory not in directories, not same_stem, -depth, name)

        return tuple(row[-1] for row in heapq.nsmallest(max_paths, candidates()))

    def anchor(self, path: str, start_line: int, end_line: int, side: str = "RIGHT") -> bool:
        for f in self.files:
            location = f.new_path if side == "RIGHT" else f.old_path
            if location == path and f.anchor(start_line, end_line, side):
                return True
        return False

    def read_file(self, path: str, start_line: int = 1, end_line: int | None = None,
                  side: str = "RIGHT", max_chars: int = 16000) -> str:
        """Read a bounded, numbered range directly from a regular tracked blob."""
        return self.read_context(path, start_line, end_line, side, max_chars)["text"]

    def read_context(self, path: str, start_line: int = 1, end_line: int | None = None,
                     side: str = "RIGHT", max_chars: int = 16000) -> dict:
        """An exact content slice. end_line is the last fully returned line, with EOF and clipping explicit."""
        if not _path_ok(path) or side not in {"LEFT", "RIGHT"}:
            raise GitInputError("context requires a relative repository path and a valid side")
        if (type(start_line) is not int or start_line < 1 or
                (end_line is not None and (type(end_line) is not int or end_line < start_line)) or
                type(max_chars) is not int or max_chars < 1):
            raise GitInputError("invalid context line range or size")
        rev = self.head if side == "RIGHT" else self.start
        raw = _git(self.repo, "ls-tree", "-z", rev, "--", ":(literal)" + path)
        if not raw:
            raise GitInputError("context path is absent from this revision")
        metadata, name = raw.rstrip(b"\0").split(b"\t", 1)
        mode, kind, oid = metadata.split()
        if (name != os.fsencode(path) or kind != b"blob" or
                mode not in {b"100644", b"100755"}):
            raise GitInputError("context path must be a regular tracked file")
        oid = oid.decode("ascii")
        size = int(_git(self.repo, "cat-file", "-s", oid))
        if size > self.max_blob_bytes:
            raise GitInputError("context blob exceeds the configured size limit")
        blob = _git(self.repo, "cat-file", "blob", oid)
        if b"\0" in blob:
            raise GitInputError("binary context is unavailable")
        lines = _text_lines(blob)
        rows = []
        remaining = max_chars
        stop_line = min(end_line or len(lines), len(lines))
        last_complete = start_line - 1
        partial_line = None
        for number in range(start_line, stop_line + 1):
            row = f"{number}: {lines[number - 1]}"
            if rows:
                remaining -= 1  # separator between adjacent numbered lines
            if remaining <= 0:
                break
            if len(row) > remaining:
                partial_line = number
                rows.append(row[:remaining])
                break
            rows.append(row)
            remaining -= len(row)
            last_complete = number
        truncated = last_complete < stop_line
        return {"text": "\n".join(rows), "start_line": start_line, "end_line": last_complete,
                "partial_line": partial_line, "eof": not truncated and stop_line == len(lines),
                "truncated": truncated}


@dataclass(frozen=True)
class _Entry:
    old_mode: str
    new_mode: str
    old_oid: str
    new_oid: str
    status: str
    old_path: str | None
    new_path: str | None


def _directory_prefixes(directory: str):
    parts = directory.split("/") if directory else []
    return ("/".join(parts[:i]) for i in range(1, len(parts) + 1))


def _entries(raw: bytes):
    fields = iter(raw.rstrip(b"\0").split(b"\0")) if raw else iter(())
    for meta in fields:
        if not meta.startswith(b":"):
            raise GitInputError("unexpected Git change metadata")
        before, after, old_id, new_id, status = meta[1:].decode("ascii").split()
        first = os.fsdecode(next(fields))
        code = status[0]
        second = os.fsdecode(next(fields)) if code in {"R", "C"} else first
        yield _Entry(before, after, old_id, new_id, code,
                     None if code == "A" else first, None if code == "D" else second)


def _stats(raw: bytes) -> dict[tuple[str, str], tuple[int, int, bool]]:
    output = {}
    fields = iter(raw.rstrip(b"\0").split(b"\0")) if raw else iter(())
    for field in fields:
        plus, minus, path = field.split(b"\t", 2)
        if path:
            old = new = os.fsdecode(path)
        else:
            old, new = os.fsdecode(next(fields)), os.fsdecode(next(fields))
        binary = b"-" in (plus, minus)
        prev_add, prev_remove, prev_bin = output.get((old, new), (0, 0, False))
        output[(old, new)] = (prev_add + (0 if binary else int(plus)),
                              prev_remove + (0 if binary else int(minus)),
                              prev_bin or binary)
    return output


_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_KINDS = {"A": "added", "D": "deleted", "R": "renamed", "C": "copied",
          "T": "typechange", "M": "modified"}


def _text_lines(data: bytes) -> list[str]:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _NonUtf8("text uses an unsupported encoding") from exc
    if not text:
        return []
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    return lines


def _patch_hunks(patch: bytes) -> tuple[Hunk, ...]:
    header = None
    result = []
    lines = []
    old = new = 0
    for row in _text_lines(patch):
        match = _HUNK.match(row)
        if match:
            if header is not None:
                result.append(Hunk(header, tuple(lines)))
            header, lines = row, []
            old, new = int(match[1]), int(match[3])
        elif header is not None and row[:1] in {"+", "-", " "}:
            kind = row[0]
            lines.append(DiffLine(kind, old if kind != "+" else None,
                                  new if kind != "-" else None, row[1:]))
            old += kind != "+"
            new += kind != "-"
    if header is not None:
        result.append(Hunk(header, tuple(lines)))
    return tuple(result)


def _blob_sizes(repo: Path, entries: tuple[_Entry, ...]) -> dict[str, int]:
    ids = set()
    for e in entries:
        for oid, mode in ((e.old_oid, e.old_mode), (e.new_oid, e.new_mode)):
            if mode.startswith("100") or mode == "120000":
                ids.add(oid)
    if not ids:
        return {}
    raw = _git(repo, "cat-file", "--batch-check=%(objectname) %(objecttype) %(objectsize)",
               stdin=("\n".join(sorted(ids)) + "\n").encode("ascii"))
    sizes = {}
    for row in raw.splitlines():
        fields = row.split()
        if len(fields) != 3 or fields[1] != b"blob":
            raise GitInputError("a required Git blob is unavailable")
        sizes[fields[0].decode("ascii")] = int(fields[2])
    return sizes


def _sided_hunk(repo: Path, oid: str, kind: str, budget: int):
    blob = _git(repo, "cat-file", "blob", oid)
    if b"\0" in blob:
        return (), "binary blob", 0
    # One diff prefix and one line number per line are materialized in memory.
    weight = len(blob) + blob.count(b"\n") + 1
    if weight > budget:
        return (), "diff exceeds the configured byte budget", 0
    rows = _text_lines(blob)
    if not rows:
        return (), "empty file has no text anchors", 0
    added = kind == "added"
    header = f"@@ -0,0 +1,{len(rows)} @@" if added else f"@@ -1,{len(rows)} +0,0 @@"
    lines = tuple(DiffLine("+" if added else "-", None if added else i, i if added else None, row)
                  for i, row in enumerate(rows, 1))
    return (Hunk(header, lines),), None, weight


def _file(repo, head, entry, stats, sizes, max_blob_bytes, budget):
    e = entry
    path = e.new_path or e.old_path
    kind = _KINDS.get(e.status, "unknown")
    key = (e.old_path or path, e.new_path or path)
    if key not in stats:
        raise GitInputError("Git change and statistics inventories disagree")
    added, deleted, binary = stats[key]
    hunks, why, weight = (), None, 0
    if not all(_path_ok(name) for name in key):
        why = "path cannot be represented in the review contract"
    elif e.old_mode == "160000" or e.new_mode == "160000":
        why = "submodule pointer change"
    elif kind == "unknown":
        why = "unsupported Git change type"
    elif binary:
        why = "binary blob"
    elif e.old_oid == e.new_oid:
        why = "metadata-only change with no text anchors"
    elif max(sizes.get(e.old_oid, 0), sizes.get(e.new_oid, 0)) > max_blob_bytes:
        why = "blob exceeds the configured byte limit"
    elif budget <= 0:
        why = "diff exceeds the configured byte budget"
    else:
        try:
            if kind in {"added", "deleted"}:
                oid = e.new_oid if kind == "added" else e.old_oid
                hunks, why, weight = _sided_hunk(repo, oid, kind, budget)
                binary = why == "binary blob"
            else:
                patch = _git(repo, "diff", "--no-color", "--no-ext-diff", "--no-textconv",
                             "--unified=3", "--diff-algorithm=myers", e.old_oid, e.new_oid,
                             "--", attr_source=head)
                if len(patch) > budget:
                    why = "diff exceeds the configured byte budget"
                else:
                    hunks = _patch_hunks(patch)
                    if hunks:
                        weight = len(patch)
                    else:
                        why = "change has no reviewable text anchors"
        except _NonUtf8 as exc:
            why = str(exc)
    change = FileChange(path, e.old_path, e.new_path, kind, binary, why, hunks,
                        added, deleted, e.old_mode, e.new_mode)
    return change, weight


def load_change(repo: Path | str, base: str, head: str, *, three_dot: bool = True,
                max_blob_bytes: int = 8_000_000, max_patch_bytes: int = 4_000_000,
                max_total_patch_bytes: int = 32_000_000) -> Change:
    """Return immutable three-dot (or explicitly two-dot) PR input with every changed path accounted for."""
    path = Path(repo).resolve()
    if any(type(limit) is not int or limit < 1 for limit in
           (max_blob_bytes, max_patch_bytes, max_total_patch_bytes)):
        raise GitInputError("Git input budgets must be positive integers")
    base_sha, head_sha = _commit(path, base), _commit(path, head)
    if three_dot:
        bases = _git(path, "merge-base", "--all", base_sha, head_sha).decode("ascii").splitlines()
        if len(bases) != 1:
            raise GitInputError("a unique merge base is required for this review")
        start = bases[0]
    else:
        start = base_sha
    flags = ("--no-color", "--no-ext-diff", "--no-textconv", "--find-renames",
             "--ignore-submodules=none", "-z")
    entries = tuple(_entries(_git(path, "diff", "--raw", "--no-abbrev", *flags, start, head_sha, "--", attr_source=head_sha)))
    stats = _stats(_git(path, "diff", "--numstat", *flags, start, head_sha, "--", attr_source=head_sha))
    sizes = _blob_sizes(path, entries)
    files = []
    remaining = max_total_patch_bytes
    for entry in entries:
        file, used = _file(path, head_sha, entry, stats, sizes, max_blob_bytes, min(remaining, max_patch_bytes))
        files.append(file)
        remaining -= used
    return Change(path, base_sha, start, head_sha, tuple(files), max_blob_bytes)
