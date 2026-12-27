"""The tools of a shared session (SHARED_SESSION): the same ones, each on the tab it names, and three about tabs."""

from __future__ import annotations

import dataclasses
from typing import Any

from pydantic import Field

from ...browser.services.shared_session import SESSION_TOOLS, WITHHELD_TOOLS
from ...models import HTTP_URL_SCHEMES, validate_url
from ...tool_inputs import ListTabsInput, SessionIdInput
from ..registry import ToolSpec


class SharedOpenTabInput(SessionIdInput):
    url: str | None = Field(default=None, min_length=1, max_length=2000, description="Where to go; blank if omitted.")


def register(registry: Any, gateway: Any) -> None:
    """Replace what register_all registered: called after it, once the controller is known to be shared.

    The tab tools are in the browse pack here, which every selection serves: without a tab no other tool works.
    """
    shared = gateway.manager.shared

    async def open_tab(payload: SharedOpenTabInput) -> dict[str, Any]:
        url = payload.url
        if url is not None:
            url = validate_url(url, field_name="url", allowed_schemes=HTTP_URL_SCHEMES)
        return await shared.open_tab(payload.session_id, url)

    async def activate_tab(payload: SessionIdInput) -> dict[str, Any]:
        return {"yours": True, "tabs": await shared.manager.list_tabs(payload.session_id)}

    async def release_tab(payload: SessionIdInput) -> dict[str, Any]:
        return await shared.release_tab(payload.session_id)

    async def close_tab(payload: SessionIdInput) -> dict[str, Any]:
        return await shared.close_tab(payload.session_id)

    for name in WITHHELD_TOOLS:
        registry.forget(name)
    for spec in [
        ToolSpec(
            name="browser.open_tab",
            description=(
                "Open a tab of your own in the shared browser, with its logins, and optionally go to a URL. Returns "
                "its tab_id. It opens behind the tab on the screen."
            ),
            input_model=SharedOpenTabInput,
            handler=open_tab,
            pack="browse",
            open_world_hint=True,
        ),
        ToolSpec(
            name="browser.activate_tab",
            description=(
                "Take a free tab without doing anything in it yet. Any other tool takes the tab it names as well. The "
                "screen does not change."
            ),
            input_model=SessionIdInput,
            handler=activate_tab,
            pack="browse",
        ),
        ToolSpec(
            name="browser.release_tab",
            description="Leave a tab open and free it for the other agents.",
            input_model=SessionIdInput,
            handler=release_tab,
            pack="browse",
        ),
        ToolSpec(
            name="browser.close_tab",
            description="Close a tab you are done with.",
            input_model=SessionIdInput,
            handler=close_tab,
            pack="browse",
            governed_kind="write",
        ),
        ToolSpec(
            name="browser.list_tabs",
            description=(
                "List the open tabs: tab_id, title, URL, in_use_by (the agent working in it, null when free) and "
                "held (why it waits for a person, null when it does not). Choose any free tab, or open your own."
            ),
            input_model=ListTabsInput,
            handler=gateway._list_tabs,
            pack="browse",
        ),
    ]:
        registry.forget(spec.name)
        registry.register(spec)
    for spec in list(registry.tools.values()):
        if issubclass(spec.input_model, SessionIdInput) and spec.name not in SESSION_TOOLS:
            registry.register(dataclasses.replace(spec, takes_tab=True))
