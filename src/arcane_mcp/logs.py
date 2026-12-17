"""Container logs: the end of a log file Arcane can only send whole.

Arcane v3.1.1 has one REST route for container logs,
``GET /api/agents/{id}/containers/{containerId}/logs/download``
(``backend/internal/container/handler.go`` ``DownloadContainerLogs``).  It
takes no parameters and streams **every** line Docker retains — stdout and
stderr, demultiplexed, each line prefixed with Docker's timestamp — as
``application/octet-stream`` (``service.go`` ``DownloadLogs``: ``Tail: "all"``,
``Timestamps: true``).  Live logs are websocket-only.  ``docs/api-notes.md``
§1.5 has the evidence.

So "the last 50 lines" is cut here, while the body streams past
(:func:`arcane_mcp.client.api_download`):

* memory is bounded whatever the log's size: :class:`LineTail` keeps the last
  ``tail`` matching lines, each at most :data:`LINE_CAP` bytes;
* the download is bounded too: after ``ARCANE_MCP_MAX_LOG_BYTES`` (default
  50 MB) it is stopped and the call fails — the lines read so far would be the
  *oldest* ones, and handing those out as "the tail" would mislead;
* what is returned is cleaned (terminal escape sequences, control characters,
  the fraction of the timestamp), masked like every result
  (:func:`arcane_mcp.audit.mask_secrets` — applications print connection
  strings and tokens), cut to :data:`MAX_LINE_CHARS` per line and to the
  response budget, dropping the oldest lines first.
"""

from __future__ import annotations

import logging
import os
import re
from collections import deque
from typing import Any

from .audit import mask_secrets
from .budget import ENV_VAR as BUDGET_ENV_VAR
from .budget import max_response_chars, serialized_size
from .client import ToolFailure, api_download

logger = logging.getLogger(__name__)

ENV_VAR = "ARCANE_MCP_MAX_LOG_BYTES"
#: Most bytes of one log download that are read before the call gives up; ``0`` disables the limit.
DEFAULT_MAX_LOG_BYTES = 50_000_000
DEFAULT_TAIL = 50
#: Most lines one call returns; a larger ``tail`` is lowered to this.
MAX_TAIL = 1000
#: Longest line shown.
MAX_LINE_CHARS = 500
#: Most bytes of one line that are kept while the log streams past (the rest of the line is skipped).
LINE_CAP = 8192
#: Room left in the response budget for everything but the lines (counters, hint).
_ENVELOPE_ROOM = 700

#: CSI / OSC and two-character terminal escape sequences (colours, cursor moves, window titles).
_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\\\)?|[@-Z\\\\-_])")
_CONTROL = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028\u2029]")
#: Docker's ``2026-01-31T12:00:00.123456789Z `` prefix: the fraction costs ten characters a line and tells nothing.
_TIMESTAMP = re.compile(r"\A(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)\.\d+(Z|[+-]\d\d:\d\d)(?= |\Z)")


def max_log_bytes() -> int:
    """The configured download limit in bytes; ``0`` means "no limit"."""
    raw = os.environ.get(ENV_VAR, "").strip()
    if not raw:
        return DEFAULT_MAX_LOG_BYTES
    try:
        return max(int(raw), 0)
    except ValueError:
        logger.warning("%s=%r is not an integer; using the default %d", ENV_VAR, raw, DEFAULT_MAX_LOG_BYTES)
        return DEFAULT_MAX_LOG_BYTES


class LineTail:
    """The last ``tail`` lines of a byte stream that contain ``search``, in bounded memory.

    ``feed`` takes the chunks in order, ``close`` ends the stream.  ``total``
    counts every line, ``matched`` the ones that contain ``search``
    (case-insensitive for ASCII; every line when there is no search text);
    ``lines`` holds the newest ``tail`` of those as ``(bytes, cut)`` — at most
    :data:`LINE_CAP` bytes each, ``cut`` when the line was longer.
    """

    def __init__(self, tail: int, search: str | None = None, max_bytes: int = 0) -> None:
        self.lines: deque[tuple[bytes, bool]] = deque(maxlen=tail)
        self.total = 0
        self.matched = 0
        self.received = 0
        self._needle = search.lower().encode() if search else b""
        self._max_bytes = max_bytes
        self._carry = bytearray()
        self._cut = False
        self._open = False  # a line has begun (it may be empty so far)

    def feed(self, chunk: bytes) -> None:
        self.received += len(chunk)
        if self._max_bytes and self.received > self._max_bytes:
            raise ToolFailure(
                f"The container's log is larger than {self._max_bytes} bytes ({ENV_VAR}); the download was stopped. "
                "Arcane can only send a container's whole log, so its last lines cannot be read without the rest.",
                hint=f"Nothing was changed; do not retry. Read it on the Docker host (docker logs --tail), or raise {ENV_VAR}.",
            )
        start = 0
        while start < len(chunk):
            end = chunk.find(b"\n", start)
            piece = chunk[start:] if end == -1 else chunk[start:end]
            room = LINE_CAP - len(self._carry)
            if len(piece) > room:
                self._cut = True
                piece = piece[:room]
            self._carry += piece
            self._open = True
            if end == -1:
                return
            self._emit()
            start = end + 1

    def close(self) -> None:
        """End of the stream: a last line without a newline counts too."""
        if self._open:
            self._emit()

    def _emit(self) -> None:
        line = bytes(self._carry)
        cut = self._cut
        self._carry.clear()
        self._cut = self._open = False
        self.total += 1
        if self._needle and self._needle not in line.lower():
            return
        self.matched += 1
        self.lines.append((line, cut))


def render_line(line: bytes, cut: bool = False) -> str:
    """One log line as shown to the model: text, cleaned, secrets masked, at most :data:`MAX_LINE_CHARS` (+ a marker).

    Masking happens on the line as kept, *before* it is shortened: a URL cut
    in front of its ``@`` no longer looks like one that carries a password.
    For the same reason a line that was cut at :data:`LINE_CAP` loses its last,
    incomplete word — and is not shown at all when it is one unbroken word.
    """
    text = line.decode("utf-8", "replace").rstrip("\r")
    text = _CONTROL.sub(" ", _ANSI.sub("", text)).rstrip()
    text = _TIMESTAMP.sub(r"\1\2", text)
    if cut:
        head, separator, _ = text.rpartition(" ")
        if not separator:
            return f"[a line longer than {LINE_CAP} bytes without spaces is not shown]"
        text = head
    masked, _ = mask_secrets(text)
    text = masked if isinstance(masked, str) else text
    if len(text) > MAX_LINE_CHARS or cut:
        return f"{text[:MAX_LINE_CHARS]} … [line shortened]"
    return text


async def fetch_log_tail(path: str, *, tail: int = DEFAULT_TAIL, search: str | None = None) -> dict[str, Any]:
    """Download the log at ``path`` and return its last ``tail`` lines (those containing ``search``), oldest first.

    ``{lines_total, [search, lines_matched], returned, lines, [truncated, hint], [note]}``; never more than the
    response budget, the newest lines winning.  ``path`` is the ``logs/download`` route built with ``agent_path``.
    """
    if tail < 1:
        raise ValueError(f"tail must be an integer >= 1, got {tail!r}; nothing was sent.")
    search = search.strip() if search else None
    collected = LineTail(min(tail, MAX_TAIL), search or None, max_log_bytes())
    await api_download(path, collected.feed)
    collected.close()

    budget = max_response_chars()
    room = max(budget - _ENVELOPE_ROOM, 0) if budget else None
    lines: list[str] = []
    used = 0
    for raw, cut in reversed(collected.lines):
        shown = render_line(raw, cut)
        used += serialized_size(shown) + 1
        if room is not None and used > room and lines:
            break
        lines.append(shown)
    lines.reverse()

    result: dict[str, Any] = {"lines_total": collected.total}
    if search:
        result["search"] = search
        result["lines_matched"] = collected.matched
    result["returned"] = len(lines)
    if len(lines) < len(collected.lines):
        result["truncated"] = True
        result["hint"] = (
            f"Only the newest {len(lines)} of the {len(collected.lines)} requested lines fit {budget} chars ({BUDGET_ENV_VAR}). "
            "Use a smaller tail or a search text."
        )
    if collected.total == 0:
        result["note"] = "Docker holds no log lines for this container (nothing was written, or its logging driver keeps none)."
    result["lines"] = lines
    return result
