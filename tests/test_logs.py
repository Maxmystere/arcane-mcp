"""The line collector and renderer behind ``get_container_logs`` (``arcane_mcp.logs``)."""

from __future__ import annotations

import random

import pytest

from arcane_mcp import logs
from arcane_mcp.client import ToolFailure
from arcane_mcp.logs import LINE_CAP, LineTail, render_line


def collect(data: bytes, sizes: list[int], tail: int = 1000, search: str | None = None) -> LineTail:
    collector = LineTail(tail, search)
    position = 0
    for size in sizes:
        collector.feed(data[position : position + size])
        position += size
    collector.feed(data[position:])
    collector.close()
    return collector


@pytest.mark.parametrize("seed", range(20))
def test_lines_do_not_depend_on_where_the_chunks_end(seed: int) -> None:
    rng = random.Random(seed)
    lines = [bytes(rng.choice(b"ab \r") for _ in range(rng.choice([0, 0, 1, 5, 40]))) for _ in range(rng.randrange(1, 30))]
    data = b"\n".join(lines) + (b"\n" if rng.random() < 0.5 else b"")
    expected = data.split(b"\n")
    if expected[-1] == b"":
        expected.pop()  # a final newline ends the last line, it does not begin another
    sizes = [rng.randrange(0, 12) for _ in range(40)]
    collector = collect(data, sizes)
    assert [line for line, _ in collector.lines] == expected
    assert collector.total == collector.matched == len(expected)
    assert collector.received == len(data)


def test_only_the_last_lines_are_held() -> None:
    collector = collect(b"".join(b"line %d\n" % n for n in range(10_000)), [4096] * 10, tail=3)
    assert [line for line, _ in collector.lines] == [b"line 9997", b"line 9998", b"line 9999"]
    assert collector.total == 10_000


def test_search_is_case_insensitive_and_counts_matches() -> None:
    collector = collect(b"ok\nWARN one\nok\nwarn two\nWarn three\n", [7, 9], tail=2, search="warn")
    assert [line for line, _ in collector.lines] == [b"warn two", b"Warn three"]
    assert (collector.total, collector.matched) == (5, 3)


def test_a_line_longer_than_the_cap_is_cut_and_the_next_line_is_intact() -> None:
    collector = collect(b"a" * (3 * LINE_CAP) + b"\nnext\n", [1000] * 30)
    (long, cut), (following, intact) = collector.lines
    assert (len(long), cut) == (LINE_CAP, True)
    assert (following, intact) == (b"next", False)


def test_the_download_limit_stops_the_stream() -> None:
    collector = LineTail(10, None, max_bytes=100)
    collector.feed(b"x\n" * 50)
    with pytest.raises(ToolFailure, match="larger than 100 bytes"):
        collector.feed(b"y")


@pytest.mark.parametrize(
    ("raw", "shown"),
    [
        (b"2026-01-31T12:00:00.123456789Z hello", "2026-01-31T12:00:00Z hello"),
        (b"2026-01-31T12:00:00.5+02:00 hello", "2026-01-31T12:00:00+02:00 hello"),
        (b"2026-01-31T12:00:00.123456789Z", "2026-01-31T12:00:00Z"),
        (b"no timestamp 2026-01-31T12:00:00.5Z here", "no timestamp 2026-01-31T12:00:00.5Z here"),
        (b"\x1b[32mgreen\x1b[0m \x1b]0;title\x07done\r", "green done"),
        (b"tab\tkept", "tab\tkept"),
        (b"", ""),
    ],
)
def test_render_line(raw: bytes, shown: str) -> None:
    assert render_line(raw) == shown


def test_a_cut_line_loses_its_incomplete_last_word() -> None:
    assert render_line(b"one two thr", cut=True) == "one two … [line shortened]"
    assert "not shown" in render_line(b"onetwothr", cut=True)


@pytest.mark.parametrize(
    ("value", "limit"), [(None, 50_000_000), ("", 50_000_000), ("1000", 1000), ("0", 0), ("-5", 0), ("lots", 50_000_000)]
)
def test_max_log_bytes(monkeypatch: pytest.MonkeyPatch, value: str | None, limit: int) -> None:
    if value is None:
        monkeypatch.delenv(logs.ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(logs.ENV_VAR, value)
    assert logs.max_log_bytes() == limit
