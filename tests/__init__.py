"""Test package.

Imported before any ``arcane_mcp`` module, so the default environment is pinned
here: the suite's routes are written for ``/api/agents/0``, and a developer's
shell or ``.env`` may name another one (``client.DEFAULT_ENV_ID`` is read once,
at import).
"""

import os

os.environ["ARCANE_MCP_DEFAULT_ENV"] = "0"
