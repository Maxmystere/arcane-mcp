"""Vulnerability scanning tools.

v3 route notes: ignores are a collection at ``/vulnerabilities/ignored``
(``POST`` to create, ``DELETE /vulnerabilities/ignored/{ignoreId}`` to remove),
the scanner probe moved to ``/vulnerabilities/scanner``, and the aggregated
counts endpoint is ``/vulnerabilities/summary`` (``/overview`` is a different
shape: risk score, trend and drivers).
"""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

from ..client import agent_path, api_request, handle_api_errors, paginate_all
from ..safety import propose_operation


def register(mcp: FastMCP) -> None:
    @mcp.tool()
    @handle_api_errors
    async def get_vulnerability_summary_all(env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get vulnerability summary across all scanned images."""
        return await api_request("GET", agent_path(env_id, "vulnerabilities", "summary"), agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def list_all_vulnerabilities(env_id: str = "0", agent_token: str | None = None) -> Any:
        """List all vulnerabilities across the environment (paginated)."""
        return await paginate_all(agent_path(env_id, "vulnerabilities", "all"), agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def ignore_vulnerability(
        image_id: str,
        vulnerability_id: str,
        pkg_name: str,
        reason: str = "",
        env_id: str = "0",
        agent_token: str | None = None,
    ) -> Any:
        """Ignore a specific vulnerability.

        v3 keys an ignore record on the ``IgnoredVulnerability`` triple
        (``imageId``, ``vulnerabilityId``, ``pkgName``) — there is no single
        ``urn`` field any more. ``reason`` is free text stored with the record.
        """
        payload: dict[str, Any] = {
            "imageId": image_id,
            "vulnerabilityId": vulnerability_id,
            "pkgName": pkg_name,
        }
        if reason:
            payload["reason"] = reason
        return await api_request("POST", agent_path(env_id, "vulnerabilities", "ignored"), json=payload, agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def list_ignored_vulnerabilities(env_id: str = "0", agent_token: str | None = None) -> Any:
        """List all ignored vulnerabilities (paginated)."""
        return await paginate_all(agent_path(env_id, "vulnerabilities", "ignored"), agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def unignore_vulnerability(ignore_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Un-ignore a previously ignored vulnerability. Requires confirmation via confirmation_token."""
        return await propose_operation(
            action="unignore_vulnerability",
            target=ignore_id,
            endpoint=agent_path(env_id, "vulnerabilities", "ignored", ignore_id),
            method="DELETE",
            env_id=env_id,
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def get_scanner_status(env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get vulnerability scanner (Trivy) status."""
        return await api_request("GET", agent_path(env_id, "vulnerabilities", "scanner"), agent_token=agent_token)
