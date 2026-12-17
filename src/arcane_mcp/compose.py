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

The plan is a preview, not a validator: variables are not resolved (their
values come from the project's ``.env``), ``extends`` / ``include`` /
``env_file`` are not followed (each is named in ``notes``), and Arcane / Docker
Compose remain the judges of whether the file deploys.  What cannot be checked
is never reported as safe: a risky setting that comes from a variable is
flagged as unchecked, a default (``${X:-true}``) is judged like a literal, and
the "no risks" line says what was not looked at.

The file is read the way Arcane's compose-go reads it (YAML 1.2 scalars:
``22:22`` is a string, not the base-60 number 1342; ``yes`` / ``on`` are
strings that compose-go then accepts as booleans).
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
#: A directory that *contains* one of them (``/var/lib`` holds ``/var/lib/docker``) is flagged the same.
_HIGH_EXACT = (
    "/",
    "/etc",
    "/root",
    "/var",
    "/var/lib/docker",
    "/var/lib/containerd",
    "/var/lib/kubelet",
    "/proc",
    "/sys",
    "/dev",
    "/boot",
    "/home",
    "/usr",
    "/var/run",
    "/run",
)
#: Whole trees of other people's data: mounting the top directory is flagged medium (a path below it is not).
_SHARED_ROOTS = ("/mnt", "/srv", "/opt", "/media", "/data", "/var/lib", "/var/log", "/tmp")
#: Directories of credentials, wherever they sit (``/home/admin/.ssh``, ``~/.aws``).
_CREDENTIAL_DIRS = (".ssh", ".gnupg", ".aws", ".kube", ".docker", ".azure", ".gcloud", ".netrc", ".git-credentials")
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
#: ... and those where anything below is flagged high: configuration, root's home (keys), Docker's own data,
#: the kernel images, and ``/proc`` (``/proc/1/root`` is the host's whole file system).
_HIGH_TREES = ("/etc/", "/root/", "/var/lib/docker/", "/boot/", "/proc/")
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
    "cgroup": "cgroup namespace",
}

_VARIABLE = re.compile(r"\$\{[^}]*\}")
_BARE_VARIABLE = re.compile(r"\$[A-Za-z_][A-Za-z0-9_]*")
_UNCHECKED = "set from a variable, not checked"


class _ComposeLoader(yaml.SafeLoader):
    """``SafeLoader`` with YAML 1.2 core-schema scalars, as compose-go's loader resolves them.

    PyYAML implements YAML 1.1: an unquoted ``22:22`` is the base-60 integer
    1342 and ``yes`` / ``on`` are booleans.  Compose reads ``22:22`` as the
    port mapping it looks like, so the plan must too.  Still a safe loader:
    plain data only, no Python tags.
    """


_REPLACED_TAGS = ("tag:yaml.org,2002:bool", "tag:yaml.org,2002:int", "tag:yaml.org,2002:float")
_ComposeLoader.yaml_implicit_resolvers = {
    first: [(tag, pattern) for tag, pattern in resolvers if tag not in _REPLACED_TAGS]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
_ComposeLoader.add_implicit_resolver("tag:yaml.org,2002:bool", re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"), list("tTfF"))
_ComposeLoader.add_implicit_resolver(
    "tag:yaml.org,2002:int", re.compile(r"^(?:[-+]?(?:0|[1-9][0-9]*)|0x[0-9a-fA-F]+|0o[0-7]+)$"), list("-+0123456789")
)
_ComposeLoader.add_implicit_resolver(
    "tag:yaml.org,2002:float",
    re.compile(
        r"^(?:[-+]?(?:[0-9]+\.[0-9]*|\.[0-9]+)(?:[eE][-+]?[0-9]+)?|[-+]?[0-9]+[eE][-+]?[0-9]+|[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN))$"
    ),
    list("-+0123456789."),
)


def _fail(message: str) -> ToolFailure:
    return ToolFailure(message, hint=_INVALID_HINT)


def load_compose(text: str) -> dict[str, Any]:
    """Parse compose YAML into its top-level mapping; :class:`ToolFailure` for anything that is not a compose file."""
    if not isinstance(text, str) or not text.strip():
        raise _fail("The compose content is empty.")
    try:
        data = yaml.load(text, Loader=_ComposeLoader)  # noqa: S506 — a SafeLoader subclass (scalars only differ)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f"line {mark.line + 1}, column {mark.column + 1}: " if mark is not None else ""
        problem = getattr(exc, "problem", None) or str(exc).splitlines()[0]
        raise _fail(f"The compose content is not valid YAML: {where}{clip(str(problem), 200)}.") from exc
    except RecursionError as exc:
        raise _fail("The compose content is nested too deeply to be read.") from exc
    except ValueError as exc:  # a scalar the constructor cannot build
        raise _fail(f"The compose content is not valid YAML: {clip(one_line(str(exc)), 200)}.") from exc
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


def one_line(value: Any) -> str:
    """``value`` as text on one line: line breaks, tabs and control characters become single spaces.

    Names in a compose file come from the model; whatever of them is shown to
    the person who approves must not be able to start a line of its own.
    """
    return " ".join("".join(char if char.isprintable() else " " for char in str(value)).split())


def _text(value: Any) -> str:
    return clip(one_line(value), 120)


def _truthy(value: Any) -> bool:
    """compose-go's ``toBoolean``: ``true`` / ``y`` / ``yes`` / ``on`` in any case (and YAML's own ``true``)."""
    return value is True or (isinstance(value, str) and value.strip().lower() in ("true", "y", "yes", "on"))


def _expand(value: Any, depth: int = 0) -> tuple[str, bool]:
    """``(text with every default applied, did the value contain a variable?)``.

    ``${VAR:-default}`` / ``${VAR-default}`` become the default and
    ``${VAR:+alt}`` / ``${VAR+alt}`` the alternative (nested forms included):
    without a ``.env`` entry that *is* the value, so it is judged like one.
    ``${VAR}``, ``$VAR`` and ``${VAR:?error}`` stay as written.  ``$$`` is an
    escaped dollar sign, not a variable.
    """
    text = str(value)
    if "$" not in text or depth > 8:
        return text, False
    out: list[str] = []
    variable = False
    index = 0
    while index < len(text):
        char = text[index]
        if char != "$":
            out.append(char)
            index += 1
            continue
        if text.startswith("$$", index):
            out.append("$$")
            index += 2
            continue
        if text.startswith("${", index):
            level, end = 1, index + 2
            while end < len(text) and level:
                if text.startswith("${", end):
                    level += 1
                    end += 1
                elif text[end] == "}":
                    level -= 1
                end += 1
            inner = text[index + 2 : end - 1] if not level else text[index + 2 :]
            variable = True
            operator = re.match(r"[A-Za-z_][A-Za-z0-9_]*(:?[-+])", inner)
            if operator is not None:
                out.append(_expand(inner[operator.end() :], depth + 1)[0])
            else:
                out.append(text[index:end])
            index = end
            continue
        bare = _BARE_VARIABLE.match(text, index)
        if bare is not None:
            variable = True
            out.append(bare.group(0))
            index = bare.end()
            continue
        out.append(char)
        index += 1
    return "".join(out), variable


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
        spec, _, protocol = _expand(entry)[0].strip().partition("/")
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
        source = _expand(entry.get("source") or "")[0]
        kind = _expand(entry.get("type") or ("bind" if _looks_like_path(source) else "volume"))[0]
        return {
            "type": kind,
            "source": source,
            "target": str(entry.get("target") or ""),
            "read_only": _truthy(entry.get("read_only")),
        }
    if not isinstance(entry, str) or not entry.strip():
        return None
    # Defaults first: ``${M:-/var/run/docker.sock:/var/run/docker.sock}`` is a whole mount hidden in a variable.
    expanded, variable = _expand(entry.strip())
    parts = _split_colons(expanded)
    if len(parts) == 1:
        if variable and _whole_variable(parts[0]):
            # ``- $MOUNT``: source and target both come from the environment.
            return {"type": "bind", "source": parts[0], "target": "?", "read_only": False}
        return {"type": "volume", "source": "", "target": parts[0], "read_only": False}
    source, target = parts[0], parts[1]
    options = parts[2].split(",") if len(parts) > 2 else []
    return {
        "type": "bind" if _looks_like_path(source) else "volume",
        "source": source,
        "target": target,
        "read_only": "ro" in options,
    }


def _whole_variable(text: str) -> bool:
    return _VARIABLE.fullmatch(text) is not None or _BARE_VARIABLE.fullmatch(text) is not None


def _looks_like_path(source: str) -> bool:
    """Compose's rule: a source that starts like a path is a bind mount, anything else names a volume."""
    return source.startswith(("/", ".", "~", "$"))


def _host_path_risk(source: str) -> tuple[str, str] | None:
    """``(level, what)`` when binding host path ``source`` deserves a flag."""
    if _VARIABLE.search(source) or _BARE_VARIABLE.search(source):
        return MEDIUM, f"host path {_text(source)} (from a variable, not checked)"
    parts = posixpath.normpath(source).split("/")
    if any(part in _CREDENTIAL_DIRS for part in parts):
        return HIGH, f"host path {_text(source)} (credentials: keys, cloud or registry logins)"
    if source.startswith("~"):
        rest = posixpath.normpath(source[1:].lstrip("/") or ".")
        if rest == ".":
            return MEDIUM, f"the whole home directory {_text(source)}"
        if rest.startswith(".."):
            return HIGH, f"host path {_text(source)} (climbs out of the home directory)"
        return None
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
    inside = next((high for high in (*_HIGH_EXACT, *_ENGINE_SOCKETS) if path != "/" and high.startswith(path + "/")), None)
    if inside is not None:
        return HIGH, f"host directory {_text(path)} (it contains {inside})"
    if any(path == tree or path.startswith(tree + "/") for tree in _SENSITIVE_TREES):
        high = path.startswith(_HIGH_TREES) and not path.startswith("/etc/ssl/certs")
        return (HIGH if high else MEDIUM), f"host path {_text(path)}"
    if path in _SHARED_ROOTS or posixpath.dirname(path) in ("/home", "/var/lib"):
        return MEDIUM, f"host directory {_text(path)} (a whole tree of data that is not this project's)"
    return None


# ── one service ────────────────────────────────────────────────────────


def _service_plan(
    name: str,
    service: Mapping[str, Any],
    named_volume_devices: Mapping[str, str],
    host_files: Mapping[str, Mapping[str, str]] | None = None,
) -> tuple[dict[str, Any], list[tuple[str, str]]]:
    """``(compact service entry, [(level, risk text)])``.

    ``host_files`` maps ``"secrets"`` / ``"configs"`` to the top-level entries
    that are host files (``file: /path``): a service that uses one gets that
    file mounted.
    """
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
        contexts = {"build context": context}
        if isinstance(build, Mapping):
            if _truthy(_expand(build.get("privileged"))[0]):
                flag(HIGH, "builds with privileged: true (the build runs with full access to the host)")
            if _expand(build.get("network") or "")[0].strip().lower() == "host":
                flag(MEDIUM, "builds on the host's network (build.network: host)")
            extra_contexts = build.get("additional_contexts")
            for label, path in extra_contexts.items() if isinstance(extra_contexts, Mapping) else []:
                contexts[f"additional build context {_text(label)}"] = path
        for label, path in contexts.items():
            source = _expand(path or ".")[0]
            if "://" in source or not _looks_like_path(source):
                continue  # a git URL / image / named context: nothing of the host
            risk = _host_path_risk(source)
            if risk is None and source.startswith("/"):
                risk = (MEDIUM, f"host directory {_text(source)} (outside the project directory)")
            if risk is not None:
                flag(risk[0], f"sends {risk[1]} to the builder as {label}")
    if "image" not in entry and "build" not in entry and not service.get("extends"):
        flag(LOW, "has neither image nor build")

    def setting(key: str) -> tuple[str, bool]:
        """``(value with variable defaults applied, does it depend on a variable?)`` of a scalar setting."""
        raw = service.get(key)
        return ("", False) if raw is None or isinstance(raw, (dict, list)) else _expand(raw)

    for key, what in (
        ("privileged", "privileged (full access to the host's devices and kernel)"),
        ("use_api_socket", "use_api_socket (the container engine's socket and login are handed to the container)"),
    ):
        raw = service.get(key)
        value, variable = setting(key)
        if _truthy(raw) or _truthy(value):
            flag(HIGH, what + (" — the default of a variable" if variable else ""))
        elif variable:
            flag(MEDIUM, f"{key} is {_UNCHECKED} ({_text(raw)})")
    for key, what in _HOST_NAMESPACES.items():
        value, variable = setting(key)
        mode = value.strip().lower()
        if mode == "host":
            flag(HIGH, f"uses the host's {what} ({key}: host)" + (" — the default of a variable" if variable else ""))
        elif variable:
            flag(MEDIUM, f"{key} is {_UNCHECKED} ({_text(service.get(key))})")
        elif mode.startswith(("container:", "service:")):
            flag(MEDIUM, f"shares the {what} of another container ({key}: {_text(value)})")
    expanded_caps = [_expand(cap) for cap in _as_list(service.get("cap_add"))]
    caps = [_text(cap).upper().removeprefix("CAP_") for cap, _ in expanded_caps]
    if caps:
        unchecked = any(variable for _, variable in expanded_caps)
        level = HIGH if any(cap in _HIGH_CAPS for cap in caps) else MEDIUM
        flag(level, "adds capabilities " + ", ".join(caps[:MAX_LIST]) + (f" ({_UNCHECKED})" if unchecked else ""))
    devices = [_text(device.get("source") if isinstance(device, Mapping) else device) for device in _as_list(service.get("devices"))]
    if devices:
        flag(HIGH, "gets host devices " + ", ".join(devices[:MAX_LIST]))
    if _as_list(service.get("device_cgroup_rules")):
        flag(HIGH, "sets device cgroup rules")
    for option in _as_list(service.get("security_opt")):
        expanded, variable = _expand(option)
        text = expanded.replace(" ", "").lower()
        if "unconfined" in text or text in ("no-new-privileges:false", "no-new-privileges=false", "label:disable", "label=disable"):
            flag(HIGH, f"weakens confinement (security_opt {_text(option)})")
        elif variable:
            flag(MEDIUM, f"security_opt is {_UNCHECKED} ({_text(option)})")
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
        shown = parsed[0] + (" (from a variable; default shown)" if isinstance(raw, str) and _expand(raw)[1] else "")
        ports.append(shown)
        if parsed[1]:
            public.append(shown)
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
            mounts.append(_text(f"{mount['source']} -> {mount['target']}{mode}"))
            risk = _host_path_risk(mount["source"])
            if risk is not None:
                flag(risk[0], f"mounts {risk[1]}{mode}")
        elif mount["type"] in ("volume", "") and mount["source"] in named_volume_devices:
            device = named_volume_devices[mount["source"]]
            mounts.append(_text(f"{mount['source']} (volume bound to {device}) -> {mount['target']}{mode}"))
            risk = _host_path_risk(device)
            if risk is not None:
                flag(risk[0], f"mounts {risk[1]} through volume {_text(mount['source'])}{mode}")
    # File-based secrets and configs are bind mounts of host files under another name.
    for kind, defined in (host_files or {}).items():
        for raw in _as_list(service.get(kind)):
            used = str(raw.get("source") or "") if isinstance(raw, Mapping) else str(raw)
            if used not in defined:
                continue
            path = defined[used]
            mounts.append(_text(f"{path} ({kind[:-1]} {used})"))
            risk = _host_path_risk(path)
            if risk is None and path.startswith("/"):
                risk = (MEDIUM, f"host file {_text(path)} (outside the project directory)")
            if risk is not None:
                flag(risk[0], f"mounts {risk[1]} as {kind[:-1]} {_text(used)}")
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


def _host_files(section: Any) -> dict[str, str]:
    """Top-level ``secrets`` / ``configs`` entries that are host files: ``{name: path}``."""
    out: dict[str, str] = {}
    for name, definition in section.items() if isinstance(section, Mapping) else []:
        path = definition.get("file") if isinstance(definition, Mapping) else None
        if isinstance(path, str) and path.strip():
            out[str(name)] = _expand(path.strip())[0]
    return out


def _bound_volume_devices(volumes: Any) -> dict[str, str]:
    """Named volumes that are really host directories (``driver_opts: {o: bind, device: /path}``)."""
    out: dict[str, str] = {}
    for name, definition in volumes.items() if isinstance(volumes, Mapping) else []:
        options = definition.get("driver_opts") if isinstance(definition, Mapping) else None
        if not isinstance(options, Mapping):
            continue
        device = options.get("device")
        device = _expand(device)[0] if isinstance(device, str) else device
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

    Flagged high: ``privileged`` (also ``build.privileged``),
    ``use_api_socket``, the host's network / PID / IPC / user / UTS / cgroup
    namespace, a container engine socket, bind mounts of ``/``, ``/etc`` and
    the other host system directories or of a directory that contains one
    (``/var/lib``), credential directories (``.ssh``, ``.aws`` ...),
    ``devices``, capabilities that amount to root (``SYS_ADMIN``,
    ``NET_ADMIN``, ``ALL`` ...), ``security_opt`` that switches confinement
    off.  Flagged medium: ports published beyond localhost, other added
    capabilities, other system paths, whole shared trees (``/mnt``, a home
    directory), host paths that come from a variable or leave the project
    directory, another container's namespace, ``volumes_from``, and every
    one of the settings above whose value comes from a variable.  Host files
    behind top-level ``secrets`` / ``configs`` and build contexts are judged
    like bind mounts.

    Booleans are read like compose-go does (``true`` / ``yes`` / ``on`` /
    ``y``, quoted or not), and a variable's default (``${X:-true}``) like a
    literal value.
    """
    data = load_compose(text)
    services: Mapping[str, Any] = data.get("services") or {}
    devices = _bound_volume_devices(data.get("volumes"))
    host_files = {kind: _host_files(data.get(kind)) for kind in ("secrets", "configs")}
    entries: dict[str, Any] = {}
    risks: list[tuple[str, str]] = []
    images: list[str] = []
    notes: list[str] = []
    for raw_name, service in services.items():
        name = _text(raw_name)
        entry, found = _service_plan(name, service, devices, host_files)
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
    if _VARIABLE.search(text) or _BARE_VARIABLE.search(text):
        notes.append(
            "Variables ($VAR, ${VAR}) are not resolved: their values come from the project's .env. "
            "A default (${VAR:-x}) was judged like a literal value."
        )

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
        found = "none found (no privileged settings, host namespaces, sensitive host mounts or published ports)"
        if plan.get("notes"):
            # Never "nothing found" without saying what was not looked at.
            return found + " — but not everything could be checked: " + clip(" ".join(str(note) for note in plan["notes"]), 300)
        return found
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


def _changed(diff: list[str]) -> int:
    return sum(1 for line in diff if line[:1] in "+-" and not line.startswith(("+++", "---")))


def unified_diff(old: str, new: str) -> dict[str, Any]:
    """A bounded unified diff (one line of context) of the two files **with their secrets already redacted**.

    ``{"diff": "<text>", "lines": <total diff lines>, "omitted": <lines not shown>,
    "secret_values_changed": true}``; ``diff`` is ``""`` when the redacted texts
    are equal.

    Each file is redacted whole and the diff is computed on the results:
    redacting the diff line by line showed the body of a changed multi-line
    secret (a key in a block scalar) and — because lines were cut before they
    were redacted — the first 130 characters of a long URL password.  A change
    that is only visible in the unredacted files is reported as
    ``secret_values_changed``, without the values.
    """
    raw = list(difflib.unified_diff(old.splitlines(), new.splitlines(), "current", "new", n=1, lineterm=""))
    lines = list(difflib.unified_diff(redact_text(old).splitlines(), redact_text(new).splitlines(), "current", "new", n=1, lineterm=""))
    shown = [clip(line, MAX_DIFF_LINE_CHARS) for line in lines[:MAX_DIFF_LINES]]
    out: dict[str, Any] = {"diff": "\n".join(shown), "lines": len(lines)}
    if len(lines) > MAX_DIFF_LINES:
        out["omitted"] = len(lines) - MAX_DIFF_LINES
    if _changed(raw) > _changed(lines):
        out["secret_values_changed"] = True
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
    if text.get("secret_values_changed"):
        out["secret_values_changed"] = True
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
    if diff.get("secret_values_changed"):
        parts.append("changes secret values (not shown)")
    if not parts:
        if diff.get("note"):
            return str(diff["note"])
        return "no service changes; formatting or comments only" if diff.get("diff") else "none"
    return _joined(parts)


# ── .env files ──

_ENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_.-]*)\s*=(.*)$")


def env_variables(text: str) -> dict[str, str]:
    """``{NAME: raw value}`` of a ``.env`` file: ``NAME=value`` lines, ``export`` allowed; comments and blanks skipped.

    The last assignment of a name wins, as it does for compose.  Values are
    only compared by the caller, never shown.
    """
    found: dict[str, str] = {}
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        match = _ENV_LINE.match(line)
        if match:
            found[match.group(1)] = match.group(2).strip()
    return found


def env_diff(old_text: str | None, new_text: str) -> dict[str, Any]:
    """What changes when a project's ``.env`` file ``old_text`` is replaced by ``new_text``.

    ``{"identical", "added": [names], "removed": [names], "changed": [names],
    "diff", "diff_lines", "diff_omitted", "secret_values_changed", "note"}`` —
    empty parts are left out.  Only variable *names* are listed; the text diff
    is :func:`unified_diff`, i.e. computed on the redacted files.
    """
    out: dict[str, Any] = {}
    if old_text is None:
        out["note"] = "The current .env file could not be read, so no comparison is shown."
        return out
    out["identical"] = old_text == new_text
    before, after = env_variables(old_text), env_variables(new_text)
    for key, names in (
        ("added", [name for name in after if name not in before]),
        ("removed", [name for name in before if name not in after]),
        ("changed", [name for name in after if name in before and before[name] != after[name]]),
    ):
        if names:
            out[key] = _bounded([_text(name) for name in sorted(names)])
    text = unified_diff(old_text, new_text)
    if text["diff"]:
        out["diff"] = text["diff"]
        out["diff_lines"] = text["lines"]
        if text.get("omitted"):
            out["diff_omitted"] = text["omitted"]
    if text.get("secret_values_changed"):
        out["secret_values_changed"] = True
    return out


def env_changes_text(diff: Mapping[str, Any]) -> str:
    """:func:`env_diff` as one bounded line for the confirmation a human reads (names only)."""
    if diff.get("identical"):
        return "none: the new .env file is identical to the current one"
    parts = [
        f"{verb} {', '.join(diff[key])}"
        for key, verb in (("added", "adds"), ("removed", "REMOVES"), ("changed", "changes"))
        if diff.get(key)
    ]
    if not parts:
        if diff.get("note"):
            return str(diff["note"])
        return "no variable changes; comments or order only" if diff.get("diff") else "none"
    return _joined(parts)
