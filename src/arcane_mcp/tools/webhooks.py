"""Webhook CRUD tools.

v3 removed the inbound ``/api/webhooks/trigger/{token}`` endpoint entirely (only
``/agents/{id}/webhooks`` CRUD remains in the spec), so :func:`trigger_webhook`
returns an explanatory notice and issues no request. ``PATCH /webhooks/{id}`` is
the update verb; the created token is returned once, at creation time.
"""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

from ..client import agent_path, api_request, handle_api_errors, paginate_all
from ..safety import propose_operation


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
    async def list_webhooks(env_id: str = "0", agent_token: str | None = None) -> Any:
        """List all webhooks for the given environment."""
        return await paginate_all(agent_path(env_id, "webhooks"), agent_token=agent_token)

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
