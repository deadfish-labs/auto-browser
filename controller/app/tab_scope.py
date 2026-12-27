"""The tab a call works on, in a shared session (SHARED_SESSION, app/browser/services/shared_session.py).

A session has one active page, one lock and one mouse, which is all a session with one agent needs. In a shared
session many agents work at once, each in a tab of its own, so a call names its tab and these fields are that tab's
for as long as the call runs. Outside a shared session no call ever names a tab, and the fields are the session's,
as they always were.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from .action_errors import BrowserActionError

# The session fields that are the tab's while a call is bound to one.
PER_TAB_FIELDS = (
    "page",
    "lock",
    "mouse_position",
    "last_screenshot",
    "console_messages",
    "page_errors",
    "request_failures",
)


@dataclass(eq=False)
class Tab:
    """One tab of the shared session: its own page, lock and mouse, and who has it."""

    page: Any
    # From the browser's own target id, so it names the same tab after the controller restarts. None until read.
    id: str | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    mouse_position: tuple[float, float] | None = None
    last_screenshot: dict[str, str] | None = None
    console_messages: list[dict[str, Any]] = field(default_factory=list)
    page_errors: list[str] = field(default_factory=list)
    request_failures: list[dict[str, Any]] = field(default_factory=list)
    # The connection that keeps it drawn while another tab is on the screen.
    drawing: Any = None
    # The operator working in it, and when it last did (time.monotonic).
    holder: str | None = None
    # An agent opened it, or a tab an agent had did: it is not the person's, also once it is released.
    by_agent: bool = False
    used_at: float = 0.0
    # Why the tab is a person's for now; None while agents may use it.
    held: str | None = None
    # The URL a person gave the tab back on: a solved captcha widget still on that page asks nobody again.
    cleared_url: str | None = None


_CURRENT: ContextVar[Tab | None] = ContextVar("current_tab", default=None)


def current_tab() -> Tab | None:
    return _CURRENT.get()


def current_tab_id() -> str | None:
    tab = _CURRENT.get()
    return None if tab is None else tab.id


@contextmanager
def on_tab(tab: Tab | None) -> Iterator[None]:
    """Run as a call on ``tab``; None runs on the session itself."""
    token = _CURRENT.set(tab)
    try:
        yield
    finally:
        _CURRENT.reset(token)


def bind_for_this_task(tab: Tab) -> None:
    """Bind the rest of the running task to ``tab``: a web request, whose task ends with it."""
    _CURRENT.set(tab)


def refuse_held_tab(action: str | None = None) -> None:
    """Refuse a call whose tab a person took, asked again once the call has the tab's lock."""
    tab = _CURRENT.get()
    if tab is not None and tab.held is not None:
        raise BrowserActionError(
            f"A person is working in {tab.id} ({tab.held}). Use another tab, or wait until they give it back.",
            code="tab_held",
            action=action,
            status_code=409,
            retryable=True,
            details={"tab_id": tab.id},
        )


def install_per_tab_fields(session_class: type) -> None:
    """Make PER_TAB_FIELDS of the session dataclass read and write the bound tab's value, when there is one."""

    def bound(name: str) -> property:
        stored = f"_{name}"

        def read(self: Any) -> Any:
            tab = _CURRENT.get()
            return self.__dict__[stored] if tab is None else getattr(tab, name)

        def write(self: Any, value: Any) -> None:
            tab = _CURRENT.get()
            if tab is None:
                self.__dict__[stored] = value
            elif name != "page":  # a call never moves to another tab than the one it named
                setattr(tab, name, value)

        return property(read, write)

    for name in PER_TAB_FIELDS:
        setattr(session_class, name, bound(name))
