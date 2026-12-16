"""Compose plan: what a compose file would run, and what is risky about it.

``deploy_project`` and ``update_project`` hand Arcane a compose file written
by a model.  Before anything is proposed the file is parsed with
``yaml.safe_load`` (anchors, aliases and merge keys are resolved by the
parser; nothing is constructed but plain data) and turned into a small plan
for whoever approves the operation:

* :func:`compose_plan` — services with image / build, published ports and
  host mounts; the project's named networks and volumes; and **risk flags**
  for the settings that give a container power over the host;
* :func:`compose_diff` — what changes against the compose file the project has
  now: services added / removed / changed (with the changed keys and the image
  before and after) and a bounded unified diff with secret values redacted.

A file that is not valid YAML, or not a compose file (no ``services`` mapping),
raises :class:`~arcane_mcp.client.ToolFailure` — the tool stops before a
confirmation exists and before anything is sent.

The plan is a preview, not a validator: variables (``${TAG}``) are not
substituted, ``extends`` / ``include`` / ``env_file`` are not followed (each is
named in ``notes``), and Arcane / Docker Compose remain the judges of whether
the file deploys.
"""

from __future__ import annotations

import difflib
import posixpath
import re
from collections.abc import Mapping
from typing import Any

import yaml

from .audit import redact_text
from .client import ToolFailure

#: Most services / entries per list a plan spells out; the rest is counted.
MAX_SERVICES = 30
MAX_LIST = 12
#: Bounds of the unified diff in a proposal.
MAX_DIFF_LINES = 40
MAX_DIFF_LINE_CHARS = 160
#: Bound of the one-line texts (``risks``, ``changes``) a human reads in the confirmation.
MAX_TEXT_CHARS = 650

#: Most values (after alias expansion) a compose file may hold before it is refused.
MAX_NODES = 50_000

HIGH, MEDIUM, LOW = "high", "medium", "low"
_RANK = {LOW: 0, MEDIUM: 1, HIGH: 2}

_INVALID_HINT = "Nothing was sent and nothing was proposed. Fix the compose file and call again."

#: Sockets that control the container engine: mounting one is root on the host.
_ENGINE_SOCKETS = (
    "/var/run/docker.sock",
    "/run/docker.sock",
    "/var/run/podman/podman.sock",
    "/run/podman/podman.sock",
    "/run/containerd/containerd.sock",
    "/var/run/containerd/containerd.sock",
    "/var/run/crio/crio.sock",
)
#: Host paths whose bind mount (the path itself) is flagged high: the whole host, or its configuration.
_HIGH_EXACT = ("/", "/etc", "/root", "/var", "/var/lib/docker", "/proc", "/sys", "/dev", "/boot", "/home", "/usr", "/var/run", "/run")
#: Host directories below which every bind mount is flagged (medium unless listed above).
_SENSITIVE_TREES = (
    "/etc",
    "/root",
    "/proc",
    "/sys",
    "/dev",
    "/boot",
    "/var/run",
    "/run",
    "/var/lib/docker",
    "/usr",
    "/bin",
    "/sbin",
    "/lib",
    "/lib64",
)
#: ... and those where anything below is flagged high: configuration, root's home (keys), Docker's own data, the kernel images.
_HIGH_TREES = ("/etc/", "/root/", "/var/lib/docker/", "/boot/")
#: Files every other image mounts to get the host's time zone; not worth a flag.
_HARMLESS = ("/etc/localtime", "/etc/timezone")
#: Capabilities that amount to root on the host.
_HIGH_CAPS = {"ALL", "SYS_ADMIN", "SYS_MODULE", "SYS_PTRACE", "SYS_RAWIO", "DAC_READ_SEARCH", "BPF", "PERFMON", "NET_ADMIN"}
#: Namespaces a service can share with the host: compose key -> what it is.
_HOST_NAMESPACES = {
    "network_mode": "network",
    "pid": "PID namespace",
    "ipc": "IPC namespace",
    "userns_mode": "user namespace",
    "uts": "UTS namespace",
}

_VARIABLE = re.compile(r"\$\{[^}]*\}")


def _fail(message: str) -> ToolFailure:
    return ToolFailure(message, hint=_INVALID_HINT)


def load_compose(text: str) -> dict[str, Any]:
    """Parse compose YAML into its top-level mapping; :class:`ToolFailure` for anything that is not a compose file."""
    if not isinstance(text, str) or not text.strip():
        raise _fail("The compose content is empty.")
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f"line {mark.line + 1}, column {mark.column + 1}: " if mark is not None else ""
        problem = getattr(exc, "problem", None) or str(exc).splitlines()[0]
        raise _fail(f"The compose content is not valid YAML: {where}{clip(str(problem), 200)}.") from exc
    except RecursionError as exc:
        raise _fail("The compose content is nested too deeply to be read.") from exc
    if not _within(data, MAX_NODES):
        raise _fail(f"The compose content expands to more than {MAX_NODES} values (YAML aliases?) and was not analysed.")
    if not isinstance(data, dict):
        raise _fail(f"The compose content is not a compose file: its top level is a {_kind(data)}, not a mapping with 'services'.")
    services = data.get("services")
    if services is None and "include" in data:
        return data
    if not isinstance(services, dict) or not services:
        raise _fail("The compose content defines no services (a top-level 'services:' mapping is required).")
    for name, service in services.items():
        if not isinstance(service, dict):
            raise _fail(f"Service {str(name)!r} is a {_kind(service)}, not a mapping of settings.")
    return data


def _within(value: Any, limit: int) -> bool:
    """Does ``value`` hold at most ``limit`` values?  Aliases count each time they are used (a YAML "billion laughs" stops here)."""
    seen = 0
    stack = [value]
    while stack:
        item = stack.pop()
        seen += 1
        if seen > limit:
            return False
        if isinstance(item, dict):
            stack.extend(item.keys())
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return True


def _kind(value: Any) -> str:
    if value is None:
        return "null value"
    return {dict: "mapping", list: "list", str: "string", bool: "boolean", int: "number", float: "number"}.get(
        type(value), type(value).__name__
    )


def _as_list(value: Any) -> list[Any]:
    """A compose value that may be one item, a list, or (``environment`` style) a mapping."""
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        return [f"{key}={item}" for key, item in value.items()]
    return [value]


def clip(text: str, length: int) -> str:
    return text if len(text) <= length else text[:length] + "..."


def _text(value: Any) -> str:
    return clip(str(value), 120)


def _split_colons(text: str) -> list[str]:
    """Split ``a:b:c`` on colons that are not inside ``${VAR:-default}``."""
    hidden = _VARIABLE.sub(lambda match: match.group(0).replace(":", "\0"), text)
    return [part.replace("\0", ":") for part in hidden.split(":")]


# ── ports ──────────────────────────────────────────────────────────────


def _port(entry: Any) -> tuple[str, bool] | None:
    """``("0.0.0.0:8080->80/tcp", exposed on every interface?)`` for one ``ports`` entry; ``None`` if unreadable."""
    host_ip, published, target, protocol = "", "", "", ""
    if isinstance(entry, Mapping):
        target = str(entry.get("target") or "")
        published = str(entry.get("published") or "")
        host_ip = str(entry.get("host_ip") or "")
        protocol = str(entry.get("protocol") or "")
    elif isinstance(entry, (str, int)) and not isinstance(entry, bool):
        spec, _, protocol = str(entry).strip().partition("/")
        if spec.startswith("["):  # an IPv6 host address is written in brackets: [::1]:8080:80
            host_ip, _, rest = spec[1:].partition("]")
            parts = ["", *_split_colons(rest.removeprefix(":"))]
        else:
            parts = _split_colons(spec)
        if len(parts) == 1:
            target = parts[0]
        elif len(parts) == 2:
            published, target = parts
        elif len(parts) == 3:
            host_ip, published, target = host_ip or parts[0], parts[1], parts[2]
        else:
            return None
    else:
        return None
    if not target:
        return None
    shown = f"{published or 'random'}->{target}" + (f"/{protocol}" if protocol and protocol != "tcp" else "")
    if host_ip:
        shown = f"{host_ip}:{shown}"
    local = host_ip in ("127.0.0.1", "::1", "localhost")
    return clip(shown, 80), not local


# ── mounts ─────────────────────────────────────────────────────────────


def _mount(entry: Any) -> dict[str, Any] | None:
    """``{type, source, target, read_only}`` for one ``volumes`` entry of a service."""
    if isinstance(entry, Mapping):
        kind = str(entry.get("type") or ("bind" if _looks_like_path(str(entry.get("source") or "")) else "volume"))
        return {
            "type": kind,
            "source": str(entry.get("source") or ""),
            "target": str(entry.get("target") or ""),
            "read_only": bool(entry.get("read_only")),
        }
    if not isinstance(entry, str) or not entry.strip():
        return None
    parts = _split_colons(entry.strip())
    if len(parts) == 1:
        return {"type": "volume", "source": "", "target": parts[0], "read_only": False}
    source, target = parts[0], parts[1]
    options = parts[2].split(",") if len(parts) > 2 else []
    return {
        "type": "bind" if _looks_like_path(source) else "volume",
        "source": source,
        "target": target,
        "read_only": "ro" in options,
    }


def _looks_like_path(source: str) -> bool:
    """Compose's rule: a source that starts like a path is a bind mount, anything else names a volume."""
    return source.startswith(("/", ".", "~", "$"))


def _host_path_risk(source: str) -> tuple[str, str] | None:
    """``(level, what)`` when binding host path ``source`` deserves a flag."""
    if _VARIABLE.search(source) or source.startswith("$"):
        return MEDIUM, f"host path {_text(source)} (from a variable, not checked)"
    if source.startswith("~"):
        return (MEDIUM, f"the whole home directory {_text(source)}") if source.rstrip("/") == "~" else None
    if not source.startswith("/"):
        if posixpath.normpath(source).startswith(".."):
            return MEDIUM, f"host path {_text(source)} (outside the project directory)"
        return None
    path = posixpath.normpath(source)
    path = "/" + path.lstrip("/")  # normpath keeps a leading '//'
    if path in _ENGINE_SOCKETS or path.endswith(("/docker.sock", "/podman.sock", "/containerd.sock")):
        return HIGH, f"the container engine socket {path} (control over every container, i.e. root on the host)"
    if path in _HARMLESS:
        return None
    if path in _HIGH_EXACT:
        return HIGH, f"host directory {path}"
    if any(path == tree or path.startswith(tree + "/") for tree in _SENSITIVE_TREES):
        high = path.startswith(_HIGH_TREES) and not path.startswith("/etc/ssl/certs")
        return (HIGH if high else MEDIUM), f"host path {_text(path)}"
    return None


# ── one service ────────────────────────────────────────────────────────


def _service_plan(
    name: str, service: Mapping[str, Any], named_volume_devices: Mapping[str, str]
) -> tuple[dict[str, Any], list[tuple[str, str]]]:
    """``(compact service entry, [(level, risk text)])``."""
    entry: dict[str, Any] = {}
    risks: list[tuple[str, str]] = []

    def flag(level: str, text: str) -> None:
        risks.append((level, f"{name}: {text}"))

    if service.get("image"):
        entry["image"] = _text(service["image"])
    build = service.get("build")
    if build is not None:
        context = build.get("context") if isinstance(build, Mapping) else build
        entry["build"] = _text(context or ".")
    if "image" not in entry and "build" not in entry and not service.get("extends"):
        flag(LOW, "has neither image nor build")

    if str(service.get("privileged")).lower() == "true":
        flag(HIGH, "privileged (full access to the host's devices and kernel)")
    for key, what in _HOST_NAMESPACES.items():
        if str(service.get(key) or "").strip().lower() == "host":
            flag(HIGH, f"uses the host's {what} ({key}: host)")
    caps = [str(cap).upper().removeprefix("CAP_") for cap in _as_list(service.get("cap_add"))]
    if caps:
        level = HIGH if any(cap in _HIGH_CAPS for cap in caps) else MEDIUM
        flag(level, "adds capabilities " + ", ".join(caps[:MAX_LIST]))
    devices = [_text(device.get("source") if isinstance(device, Mapping) else device) for device in _as_list(service.get("devices"))]
    if devices:
        flag(HIGH, "gets host devices " + ", ".join(devices[:MAX_LIST]))
    if _as_list(service.get("device_cgroup_rules")):
        flag(HIGH, "sets device cgroup rules")
    for option in _as_list(service.get("security_opt")):
        text = str(option).replace(" ", "").lower()
        if "unconfined" in text or text in ("no-new-privileges:false", "no-new-privileges=false", "label:disable", "label=disable"):
            flag(HIGH, f"weakens confinement (security_opt {_text(option)})")
    if service.get("volumes_from"):
        flag(MEDIUM, "takes every mount of " + ", ".join(_text(item) for item in _as_list(service["volumes_from"])[:MAX_LIST]))

    ports: list[str] = []
    public: list[str] = []
    for raw in _as_list(service.get("ports")):
        parsed = _port(raw)
        if parsed is None:
            ports.append(_text(raw))
            public.append(_text(raw))
            continue
        ports.append(parsed[0])
        if parsed[1]:
            public.append(parsed[0])
    if ports:
        entry["ports"] = _bounded(ports)
    if public:
        flag(MEDIUM, "publishes " + ", ".join(public[:MAX_LIST]) + (f" (+{len(public) - MAX_LIST} more)" if len(public) > MAX_LIST else ""))

    mounts: list[str] = []
    for raw in _as_list(service.get("volumes")):
        mount = _mount(raw)
        if mount is None:
            continue
        mode = " (read-only)" if mount["read_only"] else ""
        if mount["type"] == "bind":
            mounts.append(clip(f"{mount['source']} -> {mount['target']}{mode}", 120))
            risk = _host_path_risk(mount["source"])
            if risk is not None:
                flag(risk[0], f"mounts {risk[1]}{mode}")
        elif mount["type"] in ("volume", "") and mount["source"] in named_volume_devices:
            device = named_volume_devices[mount["source"]]
            mounts.append(clip(f"{mount['source']} (volume bound to {device}) -> {mount['target']}{mode}", 120))
            risk = _host_path_risk(device)
            if risk is not None:
                flag(risk[0], f"mounts {risk[1]} through volume {_text(mount['source'])}{mode}")
    if mounts:
        entry["host_mounts"] = _bounded(mounts)

    if service.get("extends"):
        extended = service["extends"]
        entry["extends"] = _text(extended.get("service") if isinstance(extended, Mapping) else extended)
    return entry, risks


def _bounded(items: list[str]) -> list[str]:
    return items if len(items) <= MAX_LIST else [*items[:MAX_LIST], f"... {len(items) - MAX_LIST} more"]


def _names(section: Any) -> list[str]:
    return _bounded(sorted(str(name) for name in section)) if isinstance(section, Mapping) else []


def _bound_volume_devices(volumes: Any) -> dict[str, str]:
    """Named volumes that are really host directories (``driver_opts: {o: bind, device: /path}``)."""
    out: dict[str, str] = {}
    for name, definition in volumes.items() if isinstance(volumes, Mapping) else []:
        options = definition.get("driver_opts") if isinstance(definition, Mapping) else None
        if not isinstance(options, Mapping):
            continue
        device = options.get("device")
        if isinstance(device, str) and device.startswith(("/", "$", "~", ".")) and "bind" in str(options.get("o", "bind")):
            out[str(name)] = device
    return out


# ── the plan ───────────────────────────────────────────────────────────


def compose_plan(text: str) -> dict[str, Any]:
    """What ``text`` would run, with risk flags; :class:`ToolFailure` if it is not a readable compose file.

    Returns ``{"risk_level": "high" | "medium" | "low", "risks": ["<service>:
    <what> [high]", ...], "service_count", "services": {name: {image | build,
    ports, host_mounts, extends}}, "images", "networks", "volumes", "notes"}``.
    Lists are bounded; ``risks`` is sorted worst first.

    Flagged high: ``privileged``, the host's network / PID / IPC / user
    namespace, a container engine socket, bind mounts of ``/``, ``/etc`` and
    the other host system directories, ``devices``, capabilities that amount
    to root (``SYS_ADMIN``, ``NET_ADMIN``, ``ALL`` ...), ``security_opt``
    that switches confinement off.  Flagged medium: ports published beyond
    localhost, other added capabilities, other system paths, host paths that
    come from a variable or leave the project directory, ``volumes_from``.
    """
    data = load_compose(text)
    services: Mapping[str, Any] = data.get("services") or {}
    devices = _bound_volume_devices(data.get("volumes"))
    entries: dict[str, Any] = {}
    risks: list[tuple[str, str]] = []
    images: list[str] = []
    notes: list[str] = []
    for raw_name, service in services.items():
        name = _text(raw_name)
        entry, found = _service_plan(name, service, devices)
        risks.extend(found)
        if len(entries) < MAX_SERVICES:
            entries[name] = entry
        if entry.get("image") and entry["image"] not in images:
            images.append(entry["image"])
        if service.get("env_file"):
            notes.append(f"{name} reads env_file(s) that were not looked at.")
        if service.get("extends"):
            notes.append(f"{name} extends another service; inherited settings were not analysed.")
    if len(services) > MAX_SERVICES:
        notes.append(f"Only the first {MAX_SERVICES} of {len(services)} services are listed; all were checked for risks.")
    if "include" in data:
        notes.append("The file includes other compose files, which were not analysed.")
    if _VARIABLE.search(text):
        notes.append("Variables (${...}) are shown as written; their values come from the project's .env.")

    risks.sort(key=lambda risk: -_RANK[risk[0]])
    level = max((risk[0] for risk in risks), key=lambda item: _RANK[item], default=LOW)
    plan: dict[str, Any] = {
        "risk_level": level,
        "risks": [f"{what} [{severity}]" for severity, what in risks if severity != LOW]
        + [what for severity, what in risks if severity == LOW],
        "service_count": len(services),
        "services": entries,
        "images": _bounded(images),
    }
    for key in ("networks", "volumes"):
        names = _names(data.get(key))
        if names:
            plan[key] = names
    if notes:
        plan["notes"] = _bounded(list(dict.fromkeys(notes)))
    return plan


def risks_text(plan: Mapping[str, Any]) -> str:
    """The plan's risk flags as one bounded line for the confirmation a human reads."""
    risks = [str(risk) for risk in plan.get("risks") or []]
    if not risks:
        return "none found (no privileged settings, host namespaces, sensitive host mounts or published ports)"
    return _joined(risks)


def _joined(items: list[str]) -> str:
    """``items`` joined with ``"; "``, at most :data:`MAX_TEXT_CHARS`; what does not fit is counted, never silently cut."""
    shown: list[str] = []
    used = 0
    for index, item in enumerate(items):
        rest = len(items) - index
        if shown and used + len(item) + 2 > MAX_TEXT_CHARS - 20:
            return "; ".join(shown) + f"; ... and {rest} more"
        shown.append(clip(item, MAX_TEXT_CHARS - 40))
        used += len(shown[-1]) + 2
    return "; ".join(shown)


# ── the diff ───────────────────────────────────────────────────────────


def _try_load(text: str | None) -> dict[str, Any] | None:
    if not text:
        return None
    try:
        return load_compose(text)
    except ToolFailure:
        return None


def unified_diff(old: str, new: str) -> dict[str, Any]:
    """A bounded unified diff (one line of context), with the values of secret-looking assignments redacted.

    ``{"diff": "<text>", "lines": <total diff lines>, "omitted": <lines not shown>}``;
    ``diff`` is ``""`` when the texts are equal.
    """
    lines = list(difflib.unified_diff(old.splitlines(), new.splitlines(), "current", "new", n=1, lineterm=""))
    shown = [clip(line, MAX_DIFF_LINE_CHARS) for line in lines[:MAX_DIFF_LINES]]
    out: dict[str, Any] = {"diff": redact_text("\n".join(shown)), "lines": len(lines)}
    if len(lines) > MAX_DIFF_LINES:
        out["omitted"] = len(lines) - MAX_DIFF_LINES
    return out


def compose_diff(old_text: str | None, new_text: str) -> dict[str, Any]:
    """What changes when a project's compose file ``old_text`` is replaced by ``new_text``.

    ``{"identical", "added": [services], "removed": [services], "changed":
    [{"service", "settings": [changed settings], "image": {"from", "to"}}],
    "unchanged": <count>, "other": [changed top-level keys], "diff", "diff_lines",
    "diff_omitted", "note"}`` — empty parts are left out.  ``new_text`` must
    be a valid compose file (:class:`ToolFailure` otherwise); an unreadable
    current file only costs the structured part (``note`` says so) — the text
    diff is still there.
    """
    new = load_compose(new_text)
    out: dict[str, Any] = {}
    if old_text is None:
        out["note"] = "The current compose file could not be read, so no comparison is shown."
        return out
    out["identical"] = old_text == new_text
    old = _try_load(old_text)
    if old is None:
        out["note"] = "The current compose file is not a readable compose file; only the text diff is shown."
    else:
        before: Mapping[str, Any] = old.get("services") or {}
        after: Mapping[str, Any] = new.get("services") or {}
        added = sorted(str(name) for name in after if name not in before)
        removed = sorted(str(name) for name in before if name not in after)
        changed: list[dict[str, Any]] = []
        for name in after:
            if name not in before or before[name] == after[name]:
                continue
            was, now = before[name], after[name]
            entry: dict[str, Any] = {
                "service": _text(name),
                "settings": _bounded(sorted(str(key) for key in {*was, *now} if was.get(key) != now.get(key))),
            }
            if was.get("image") != now.get("image"):
                entry["image"] = {"from": _text(was.get("image")), "to": _text(now.get("image"))}
            changed.append(entry)
        if added:
            out["added"] = _bounded([_text(name) for name in added])
        if removed:
            out["removed"] = _bounded([_text(name) for name in removed])
        if changed:
            out["changed"] = changed[:MAX_SERVICES]
        out["unchanged"] = len(after) - len(added) - len(changed)
        other = sorted(str(key) for key in {*old, *new} if key != "services" and old.get(key) != new.get(key))
        if other:
            out["other"] = _bounded(other)
    text = unified_diff(old_text, new_text)
    if text["diff"]:
        out["diff"] = text["diff"]
        out["diff_lines"] = text["lines"]
        if text.get("omitted"):
            out["diff_omitted"] = text["omitted"]
    return out


def changes_text(diff: Mapping[str, Any]) -> str:
    """``compose_diff`` as one bounded line for the confirmation a human reads."""
    if diff.get("identical"):
        return "none: the new compose file is identical to the current one"
    parts: list[str] = []
    if diff.get("added"):
        parts.append("adds " + ", ".join(diff["added"]))
    if diff.get("removed"):
        parts.append("REMOVES " + ", ".join(diff["removed"]))
    for entry in diff.get("changed") or []:
        image = entry.get("image")
        detail = f"image {image['from']} -> {image['to']}" if image else ""
        keys = [key for key in entry.get("settings", []) if key != "image" or not image]
        detail = ", ".join(filter(None, [detail, *keys]))
        parts.append(f"changes {entry['service']} ({detail})")
    if diff.get("other"):
        parts.append("changes top-level " + ", ".join(diff["other"]))
    if not parts:
        if diff.get("note"):
            return str(diff["note"])
        return "no service changes; formatting or comments only" if diff.get("diff") else "none"
    return _joined(parts)
