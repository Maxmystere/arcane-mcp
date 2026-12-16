"""The audit log: summaries only, no secrets, bounded size, and it never breaks a tool call."""

from __future__ import annotations

import builtins
import json
import os
import stat
import time
from pathlib import Path
from typing import Any

import pytest

from arcane_mcp import audit
from arcane_mcp.audit import REDACTED, AuditLog, mask_secrets, redact, redact_text, summarize


def entries(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


# ── redaction ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "key",
    [
        "token",
        "accessToken",
        "agent_token",
        "password",
        "PASSWORD",
        "registryPasswd",
        "secret",
        "awsSecretAccessKey",
        "apiKey",
        "X-Api-Key",
        "private_key",
        "Authorization",
        "credential",
        "credentials",
        "passphrase",
    ],
)
def test_secret_looking_keys_are_redacted_at_any_depth(key: str) -> None:
    value = {"name": "reg", "nested": [{"deeper": {key: "s3cr3t-value", "keep": "visible"}}], key: {"even": "a dict"}}
    for view in (redact(value), summarize(value)):
        text = json.dumps(view)
        assert "s3cr3t-value" not in text and "a dict" not in text
        assert view[key] == REDACTED and view["nested"][0]["deeper"][key] == REDACTED
        assert view["nested"][0]["deeper"]["keep"] == "visible" and view["name"] == "reg"


def test_ordinary_keys_are_kept() -> None:
    value = {"name": "radarr", "image": "nginx:1.27", "status": "running", "ports": [80], "enabled": True, "count": 3, "none": None}
    assert redact(value) == value and summarize(value) == value


def test_a_secret_key_with_no_value_stays_null() -> None:
    assert redact({"password": None, "token": ""}) == {"password": None, "token": REDACTED}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("DB_PASSWORD=hunter2", f"DB_PASSWORD={REDACTED}"),
        ("API_TOKEN = abc def", f"API_TOKEN = {REDACTED}"),
        ("  POSTGRES_PASSWORD: hunter2", f"  POSTGRES_PASSWORD: {REDACTED}"),
        ('      - "SECRET_KEY=abc"', f'      - "SECRET_KEY={REDACTED}'),
        ("Authorization: Bearer eyJhbGciOi", f"Authorization: {REDACTED}"),
        ("AWS_SECRET_ACCESS_KEY=AKIA/x+y==", f"AWS_SECRET_ACCESS_KEY={REDACTED}"),
        ("credentials=user:pw", f"credentials={REDACTED}"),
        ("PATH=/usr/bin", "PATH=/usr/bin"),
        ("TZ=Europe/Berlin", "TZ=Europe/Berlin"),
        ("image: ghcr.io/org/app:1.2", "image: ghcr.io/org/app:1.2"),
    ],
)
def test_env_style_assignments_in_strings(text: str, expected: str) -> None:
    assert redact(text) == expected
    assert redact({"env": [text, "LOG_LEVEL=debug"]}) == {"env": [expected, "LOG_LEVEL=debug"]}


def test_compose_and_env_file_content_lose_their_secret_values_only() -> None:
    compose = (
        "services:\n  db:\n    image: postgres:16\n    environment:\n      POSTGRES_PASSWORD: hunter2\n"
        "      POSTGRES_DB: app\n      - API_KEY=abc123\n    ports:\n      - 5432:5432\n"
    )
    cleaned = redact({"composeContent": compose, "envContent": "TOKEN=t0k\nTZ=UTC\n"})
    assert "hunter2" not in json.dumps(cleaned) and "abc123" not in json.dumps(cleaned) and "t0k" not in json.dumps(cleaned)
    assert "image: postgres:16" in cleaned["composeContent"] and "POSTGRES_DB: app" in cleaned["composeContent"]
    assert "5432:5432" in cleaned["composeContent"] and "TZ=UTC" in cleaned["envContent"]


def test_json_inside_a_string_is_redacted_as_json() -> None:
    """A multipart ``project`` part is a JSON string; its keys are looked at like any other."""
    part = json.dumps({"name": "demo", "composeContent": "x:\n  SECRET: s3cr3t\n", "registry": {"password": "pw", "url": "ghcr.io"}})
    cleaned = redact({"project": part})
    inner = json.loads(cleaned["project"])
    assert inner["registry"] == {"password": REDACTED, "url": "ghcr.io"} and "s3cr3t" not in cleaned["project"]
    assert summarize({"project": part})["project"]["registry"]["password"] == REDACTED


def test_url_credentials_are_redacted() -> None:
    assert redact("pull https://deploy:glpat-abc@registry.example.com/org/app failed") == (
        f"pull https://{REDACTED}@registry.example.com/org/app failed"
    )
    assert redact("http://localhost:3552/api/agents/0/projects") == "http://localhost:3552/api/agents/0/projects"


# ── summaries ──────────────────────────────────────────────────────────


def test_summaries_are_short() -> None:
    result = {
        "success": True,
        "activityId": "act-1",
        "logs": [f"line {i} " + "x" * 400 for i in range(5000)],
        "data": {"id": "p1", "composeContent": "y" * 100_000, "services": [{"name": f"s{i}"} for i in range(300)]},
    }
    view = summarize(result)
    assert len(json.dumps(view)) < 4000
    assert view["success"] is True and view["activityId"] == "act-1" and view["data"]["id"] == "p1"
    # first and last lines of the log survive, with the count of what is missing
    assert view["logs"][0].startswith("line 0 ") and view["logs"][-1].startswith("line 4999 ")
    assert view["logs"][3] == "… [4994 more items]" and len(view["logs"]) == 7
    assert view["logs"][0].endswith("more chars]") and len(view["logs"][0]) < 260


def test_summary_of_deep_and_wide_values_terminates() -> None:
    deep: Any = "leaf"
    for _ in range(50):
        deep = {"next": deep}
    wide = {f"k{i}": i for i in range(500)}
    assert len(json.dumps(summarize({"deep": deep, "wide": wide}))) < 2000
    assert summarize(wide)["…"] == "476 more keys"


def test_entry_is_bounded_even_when_handed_something_huge(tmp_path: Path) -> None:
    log = AuditLog(str(tmp_path / "audit.log"))
    log.write("operation_result", action="x", result={f"k{i}": "v" * 190 for i in range(24)}, error="e" * 50_000)
    line = (tmp_path / "audit.log").read_text()
    assert len(line) <= audit.MAX_ENTRY_CHARS + 1
    entry = json.loads(line)
    assert entry["clipped"] is True and entry["action"] == "x" and entry["event"] == "operation_result"


# ── writing ────────────────────────────────────────────────────────────


def test_write_appends_json_lines_with_timestamp(tmp_path: Path) -> None:
    log = AuditLog(str(tmp_path / "audit.log"))
    log.write("operation_proposed", action="remove_volume", target="volume:data", env_id="0", nothing=None)
    log.write("operation_result", action="remove_volume", success=True, duration_ms=12)
    first, second = entries(tmp_path / "audit.log")
    assert first["event"] == "operation_proposed" and first["target"] == "volume:data" and "nothing" not in first
    assert second["success"] is True and second["duration_ms"] == 12
    assert first["timestamp"].endswith("+00:00") and first["timestamp"] <= second["timestamp"]


def test_write_redacts_whatever_it_is_given(tmp_path: Path) -> None:
    """Belt and braces: a caller that forgot to summarise still cannot leak a secret."""
    log = AuditLog(str(tmp_path / "audit.log"))
    log.write("operation_proposed", arguments={"password": "pw-1", "env": ["API_KEY=k-2"]}, error="login with token=t-3 failed")
    text = (tmp_path / "audit.log").read_text()
    assert "pw-1" not in text and "k-2" not in text and "t-3" not in text


def test_log_file_is_private(tmp_path: Path) -> None:
    log = AuditLog(str(tmp_path / "audit.log"))
    log.write("x")
    assert stat.S_IMODE(os.stat(tmp_path / "audit.log").st_mode) == 0o600


def test_path_comes_from_the_environment_with_a_home_default(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv(audit.ENV_VAR, raising=False)
    assert AuditLog().target == str(tmp_path / ".arcane-mcp-audit.log")
    monkeypatch.setenv(audit.ENV_VAR, str(tmp_path / "custom" / "a.log"))
    log = AuditLog()
    log.write("x")
    assert log.path == str(tmp_path / "custom" / "a.log") and (tmp_path / "custom" / "a.log").exists()  # parent is created


@pytest.mark.parametrize("value", ["stderr", "STDERR", "-", " stderr "])
def test_stderr_can_be_selected_explicitly(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], value: str) -> None:
    monkeypatch.setenv(audit.ENV_VAR, value)
    log = AuditLog()
    assert log.target == "stderr" and log.path is None
    log.write("operation_result", action="restart_container", success=True)
    captured = capsys.readouterr()
    assert captured.out == ""  # stdout carries the MCP stdio transport
    assert json.loads(captured.err)["action"] == "restart_container"
    assert log.tail(10) == []


def test_read_only_location_falls_back_to_the_temp_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The Hermes container: read-only root filesystem, only /tmp is writable."""
    temp = tmp_path / "tmp"
    temp.mkdir()
    monkeypatch.setattr(audit.tempfile, "gettempdir", lambda: str(temp))
    blocked = tmp_path / "home" / ".arcane-mcp-audit.log"
    real_open = os.open

    def read_only_fs(path: Any, flags: int, mode: int = 0o777, **kwargs: Any) -> int:
        if str(path) == str(blocked):
            raise OSError(30, "Read-only file system", str(path))
        return real_open(path, flags, mode, **kwargs)

    monkeypatch.setattr(audit.os, "open", read_only_fs)
    log = AuditLog(str(blocked))
    log.write("operation_result", action="one")
    log.write("operation_result", action="two")
    assert log.path == str(temp / "arcane-mcp-audit.log")
    assert [entry["action"] for entry in entries(temp / "arcane-mcp-audit.log")] == ["one", "two"]
    assert [entry["action"] for entry in log.tail(5)] == ["one", "two"]
    assert capsys.readouterr().out == ""


def test_unwritable_everywhere_falls_back_to_stderr_and_never_raises(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def nothing_is_writable(*args: Any, **kwargs: Any) -> int:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(audit.os, "open", nothing_is_writable)
    log = AuditLog(str(tmp_path / "audit.log"))
    log.write("operation_result", action="one")
    log.write("operation_result", action="two")
    captured = capsys.readouterr()
    assert captured.out == ""
    assert [json.loads(line)["action"] for line in captured.err.splitlines() if line.startswith("{")] == ["one", "two"]
    assert log.target == "stderr"


def test_a_directory_as_log_path_does_not_break_anything(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "logs").mkdir()
    (tmp_path / "tmp").mkdir()
    monkeypatch.setattr(audit.tempfile, "gettempdir", lambda: str(tmp_path / "tmp"))
    log = AuditLog(str(tmp_path / "logs"))  # a directory: open() fails with IsADirectoryError
    log.write("operation_result", action="one")
    assert log.target == str(tmp_path / "tmp" / "arcane-mcp-audit.log")
    assert capsys.readouterr().out == ""


def test_closed_stderr_is_survived(monkeypatch: pytest.MonkeyPatch) -> None:
    class Closed:
        def write(self, text: str) -> int:
            raise ValueError("I/O operation on closed file")

        def flush(self) -> None:
            raise ValueError("I/O operation on closed file")

    monkeypatch.setattr(audit.sys, "stderr", Closed())
    AuditLog("stderr").write("operation_result", action="one")  # must not raise


def test_unserialisable_values_do_not_raise(tmp_path: Path) -> None:
    log = AuditLog(str(tmp_path / "audit.log"))
    log.write("operation_result", result={"when": object(), "set": {1, 2}})
    assert entries(tmp_path / "audit.log")[0]["event"] == "operation_result"


def test_fallback_file_is_not_written_through_a_symlink(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The fallback lives in a shared temp dir: a planted symlink must not redirect the log."""
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me\n")
    link = tmp_path / "audit.log"
    link.symlink_to(victim)
    temp = tmp_path / "tmp"
    temp.mkdir()
    monkeypatch.setattr(audit.tempfile, "gettempdir", lambda: str(temp))
    log = AuditLog(str(link))
    log.write("operation_result", action="one")
    assert victim.read_text() == "keep me\n"
    assert log.path == str(temp / "arcane-mcp-audit.log")


def test_no_home_directory_means_temp_dir_not_a_tilde_folder(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv(audit.ENV_VAR, raising=False)
    monkeypatch.setattr(audit.os.path, "expanduser", lambda path: path)  # no HOME, no passwd entry
    monkeypatch.setattr(audit.tempfile, "gettempdir", lambda: str(tmp_path))
    assert AuditLog().target == str(tmp_path / "arcane-mcp-audit.log")


# ── rotation ───────────────────────────────────────────────────────────


def test_rotation_by_size_keeps_three_files(tmp_path: Path) -> None:
    path = tmp_path / "audit.log"
    log = AuditLog(str(path), max_bytes=2000, file_count=3)
    for index in range(200):
        log.write("operation_result", action="restart_container", n=index, pad="p" * 100)
    files = sorted(p.name for p in tmp_path.iterdir())
    assert files == ["audit.log", "audit.log.1", "audit.log.2"]
    assert all(os.stat(tmp_path / name).st_size <= 2000 for name in files)
    # the newest entries are in the current file, older ones in .1, then .2; nothing is duplicated
    numbers = [entry["n"] for name in ("audit.log.2", "audit.log.1", "audit.log") for entry in entries(tmp_path / name)]
    assert numbers == sorted(numbers) and numbers[-1] == 199 and len(set(numbers)) == len(numbers)


def test_default_rotation_is_5_mb_times_3() -> None:
    assert audit.MAX_BYTES == 5 * 1024 * 1024 and audit.FILE_COUNT == 3
    log = AuditLog("stderr")
    assert log.max_bytes == audit.MAX_BYTES and log.file_count == 3


def test_single_file_mode_truncates(tmp_path: Path) -> None:
    log = AuditLog(str(tmp_path / "audit.log"), max_bytes=500, file_count=1)
    for index in range(50):
        log.write("operation_result", n=index, pad="p" * 100)
    assert [p.name for p in tmp_path.iterdir()] == ["audit.log"]
    assert os.stat(tmp_path / "audit.log").st_size <= 500


# ── reading the tail ───────────────────────────────────────────────────


def test_tail_returns_the_newest_entries_oldest_first(tmp_path: Path) -> None:
    log = AuditLog(str(tmp_path / "audit.log"))
    for index in range(30):
        log.write("operation_result", n=index)
    assert [entry["n"] for entry in log.tail(5)] == [25, 26, 27, 28, 29]
    assert len(log.tail(500)) == 30 and log.tail(0) == []
    assert AuditLog(str(tmp_path / "missing.log")).tail(5) == []


def test_tail_does_not_load_the_whole_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Regression (review finding 3): ``read_lines`` did ``f.readlines()`` on an unrotated file."""
    path = tmp_path / "audit.log"
    with path.open("w") as handle:
        for index in range(40_000):
            handle.write(json.dumps({"event": "operation_result", "n": index, "pad": "p" * 80}) + "\n")
    size = os.stat(path).st_size
    assert size > 4_000_000
    read = 0
    real_open = builtins.open

    class Counting:
        def __init__(self, handle: Any) -> None:
            self.handle = handle

        def __enter__(self) -> Counting:
            return self

        def __exit__(self, *args: Any) -> None:
            self.handle.close()

        def read(self, count: int = -1) -> bytes:
            nonlocal read
            data: bytes = self.handle.read(count)
            read += len(data)
            return data

        def __getattr__(self, name: str) -> Any:
            return getattr(self.handle, name)

    monkeypatch.setattr(audit, "open", lambda *args, **kwargs: Counting(real_open(*args, **kwargs)), raising=False)
    tail = AuditLog(str(path)).tail(50)
    assert [entry["n"] for entry in tail] == list(range(39_950, 40_000))
    assert 0 < read <= 2 * 64 * 1024, f"read {read} of {size} bytes"


def test_tail_continues_into_rotated_files(tmp_path: Path) -> None:
    log = AuditLog(str(tmp_path / "audit.log"), max_bytes=1500, file_count=3)
    for index in range(40):
        log.write("operation_result", n=index, pad="p" * 100)
    in_current = len(entries(tmp_path / "audit.log"))
    tail = log.tail(in_current + 5)
    assert [entry["n"] for entry in tail] == list(range(40 - in_current - 5, 40))


def test_tail_survives_garbage_lines_and_caps_the_count(tmp_path: Path) -> None:
    path = tmp_path / "audit.log"
    path.write_text('{"event": "a"}\nnot json at all\n\n[1, 2]\n{"event": "b"}\n')
    tail = AuditLog(str(path)).tail(10)
    assert tail == [{"event": "a"}, {"raw": "not json at all"}, {"raw": "[1, 2]"}, {"event": "b"}]
    assert audit.MAX_TAIL == 1000


def test_process_wide_log_follows_the_environment_after_a_reset(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(audit.ENV_VAR, str(tmp_path / "one.log"))
    audit.reset_audit_log()
    assert audit.get_audit_log().target == str(tmp_path / "one.log")
    assert audit.get_audit_log() is audit.get_audit_log()
    monkeypatch.setenv(audit.ENV_VAR, "stderr")
    audit.reset_audit_log()
    assert audit.get_audit_log().target == "stderr"
    audit.reset_audit_log()


@pytest.mark.parametrize(
    "text",
    [
        "y" * 200_000,  # base64 / a minified line: one endless run of name characters
        "a." * 25_000,  # a dotted path: a word boundary at every second character
        "key " * 50_000,
        "http://" + "u" * 200_000,
        "x://" * 50_000,
        ("x" * 400 + " the key is here\n") * 1000,  # log lines: a long run and a secret word in each
        ("https://" + "h" * 300 + "/path token=abc ") * 2000,
    ],
    ids=["run", "dotted", "words", "url-user", "schemes", "log-lines", "urls"],
)
def test_redaction_is_linear_in_the_length_of_the_text(text: str) -> None:
    """Regression: the patterns rescanned a long run from every position (20 KB of ``a.a.`` took 11 s, 100 KB of ``y`` 8 s).

    Every audit entry and every error text goes through ``redact_text``, so one
    long log line stalled the tool call that produced it.
    """
    started = time.perf_counter()
    redact_text(text)
    summarize({"log": text})
    mask_secrets([text, "A=" + text])
    assert time.perf_counter() - started < 2.0


def test_bounded_patterns_still_redact_long_names_and_urls() -> None:
    long_name = "traefik.http.middlewares." + "very-long-middleware-name." * 8 + "basicauth.password"
    assert redact_text(f"{long_name}=hunter2") == f"{long_name}=[redacted]"
    assert redact_text("see postgres://admin:hunter2@db:5432/app now") == "see postgres://[redacted]@db:5432/app now"
    assert redact_text('"API_KEY": "abc"\nPLAIN=1') == '"API_KEY": [redacted]\nPLAIN=1'
