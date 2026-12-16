"""Vulnerability scanning tools.

v3 route notes: ignores are a collection at ``/vulnerabilities/ignored``
(``POST`` to create, ``DELETE /vulnerabilities/ignored/{ignoreId}`` to remove),
the scanner probe moved to ``/vulnerabilities/scanner``, and the aggregated
counts endpoint is ``/vulnerabilities/summary`` (``/overview`` is a different
shape: risk score, trend and drivers).
"""

from __future__ import annotations

from typing import Any, Literal

from fastmcp import FastMCP

from ..client import agent_path, api_request, handle_api_errors
from ..listing import DEFAULT_LIMIT, clip, fetch_list, pick
from ..resolve import resolve_image_id
from ..safety import propose_operation


def _finding_summary(item: dict[str, Any]) -> dict[str, Any]:
    """Compact ``VulnerabilityWithImage``: CVE, severity, package, versions, image.

    ``imageId`` stays complete: ``ignore_vulnerability`` stores it verbatim and
    Arcane matches ignore records by exact image ID.
    """
    out = pick(item, "vulnerabilityId", "severity", "pkgName", "installedVersion", "fixedVersion", "imageName", "imageId")
    if item.get("title"):
        out["title"] = clip(item["title"], 100)
    if item.get("ignored"):
        out["ignored"] = True
        out.update(pick(item, "ignoreId"))
    return out


def _ignore_summary(item: dict[str, Any]) -> dict[str, Any]:
    """Compact ``IgnoredVulnerability``: the ignore record's id, what it covers and why."""
    out = pick(item, "id", "vulnerabilityId", "pkgName", "installedVersion", "imageId", "createdBy", "createdAt")
    if item.get("reason"):
        out["reason"] = clip(item["reason"], 200)
    return out


def register(mcp: FastMCP) -> None:
    @mcp.tool()
    @handle_api_errors
    async def get_vulnerability_summary_all(env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get vulnerability summary across all scanned images."""
        return await api_request("GET", agent_path(env_id, "vulnerabilities", "summary"), agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def list_all_vulnerabilities(
        env_id: str = "0",
        search: str | None = None,
        severity: str | None = None,
        image_name: str | None = None,
        fix_available: bool | None = None,
        ignored: bool | None = None,
        sort: Literal["severity", "vulnerabilityId", "pkgName", "installedVersion", "fixedVersion", "imageName"] | None = None,
        order: Literal["asc", "desc"] | None = None,
        limit: int = DEFAULT_LIMIT,
        start: int = 0,
        detail: bool = False,
        agent_token: str | None = None,
    ) -> Any:
        """List vulnerabilities found in the environment's scanned images, one item per finding and image.

        Compact item: vulnerabilityId, severity, pkgName, installedVersion, fixedVersion, imageName,
        imageId (full), title. An environment easily has thousands of findings - always filter.
        For counts only, use get_vulnerability_summary_all.

        Filters (optional, combined with AND):
        - severity: one or more of CRITICAL, HIGH, MEDIUM, LOW, UNKNOWN, comma-separated
          ("CRITICAL,HIGH" for what needs attention first).
        - image_name: substring of the image/repository name ("nginx"); several comma-separated
          names match any of them.
        - fix_available: true = only findings that have a fixed version (fixable by updating the
          image). false is the same as not setting it.
        - ignored: true = show the ignored findings instead of the active ones (items then carry
          ignored and ignoreId). false is the same as not setting it.
        - search: substring of the CVE ID, package, installed/fixed version, title, image name or
          image ID ("CVE-2024-3094", "openssl").
        - sort / order: e.g. sort="severity", order="desc" for the worst findings first.

        Returns at most `limit` items (default 50) from offset `start`, with total and has_more
        (next_start when there is more). No fixedVersion in an item means no fix is published.
        detail=True returns the full records (description, CVSS, references, dates).
        """
        return await fetch_list(
            agent_path(env_id, "vulnerabilities", "all"),
            params={
                "search": search,
                "severity": severity,
                "imageName": image_name,
                "fixAvailable": fix_available,
                "ignored": ignored,
                "sort": sort,
                "order": order,
            },
            limit=limit,
            start=start,
            compact=_finding_summary,
            detail=detail,
            filters_hint="Filters: severity, image_name, fix_available, search.",
            agent_token=agent_token,
        )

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

        image_id: the image ID as list_all_vulnerabilities returns it in
        ``imageId``. Arcane matches ignore records by the complete
        ``sha256:...`` ID, so a short ID or repo:tag is first looked up with
        one extra request; an unknown image is an error and nothing is stored.
        """
        payload: dict[str, Any] = {
            "imageId": await resolve_image_id(image_id, env_id, agent_token),
            "vulnerabilityId": vulnerability_id,
            "pkgName": pkg_name,
        }
        if reason:
            payload["reason"] = reason
        return await api_request("POST", agent_path(env_id, "vulnerabilities", "ignored"), json=payload, agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def list_ignored_vulnerabilities(
        env_id: str = "0",
        search: str | None = None,
        sort: Literal["createdAt", "vulnerabilityId"] | None = None,
        order: Literal["asc", "desc"] | None = None,
        limit: int = DEFAULT_LIMIT,
        start: int = 0,
        detail: bool = False,
        agent_token: str | None = None,
    ) -> Any:
        """List the ignore records (compact: id, vulnerabilityId, pkgName, installedVersion, imageId, reason, createdBy, createdAt).

        `id` is the ignore_id that unignore_vulnerability needs. Newest first by default.

        Filters (optional):
        - search: substring of the CVE ID, package name, installed version, image ID or reason -
          use it to find the record for one CVE ("CVE-2023-1234").
        - sort / order: "createdAt" or "vulnerabilityId", asc/desc.

        Returns at most `limit` items (default 50) from offset `start`, with total and has_more
        (next_start when there is more). detail=True returns the full records.
        """
        return await fetch_list(
            agent_path(env_id, "vulnerabilities", "ignored"),
            params={"search": search, "sort": sort, "order": order},
            limit=limit,
            start=start,
            compact=_ignore_summary,
            detail=detail,
            filters_hint="Filters: search.",
            agent_token=agent_token,
        )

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
