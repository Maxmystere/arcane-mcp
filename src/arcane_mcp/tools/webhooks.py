"""Webhook CRUD tools.

v3 removed the inbound ``/api/webhooks/trigger/{token}`` endpoint entirely (only
``/agents/{id}/webhooks`` CRUD remains in the spec), so :func:`trigger_webhook`
returns an explanatory notice and issues no request. ``PATCH /webhooks/{id}`` is
the update verb; the created token is returned once, at creation time.

``GET /agents/{id}/webhooks`` takes no query parameters and is not paginated
(``ListWebhooks`` in ``backend/internal/webhook/handler.go`` returns every row),
so :func:`list_webhooks` sends none and cuts the ``start`` / ``limit`` window
client-side.
"""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

from ..client import agent_path, api_request, handle_api_errors
from ..listing import DEFAULT_LIMIT, fetch_list, pick
from ..safety import propose_operation

#: Fields dropped from listed webhooks even with ``detail=True``.  v3.1.1's list
#: returns none of them (only ``tokenPrefix``, a masked prefix shown for
#: identification, which ``detail`` keeps and the compact item omits); this is a
#: guard in case another Arcane version returns token material.
_SECRET_FIELDS = frozenset({"token", "tokenHash", "secret"})


def _webhook_summary(item: dict[str, Any]) -> dict[str, Any]:
    """Compact webhook: what is needed to pick one and enable/disable/delete it. No token material."""
    out = pick(item, "id", "name", "targetType")
    target_name = item.get("targetName")
    if target_name:
        out["targetName"] = target_name
    elif item.get("targetId"):
        out["targetId"] = item["targetId"]
    out.update(pick(item, "actionType", "enabled", "lastTriggeredAt"))
    return out


def _without_secrets(item: dict[str, Any]) -> dict[str, Any]:
    """The full record minus token material."""
    return {key: value for key, value in item.items() if key not in _SECRET_FIELDS}


def register(mcp: FastMCP) -> None:
    @mcp.tool()
    async def trigger_webhook(token: str, action: str) -> Any:
        """Trigger an Arcane inbound webhook by token (removed in Arcane v3)."""
        return {
            "error": "Webhook trigger endpoints were removed in Arcane v3; use /webhooks CRUD instead.",
            "removed_in": "Arcane v3.0.0",
            "requested": {"token": token, "action": action},
            "alternatives": [
                "create_webhook(name=..., target_type=..., action_type=..., target_id=...) "
                "returns the token once; the trigger URL is served by the Arcane UI, not this API",
                "update_webhook(webhook_id, enabled=...) to pause or resume a hook",
            ],
        }

    @mcp.tool()
    @handle_api_errors
    async def list_webhooks(
        env_id: str = "0",
        limit: int = DEFAULT_LIMIT,
        start: int = 0,
        detail: bool = False,
        agent_token: str | None = None,
    ) -> Any:
        """List webhooks (compact items: id, name, targetType, targetName or targetId, actionType, enabled, lastTriggeredAt).

        Pass an item's `id` to update_webhook (enable/disable) or delete_webhook.
        Arcane has no filters for this list and returns all webhooks in one
        response; `limit` (default 50) and `start` only choose which part of it is
        returned here. `total` is the number of webhooks; when has_more is true,
        call again with start=next_start.
        detail=True returns the full records (createdAt, targetId, the masked
        tokenPrefix). A webhook's token is shown once by create_webhook and
        cannot be read back; no list output contains it.
        """
        return await fetch_list(
            agent_path(env_id, "webhooks"),
            paginated=False,
            limit=limit,
            start=start,
            # Not fetch_list's own detail switch: full records are filtered too.
            compact=_without_secrets if detail else _webhook_summary,
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def create_webhook(
        name: str,
        target_type: str,
        action_type: str,
        target_id: str = "",
        env_id: str = "0",
        agent_token: str | None = None,
    ) -> Any:
        """Create a webhook that triggers a container, project or updater action.

        ``target_type`` is ``container``, ``project``, ``updater`` or ``gitops``;
        ``action_type`` is one of ``update``, ``start``, ``stop``, ``restart``,
        ``redeploy``, ``up``, ``down``, ``run``, ``sync``. ``target_id`` may be
        empty for ``updater`` webhooks. The response carries the webhook token —
        it is shown once and never returned again.
        """
        body: dict[str, Any] = {
            "name": name,
            "targetType": target_type,
            "actionType": action_type,
        }
        if target_id:
            body["targetId"] = target_id
        return await api_request("POST", agent_path(env_id, "webhooks"), json=body, agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def update_webhook(
        webhook_id: str,
        enabled: bool,
        env_id: str = "0",
        agent_token: str | None = None,
    ) -> Any:
        """Enable or disable a webhook."""
        return await api_request(
            "PATCH",
            agent_path(env_id, "webhooks", webhook_id),
            json={"enabled": enabled},
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def delete_webhook(
        webhook_id: str,
        env_id: str = "0",
        agent_token: str | None = None,
    ) -> Any:
        """Delete a webhook. Destructive; requires confirmation via confirmation_token."""
        return await propose_operation(
            action="delete_webhook",
            target=webhook_id,
            endpoint=agent_path(env_id, "webhooks", webhook_id),
            method="DELETE",
            env_id=env_id,
            agent_token=agent_token,
        )
