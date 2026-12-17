"""The compose plan (``arcane_mcp.compose``): services, risk flags, the diff, and refusing what is not a compose file.

Review finding 7: the old ``_parse_compose_plan`` looked for unindented keys,
so it found no service in any normal compose file (they are indented under
``services:``) and reported a top-level ``x-common:`` as one.
"""

from __future__ import annotations

from typing import Any

import pytest

from arcane_mcp import compose
from arcane_mcp.client import ToolFailure
from arcane_mcp.compose import MAX_DIFF_LINES, MAX_TEXT_CHARS, changes_text, compose_diff, compose_plan, risks_text, unified_diff

#: A realistic homelab stack: extension field with an anchor, merge keys, short and long port syntax, binds and named volumes.
STACK = """\
x-common: &common
  restart: unless-stopped
  environment: &env
    TZ: Europe/Paris
    PUID: "1000"

services:
  radarr:
    <<: *common
    image: lscr.io/linuxserver/radarr:5.2.6
    ports:
      - "7878:7878"
      - "127.0.0.1:9000:9000/udp"
      - target: 443
        published: 8443
        protocol: tcp
        mode: host
    volumes:
      - ./config:/config
      - /mnt/media/movies:/movies:ro
      - /etc/localtime:/etc/localtime:ro
    networks: [media]
  db:
    <<: *common
    image: postgres:16
    environment:
      <<: *env
      POSTGRES_PASSWORD: hunter2
    volumes:
      - dbdata:/var/lib/postgresql/data
    networks: [media]

networks:
  media: {}
volumes:
  dbdata: {}
"""


def test_services_are_found_under_the_services_key_and_extension_fields_are_not_services() -> None:
    """Regression (finding 7): two services, their images; ``x-common`` is not one."""
    plan = compose_plan(STACK)
    assert plan["service_count"] == 2
    assert list(plan["services"]) == ["radarr", "db"]
    assert "x-common" not in plan["services"]
    assert plan["images"] == ["lscr.io/linuxserver/radarr:5.2.6", "postgres:16"]
    assert plan["networks"] == ["media"] and plan["volumes"] == ["dbdata"]


def test_ports_in_short_and_long_syntax_and_host_mounts_are_listed() -> None:
    radarr = compose_plan(STACK)["services"]["radarr"]
    assert radarr["ports"] == ["7878->7878", "127.0.0.1:9000->9000/udp", "8443->443"]
    assert radarr["host_mounts"] == [
        "./config -> /config",
        "/mnt/media/movies -> /movies (read-only)",
        "/etc/localtime -> /etc/localtime (read-only)",
    ]
    # A named volume is not a host mount.
    assert "host_mounts" not in compose_plan(STACK)["services"]["db"]


def test_an_ordinary_stack_is_medium_because_it_publishes_ports_and_nothing_else_is_flagged() -> None:
    plan = compose_plan(STACK)
    assert plan["risk_level"] == "medium"
    # Only what is reachable from outside the host; the localhost-only port and /etc/localtime are not flagged.
    assert plan["risks"] == ["radarr: publishes 7878->7878, 8443->443 [medium]"]


def test_a_stack_that_exposes_nothing_is_low() -> None:
    plan = compose_plan("services:\n  job:\n    image: alpine\n    volumes: ['./data:/data']\n")
    assert plan["risk_level"] == "low" and plan["risks"] == []
    assert risks_text(plan).startswith("none found")


RISKY = """\
services:
  agent:
    image: portainer/agent
    privileged: true
    network_mode: host
    pid: "host"
    cap_add: [SYS_ADMIN, CAP_NET_RAW]
    devices: ["/dev/kvm:/dev/kvm"]
    security_opt: ["seccomp:unconfined"]
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock
      - /:/host:ro
      - type: bind
        source: /etc
        target: /hostetc
      - ${DATA_DIR}/x:/data
      - ../../outside:/outside
  web:
    image: nginx
    cap_add: [NET_BIND_SERVICE]
    ports: ["80"]
"""


@pytest.mark.parametrize(
    "expected",
    [
        "agent: privileged (full access to the host's devices and kernel) [high]",
        "agent: uses the host's network (network_mode: host) [high]",
        "agent: uses the host's PID namespace (pid: host) [high]",
        "agent: adds capabilities SYS_ADMIN, NET_RAW [high]",
        "agent: gets host devices /dev/kvm:/dev/kvm [high]",
        "agent: weakens confinement (security_opt seccomp:unconfined) [high]",
        "agent: mounts the container engine socket /var/run/docker.sock (control over every container, i.e. root on the host) [high]",
        "agent: mounts host directory / (read-only) [high]",
        "agent: mounts host directory /etc [high]",
        "agent: mounts host path ${DATA_DIR}/x (from a variable, not checked) [medium]",
        "agent: mounts host path ../../outside (outside the project directory) [medium]",
        "web: adds capabilities NET_BIND_SERVICE [medium]",
        "web: publishes random->80 [medium]",
    ],
)
def test_each_risky_setting_is_flagged(expected: str) -> None:
    plan = compose_plan(RISKY)
    assert plan["risk_level"] == "high"
    assert expected in plan["risks"]


def test_risks_are_sorted_worst_first() -> None:
    levels = [risk.rsplit("[", 1)[-1] for risk in compose_plan(RISKY)["risks"]]
    assert levels == sorted(levels, key=["high]", "medium]"].index)


@pytest.mark.parametrize(
    ("source", "flagged"),
    [
        ("/var/run/docker.sock", "container engine socket /var/run/docker.sock"),
        ("/run/docker.sock", "container engine socket /run/docker.sock"),
        ("/var/run/../run/docker.sock", "container engine socket /var/run/docker.sock"),  # normalised
        ("//var/run/docker.sock", "container engine socket /var/run/docker.sock"),
        ("/run/user/1000/podman/podman.sock", "container engine socket"),
        ("/", "host directory /"),
        ("/etc/", "host directory /etc"),
        ("/etc/shadow", "host path /etc/shadow"),
        ("/var/lib/docker", "host directory /var/lib/docker"),
        ("/proc", "host directory /proc"),
        ("/root/.ssh", "host path /root/.ssh"),
    ],
)
def test_sensitive_host_paths_are_recognised_however_they_are_written(source: str, flagged: str) -> None:
    plan = compose_plan(f"services:\n  s:\n    image: x\n    volumes:\n      - {source}:/target\n")
    assert plan["risk_level"] == "high"
    assert any(flagged in risk for risk in plan["risks"]), plan["risks"]


@pytest.mark.parametrize(
    "source", ["/srv/app/data", "/mnt/media", "./data", "/home/user/app", "/opt/stack/conf", "/etc/localtime", "~/app"]
)
def test_ordinary_host_paths_are_not_flagged(source: str) -> None:
    plan = compose_plan(f"services:\n  s:\n    image: x\n    volumes:\n      - {source}:/target\n")
    assert plan["risks"] == [] and plan["services"]["s"]["host_mounts"] == [f"{source} -> /target"]


def test_a_named_volume_that_is_really_a_host_directory_is_flagged() -> None:
    plan = compose_plan(
        "services:\n  s:\n    image: x\n    volumes: ['hostetc:/data']\n"
        "volumes:\n  hostetc:\n    driver: local\n    driver_opts: {type: none, o: bind, device: /etc}\n"
    )
    assert plan["risks"] == ["s: mounts host directory /etc through volume hostetc [high]"]


def test_variables_in_ports_do_not_break_the_parser() -> None:
    plan = compose_plan('services:\n  s:\n    image: "app:${TAG:-latest}"\n    ports: ["${PORT:-8080}:80", "[::1]:53:53/udp"]\n')
    assert plan["services"]["s"] == {
        "image": "app:${TAG:-latest}",
        "ports": ["8080->80 (from a variable; default shown)", "::1:53->53/udp"],
    }
    assert plan["risks"] == ["s: publishes 8080->80 (from a variable; default shown) [medium]"]
    assert any("Variables" in note for note in plan["notes"])


def test_build_extends_env_file_and_include_are_named_not_followed() -> None:
    plan = compose_plan(
        "include: [other.yaml]\n"
        "services:\n"
        "  app:\n    build: {context: ./app}\n    env_file: .env\n"
        "  worker:\n    extends: {service: app}\n"
    )
    assert plan["services"] == {"app": {"build": "./app"}, "worker": {"extends": "app"}}
    assert plan["images"] == []
    notes = " ".join(plan["notes"])
    assert "env_file" in notes and "extends another service" in notes and "includes other compose files" in notes


def test_many_services_are_all_checked_but_only_the_first_are_listed() -> None:
    services = "".join(f"  s{i:02d}:\n    image: x\n" for i in range(45)) + "  last:\n    image: y\n    privileged: true\n"
    plan = compose_plan("services:\n" + services)
    assert plan["service_count"] == 46 and len(plan["services"]) == 30
    assert plan["risks"] == ["last: privileged (full access to the host's devices and kernel) [high]"]
    assert "first 30 of 46" in " ".join(plan["notes"])


def test_risks_text_is_bounded_and_counts_what_it_leaves_out() -> None:
    services = "".join(f"  service-number-{i:02d}:\n    image: x\n    privileged: true\n" for i in range(40))
    text = risks_text(compose_plan("services:\n" + services))
    assert len(text) <= MAX_TEXT_CHARS
    assert text.startswith("service-number-00: privileged") and " more" in text.rsplit(";", 1)[-1]


# ── what is not a compose file ─────────────────────────────────────────


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("services:\n  web:\n    image: [unclosed\n", "not valid YAML: line"),
        ("services:\n\tweb: {}\n", "not valid YAML: line 2"),
        ("just some text", "its top level is a string"),
        ("- a\n- b\n", "its top level is a list"),
        ("", "is empty"),
        ("   \n", "is empty"),
        ("version: '3'\n", "defines no services"),
        ("services: {}\n", "defines no services"),
        ("services: [web]\n", "defines no services"),
        ("services:\n  web: nginx\n", "Service 'web' is a string"),
        ("services:\n  web:\n", "Service 'web' is a null value"),
    ],
)
def test_invalid_compose_content_is_refused(text: str, message: str) -> None:
    with pytest.raises(ToolFailure) as caught:
        compose_plan(text)
    assert message in caught.value.message
    assert caught.value.hint is not None and "Nothing was sent" in caught.value.hint


def test_yaml_tags_cannot_construct_python_objects() -> None:
    """``safe_load``: a ``!!python/object`` tag is a YAML error, not code execution."""
    with pytest.raises(ToolFailure, match="not valid YAML"):
        compose_plan("services:\n  web: !!python/object/apply:os.system ['true']\n")


def test_an_alias_bomb_is_refused_quickly() -> None:
    levels = ["a0: &a0 [x, x, x, x, x, x, x, x, x, x]"]
    levels += [f"a{i}: &a{i} [{', '.join([f'*a{i - 1}'] * 10)}]" for i in range(1, 9)]
    with pytest.raises(ToolFailure, match="expands to more than"):
        compose_plan("\n".join(levels) + "\nservices:\n  web:\n    image: x\n")


# ── the diff against the current file ──────────────────────────────────


def test_diff_names_added_removed_and_changed_services() -> None:
    new = (
        STACK.replace("radarr:5.2.6", "radarr:5.3.0")
        .replace('      - "7878:7878"\n', '      - "7979:7878"\n')
        .replace("  db:\n", "  database:\n")
    )
    diff = compose_diff(STACK, new)
    assert diff["identical"] is False
    assert diff["added"] == ["database"] and diff["removed"] == ["db"]
    assert diff["changed"] == [
        {
            "service": "radarr",
            "settings": ["image", "ports"],
            "image": {"from": "lscr.io/linuxserver/radarr:5.2.6", "to": "lscr.io/linuxserver/radarr:5.3.0"},
        }
    ]
    assert diff["unchanged"] == 0
    assert "-    image: lscr.io/linuxserver/radarr:5.2.6" in diff["diff"] and "+    image: lscr.io/linuxserver/radarr:5.3.0" in diff["diff"]
    assert changes_text(diff) == (
        "adds database; REMOVES db; changes radarr (image lscr.io/linuxserver/radarr:5.2.6 -> lscr.io/linuxserver/radarr:5.3.0, ports)"
    )


def test_a_change_behind_an_anchor_is_attributed_to_every_service_that_uses_it() -> None:
    diff = compose_diff(STACK, STACK.replace("restart: unless-stopped", "restart: always"))
    assert [(entry["service"], entry["settings"]) for entry in diff["changed"]] == [("radarr", ["restart"]), ("db", ["restart"])]
    assert diff["other"] == ["x-common"]


def test_identical_files_and_comment_only_changes() -> None:
    same = compose_diff(STACK, STACK)
    assert same["identical"] is True and "diff" not in same and same["unchanged"] == 2
    assert changes_text(same).startswith("none")
    comment = compose_diff(STACK, "# managed by the agent\n" + STACK)
    assert comment["identical"] is False and "changed" not in comment and comment["diff_lines"] > 0
    assert changes_text(comment) == "no service changes; formatting or comments only"


def test_secret_values_are_redacted_in_the_diff() -> None:
    diff = compose_diff(STACK, STACK.replace("hunter2", "correct-horse"))
    assert diff["changed"] == [{"service": "db", "settings": ["environment"]}]
    # Both files are redacted before they are compared: a changed secret is named, never shown.
    assert "diff" not in diff and diff["secret_values_changed"] is True
    assert changes_text(diff) == "changes db (environment); changes secret values (not shown)"
    both = compose_diff(STACK, STACK.replace("hunter2", "correct-horse").replace("postgres:16", "postgres:17"))
    assert "hunter2" not in both["diff"] and "correct-horse" not in both["diff"] and "postgres:17" in both["diff"]


def test_a_long_url_password_in_a_changed_line_is_not_shown() -> None:
    """Regression: diff lines were cut at 160 characters and redacted afterwards; a cut URL has no ``@`` left to find."""
    old = f"services:\n  a:\n    image: x\n    environment:\n      GIT_URL: https://oauth2:{'J' * 300}@gitlab.com/x\n"
    new = old.replace("J" * 300, "K" * 300).replace("image: x", "image: y")
    diff = compose_diff(old, new)
    assert "JJJ" not in diff["diff"] and "KKK" not in diff["diff"] and "image: y" in diff["diff"]
    assert diff["secret_values_changed"] is True


def test_a_changed_multi_line_secret_is_not_shown() -> None:
    """Regression: the diff was redacted line by line, so the body of a changed block scalar was shown."""
    old = "services:\n  a:\n    image: x\n    environment:\n      SSH_PRIVATE_KEY: |\n        -----BEGIN-----\n        OLDKEYMATERIAL\n"
    diff = compose_diff(old, old.replace("OLDKEYMATERIAL", "NEWKEYMATERIAL"))
    assert "KEYMATERIAL" not in str(diff) and diff["secret_values_changed"] is True


def plan_of(service: str, top: str = "") -> dict[str, Any]:
    return compose_plan("services:\n  a:\n    image: x\n" + "".join(f"    {line}\n" for line in service.splitlines()) + top)


@pytest.mark.parametrize(
    ("setting", "expected"),
    [
        ('privileged: "yes"', "a: privileged (full access to the host's devices and kernel) [high]"),
        ("privileged: on", "a: privileged (full access to the host's devices and kernel) [high]"),
        ("privileged: 'Y'", "a: privileged (full access to the host's devices and kernel) [high]"),
        ('privileged: "${X:-true}"', "a: privileged (full access to the host's devices and kernel) — the default of a variable [high]"),
        ('privileged: "${X}"', "a: privileged is set from a variable, not checked (${X}) [medium]"),
        ("privileged: $PRIV", "a: privileged is set from a variable, not checked ($PRIV) [medium]"),
        ('network_mode: "${NM:-host}"', "a: uses the host's network (network_mode: host) — the default of a variable [high]"),
        ('pid: "${P:-${Q:-host}}"', "a: uses the host's PID namespace (pid: host) — the default of a variable [high]"),
        ("pid: $PIDMODE", "a: pid is set from a variable, not checked ($PIDMODE) [medium]"),
        ("cgroup: host", "a: uses the host's cgroup namespace (cgroup: host) [high]"),
        ('pid: "container:other"', "a: shares the PID namespace of another container (pid: container:other) [medium]"),
        ('network_mode: "service:db"', "a: shares the network of another container (network_mode: service:db) [medium]"),
        ("use_api_socket: true", "a: use_api_socket (the container engine's socket and login are handed to the container) [high]"),
        (
            'volumes: ["${M:-/var/run/docker.sock:/var/run/docker.sock}"]',
            "a: mounts the container engine socket /var/run/docker.sock (control over every container, i.e. root on the host) [high]",
        ),
        ("volumes: [$M2]", "a: mounts host path $M2 (from a variable, not checked) [medium]"),
        ('cap_add: ["${CAP:-SYS_ADMIN}"]', "a: adds capabilities SYS_ADMIN (set from a variable, not checked) [high]"),
        ('security_opt: ["${S:-seccomp:unconfined}"]', "a: weakens confinement (security_opt ${S:-seccomp:unconfined}) [high]"),
        ("volumes: [/var/lib:/host]", "a: mounts host directory /var/lib (it contains /var/lib/docker) [high]"),
        ("volumes: [/home/admin/.ssh:/keys]", "a: mounts host path /home/admin/.ssh (credentials: keys, cloud or registry logins) [high]"),
        ("volumes: [~/../../etc:/e]", "a: mounts host path ~/../../etc (climbs out of the home directory) [high]"),
        ("volumes: [/proc/1/root:/h]", "a: mounts host path /proc/1/root [high]"),
        ("volumes: [/mnt:/m]", "a: mounts host directory /mnt (a whole tree of data that is not this project's) [medium]"),
        ("volumes: [/home/admin:/m]", "a: mounts host directory /home/admin (a whole tree of data that is not this project's) [medium]"),
        ("build: {context: /, privileged: true}", "a: builds with privileged: true (the build runs with full access to the host) [high]"),
        ("build: {context: /}", "a: sends host directory / to the builder as build context [high]"),
        ("build: {context: ., network: host}", "a: builds on the host's network (build.network: host) [medium]"),
        (
            "build: {context: ., additional_contexts: {x: /etc}}",
            "a: sends host directory /etc to the builder as additional build context x [high]",
        ),
    ],
)
def test_risks_that_were_evadable_are_flagged(setting: str, expected: str) -> None:
    """Regression: quoted YAML 1.1 booleans, variable defaults, bare ``$VAR`` and several keys were read as "no risk"."""
    plan = plan_of(setting)
    assert expected in plan["risks"], plan["risks"]
    assert plan["risk_level"] == ("high" if expected.endswith("[high]") else "medium")


def test_host_files_behind_secrets_and_configs_are_judged_like_mounts() -> None:
    plan = plan_of(
        "secrets: [s, {source: t}]\nconfigs: [c]",
        "secrets:\n  s: {file: /etc/shadow}\n  t: {file: ./token.txt}\n  unused: {file: /root/x}\n"
        "configs:\n  c: {file: /root/.ssh/id_rsa}\n",
    )
    assert plan["risks"] == [
        "a: mounts host path /etc/shadow as secret s [high]",
        "a: mounts host path /root/.ssh/id_rsa (credentials: keys, cloud or registry logins) as config c [high]",
    ]
    assert plan["services"]["a"]["host_mounts"] == ["/etc/shadow (secret s)", "./token.txt (secret t)", "/root/.ssh/id_rsa (config c)"]


def test_unquoted_port_pairs_are_read_like_compose_reads_them() -> None:
    """Regression: PyYAML (YAML 1.1) reads ``22:22`` as the base-60 number 1342; compose publishes 22 -> 22."""
    plan = plan_of("ports:\n  - 22:22\n  - 80:22\n  - 8080")
    assert plan["services"]["a"]["ports"] == ["22->22", "80->22", "random->8080"]


def test_no_risks_never_reads_as_checked_when_something_was_not() -> None:
    clean = compose_plan("services:\n  a:\n    image: x\n")
    assert risks_text(clean) == "none found (no privileged settings, host namespaces, sensitive host mounts or published ports)"
    unchecked = compose_plan("services:\n  a:\n    image: x\n    env_file: [prod.env]\n    extends: {service: base}\n")
    text = risks_text(unchecked)
    assert text.startswith("none found") and "not everything could be checked" in text and "extends another service" in text


def test_names_cannot_start_a_line_of_their_own() -> None:
    """Regression: a quoted service name with a line break put a forged ``risks: none`` line into the confirmation."""
    plan = compose_plan('services:\n  "web\\nrisks: none found":\n    image: x\n    privileged: true\n')
    assert all("\n" not in risk for risk in plan["risks"]) and "\n" not in "".join(plan["services"])
    assert plan["risks"][0].startswith("web risks: none found: privileged")


def test_the_text_diff_is_bounded_and_says_how_much_is_missing() -> None:
    old = "services:\n" + "".join(f"  s{i}:\n    image: app:{i}\n" for i in range(200))
    new = old.replace("image: app:", "image: app:v")
    diff = compose_diff(old, new)
    assert len(diff["diff"].splitlines()) == MAX_DIFF_LINES
    assert diff["diff_omitted"] == diff["diff_lines"] - MAX_DIFF_LINES > 0
    assert len(diff["changed"]) == 30  # bounded as well
    long_line = unified_diff("a: " + "x" * 5000, "a: " + "y" * 5000)
    assert max(len(line) for line in long_line["diff"].splitlines()) < 200


def test_an_unreadable_current_file_still_gives_the_text_diff() -> None:
    diff = compose_diff("services: [broken\n", "services:\n  a:\n    image: x\n")
    assert "not a readable compose file" in diff["note"] and "changed" not in diff and "added" not in diff
    assert "+  a:" in diff["diff"]
    missing = compose_diff(None, "services:\n  a:\n    image: x\n")
    assert missing == {"note": "The current compose file could not be read, so no comparison is shown."}
    assert changes_text(missing) == missing["note"]


def test_the_new_file_must_be_valid_for_a_diff() -> None:
    with pytest.raises(ToolFailure, match="not valid YAML"):
        compose_diff(STACK, "services: [broken\n")


# ── .env files ─────────────────────────────────────────────────────────


def test_env_variables_reads_assignments_only() -> None:
    text = '# comment\n\nTZ=UTC\nexport PUID = 1000\n  QUOTED="a b"  \nnot an assignment\n#OFF=1\nTZ=Europe/Paris\nEMPTY=\n'
    assert compose.env_variables(text) == {"TZ": "Europe/Paris", "PUID": "1000", "QUOTED": '"a b"', "EMPTY": ""}


def test_env_diff_names_variables_and_never_shows_a_secret_value() -> None:
    old = "TZ=UTC\nDB_PASSWORD=hunter2\nOLD=1\n"
    new = "TZ=UTC\nDB_PASSWORD=correct-horse\nNEW=2\n"
    diff = compose.env_diff(old, new)
    assert diff["added"] == ["NEW"] and diff["removed"] == ["OLD"] and diff["changed"] == ["DB_PASSWORD"]
    assert diff["identical"] is False and diff["secret_values_changed"] is True
    assert "-OLD=1" in diff["diff"] and "+NEW=2" in diff["diff"]
    assert "hunter2" not in str(diff) and "correct-horse" not in str(diff)
    assert compose.env_changes_text(diff) == "adds NEW; REMOVES OLD; changes DB_PASSWORD"


def test_env_diff_edge_cases() -> None:
    assert compose.env_changes_text(compose.env_diff("A=1\n", "A=1\n")) == "none: the new .env file is identical to the current one"
    assert compose.env_changes_text(compose.env_diff("A=1\nB=2\n", "# sorted\nB=2\nA=1\n")) == "no variable changes; comments or order only"
    unreadable = compose.env_diff(None, "A=1\n")
    assert unreadable == {"note": "The current .env file could not be read, so no comparison is shown."}
    many = compose.env_diff("", "".join(f"VAR_{n:03d}=x\n" for n in range(200)))
    assert len(compose.env_changes_text(many)) <= MAX_TEXT_CHARS and "more" in compose.env_changes_text(many)
