"""Durable, revision-bound review windows. All model replies stay in the caller's private state directory."""
from contextlib import ExitStack, closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3

from .follow.sf_review.standard import decision, summary


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def database(directory, name):
    path = directory / name
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    os.close(fd)
    return sqlite3.connect(path, isolation_level=None, timeout=0)


def spec_for(request):
    spec = request["checkpoint"]
    if not isinstance(spec, dict) or not isinstance(spec.get("directory"), str) or not spec["directory"].strip():
        raise ValueError("checkpoint.directory must name a private checkpoint directory")
    window = spec.get("window")
    if type(window) is not int or window < 1:
        raise ValueError("checkpoint.window must be a positive integer starting at 1")
    return Path(spec["directory"]).resolve(), window


@contextmanager
def locked(directory):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with ExitStack() as stack:
        guard = stack.enter_context(closing(database(directory, "review.lock")))
        try:
            guard.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as exc:
            raise ValueError("Checkpoint is busy or inaccessible. Retry this window.") from exc
        db = stack.enter_context(closing(database(directory, "review.sqlite3")))
        db.execute("PRAGMA synchronous=FULL")
        db.execute("CREATE TABLE IF NOT EXISTS records (key TEXT PRIMARY KEY, value TEXT NOT NULL, checksum TEXT NOT NULL)")
        yield Journal(db)


class Journal:
    def __init__(self, db):
        self.db = db
        self.restored = 0

    def read(self, key):
        row = self.db.execute("SELECT value, checksum FROM records WHERE key=?", (key,)).fetchone()
        if row is None:
            return None
        value, checksum = row
        if checksum != digest(key + "\0" + value):
            raise ValueError("Checkpoint record failed integrity verification")
        return json.loads(value)

    def write(self, key, value):
        data = encode(value)
        self.db.execute("INSERT INTO records VALUES (?, ?, ?)", (key, data, digest(key + "\0" + data)))

    def lookup(self, stage, system, payload):
        key = "reply/" + digest(encode([stage, system, payload]))
        raw = self.read(key)
        if raw is not None:
            self.restored += 1
        return key, raw

    def open_window(self, binding, window):
        saved = self.read("binding")
        if saved is None:
            if window != 1 or self.db.execute("SELECT 1 FROM records LIMIT 1").fetchone():
                raise ValueError("Start a new checkpoint with window 1")
            self.write("binding", binding)
        elif saved != binding:
            raise ValueError("Checkpoint belongs to a different revision, request, or reviewer configuration")
        if window > 1 and self.read(f"window/{window-1}") is None:
            raise ValueError("The preceding window must finish before starting this window")
        return self.read(f"window/{window}")


def distinct(rows):
    return list({encode(row): row for row in rows}.values())


def retain(current, previous, verified):
    if not previous:
        return
    current["comments"] = distinct(previous["comments"] + current["comments"])
    old, new = previous["editorial"], current["editorial"]
    notes = distinct(old["notes"] + new["notes"])
    verified = verified and all(f["evidence"] == "reviewed_against_change" for e in (old, new) for f in e["findings"])
    editorial = decision(current, None, head=new["revision"], base=new["base"], verified=verified,
                         ci_only=new["scope"] == "ci_only")
    editorial.update(notes=notes, scope=new["scope"], pull_request_base=new["pull_request_base"])
    current.update(editorial=editorial, summary=summary(editorial))
