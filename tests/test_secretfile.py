"""Secrets from files: ``ARCANE_API_KEY_FILE`` (and the rules every ``<NAME>_FILE`` variable follows).

A container mounts its secrets as files.  The file's content, stripped, is the
secret; a file that is named but unusable is an error, never "no secret".
"""

from __future__ import annotations

from pathlib import Path

import pytest
from pytest_httpx import HTTPXMock

from arcane_mcp import client
from arcane_mcp.safety import ConfigurationError
from arcane_mcp.secretfile import MAX_SECRET_FILE_BYTES, SecretError, read_secret

SECRET = "arc_file-key-5e1c9a7d"


@pytest.fixture
def no_cached_client(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client, "_client", None)


def secret_file(tmp_path: Path, content: str | bytes = SECRET + "\n") -> str:
    path = tmp_path / "secret"
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")
    return str(path)


# ── read_secret ────────────────────────────────────────────────────────


def test_value_from_the_variable() -> None:
    assert read_secret("X_KEY", {"X_KEY": " abc \n"}) == "abc"


@pytest.mark.parametrize("environ", [{}, {"X_KEY": ""}, {"X_KEY": "  "}, {"X_KEY_FILE": ""}, {"X_KEY": "", "X_KEY_FILE": " "}])
def test_unset_or_empty_is_none(environ: dict[str, str]) -> None:
    assert read_secret("X_KEY", environ) is None


@pytest.mark.parametrize("content", [SECRET, SECRET + "\n", f"  {SECRET}\r\n\n", f"\n{SECRET}\t"])
def test_value_from_the_file_is_stripped(content: str, tmp_path: Path) -> None:
    assert read_secret("X_KEY", {"X_KEY_FILE": secret_file(tmp_path, content)}) == SECRET
    assert read_secret("X_KEY", {"X_KEY": "", "X_KEY_FILE": secret_file(tmp_path, content)}) == SECRET


def test_both_set_is_refused_without_showing_either(tmp_path: Path) -> None:
    with pytest.raises(SecretError) as caught:
        read_secret("X_KEY", {"X_KEY": "inline-value-77", "X_KEY_FILE": secret_file(tmp_path)})
    text = str(caught.value)
    assert "X_KEY and X_KEY_FILE are both set" in text
    assert "inline-value-77" not in text and SECRET not in text


@pytest.mark.parametrize(
    ("content", "named"),
    [
        ("", "is empty"),
        (" \n\t\n", "is empty"),
        (b"\xff\xfe\x00k", "not a UTF-8 text file"),
        ("k" * (MAX_SECRET_FILE_BYTES + 1), "larger than"),
    ],
)
def test_an_unusable_file_is_refused(content: str | bytes, named: str, tmp_path: Path) -> None:
    path = secret_file(tmp_path, content)
    with pytest.raises(SecretError) as caught:
        read_secret("X_KEY", {"X_KEY_FILE": path})
    assert named in str(caught.value) and f"X_KEY_FILE={path!r}" in str(caught.value)
    assert "kkkk" not in str(caught.value)


def test_a_missing_file_or_a_directory_is_refused(tmp_path: Path) -> None:
    for path in (tmp_path / "nope", tmp_path):
        with pytest.raises(SecretError, match="cannot be read"):
            read_secret("X_KEY", {"X_KEY_FILE": str(path)})


# ── ARCANE_API_KEY_FILE ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_api_key_is_read_from_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, httpx_mock: HTTPXMock, no_cached_client: None
) -> None:
    monkeypatch.delenv("ARCANE_API_KEY")
    monkeypatch.setenv("ARCANE_API_KEY_FILE", secret_file(tmp_path))
    httpx_mock.add_response(json={"success": True, "data": {}})
    await client.api_request("GET", client.agent_path("0", "containers", "counts"))
    assert httpx_mock.get_requests()[0].headers["X-Api-Key"] == SECRET  # no trailing newline


def test_no_key_at_all_is_still_reported_by_the_first_call(monkeypatch: pytest.MonkeyPatch, no_cached_client: None) -> None:
    monkeypatch.delenv("ARCANE_API_KEY")
    client.check_api_key_config()  # not a startup error
    with pytest.raises(client.NotConfiguredError, match="ARCANE_BASE_URL and ARCANE_API_KEY are not both set"):
        client.require_client()


def test_an_unreadable_key_file_never_means_no_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_cached_client: None) -> None:
    monkeypatch.delenv("ARCANE_API_KEY")
    monkeypatch.setenv("ARCANE_API_KEY_FILE", str(tmp_path / "missing"))
    with pytest.raises(client.NotConfiguredError, match="ARCANE_API_KEY_FILE=.* cannot be read"):
        client.require_client()
    with pytest.raises(SecretError):
        client.check_api_key_config()


@pytest.mark.parametrize("both", [False, True])
def test_the_server_does_not_start_with_an_unusable_key_configuration(both: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from arcane_mcp.server import build_server

    if both:  # conftest sets ARCANE_API_KEY
        monkeypatch.setenv("ARCANE_API_KEY_FILE", secret_file(tmp_path))
        expected = "ARCANE_API_KEY and ARCANE_API_KEY_FILE are both set"
    else:
        monkeypatch.delenv("ARCANE_API_KEY")
        monkeypatch.setenv("ARCANE_API_KEY_FILE", str(tmp_path / "missing"))
        expected = "cannot be read"
    with pytest.raises(ConfigurationError) as caught:
        build_server()
    assert expected in str(caught.value)
    assert "test-key-abc123" not in str(caught.value) and SECRET not in str(caught.value)


def test_the_server_starts_with_a_key_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from arcane_mcp.server import build_server

    monkeypatch.delenv("ARCANE_API_KEY")
    monkeypatch.setenv("ARCANE_API_KEY_FILE", secret_file(tmp_path))
    assert build_server().name == "arcane-mcp"
