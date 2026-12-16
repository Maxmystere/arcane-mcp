"""Audit log: one JSON line per event of every operation that changes something.

What is written
---------------
Summaries only.  An entry names the operation (``action``, ``target``,
``env_id``, the request line) and how it ended (``success``, ``duration_ms``,
a short ``result`` or ``error``).  It never holds a full response, a build log
or a request body: :func:`summarize` clips every string, keeps the first and
last items of long lists and bounds the whole entry (:data:`MAX_ENTRY_CHARS`).

What is never written
---------------------
Secrets.  :func:`redact` replaces the value of every key that looks like a
credential (``token``, ``password``, ``secret``, ``key``, ``authorization``,
``credential`` — anywhere in the name, any case, at any depth), the value of
``KEY=VALUE`` / ``KEY: VALUE`` assignments with such a name inside strings
(compose files, ``.env`` content, container ``env`` lists) and the user-info
part of URLs.  Confirmation tokens are not logged either; events of one
operation are tied together by ``op``, a random id that grants nothing.

Where it goes
-------------
``ARCANE_MCP_AUDIT_LOG`` names the file (default ``~/.arcane-mcp-audit.log``);
``stderr`` or ``-`` selects standard error.  When the file cannot be written —
a container with a read-only root filesystem — the log falls back to
``<temp dir>/arcane-mcp-audit.log`` and, failing that, to standard error.  A
tool call never fails because the audit log cannot be written, and nothing is
ever written to standard output (it carries the MCP stdio transport).

The file is rotated by size: at :data:`MAX_BYTES` it becomes ``<file>.1``
(``.1`` becomes ``.2``); :data:`FILE_COUNT` files are kept in all.
:meth:`AuditLog.tail` reads the newest entries from the end of the file
without loading it.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import tempfile
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger(__name__)

ENV_VAR = "ARCANE_MCP_AUDIT_LOG"
DEFAULT_PATH = "~/.arcane-mcp-audit.log"
FALLBACK_NAME = "arcane-mcp-audit.log"
#: Values of ``ARCANE_MCP_AUDIT_LOG`` that mean "write to standard error".
STDERR_NAMES = frozenset({"stderr", "-"})
STDERR = "stderr"

#: Rotate when the current file would grow beyond this.
MAX_BYTES = 5 * 1024 * 1024
#: Files kept in all: the current one plus ``FILE_COUNT - 1`` rotated ones.
FILE_COUNT = 3
#: Upper bound for one entry (characters of JSON); larger summaries are flattened to text and cut.
MAX_ENTRY_CHARS = 4000
#: Most entries :meth:`AuditLog.tail` returns.
MAX_TAIL = 1000

REDACTED = "[redacted]"

_SECRET_WORDS = r"token|passw(?:or)?d|passphrase|secret|key|authorization|credential"
_SECRET_KEY = re.compile(_SECRET_WORDS, re.IGNORECASE)
#: Characters of a variable / key name, and how many of them are looked at on
#: either side of the secret word.  The bound keeps the patterns linear: without
#: it a long run of name characters (base64, a dotted path, a minified line) is
#: rescanned from every position — 20 KB of ``a.a.a.`` took 11 seconds.
_NAME = r"[A-Za-z0-9_.-]{0,128}"
#: ``NAME=value`` / ``NAME: value`` where NAME contains a secret word; the value runs to the end of the line.
_SECRET_ASSIGNMENT = re.compile(
    rf"(?im)(?P<name>[\"']?(?<![A-Za-z0-9_])(?=[A-Za-z0-9_]){_NAME}(?:{_SECRET_WORDS}){_NAME}[\"']?)(?P<sep>\s*[=:]\s*)(?P<value>[^\r\n]+)"
)
#: ``scheme://user:password@host``.  The scheme starts at a boundary and every part is bounded (linear, see above).
_URL_USERINFO = re.compile(r"(?P<scheme>(?<![A-Za-z0-9+.-])[A-Za-z][A-Za-z0-9+.-]{0,31}://)[^/\s:@]{1,256}:[^/\s@]{1,1024}@")

_MAX_STRING = 200
_MAX_LIST = 6
_MAX_KEYS = 24
_MAX_DEPTH = 6
_TAIL_BLOCK = 64 * 1024


# ── redaction and summaries ────────────────────────────────────────────


def is_secret_key(name: object) -> bool:
    """Does a key / variable name look like it holds a credential?"""
    return isinstance(name, str) and _SECRET_KEY.search(name) is not None


def redact_text(text: str) -> str:
    """``text`` without the values of secret-looking assignments and without URL credentials."""
    text = _URL_USERINFO.sub(lambda match: f"{match.group('scheme')}{REDACTED}@", text)
    return _SECRET_ASSIGNMENT.sub(lambda match: f"{match.group('name')}{match.group('sep')}{REDACTED}", text)


def _embedded_json(text: str) -> Any:
    """The parsed value if ``text`` is a JSON object / array (multipart form fields are), else ``None``."""
    stripped = text.strip()
    if not stripped or stripped[0] not in "{[":
        return None
    try:
        parsed = json.loads(stripped)
    except ValueError:
        return None
    return parsed if isinstance(parsed, (dict, list)) else None


def redact(value: Any) -> Any:
    """A deep copy of ``value`` with every secret replaced by ``"[redacted]"``; nothing is shortened.

    Dict keys decide first (``{"password": ...}`` at any depth, whatever the
    value's type); strings are then searched for assignments
    (``DB_PASSWORD=...``) and URL credentials.  A string that is itself JSON is
    redacted as the structure it encodes and written back as JSON.
    """
    if isinstance(value, dict):
        return {str(key): REDACTED if is_secret_key(key) and item is not None else redact(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(item) for item in value]
    if isinstance(value, str):
        embedded = _embedded_json(value)
        if embedded is not None:
            return json.dumps(redact(embedded), ensure_ascii=False)
        return redact_text(value)
    return value


#: One ``NAME=value`` string: an entry of a container's ``env`` list, or a ``--flag=value`` argument.
_NAMED_VALUE = re.compile(r"(?s)\A(?P<name>-{0,2}[A-Za-z0-9_.-]+)=(?P<value>.+)\Z")


#: Keys whose string value is a whole file (a compose file, ``.env`` content, a file read from a
#: project or volume): :func:`mask_secrets` treats it as free text, not as one value.
TEXT_KEYS = frozenset({"composeContent", "envContent", "content"})


def mask_secrets(value: Any, text_keys: frozenset[str] = TEXT_KEYS) -> tuple[Any, int]:
    """A copy of a tool *result* with secret values replaced, and how many values were replaced.

    For what the model is shown (container inspect output: ``config.env``,
    ``labels``; project records with their compose and ``.env`` files), where
    :func:`redact` would be too coarse: it replaces whatever sits under a
    secret-looking key, and in an inspect result that can be a whole network
    called ``keycloak_default``.  Same name list as everywhere else
    (:func:`is_secret_key`); only *string* values are touched:

    * a string ``NAME=value`` (an ``env`` entry, a ``--password=...``
      argument) whose NAME looks secret becomes ``NAME=[redacted]``;
    * a string under a secret-looking dict key (a label, an env map entry),
      also as an item of a list under such a key, becomes ``[redacted]``; a
      dict under such a key is walked;
    * a string under one of ``text_keys`` is a file: every secret-looking
      ``NAME=value`` / ``NAME: value`` line in it loses its value
      (:func:`redact_text`);
    * the ``user:password@`` part of a URL is replaced in every string.

    Empty strings are left alone (nothing to hide).
    """
    count = 0

    def userinfo(item: str) -> str:
        nonlocal count
        cleaned, found = _URL_USERINFO.subn(lambda match: f"{match.group('scheme')}{REDACTED}@", item)
        count += found
        return cleaned

    def text(item: str) -> str:
        nonlocal count
        named = _NAMED_VALUE.match(item)
        if named is not None and is_secret_key(named.group("name")):
            count += 1
            return f"{named.group('name')}={REDACTED}"
        return userinfo(item)

    def file_text(item: str) -> str:
        nonlocal count
        cleaned, found = _SECRET_ASSIGNMENT.subn(lambda match: f"{match.group('name')}{match.group('sep')}{REDACTED}", userinfo(item))
        count += found
        return cleaned

    def walk(item: Any, key: object = None) -> Any:
        nonlocal count
        if isinstance(item, dict):
            return {name: walk(child, name) for name, child in item.items()}
        if isinstance(item, (list, tuple)):
            return [walk(child, key) for child in item]  # ``"tokens": ["a", "b"]``: the key covers the items
        if isinstance(item, str) and item:
            if is_secret_key(key):
                count += 1
                return REDACTED
            return file_text(item) if key in text_keys else text(item)
        return item

    return walk(value), count


def _clip(text: str, limit: int = _MAX_STRING) -> str:
    return text if len(text) <= limit else f"{text[:limit]}… [{len(text) - limit} more chars]"


def _summary(value: Any, depth: int) -> Any:
    if depth > _MAX_DEPTH:
        return "…"
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= _MAX_KEYS:
                out["…"] = f"{len(value) - _MAX_KEYS} more keys"
                break
            out[str(key)] = REDACTED if is_secret_key(key) and item is not None else _summary(item, depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        items = list(value)
        if len(items) > _MAX_LIST:
            # First and last entries: for a log that is the start and the outcome.
            half = _MAX_LIST // 2
            kept = [*items[:half], f"… [{len(items) - _MAX_LIST} more items]", *items[-half:]]
        else:
            kept = items
        return [_summary(item, depth + 1) for item in kept]
    if isinstance(value, str):
        embedded = _embedded_json(value)
        if embedded is not None:
            return _summary(embedded, depth + 1)
        return _clip(redact_text(value))
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return _clip(redact_text(str(value)))


def summarize(value: Any) -> Any:
    """A short, secret-free view of ``value`` for an audit entry.

    Redacted like :func:`redact`; in addition strings are cut at 200
    characters, lists keep their first and last three items, dicts their first
    24 keys, and nesting stops at depth 6.  A JSON string is summarised as the
    structure it encodes.
    """
    return _summary(value, 0)


def _bounded(entry: dict[str, Any]) -> str:
    """One JSON line for ``entry``, at most :data:`MAX_ENTRY_CHARS` (plus the newline)."""
    line = json.dumps(entry, ensure_ascii=False, default=str)
    if len(line) <= MAX_ENTRY_CHARS:
        return line
    # Flatten the bulky fields to cut text, largest first, until the entry fits.
    slim = dict(entry)
    bulky = sorted(
        (key for key, value in slim.items() if isinstance(value, (dict, list, str))),
        key=lambda key: len(json.dumps(slim[key], ensure_ascii=False, default=str)),
        reverse=True,
    )
    for key in bulky:
        text = slim[key] if isinstance(slim[key], str) else json.dumps(slim[key], ensure_ascii=False, default=str)
        slim[key] = _clip(text, 600)
        slim["clipped"] = True
        line = json.dumps(slim, ensure_ascii=False, default=str)
        if len(line) <= MAX_ENTRY_CHARS:
            return line
    return line[:MAX_ENTRY_CHARS]


# ── the log ────────────────────────────────────────────────────────────


def _configured_target(path: str | None) -> str:
    """The configured destination: a file path, or :data:`STDERR`."""
    raw = path if path is not None else os.environ.get(ENV_VAR, "")
    raw = raw.strip()
    if raw.lower() in STDERR_NAMES:
        return STDERR
    expanded = os.path.expanduser(raw or DEFAULT_PATH)
    if expanded.startswith("~"):
        # No home directory to expand to; "~/x" would become a directory named "~".
        return os.path.join(tempfile.gettempdir(), FALLBACK_NAME)
    return expanded


class AuditLog:
    """Append-only JSON-lines audit log with size rotation and fallbacks.

    Parameters
    ----------
    path:
        File to write, or ``"stderr"`` / ``"-"``.  ``None`` reads
        ``ARCANE_MCP_AUDIT_LOG`` (default ``~/.arcane-mcp-audit.log``).
    max_bytes, file_count:
        Rotation: see :data:`MAX_BYTES` and :data:`FILE_COUNT`.

    Destinations are tried in order — the configured one, the temp-dir file,
    standard error — and a destination that fails is not tried again, so one
    read-only directory costs one failed ``open``, not one per event.
    """

    def __init__(self, path: str | None = None, *, max_bytes: int = MAX_BYTES, file_count: int = FILE_COUNT) -> None:
        self.max_bytes = max_bytes
        self.file_count = max(file_count, 1)
        first = _configured_target(path)
        self._targets: list[str] = [first]
        if first != STDERR:
            fallback = os.path.join(tempfile.gettempdir(), FALLBACK_NAME)
            if os.path.abspath(fallback) != os.path.abspath(first):
                self._targets.append(fallback)
            self._targets.append(STDERR)
        self._active = 0

    @property
    def target(self) -> str:
        """Where entries go right now: a file path or ``"stderr"``."""
        return self._targets[self._active]

    @property
    def path(self) -> str | None:
        """The current log file, or ``None`` while the log goes to standard error."""
        return None if self.target == STDERR else self.target

    # -- writing --

    def write(self, event: str, **fields: Any) -> None:
        """Append one entry.  Never raises; ``None`` fields are left out.

        The caller passes summaries (:func:`summarize`); the entry is redacted
        once more here, so a secret cannot reach the log through a field
        somebody forgot to summarise.
        """
        try:
            entry: dict[str, Any] = {"timestamp": datetime.now(UTC).isoformat(timespec="milliseconds"), "event": event}
            entry.update({key: redact(value) for key, value in fields.items() if value is not None})
            line = _bounded(entry) + "\n"
        except Exception as exc:  # a value that cannot be serialised must not fail the tool call
            logger.warning("Audit entry for %s could not be built: %s", event, exc)
            return
        while self.target != STDERR:
            try:
                self._append(self.target, line)
                return
            except OSError as exc:
                failed = self.target
                self._active += 1
                logger.warning("Audit log %s is not writable (%s); using %s instead", failed, exc, self.target)
        try:
            sys.stderr.write(line)
            sys.stderr.flush()
        except Exception as exc:  # closed stderr: nothing left to write to
            logger.debug("Audit entry dropped: %s", exc)

    def _append(self, path: str, line: str) -> None:
        data = line.encode("utf-8")
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._rotate_if_needed(path, len(data))
        # O_NOFOLLOW: the fallback lives in a shared temp dir; never write through a planted symlink.
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags, 0o600)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)

    def _rotate_if_needed(self, path: str, incoming: int) -> None:
        try:
            size = os.stat(path).st_size
        except FileNotFoundError:
            return
        if size == 0 or size + incoming <= self.max_bytes:
            return
        if self.file_count == 1:
            os.truncate(path, 0)
            return
        for index in range(self.file_count - 1, 1, -1):
            older = f"{path}.{index - 1}"
            if os.path.exists(older):
                os.replace(older, f"{path}.{index}")
        os.replace(path, f"{path}.1")

    # -- reading --

    def tail(self, count: int = 50) -> list[dict[str, Any]]:
        """The newest ``count`` entries (at most :data:`MAX_TAIL`), oldest first.

        Reads backwards from the end of the current file in 64 KB blocks and
        continues into the rotated files only when the current one is too
        short — the file is never loaded whole.  A line that is not JSON comes
        back as ``{"raw": <first 200 chars>}``.  Empty when the log goes to
        standard error or does not exist yet.
        """
        path = self.path
        count = max(0, min(int(count), MAX_TAIL))
        if path is None or count == 0:
            return []
        lines: list[str] = []
        for candidate in [path, *(f"{path}.{index}" for index in range(1, self.file_count))]:
            if len(lines) >= count:
                break
            try:
                lines = _tail_lines(candidate, count - len(lines)) + lines
            except OSError:
                continue
        entries: list[dict[str, Any]] = []
        for line in lines:
            try:
                parsed = json.loads(line)
            except ValueError:
                parsed = None
            entries.append(parsed if isinstance(parsed, dict) else {"raw": _clip(line)})
        return entries


def _tail_lines(path: str, count: int) -> list[str]:
    """The last ``count`` non-empty lines of ``path``, read from the end."""
    with open(path, "rb") as handle:
        handle.seek(0, os.SEEK_END)
        position = handle.tell()
        buffer = b""
        while position > 0 and buffer.count(b"\n") <= count:
            step = min(_TAIL_BLOCK, position)
            position -= step
            handle.seek(position)
            buffer = handle.read(step) + buffer
    lines = [line for line in buffer.split(b"\n") if line.strip()]
    if position > 0 and lines:
        lines = lines[1:]  # the first piece may be the tail end of a longer line
    return [line.decode("utf-8", "replace") for line in lines[-count:]]


_audit_log: AuditLog | None = None


def get_audit_log() -> AuditLog:
    """The process-wide audit log (created on first use from the environment)."""
    global _audit_log
    if _audit_log is None:
        _audit_log = AuditLog()
    return _audit_log


def reset_audit_log() -> None:
    """Forget the process-wide log so the next use reads the environment again (tests)."""
    global _audit_log
    _audit_log = None
