"""Webhook CRUD tools.

v3 removed the inbound ``/api/webhooks/trigger/{token}`` endpoint entirely (only
``/agents/{id}/webhooks`` CRUD remains in the spec), so :func:`trigger_webhook`
returns an explanatory notice and issues no request. ``PATCH /webhooks/{id}`` is
the update verb; the created token is returned once, at creation time.

``GET /agents/{id}/webhooks`` takes no query parameters and is not paginated
(``ListWebhooks`` in ``backend/internal/webhook/handler.go`` returns every row),
so :func:`list_webhooks` sends none and cuts the ``start`` / ``limit`` window
client-side.

Token material.  A webhook's token is a credential: whoever has it can run the
hook's action without logging in.  Arcane stores only a hash and returns the
token exactly once, in the answer to ``POST .../webhooks``
(``WebhookCreated.token``); :func:`create_webhook` passes that one answer on
and says so.  Nothing else this module returns carries token material: every
field of a listed webhook whose name looks secret
(:func:`arcane_mcp.audit.is_secret_key` — in v3.1.1 that is ``tokenPrefix``,
the first characters of the token) is dropped, with ``detail=True`` too, and
the confirmation preview of :func:`delete_webhook` is built from the compact
item.  The audit log redacts the token by key name.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastmcp import FastMCP
from pydantic import Field

from ..audit import is_secret_key
from ..client import ToolFailure, agent_path, api_request, try_api_request
from ..listing import DEFAULT_LIMIT, Detail, Limit, Start, clip, fetch_list, nested, pick
from ..safety import preview_wanted, propose_operation, tool, unmasked

TOKEN_NOTE = (
    "The token is shown only this once and cannot be read again: give it to the user now. "
    "Whoever has it can run this webhook's action without logging in to Arcane."
)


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
    """The full record minus every field whose name looks secret (``tokenPrefix``, and ``token`` / ``tokenHash`` / ``secret`` if sent)."""
    return {key: value for key, value in item.items() if not is_secret_key(key)}


def _created(body: Any) -> Any:
    """The answer to a create: the new hook with its token (the one time it is returned) and a note saying so."""
    data = nested(body, "data")
    if not isinstance(data, dict) or not data.get("token"):
        return body
    result = pick(data, "id", "name", "targetType", "targetId", "actionType", "createdAt")
    result["token"] = data["token"]
    result["note"] = TOKEN_NOTE
    return unmasked(result)  # the one result of this module that carries the token, on purpose


def _describe(hook: dict[str, Any]) -> str:
    """``'nightly' (redeploy project radarr, enabled)`` from a compact webhook item."""
    target = " ".join(str(hook[key]) for key in ("actionType", "targetType") if hook.get(key))
    name = hook.get("targetName") or hook.get("targetId")
    if name:
        target = f"{target} {clip(name, 80)}".strip()
    state = "enabled" if hook.get("enabled") else "disabled"
    return f"'{clip(hook.get('name') or hook.get('id'), 80)}' ({target + ', ' if target else ''}{state})"


def register(mcp: FastMCP) -> None:
    @tool(mcp)
    async def trigger_webhook(token: str, action: str) -> Any:
        """Trigger an Arcane inbound webhook by token (removed in Arcane v3)."""
        raise ToolFailure(
            "Webhook trigger endpoints were removed in Arcane v3.0.0; this tool cannot trigger anything.",
            hint="No request was sent; do not retry. create_webhook returns a hook's token once (its trigger URL is served by "
            "the Arcane UI, not this API); update_webhook(webhook_id, enabled=...) pauses or resumes a hook.",
        )

    @tool(mcp)
    async def list_webhooks(
        env_id: str = "0",
        limit: Limit = DEFAULT_LIMIT,
        start: Start = 0,
        detail: Detail = False,
        agent_token: str | None = None,
    ) -> Any:
        """List webhooks (compact: id, name, targetType, targetName or targetId, actionType, enabled, lastTriggeredAt).

        Arcane has no filters for this list; a webhook's token is never part of it.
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

    @tool(mcp)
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
        empty for ``updater`` webhooks. The result carries the webhook token —
        a credential that is returned this once and never again.
        """
        body: dict[str, Any] = {
            "name": name,
            "targetType": target_type,
            "actionType": action_type,
        }
        if target_id:
            body["targetId"] = target_id
        return _created(await api_request("POST", agent_path(env_id, "webhooks"), json=body, agent_token=agent_token))

    @tool(mcp)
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

    @tool(mcp)
    async def delete_webhook(
        webhook_id: Annotated[str, Field(description="Webhook id from list_webhooks.")],
        env_id: str = "0",
        agent_token: str | None = None,
    ) -> Any:
        """Delete a webhook; its token stops working for good. Asks for confirmation, showing what the hook triggers."""
        endpoint = agent_path(env_id, "webhooks", webhook_id)
        gone = "its token stops working and cannot be restored (a new webhook gets a new token)"
        warning = f"Deletes webhook {clip(webhook_id, 80)}; {gone}."
        extra: dict[str, Any] = {}
        if preview_wanted():  # nobody reads a preview when the call executes at once
            # The list is the only read the API has; it is optional here — the DELETE itself answers 404 for an unknown id.
            body, _ = await try_api_request("GET", agent_path(env_id, "webhooks"), agent_token=agent_token)
            rows = nested(body, "data")
            hook = (
                next((row for row in rows if isinstance(row, dict) and row.get("id") == webhook_id), None)
                if isinstance(rows, list)
                else None
            )
            if hook is not None:
                summary = _webhook_summary(hook)
                warning = f"Deletes webhook {_describe(summary)}; {gone}."
                extra = {"webhook": summary}
            elif isinstance(rows, list):
                extra = {"webhook": "not in this environment's webhook list; check list_webhooks"}
        return await propose_operation(
            action="delete_webhook",
            target=webhook_id,
            endpoint=endpoint,
            method="DELETE",
            env_id=env_id,
            agent_token=agent_token,
            warning=warning,
            extra=extra,
        )
