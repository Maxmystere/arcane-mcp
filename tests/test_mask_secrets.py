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
from arcane_mcp.client import ToolFailure
from tests.conftest import audit_entries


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
    # The same text under any other key is one value, not a file.
    assert audit.mask_secrets({"description": compose})[0] == {"description": compose}


def test_strings_in_a_list_under_a_secret_key_are_masked() -> None:
    masked, count = audit.mask_secrets({"tokens": ["a", "b"], "names": ["a"], "secrets": [{"name": "db"}]})
    assert masked == {"tokens": ["[redacted]", "[redacted]"], "names": ["a"], "secrets": [{"name": "db"}]} and count == 2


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
