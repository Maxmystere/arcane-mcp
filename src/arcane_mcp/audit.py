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
``credential``, ``cookie`` anywhere in the name; ``pass`` / ``pwd`` / ``auth``
/ ``dsn`` as a part of it: ``DB_PASS``, ``MYSQL_PWD``, ``REDIS_AUTH`` — any
case, at any depth), the value of ``KEY=VALUE`` / ``KEY: VALUE`` assignments
with such a name inside strings (compose files, ``.env`` content, container
``env`` lists) including the lines a value continues on, PEM private-key
blocks, and the user-info part of URLs (``user:pw@``, ``:pw@``, ``token@``).
A credential the current tool call itself sent to Arcane (a registry password)
is also replaced by value, wherever Arcane quotes it back
(:func:`remember_sent_secrets`).
Confirmation tokens are not logged either; events of one operation are tied
together by ``op``, a random id that grants nothing.

The same patterns serve three callers: :func:`redact` / :func:`summarize` (the
audit log), :func:`mask_secrets` (every tool result) and :func:`redact_inline`
(error texts and log lines, which are never tool results).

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
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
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

#: Names of our own result keys that contain a secret word but hold a count, not a credential.
_PLAIN_KEYS = frozenset({"secrets_redacted", "secrets_revealed"})

#: ``pass`` as a whole component (``DB_PASS``, ``pass``, ``dbPass`` — not ``bypass`` / ``passthrough``).
_PASS = r"(?<![A-Za-z])pass(?![A-Za-z])|(?-i:(?<=[a-z0-9])Pass(?![a-z]))"
#: ``pwd`` (``MYSQL_PWD``, ``pwd``, ``dbPwd``) — but not the shell's ``PWD`` / ``OLDPWD``, the working directory.
_PWD = r"(?-i:pwd|Pwd)|(?<=[_.-])pwd|pwd(?=[_.-])"
#: ``auth`` as the end of a component (``REDIS_AUTH``, ``auth``, ``registryAuth``, ``auths``) — not ``authType`` / ``author``.
_AUTH = r"auths?(?![A-Za-z])"
#: Words that carry on their own: a dict under such a key is a collection of credentials (see :func:`mask_secrets`).
_STRONG_WORDS = (
    rf"token|passw(?:or)?d|passphrase|secret|authorization|credential|cookie|(?<![A-Za-z])dsn(?![A-Za-z])|{_PASS}|{_PWD}|{_AUTH}"
)
_SECRET_WORDS = rf"{_STRONG_WORDS}|key"
_SECRET_KEY = re.compile(_SECRET_WORDS, re.IGNORECASE)
_STRONG_KEY = re.compile(_STRONG_WORDS, re.IGNORECASE)
#: Characters of a variable / key name, and how many of them are looked at on
#: either side of the secret word.  The bound keeps the patterns linear: without
#: it a long run of name characters (base64, a dotted path, a minified line) is
#: rescanned from every position — 20 KB of ``a.a.a.`` took 11 seconds.
_NAME = r"[A-Za-z0-9_.-]{0,128}"
#: A secret-looking name.  It starts where a run of name characters starts — one start per run, which is
#: what keeps the search linear — and may be long before the word (a dotted label name), up to 512 characters.
_NAME_START = r"(?<![A-Za-z0-9_.-])(?=[A-Za-z0-9_-])"
#: The part of a name before the secret word.  One quantifier only: two in a row over the same
#: characters would try every split of a long run (400 x's took 6 ms per log line).
_NAME_PREFIX = r"[A-Za-z0-9_.-]{0,512}"
_SECRET_NAME = rf"[\"']?{_NAME_START}{_NAME_PREFIX}(?:{_SECRET_WORDS}){_NAME}[\"']?"
#: ``NAME=value`` / ``NAME: value`` where NAME contains a secret word; the value runs to the end of the line.
_SECRET_ASSIGNMENT = re.compile(rf"(?im)(?P<name>{_SECRET_NAME})(?P<sep>[ \t]*[=:][ \t]*)(?P<value>[^\r\n]+)")
#: The same at the start of a line of a file (after indentation and a YAML list dash): the line whose
#: value may continue on the following lines (block scalar, multi-line plain or quoted scalar).
_KEY_LINE = re.compile(rf"(?i)^(?P<indent>[ \t]*(?:-[ \t]+)?)(?P<name>{_SECRET_NAME})(?P<sep>[ \t]*[=:][ \t]*)(?P<value>.*)$")
#: Inside one line of prose (a log line, an error text): ``NAME=value`` up to the next whitespace ...
_INLINE_ASSIGNMENT = re.compile(rf"(?i)(?P<name>{_SECRET_NAME})(?P<sep>=)(?P<value>\"[^\"\r\n]{{0,1024}}\"|'[^'\r\n]{{0,1024}}'|[^\s]+)")
#: ... ``"name": "value"`` (JSON inside a longer line) ...
_INLINE_JSON_PAIR = re.compile(
    rf"(?i)(?P<name>\\?[\"']{_NAME_START}{_NAME_PREFIX}(?:{_SECRET_WORDS}){_NAME}\\?[\"'])(?P<sep>\s*:\s*)(?P<value>\\?\"(?:[^\"\\\r\n]|\\.){{0,1024}}\")"
)
#: ... ``name: value`` for a name that is more than a bare word (``api_key: x``; not "invalid token: expired") ...
_INLINE_COLON = re.compile(
    rf"(?i)(?P<name>(?<![A-Za-z0-9_.\"'-])(?=[A-Za-z0-9_-]){_NAME}(?:{_SECRET_WORDS}){_NAME})"
    r"(?P<sep>:[ \t]+)(?P<value>(?:(?:Bearer|Basic|Token|Digest)[ \t]+)?[^\s]+)"
)
#: ... and ``--password value``.
_INLINE_FLAG = re.compile(rf"(?i)(?P<name>(?<![A-Za-z0-9_-])--?{_NAME}(?:{_SECRET_WORDS}){_NAME})(?P<sep>[ \t]+)(?P<value>(?!-)[^\s]+)")
#: Header names whose value is a credential even though the name is one bare word.
_HEADER_NAMES = frozenset({"authorization", "cookie"})
#: ``scheme://user:password@host``, ``scheme://:password@host``, ``scheme://token@host`` — everything
#: before the last ``@`` of the authority.  The scheme starts at a boundary and every part is bounded (linear, see above).
_URL_USERINFO = re.compile(r"(?P<scheme>(?<![A-Za-z0-9+.-])[A-Za-z][A-Za-z0-9+.-]{0,31}://)[^/\s?#\"'<>`]{1,1280}@")
#: A PEM block (a private key pasted into a value); one that never ends is redacted to the end of the text.
_PEM_BLOCK = re.compile(r"-----BEGIN (?P<label>[A-Z0-9 ]{1,64})-----(?s:.*?)(?:-----END (?P=label)-----|\Z)")
#: PEM labels that are public by definition.
_PUBLIC_PEM = ("CERTIFICATE", "PUBLIC KEY", "CERTIFICATE REQUEST", "X509 CRL")

_MAX_STRING = 200
_MAX_LIST = 6
_MAX_KEYS = 24
_MAX_DEPTH = 6
_TAIL_BLOCK = 64 * 1024


# ── redaction and summaries ────────────────────────────────────────────


def is_secret_key(name: object) -> bool:
    """Does a key / variable name look like it holds a credential?"""
    return isinstance(name, str) and name not in _PLAIN_KEYS and _SECRET_KEY.search(name) is not None


#: A sent value shorter than this is not searched for: replacing every "ci" or "1" would shred the
#: text around it without protecting anything.
MIN_SENT_SECRET = 4

#: The exact values the current tool call has sent to Arcane under a secret-looking name (the
#: ``token`` of a registry body, the value of a ``DB_PASSWORD=...`` entry of a container's
#: environment).  Names cannot find these once a server quotes one back in a
#: sentence — "token hunter2 rejected" — so every text this call produces is searched for the values.
_sent_secrets: ContextVar[tuple[str, ...]] = ContextVar("arcane_mcp_sent_secrets", default=())


def _secret_values(value: Any, secret: bool = False) -> list[str]:
    if isinstance(value, dict):
        return [found for key, item in value.items() for found in _secret_values(item, secret or is_secret_key(key))]
    if isinstance(value, (list, tuple)):
        return [found for item in value for found in _secret_values(item, secret)]
    if not isinstance(value, str):
        return []
    if not secret:
        # An entry of a container's ``environment`` list: ``DB_PASSWORD=hunter2`` sends ``hunter2``.
        entry = _NAMED_VALUE.match(value)
        if entry is None or not is_secret_key(entry["name"]):
            return []
        value = entry["value"]
    return [value] if len(value) >= MIN_SENT_SECRET and value != REDACTED else []


def remember_sent_secrets(body: Any) -> None:
    """Note the credentials in a request body that is about to be sent (``client.api_request`` calls this).

    From here to the end of the tool call (:func:`sent_secrets_scope`) they
    are replaced wherever they turn up as text: Arcane's error message, the
    log line about it, the audit entry, the result.
    """
    values = _secret_values(body)
    if values:
        known = {*_sent_secrets.get(), *values}
        # Longest first: a value that contains another must go as a whole.
        _sent_secrets.set(tuple(sorted(known, key=len, reverse=True)))


@contextmanager
def sent_secrets_scope() -> Iterator[None]:
    """One tool call: what it sends is forgotten when it ends (``safety.tool`` wraps every tool in this)."""
    token = _sent_secrets.set(())
    try:
        yield
    finally:
        _sent_secrets.reset(token)


def _is_bare_word(name: str) -> bool:
    """A name that is one plain word ("token", "Password"), as it occurs in prose before a colon."""
    return re.search(r"[_.\-0-9]|[a-z][A-Z]", name) is None


#: One ``NAME=value`` string: an entry of a container's ``env`` list, or a ``--flag=value`` argument.
_NAMED_VALUE = re.compile(r"(?s)\A(?P<name>-{0,2}[A-Za-z0-9_.-]+)=(?P<value>.+)\Z")
#: A later line that starts another assignment: the string is a file of entries, not one entry.
_LATER_ASSIGNMENT = re.compile(r"\n[ \t]*(?:export[ \t]+)?[A-Za-z_][A-Za-z0-9_.-]{0,128}[ \t]*=")


#: Values that are no secret whatever the name: booleans / null (``reveal_secrets=true``) and ``<placeholders>``.
_NOT_A_VALUE = re.compile(r"(?i)[\"']?(?:true|false|yes|no|null|none|<[a-z0-9_ -]{1,64}>)[\"']?[).,;]*\Z")


class _Redactor:
    """Applies the text patterns and counts what they replaced."""

    def __init__(self) -> None:
        self.count = 0

    def _hit(self, replacement: str) -> str:
        self.count += 1
        return replacement

    def _assignment(self, match: re.Match[str]) -> str:
        value = match.group("value").strip()
        if value == REDACTED or _NOT_A_VALUE.match(value):
            return match.group(0)  # already replaced; or a flag / a placeholder, which gives nothing away
        if not is_secret_key(match.group("name").strip("\"'\\")):
            return match.group(0)
        return self._hit(f"{match.group('name')}{match.group('sep')}{REDACTED}")

    def _json_pair(self, match: re.Match[str]) -> str:
        value = match.group("value")
        quote = '\\"' if value.startswith("\\") else '"'
        if value.strip('\\"') == REDACTED or not is_secret_key(match.group("name").strip("\"'\\")):
            return match.group(0)
        return self._hit(f"{match.group('name')}{match.group('sep')}{quote}{REDACTED}{quote}")

    def _colon(self, match: re.Match[str]) -> str:
        name = match.group("name")
        if _is_bare_word(name) and name.lower() not in _HEADER_NAMES:
            return match.group(0)
        if name.endswith(("Error", "Exception", "Warning")):
            return match.group(0)  # "KeyError: 'data'" names an exception, not a key
        return self._assignment(match)

    def _pem(self, match: re.Match[str]) -> str:
        if match.group("label").strip().endswith(_PUBLIC_PEM):
            return match.group(0)
        return self._hit(REDACTED)

    def entry(self, text: str) -> str | None:
        """``NAME=[redacted]`` when ``text`` is one secret ``NAME=value`` entry — however many lines the value has."""
        named = _NAMED_VALUE.match(text)
        if named is None or not is_secret_key(named.group("name")) or _LATER_ASSIGNMENT.search(named.group("value")):
            return None
        return self._hit(f"{named.group('name')}={REDACTED}")

    def common(self, text: str) -> str:
        """Values this call sent as credentials, URL credentials and PEM blocks: the same in a file and in a line of prose."""
        for value in _sent_secrets.get():
            if value in text:
                text = text.replace(value, self._hit(REDACTED))
            escaped = json.dumps(value)[1:-1]
            if escaped != value and escaped in text:
                text = text.replace(escaped, self._hit(REDACTED))
        if "://" in text:
            text = _URL_USERINFO.sub(lambda match: self._hit(f"{match.group('scheme')}{REDACTED}@"), text)
        if "-----BEGIN " in text:
            text = _PEM_BLOCK.sub(self._pem, text)
        return text

    def inline(self, text: str) -> str:
        text = self.common(text)
        if _SECRET_KEY.search(text) is None:
            return text
        text = _INLINE_JSON_PAIR.sub(self._json_pair, text)
        text = _INLINE_ASSIGNMENT.sub(self._assignment, text)
        text = _INLINE_COLON.sub(self._colon, text)
        return _INLINE_FLAG.sub(self._assignment, text)

    def file(self, text: str) -> str:
        if "\n" in text:
            entry = self.entry(text)
            if entry is not None:
                return entry
        text = self.common(text)
        if _SECRET_KEY.search(text) is None:
            return text
        if "\n" in text:
            text = self._continued_values(text)
        return _SECRET_ASSIGNMENT.sub(self._assignment, text)

    def _continued_values(self, text: str) -> str:
        """Secret values that span lines: YAML block / folded / multi-line scalars, quoted ``.env`` values."""
        lines = text.split("\n")
        out: list[str] = []
        index = 0
        while index < len(lines):
            line = lines[index]
            match = _KEY_LINE.match(line.rstrip("\r"))
            end = index + 1
            if match is not None and is_secret_key(match.group("name").strip("\"'")):
                value = match.group("value").strip()
                if ":" in match.group("sep"):
                    # YAML: every following line indented deeper than the key belongs to its value —
                    # unless the value opens a mapping / sequence, whose own keys decide.
                    if value and value[0] not in "{[":
                        column = len(match.group("indent"))
                        while end < len(lines) and (not lines[end].strip() or _indent(lines[end]) > column):
                            end += 1
                        while end > index + 1 and not lines[end - 1].strip():
                            end -= 1
                elif value[:1] in ('"', "'") and value.count(value[0]) == 1:
                    # .env: a quoted value that is not closed on its line runs to the closing quote.
                    while end < len(lines) and value[0] not in lines[end]:
                        end += 1
                    end = min(end + 1, len(lines))
            if match is not None and end > index + 1:
                out.append(self._hit(f"{match.group('indent')}{match.group('name')}{match.group('sep')}{REDACTED}"))
            else:
                out.append(line)
            index = end
        return "\n".join(out)


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def redact_text(text: str) -> str:
    """``text`` as a *file* (compose, ``.env``, a request body) without its secrets.

    The value of every secret-looking ``NAME=value`` / ``NAME: value`` goes, to
    the end of the line and over the lines it continues on (a YAML block
    scalar, a quoted multi-line value); so do PEM private-key blocks and the
    credentials of URLs.  What :func:`redact_inline` finds inside the remaining
    lines (``--password value``, ``"name": "value"``) goes as well.
    """
    redactor = _Redactor()
    return redactor.inline(redactor.file(text))


def redact_inline(text: str) -> str:
    """``text`` as *prose* (an error text, a log line) without the secrets embedded in it.

    Narrower than :func:`redact_text`, so that the sentence survives: of
    ``NAME=value`` only the value up to the next whitespace goes, and
    ``name: value`` only counts for a name that is more than one bare word
    ("invalid token: expired" stays readable).  Also ``"name": "value"``,
    ``--password value``, ``Authorization: Bearer ...``, PEM blocks and URL
    credentials.
    """
    return _Redactor().inline(text)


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


#: Keys whose string value is a whole file (a compose file, ``.env`` content, a file read from a
#: project or volume): :func:`mask_secrets` treats it as a file even when it is a single line.
TEXT_KEYS = frozenset({"composeContent", "envContent", "content"})


#: A number under a secret-looking name is a secret (a numeric password, a PIN) unless the name says it is
#: a number *about* the secret: ``TOKEN_TTL``, ``passkeyCount``, ``tokenTtlSeconds``, ``KEY_SIZE``.
_NUMBER_ABOUT = re.compile(
    r"(?i)ttl|count|len|size|expir|timeout|seconds|minutes|hours|days|age|limit|max|min|version|port|bits|interval|rotation|index|id$"
)


_KEY_COLLECTION = re.compile(r"(?i)keys?\Z")


def _flat(value: Any) -> bool:
    """A dict / list that holds scalars only (a map of secrets, not a record that merely has a key-ish name)."""
    items = value.values() if isinstance(value, dict) else value
    return all(not isinstance(item, (dict, list, tuple)) for item in items)


def mask_secrets(value: Any, text_keys: frozenset[str] = TEXT_KEYS) -> tuple[Any, int]:
    """A copy of a tool *result* with secret values replaced, and how many values were replaced.

    For what the model is shown (container inspect output: ``config.env``,
    ``labels``; project records with their compose and ``.env`` files; logs).
    Same name list as the audit log (:func:`is_secret_key`), and at least as
    strict as :func:`redact` for everything but one case: :func:`redact`
    replaces whatever sits under a secret-looking key, and in an inspect
    result that can be a whole network called ``keycloak_default``.  Here:

    * a string or number under a secret-looking dict key (a label, an env map
      entry), also as an item of a list under such a key, becomes
      ``[redacted]`` — except a number whose name says what it measures
      (``TOKEN_TTL``, ``passkeyCount``);
    * a dict (or list of dicts) under such a key has **all** its values
      replaced when the name says "credentials" on its own (``secrets``,
      ``credentials``, ``auth``, ``tokens`` ...) or ends in ``key(s)`` and it
      only holds scalars (``apiKeys``); a record under a name that merely
      contains ``key`` (a network called ``keycloak_default``) is walked
      instead;
    * a string ``NAME=value`` (an ``env`` entry, a ``--password=...``
      argument) whose NAME looks secret becomes ``NAME=[redacted]``;
    * a string that is JSON is masked as the structure it encodes;
    * a string under one of ``text_keys``, and any string of several lines, is
      a file: :func:`redact_text`;
    * any other string is prose: :func:`redact_inline` (assignments, JSON
      pairs, flags, PEM blocks and URL credentials inside it).

    Empty strings, booleans and ``None`` are left alone (nothing to hide).
    """
    redactor = _Redactor()

    def text(item: str, key: object) -> str:
        entry = redactor.entry(item)
        if entry is not None:
            return entry
        embedded = _embedded_json(item)
        if embedded is not None:
            before = redactor.count
            masked = walk(embedded, None, False)
            return json.dumps(masked, ensure_ascii=False) if redactor.count > before else item
        if key in text_keys or "\n" in item:
            return redactor.file(item)
        return redactor.inline(item)

    def covers(name: object, child: Any) -> bool:
        """Is everything below ``name`` a secret?"""
        if not is_secret_key(name):
            return False
        if not isinstance(child, (dict, list, tuple)):
            return True
        # "keycloak_default" merely contains the word; "apiKeys" / "ssh_keys" end in it.
        return _STRONG_KEY.search(str(name)) is not None or (_KEY_COLLECTION.search(str(name)) is not None and _flat(child))

    def walk(item: Any, key: object, secret: bool) -> Any:
        if isinstance(item, dict):
            return {name: walk(child, name, secret or covers(name, child)) for name, child in item.items()}
        if isinstance(item, (list, tuple)):
            return [walk(child, key, secret) for child in item]  # ``"tokens": ["a", "b"]``: the key covers the items
        if isinstance(item, str) and item:
            if secret:
                redactor.count += 1
                return REDACTED
            return text(item, key)
        if secret and isinstance(item, (int, float)) and not isinstance(item, bool) and not _NUMBER_ABOUT.search(str(key)):
            redactor.count += 1
            return REDACTED
        return item

    return walk(value, None, False), redactor.count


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
