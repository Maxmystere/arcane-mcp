"""A secret from the environment or from a file named in the environment.

A container deployment mounts its secrets as files (Docker / Kubernetes
secrets) instead of putting them into the environment, where ``docker inspect``
and every child process can read them.  Each secret of this server therefore
has two variables: ``NAME`` holds the value, ``NAME_FILE`` the path of a file
that holds it (surrounding whitespace, usually the final newline, is stripped).

No message of this module contains the secret or any part of it.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

#: A secret file larger than this is not a secret file (a wrong path, e.g. a log).
MAX_SECRET_FILE_BYTES = 16 * 1024


class SecretError(ValueError):
    """A secret is configured in a way that cannot be used (both variables set, unreadable or empty file)."""


def read_secret(variable: str, environ: Mapping[str, str] | None = None) -> str | None:
    """The secret of ``variable``, from ``variable`` itself or from the file ``<variable>_FILE`` names.

    ``None`` when neither is set (an empty value counts as unset).  Raises
    :class:`SecretError` when both are set (which one is meant?), or when the
    file cannot be read, is not text, is too large, or holds only whitespace —
    a deployment that names a secret file must never run as if it had none.
    """
    env = os.environ if environ is None else environ
    file_variable = f"{variable}_FILE"
    value = env.get(variable, "").strip()
    path = env.get(file_variable, "").strip()
    if not path:
        return value or None
    if value:
        raise SecretError(f"{variable} and {file_variable} are both set; set only one of them.")
    try:
        with Path(path).open("rb") as handle:
            raw = handle.read(MAX_SECRET_FILE_BYTES + 1)
    except OSError as exc:
        raise SecretError(f"{file_variable}={path!r} cannot be read: {exc.strerror or type(exc).__name__}.") from None
    if len(raw) > MAX_SECRET_FILE_BYTES:
        raise SecretError(f"{file_variable}={path!r} is larger than {MAX_SECRET_FILE_BYTES} bytes; that is not a secret file.")
    try:
        secret = raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        raise SecretError(f"{file_variable}={path!r} is not a UTF-8 text file.") from None
    if not secret:
        raise SecretError(f"{file_variable}={path!r} is empty.")
    return secret
