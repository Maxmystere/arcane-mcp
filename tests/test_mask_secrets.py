"""``audit.mask_secrets`` / ``safety.masked_result``: secrets out of results the model is shown.

The audit log has its own, coarser redaction (``audit.redact``, tested in
``test_audit.py``).  A tool *result* must stay usable, so only whole string
values are replaced here and structure is never dropped.
"""

from __future__ import annotations

from typing import Any

import pytest

from arcane_mcp import audit, safety
from arcane_mcp.audit import REDACTED, mask_secrets
from arcane_mcp.budget import fit_to_budget
from arcane_mcp.client import ToolFailure
from tests.conftest import audit_entries, call_tool_error

#: Valid YAML, although its middle is missing: the marker stands in a comment.
CUT_COMPOSE = "services:\n  a:\n    image: nginx\n# the...[812 chars truncated]... end\n"


@pytest.mark.parametrize(
    "entry",
    [
        "DB_PASSWORD=hunter2",
        "API_TOKEN=abc.def",
        "AWS_SECRET_ACCESS_KEY=AKIA/with=equals",
        "POSTGRES_PASSWD=x",
        "SSH_PASSPHRASE=a b c",
        "REGISTRY_CREDENTIALS=dXNlcjpwdw==",
        "Authorization=Bearer abc",
        "--api-key=s3cr3t",
        "MULTILINE_PRIVATE_KEY=-----BEGIN-----\nabc\n-----END-----",
    ],
)
def test_env_entries_with_a_secret_name_lose_their_value(entry: str) -> None:
    masked, count = mask_secrets([entry])
    name = entry.split("=", 1)[0]
    assert masked == [f"{name}={REDACTED}"]
    assert count == 1


@pytest.mark.parametrize(
    "entry",
    [
        "PATH=/usr/local/bin:/opt/key:/bin",  # "key:" inside a value is not an assignment
        "TZ=Europe/Berlin",
        "LOG_LEVEL=debug",
        "JAVA_OPTS=-Dfoo=bar",
        "nginx",
        "-g",
        "daemon off;",
        "",
    ],
)
def test_ordinary_strings_are_left_alone(entry: str) -> None:
    assert mask_secrets([entry]) == ([entry], 0)


def test_string_values_under_secret_keys_are_replaced_and_structures_are_kept() -> None:
    value = {
        "labels": {
            "com.example.api-token": "abc",
            "com.docker.compose.project": "media",
            "traefik.http.routers.keycloak.rule": "Host(`x`)",
        },
        "networkSettings": {"networks": {"keycloak_default": {"ipAddress": "172.18.0.2", "aliases": ["keycloak"]}}},
        "env": {"DB_PASSWORD": "hunter2", "DB_HOST": "db", "TOKEN_TTL": 30, "EMPTY_SECRET": ""},
        "updateInfo": {"usedCredential": True},
    }
    masked, count = mask_secrets(value)
    assert masked["labels"] == {
        "com.example.api-token": REDACTED,
        "com.docker.compose.project": "media",
        "traefik.http.routers.keycloak.rule": REDACTED,  # a label *name* with "key" in it: over-masked, by design
    }
    # A network that happens to be called keycloak_default is walked, not replaced.
    assert masked["networkSettings"] == value["networkSettings"]
    assert masked["env"] == {"DB_PASSWORD": REDACTED, "DB_HOST": "db", "TOKEN_TTL": 30, "EMPTY_SECRET": ""}
    assert masked["updateInfo"] == {"usedCredential": True}
    assert count == 3


def test_url_passwords_are_masked_whatever_the_variable_is_called() -> None:
    masked, count = mask_secrets({"config": {"env": ["DATABASE_URL=postgres://app:hunter2@db:5432/app", "REDIS=redis://cache:6379"]}})
    assert masked["config"]["env"] == [f"DATABASE_URL=postgres://{REDACTED}@db:5432/app", "REDIS=redis://cache:6379"]
    assert count == 1


def test_the_input_is_not_modified() -> None:
    original: dict[str, Any] = {"config": {"env": ["API_KEY=abc"]}}
    mask_secrets(original)
    assert original == {"config": {"env": ["API_KEY=abc"]}}


def test_masked_result_counts_and_only_notes_when_something_was_masked() -> None:
    assert safety.masked_result({"config": {"env": ["TZ=UTC"]}}) == {"secrets_redacted": 0, "data": {"config": {"env": ["TZ=UTC"]}}}
    result = safety.masked_result({"config": {"env": ["API_KEY=abc", "DB_PASSWORD=x"]}})
    assert result["secrets_redacted"] == 2
    assert result["note"] == safety.REDACTED_NOTE
    assert "abc" not in str(result)


def test_audit_disclosure_names_the_tool_and_target_and_nothing_else() -> None:
    safety.audit_disclosure("inspect_container", "web", "0")
    (entry,) = audit_entries("secrets_revealed")
    assert {key: entry[key] for key in ("action", "target", "env_id", "classification")} == {
        "action": "inspect_container",
        "target": "web",
        "env_id": "0",
        "classification": "read",
    }
    assert set(entry) == {"timestamp", "event", "action", "target", "env_id", "classification"}


def test_audit_disclosure_needs_a_classified_tool() -> None:
    with pytest.raises(KeyError):
        safety.audit_disclosure("no_such_tool", "x")


# ── the default for every tool result ─────────────────────────────────


def test_file_text_under_a_text_key_loses_secret_assignments_only() -> None:
    compose = "services:\n  db:\n    image: postgres:16\n    environment:\n      - POSTGRES_PASSWORD=hunter2\n      TZ: UTC\n"
    masked, count = audit.mask_secrets({"name": "radarr", "composeContent": compose, "envContent": "API_TOKEN=abc\nPORT=80\n"})
    assert count == 2 and "hunter2" not in str(masked) and "abc" not in str(masked)
    assert masked["composeContent"] == compose.replace("hunter2", "[redacted]")
    assert masked["envContent"] == "API_TOKEN=[redacted]\nPORT=80\n"
    # A text of several lines is a file under any key (``compose``, ``data``, ``output`` ...).
    assert audit.mask_secrets({"description": compose})[0] == {"description": compose.replace("hunter2", "[redacted]")}


def test_strings_in_a_list_under_a_secret_key_are_masked() -> None:
    masked, count = audit.mask_secrets({"tokens": ["a", "b"], "names": ["a"], "sshKeys": [{"name": "db", "meta": {"n": 1}}]})
    assert masked == {"tokens": ["[redacted]", "[redacted]"], "names": ["a"], "sshKeys": [{"name": "db", "meta": {"n": 1}}]}
    assert count == 2


def test_every_tool_result_is_masked_unless_marked() -> None:
    result = {"confirmation_token": "0123456789abcdef", "labels": {"backup.password": "hunter2"}, "status": "confirmation_required"}
    masked = safety._mask_output(result)
    assert masked == {**result, "labels": {"backup.password": "[redacted]"}}  # the token is the model's to use
    assert safety._mask_output(["API_KEY=abc", "TZ=UTC"]) == ["API_KEY=[redacted]", "TZ=UTC"]
    assert safety._mask_output("plain text") == "plain text" and safety._mask_output(None) is None
    kept = safety._mask_output(safety.unmasked({"token": "arc_wh_secret"}))
    assert kept == {"token": "arc_wh_secret"} and type(kept) is dict
    assert safety._mask_output(safety.sensitive_result({"env": ["API_KEY=abc"]}))["data"] == {"env": ["API_KEY=abc"]}


def test_secret_bearing_result_unwraps_arcanes_envelope_and_audits_a_reveal() -> None:
    answer = {"success": True, "data": {"config": {"env": ["API_KEY=abc"]}}}
    hidden = safety.secret_bearing_result(answer, reveal=False, action="inspect_image", target="nginx", env_id="0")
    assert hidden["data"] == {"config": {"env": ["API_KEY=[redacted]"]}} and hidden["secrets_redacted"] == 1
    assert "reveal_secrets=true" in hidden["note"]
    assert audit_entries() == []
    shown = safety.secret_bearing_result(answer, reveal=True, action="inspect_image", target="nginx", env_id="0")
    assert shown["data"] == {"config": {"env": ["API_KEY=abc"]}} and shown["classification"] == "credential_sensitive"
    (entry,) = audit_entries()
    assert (entry["event"], entry["action"], entry["target"]) == ("secrets_revealed", "inspect_image", "nginx")
    assert "abc" not in str(entry)


def test_a_masked_file_cannot_be_written_back() -> None:
    safety.refuse_masked_content(None, "compose file")
    safety.refuse_masked_content("services:\n  a:\n    image: nginx\n", "compose file")
    with pytest.raises(ToolFailure, match="masked copy") as caught:
        safety.refuse_masked_content("services:\n  a:\n    environment:\n      - DB_PASSWORD=[redacted]\n", "compose file")
    assert "reveal_secrets=true" in str(caught.value)


def test_a_file_the_budget_cut_cannot_be_written_back() -> None:
    """Regression: the marker can land in a comment, so a cut compose file may still be valid YAML."""
    compose = "services:\n  a:\n    image: nginx\n" + "# a comment line\n" * 3000
    cut = fit_to_budget({"data": {"composeContent": compose, "envContent": "A=1\n" * 1500}})["data"]
    assert len(cut["composeContent"]) < len(compose)
    with pytest.raises(ToolFailure, match="shortened copy") as caught:
        safety.refuse_masked_content(cut["composeContent"], "compose file")
    assert "ARCANE_MCP_MAX_RESPONSE_CHARS" in str(caught.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["elicit", "token", "none"])
@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("update_project", {"project": "myapp", "compose_content": CUT_COMPOSE}),
        ("update_project", {"project": "myapp", "env_content": "A=1\nB=...[812 chars truncated]...\nC=3\n"}),
        ("deploy_project", {"project_name": "myapp", "compose_content": CUT_COMPOSE}),
    ],
)
async def test_the_project_tools_send_nothing_for_a_cut_file(
    mcp: Any, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch, mode: str, tool: str, arguments: dict[str, Any]
) -> None:
    monkeypatch.setenv(safety.CONFIRM_ENV_VAR, mode)
    assert "shortened copy" in await call_tool_error(mcp, tool, **arguments)
    assert httpx_mock.get_requests() == [] and audit_entries() == []


# ── Phase 4 review: what the mask missed ──


@pytest.mark.parametrize(
    "name",
    [
        "DB_PASS",
        "MYSQL_ROOT_PASS",
        "SMTP_PASS",
        "MYSQL_PWD",
        "dbPwd",
        "pwd",
        "REDIS_AUTH",
        "auth",
        "registryAuth",
        "auths",
        "cookie",
        "DSN",
    ],
)
def test_more_spellings_of_a_secret_name(name: str) -> None:
    """Regression: ``*_PASS`` (named in the brief), ``PWD`` and ``AUTH`` names were not on the list."""
    assert audit.is_secret_key(name)
    assert mask_secrets({"env": [f"{name}=hunter2"], "labels": {name: "hunter2"}})[0] == {
        "env": [f"{name}={REDACTED}"],
        "labels": {name: REDACTED},
    }
    assert "hunter2" not in audit.redact_text(f"{name}=hunter2")


@pytest.mark.parametrize(
    "name", ["PWD", "OLDPWD", "bypass", "passthrough", "compass", "authType", "authMethod", "author", "secrets_redacted"]
)
def test_names_that_only_look_alike_are_kept(name: str) -> None:
    assert not audit.is_secret_key(name)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("redis://:hunter2@redis:6379/0", "redis://[redacted]@redis:6379/0"),
        ("https://ghp_hunter2@github.com/o/r.git", "https://[redacted]@github.com/o/r.git"),
        ("postgres://app:hunter2@with@signs@db/app", "postgres://[redacted]@db/app"),
        ("https://example.com/users/me@example.com", "https://example.com/users/me@example.com"),
        ("http://host:8080/path?mail=a@b", "http://host:8080/path?mail=a@b"),
    ],
)
def test_url_credentials_without_a_user_or_without_a_colon(url: str, expected: str) -> None:
    """Regression: only ``user:password@`` was recognised, and a password containing ``@`` kept its tail."""
    assert audit.redact_text(url) == expected
    assert audit.redact_inline(f"clone of {url} failed") == f"clone of {expected} failed"
    assert mask_secrets({"env": [f"REDIS_URL={url}"]})[0] == {"env": [f"REDIS_URL={expected}"]}


def test_multi_line_values_are_redacted_whole() -> None:
    """Regression: only the first line of a block scalar / PEM key was replaced; the key body stayed."""
    compose = (
        "services:\n  a:\n    image: x\n    environment:\n"
        "      SSH_PRIVATE_KEY: |\n        -----BEGIN OPENSSH PRIVATE KEY-----\n        b3BlbnNzaC1rZXktdjEAAAAA\n"
        "        -----END OPENSSH PRIVATE KEY-----\n"
        "      DB_PASSWORD: >-\n        hunter2\n        continued\n\n"
        "      TZ: UTC\n  keycloak:\n    image: kc\n"
    )
    masked = mask_secrets({"composeContent": compose})[0]["composeContent"]
    assert masked == (
        "services:\n  a:\n    image: x\n    environment:\n"
        "      SSH_PRIVATE_KEY: [redacted]\n      DB_PASSWORD: [redacted]\n\n"
        "      TZ: UTC\n  keycloak:\n    image: kc\n"
    )
    assert audit.redact_text(compose) == masked
    # One env entry whose value has several lines, and a quoted multi-line value in a .env file.
    assert audit.redact("TLS_KEY=-----BEGIN PRIVATE KEY-----\nMIIEhunter2keybody\n-----END") == "TLS_KEY=[redacted]"
    assert mask_secrets(["DB_PASS=line one\nline two"])[0] == ["DB_PASS=[redacted]"]
    assert audit.redact_text('A=1\nDB_PASS="line one\nline two"\nB=2') == "A=1\nDB_PASS=[redacted]\nB=2"
    # A PEM private key is a secret wherever it stands; a certificate is not.
    pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEhunter2\n-----END RSA PRIVATE KEY-----"
    assert mask_secrets({"note": f"cert: {pem} end"})[0] == {"note": "cert: [redacted] end"}
    certificate = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----"
    assert mask_secrets({"ca": certificate})[0] == {"ca": certificate}


def test_secrets_inside_ordinary_strings_and_below_secret_keys() -> None:
    """Regression: the mask was weaker than the audit redaction (assignments in prose, dicts, JSON, numbers)."""
    cases: list[tuple[Any, Any]] = [
        ({"message": "Setting DB_PASSWORD=hunter2 done"}, {"message": "Setting DB_PASSWORD=[redacted] done"}),
        ({"log_tail": ["RUN echo NPM_TOKEN=hunter2 > ~/.npmrc"]}, {"log_tail": ["RUN echo NPM_TOKEN=[redacted] > ~/.npmrc"]}),
        ({"cmd": "mysql --password hunter2 -h db"}, {"cmd": "mysql --password [redacted] -h db"}),
        ({"line": 'got {"password":"hunter2"} back'}, {"line": 'got {"password":"[redacted]"} back'}),
        ({"line": "api_key: hunter2 rejected"}, {"line": "api_key: [redacted] rejected"}),
        ({"header": "Authorization: Bearer hunter2"}, {"header": "Authorization: [redacted]"}),
        ({"credentials": {"user": "bob", "pass": "hunter2"}}, {"credentials": {"user": REDACTED, "pass": REDACTED}}),
        ({"secrets": {"db": "hunter2"}}, {"secrets": {"db": REDACTED}}),
        ({"secrets": [{"name": "db", "value": "hunter2"}]}, {"secrets": [{"name": REDACTED, "value": REDACTED}]}),
        ({"apiKeys": {"ci": "hunter2"}}, {"apiKeys": {"ci": REDACTED}}),
        ({"config": '{"password": "hunter2", "n": 1}'}, {"config": '{"password": "[redacted]", "n": 1}'}),
        ({"password": 12345678}, {"password": REDACTED}),
    ]
    for value, expected in cases:
        assert mask_secrets(value)[0] == expected, value
    # Prose stays prose, numbers about a secret stay numbers, JSON without secrets is not re-formatted.
    for value in (
        {"error": "invalid token: expired"},
        {"error": "API key: not found"},
        {"TOKEN_TTL": 30, "passkeyCount": 2, "tokenTtlSeconds": 3600},
        {"config": '{"a":  1}'},
        {"env": ["PWD=/app", "PATH=/usr/bin"]},
    ):
        assert mask_secrets(value) == (value, 0), value


# ── credentials the call itself sent (Phase 5) ─────────────────────────


def test_a_sent_credential_is_replaced_by_value_until_the_call_ends() -> None:
    """Names cannot find a password a server quotes back in a sentence; the value can."""
    prose = 'login failed: hunter2-x9 rejected ("hunter2-x9"), 1 retry left for ci'
    with audit.sent_secrets_scope():
        assert audit.redact_inline(prose) == prose  # nothing sent yet
        audit.remember_sent_secrets({"url": "r.example", "username": "ci", "token": "hunter2-x9", "auth": {"nested": ["tok-abcdef"]}})
        assert audit.redact_inline(prose) == 'login failed: [redacted] rejected ("[redacted]"), 1 retry left for ci'
        assert audit.redact_text(f"line one\nvalue tok-abcdef here\n{prose}").count("[redacted]") == 3
        assert audit.summarize({"error": prose})["error"].count("hunter2") == 0
        assert audit.mask_secrets({"message": prose})[0]["message"].count("hunter2") == 0
    assert audit.redact_inline(prose) == prose  # the next call knows nothing about it


def test_short_and_non_secret_sent_values_are_not_searched_for() -> None:
    with audit.sent_secrets_scope():
        audit.remember_sent_secrets({"token": "abc", "password": "", "name": "registry", "secret": None, "apiKey": "[redacted]"})
        text = "abc registry [redacted] ok"
        assert audit.redact_inline(text) == text


def test_a_sent_credential_that_contains_another_goes_as_a_whole() -> None:
    with audit.sent_secrets_scope():
        audit.remember_sent_secrets({"token": "s3cr3t", "password": "s3cr3t-long-form"})
        assert audit.redact_inline("got s3cr3t-long-form and s3cr3t") == "got [redacted] and [redacted]"
        audit.remember_sent_secrets({"token": 'quo"te\\d'})
        assert audit.redact_inline(r'{"value": "quo\"te\\d"}') == '{"value": "[redacted]"}'
