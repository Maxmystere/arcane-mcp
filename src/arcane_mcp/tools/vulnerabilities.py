"""Vulnerability scanning tools.

v3 route notes: ignores are a collection at ``/vulnerabilities/ignored``
(``POST`` to create, ``DELETE /vulnerabilities/ignored/{ignoreId}`` to remove),
the scanner probe moved to ``/vulnerabilities/scanner``, and the aggregated
counts endpoint is ``/vulnerabilities/summary`` (``/overview`` is a different
shape: risk score, trend and drivers).
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastmcp import FastMCP
from pydantic import Field

from ..client import agent_path, api_request
from ..listing import DEFAULT_LIMIT, Detail, Limit, Order, Start, clip, fetch_list, pick
from ..resolve import resolve_image_id
from ..safety import propose_operation, tool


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
        out["reason"] = clip(item["reason"], 120)
    return out


def register(mcp: FastMCP) -> None:
    @tool(mcp)
    async def get_vulnerability_summary_all(env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get the vulnerability counts per severity across all scanned images."""
        return await api_request("GET", agent_path(env_id, "vulnerabilities", "summary"), agent_token=agent_token)

    @tool(mcp)
    async def list_all_vulnerabilities(
        env_id: str = "0",
        severity: Annotated[
            str | None, Field(description='CRITICAL, HIGH, MEDIUM, LOW or UNKNOWN; comma-separated, e.g. "CRITICAL,HIGH".')
        ] = None,
        image_name: Annotated[str | None, Field(description='Substring of the image name, e.g. "nginx"; comma-separated.')] = None,
        fix_available: Annotated[bool | None, Field(description="true: only findings that have a fixed version.")] = None,
        ignored: Annotated[bool | None, Field(description="true: show the ignored findings instead of the active ones.")] = None,
        search: Annotated[str | None, Field(description="Substring of the CVE ID, package, version, title or image name.")] = None,
        sort: Annotated[
            Literal["severity", "vulnerabilityId", "pkgName", "installedVersion", "fixedVersion", "imageName"] | None,
            Field(description="Sort column; default severity, worst first."),
        ] = None,
        order: Order = None,
        limit: Limit = DEFAULT_LIMIT,
        start: Start = 0,
        detail: Detail = False,
        agent_token: str | None = None,
    ) -> Any:
        """List vulnerabilities across all scanned images, worst first; there can be thousands, so filter by severity or image_name.

        Compact items: vulnerabilityId, severity, pkgName, installedVersion, fixedVersion, imageName, imageId, title.
        """
        if sort is None:
            sort, order = "severity", order or "desc"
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

    @tool(mcp)
    async def ignore_vulnerability(
        image_id: str,
        vulnerability_id: str,
        pkg_name: str,
        reason: str = "",
        env_id: str = "0",
        agent_token: str | None = None,
    ) -> Any:
        """Ignore one vulnerability of one image; image_id, vulnerability_id and pkg_name as list_all_vulnerabilities shows them."""
        # v3 keys an ignore record on (imageId, vulnerabilityId, pkgName) and
        # matches the complete sha256 ID, so a short ID or repo:tag is looked
        # up first; an unknown image is an error and nothing is stored.
        payload: dict[str, Any] = {
            "imageId": await resolve_image_id(image_id, env_id, agent_token),
            "vulnerabilityId": vulnerability_id,
            "pkgName": pkg_name,
        }
        if reason:
            payload["reason"] = reason
        return await api_request("POST", agent_path(env_id, "vulnerabilities", "ignored"), json=payload, agent_token=agent_token)

    @tool(mcp)
    async def list_ignored_vulnerabilities(
        env_id: str = "0",
        search: Annotated[str | None, Field(description="Substring of the CVE ID, package, version, image ID or reason.")] = None,
        sort: Annotated[Literal["createdAt", "vulnerabilityId"] | None, Field(description="Sort column; default newest first.")] = None,
        order: Order = None,
        limit: Limit = DEFAULT_LIMIT,
        start: Start = 0,
        detail: Detail = False,
        agent_token: str | None = None,
    ) -> Any:
        """List the vulnerability ignore records; an item's id is the `ignore_id` of unignore_vulnerability.

        Compact items: id, vulnerabilityId, pkgName, installedVersion, imageId, reason, createdBy, createdAt.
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

    @tool(mcp)
    async def unignore_vulnerability(
        ignore_id: Annotated[str, Field(description="The ignore record's id, as list_ignored_vulnerabilities shows it.")],
        env_id: str = "0",
        agent_token: str | None = None,
    ) -> Any:
        """Delete a vulnerability ignore record, so the finding counts again. Asks for confirmation."""
        return await propose_operation(
            action="unignore_vulnerability",
            target=ignore_id,
            endpoint=agent_path(env_id, "vulnerabilities", "ignored", ignore_id),
            method="DELETE",
            env_id=env_id,
            agent_token=agent_token,
            warning="Deletes the ignore record with its reason: the finding is reported and counted again. "
            "It can be ignored again with ignore_vulnerability.",
        )

    @tool(mcp)
    async def get_scanner_status(env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get vulnerability scanner (Trivy) status."""
        return await api_request("GET", agent_path(env_id, "vulnerabilities", "scanner"), agent_token=agent_token)
