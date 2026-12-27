"""SHARED_SESSION without a browser: its settings, who has which tab, what a person holds, and the tools it serves."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

from pydantic import ValidationError

from app.action_errors import BrowserActionError
from app.audit import reset_current_operator, set_current_operator
from app.browser.services.shared_session import (
    PERSON_ROUTES,
    SESSION_ROUTES,
    SESSION_TOOLS,
    UNNAMED,
    WITHHELD_ROUTES,
    WITHHELD_TOOLS,
    SharedSessionService,
)
from app.browser_manager import BrowserManager, BrowserSession
from app.config import Settings
from app.mcp_instructions import SERVER_INSTRUCTIONS, server_instructions
from app.mcp_transport import McpHttpTransport
from app.session_ownership import as_system
from app.tab_scope import Tab, current_tab_id, on_tab
from app.tool_gateway import McpToolGateway
from tests.test_browser_manager_create_session import _settings

SHARED = {"SHARED_SESSION": True, "CDP_CONNECT_URL": "http://127.0.0.1:9222"}


class Page:
    def __init__(self, target: str, url: str = "https://example.com/") -> None:
        self.target, self.url, self.closed = target, url, False
        self.bring_to_front = AsyncMock()
        self.context = SimpleNamespace(new_cdp_session=AsyncMock())

    def is_closed(self) -> bool:
        return self.closed


class as_agent:
    """Run as an operator a named credential proved."""

    def __init__(self, name: str) -> None:
        self.name = name

    def __enter__(self) -> None:
        self.token = set_current_operator(self.name, source="token")

    def __exit__(self, *_: Any) -> None:
        reset_current_operator(self.token)


class SharedCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.pages = [Page("AAAAAAAAAAAAAAAA"), Page("BBBBBBBBBBBBBBBB")]
        self.session = SimpleNamespace(id="shared-1")
        settings = SimpleNamespace(
            shared_session=True,
            shared_session_idle_seconds=300,
            takeover_token="person-token",  # noqa: S106 - a fixture
            api_admin_operator_ids=frozenset({"owner"}),
        )

        async def list_tabs(_session_id: str) -> list[dict[str, Any]]:
            tabs = [{"url": page.url} for page in self.pages]
            await self.shared.describe(tabs, self.pages, self.session)
            return tabs

        self.manager = SimpleNamespace(
            settings=settings,
            tabs=SimpleNamespace(pages=lambda _session: list(self.pages)),
            request_gates=SimpleNamespace(target_id_of=AsyncMock(side_effect=lambda page: page.target)),
            get_session=AsyncMock(return_value=self.session),
            list_tabs=list_tabs,
            audit=SimpleNamespace(append=AsyncMock()),
        )
        self.shared = SharedSessionService(self.manager)
        self.a, self.b = "tab-aaaaaaaaaaaa", "tab-bbbbbbbbbbbb"

    async def use(self, agent: str, tab_id: Any) -> Tab:
        with as_agent(agent):
            async with self.shared.use("shared-1", tab_id, "click") as tab:
                self.assertEqual(current_tab_id(), tab.id)
                return tab

    async def refused(self, agent: str, tab_id: Any) -> BrowserActionError:
        with self.assertRaises(BrowserActionError) as caught:
            await self.use(agent, tab_id)
        return caught.exception


class ClaimTests(SharedCase):
    async def test_a_tab_is_the_agents_that_used_it_until_it_is_released(self) -> None:
        await self.use("alice", self.a)
        await self.use("alice", self.a)
        error = await self.refused("bob", self.a)
        self.assertEqual((error.code, error.details["in_use_by"], error.status_code), ("tab_in_use", "alice", 409))
        await self.use("bob", self.b)
        with as_agent("alice"):
            async with self.shared.use("shared-1", self.a):
                await self.shared.release_tab("shared-1")
        await self.use("bob", self.a)

    async def test_an_idle_tab_is_free_and_one_that_is_working_is_not(self) -> None:
        tab = await self.use("alice", self.a)
        tab.used_at -= 301
        async with tab.lock:
            self.assertEqual((await self.refused("bob", self.a)).code, "tab_in_use")
        await self.use("bob", self.a)
        self.assertEqual(tab.holder, "bob")

    async def test_a_call_without_a_known_tab_is_told_the_tabs(self) -> None:
        await self.use("alice", self.a)
        for tab_id, code in ((None, "tab_required"), ("tab-0", "unknown_tab"), (0, "unknown_tab")):
            error = await self.refused("bob", tab_id)
            self.assertEqual(error.code, code)
            self.assertEqual(
                [(tab["tab_id"], tab["in_use_by"], tab["held"]) for tab in error.details["tabs"]],
                [(self.a, "alice", None), (self.b, None, None)],
            )

    async def test_an_agents_tab_is_kept_drawn_behind_the_others(self) -> None:
        await self.use("alice", self.a)
        await self.use("alice", self.a)
        open_session = self.pages[0].context.new_cdp_session
        open_session.assert_awaited_once()
        self.assertEqual(open_session.return_value.send.await_args.args[0], "Page.startScreencast")
        self.pages[1].context.new_cdp_session.assert_not_awaited()

    async def test_callers_nothing_names_are_one_holder(self) -> None:
        async with self.shared.use("shared-1", self.a) as tab:
            self.assertEqual(tab.holder, UNNAMED)
        self.assertEqual((await self.refused("alice", self.a)).details["in_use_by"], UNNAMED)

    async def test_an_approved_action_runs_for_the_agent_that_asked_and_not_in_anothers_tab(self) -> None:
        await self.use("alice", self.a)
        approval = SimpleNamespace(session_id="shared-1", tab_id=self.a, owner="alice")
        with as_agent("owner"):  # whoever starts it, the tab stays the agent's
            async with self.shared.for_approval(approval):
                self.assertEqual(current_tab_id(), self.a)
            self.assertEqual(self.shared.tab_of(self.pages[0]).holder, "alice")
            approval.owner = "bob"
            with self.assertRaises(BrowserActionError) as caught:
                async with self.shared.for_approval(approval):
                    self.fail("ran in another agent's tab")
        self.assertEqual(caught.exception.code, "tab_in_use")

    async def test_a_popup_is_its_openers(self) -> None:
        await self.use("alice", self.a)
        popup = Page("CCCCCCCCCCCCCCCC")
        self.pages.append(popup)
        self.shared.popup_opened(self.pages[0], popup)
        self.assertEqual((await self.refused("bob", "tab-cccccccccccc")).code, "tab_in_use")

    async def test_a_tab_seen_through_a_new_connection_keeps_its_holder_and_its_hold(self) -> None:
        tab = await self.use("alice", self.a)
        tab.held = "log in"
        self.pages[0] = Page("AAAAAAAAAAAAAAAA")
        error = await self.refused("bob", self.a)
        self.assertEqual(error.code, "tab_held")
        self.assertIsNot(self.shared.tab_of(self.pages[0]), tab)
        self.assertEqual(self.shared.tab_of(self.pages[0]).holder, "alice")


class PersonTests(SharedCase):
    async def guard(self, method: str, route: str, **sent: Any) -> None:
        fields = {"session_id": "shared-1", "tab_id": None, "takeover_token": None, **sent}
        await self.shared.guard_request(method=method, route=route, **fields)

    async def test_a_held_tab_waits_for_the_person_and_the_other_goes_on(self) -> None:
        await self.use("alice", self.a)
        with as_agent("alice"):
            async with self.shared.use("shared-1", self.a):
                await self.shared.hold("solve the captcha")
        self.assertEqual((await self.refused("alice", self.a)).code, "tab_held")
        await self.use("alice", self.b)
        tab = self.shared.tab_of(self.pages[0])
        tab.used_at -= 999  # a person may take longer than the idle time: the tab stays its agent's
        await self.shared.person_gives_back("shared-1", self.a)
        self.assertEqual((await self.refused("bob", self.a)).details["in_use_by"], "alice")
        await self.use("alice", self.a)

    async def test_taking_a_tab_waits_for_the_action_in_it_and_refuses_the_one_behind(self) -> None:
        tab = await self.use("alice", self.a)
        await tab.lock.acquire()
        taking = asyncio.create_task(self.shared.person_takes("shared-1", self.a))
        await asyncio.sleep(0)
        await asyncio.sleep(0.01)
        self.assertFalse(taking.done())
        self.assertEqual((await self.refused("alice", self.a)).code, "tab_held")
        tab.lock.release()
        self.assertTrue((await taking)["running_action_ended"])
        self.pages[0].bring_to_front.assert_awaited_once()

    async def test_a_captcha_is_not_asked_about_again_on_the_page_it_was_solved_on(self) -> None:
        tab = await self.use("alice", self.a)
        with on_tab(tab):
            self.assertFalse(self.shared.challenge_was_solved())
            await self.shared.hold("captcha")
            await self.shared.person_gives_back("shared-1", self.a)
            self.assertTrue(self.shared.challenge_was_solved())
            tab.page.url = "https://example.com/next"
            self.assertFalse(self.shared.challenge_was_solved())
        self.assertFalse(self.shared.challenge_was_solved())

    async def test_only_the_person_takes_or_gives_back_a_tab(self) -> None:
        for method, route in PERSON_ROUTES:
            with as_agent("alice"):
                for token in (None, "wrong"):
                    with self.assertRaises(BrowserActionError) as caught:
                        await self.guard(method, route, takeover_token=token)
                    self.assertEqual(caught.exception.status_code, 403)
                await self.guard(method, route, takeover_token="person-token")  # noqa: S106 - a fixture
            with as_agent("owner"):
                await self.guard(method, route)

    async def test_a_web_request_needs_a_tab_unless_its_route_is_about_the_session(self) -> None:
        with as_agent("alice"):
            for method, route in SESSION_ROUTES:
                await self.guard(method, route)
            for method, route in WITHHELD_ROUTES:
                with self.assertRaises(BrowserActionError) as caught:
                    await self.guard(method, route, tab_id=self.a)
                self.assertEqual(caught.exception.code, "not_in_shared_session")
            with self.assertRaises(BrowserActionError) as caught:
                await self.guard("POST", "/sessions/{session_id}/a-route-added-later")
            self.assertEqual(caught.exception.code, "tab_required")
            await self.guard("GET", "/audit/events", session_id=None)

    async def test_the_session_is_closed_by_the_controller_only(self) -> None:
        with as_agent("alice"), self.assertRaises(PermissionError):
            self.shared.refuse_close()
        with as_system():
            self.shared.refuse_close()


class PerTabFieldTests(unittest.TestCase):
    def test_a_sessions_fields_are_the_bound_tabs(self) -> None:
        first, second = object(), object()
        session = BrowserSession(
            id="s", name="s", created_at=Mock(), context=Mock(), page=first, artifact_dir=Path("a"),
            auth_dir=Path("a"), upload_dir=Path("a"), takeover_url="", trace_path=Path("a"),
        )  # fmt: skip
        session.page_errors.append("the session's")
        lock = session.lock
        with on_tab(Tab(second)):
            self.assertIs(session.page, second)
            self.assertIsNot(session.lock, lock)
            self.assertEqual(session.page_errors, [])
            session.mouse_position = (1.0, 2.0)
            session.page = first
            self.assertIs(session.page, second)
        self.assertIs(session.page, first)
        self.assertIs(session.lock, lock)
        self.assertIsNone(session.mouse_position)
        session.page = second
        self.assertIs(session.page, second)


class SettingsTests(unittest.TestCase):
    def test_it_is_off_unless_asked_for(self) -> None:
        self.assertFalse(Settings().shared_session)
        self.assertTrue(Settings().human_like_input)

    def test_it_turns_the_human_like_pointer_off(self) -> None:
        self.assertFalse(Settings(**SHARED).human_like_input)

    def test_what_it_cannot_run_with_stops_startup(self) -> None:
        for extra in (
            {"CDP_CONNECT_URL": None},
            {"SESSION_ISOLATION_MODE": "docker_ephemeral"},
            {"ENABLE_TRACING": True},
            {"HUMAN_LIKE_INPUT": True},
            {"AGENT_IDENTITY": "agent"},
        ):
            with self.subTest(extra=extra), self.assertRaises(ValidationError):
                Settings(**{**SHARED, **extra})


class PersonsTabTests(SharedCase):
    async def test_a_tab_no_agent_has_or_opened_is_the_persons(self) -> None:
        first, second = self.pages
        self.assertTrue(self.shared.persons(first))
        tab = await self.use("alice", self.a)
        self.assertFalse(self.shared.persons(first))
        self.assertTrue(self.shared.persons(second))
        # An agent that took the person's tab and released it leaves it the person's.
        tab.holder = None
        self.assertTrue(self.shared.persons(first))

    async def test_a_tab_an_agent_opened_is_never_the_persons(self) -> None:
        first, second = self.pages
        self.shared.tab_of(first).by_agent = True
        self.assertFalse(self.shared.persons(first))
        # Nor is a window it opens, and a window the person's tab opens is the person's.
        popup, persons_popup = Page("CCCCCCCCCCCCCCCC"), Page("DDDDDDDDDDDDDDDD")
        self.shared.popup_opened(first, popup)
        self.shared.popup_opened(second, persons_popup)
        self.assertFalse(self.shared.persons(popup))
        self.assertTrue(self.shared.persons(persons_popup))

    def test_no_page_is_the_persons_when_it_is_off(self) -> None:
        self.manager.settings.shared_session = False
        self.assertFalse(self.shared.persons(self.pages[0]))


class ToolTests(unittest.IsolatedAsyncioTestCase):
    def gateway(self, *, shared: bool, **selection: Any) -> McpToolGateway:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        settings = _settings(Path(directory.name))
        settings.shared_session = shared
        manager = BrowserManager(settings)
        return McpToolGateway(manager=manager, orchestrator=Mock(), job_queue=Mock(), **selection)

    def test_every_page_tool_takes_a_required_tab_id(self) -> None:
        tools = {tool["name"]: tool for tool in self.gateway(shared=True, tool_profile="full").list_tools()}
        self.assertFalse(WITHHELD_TOOLS & set(tools))
        with_session = {name for name, tool in tools.items() if "session_id" in tool["inputSchema"]["properties"]}
        with_tab = {name for name, tool in tools.items() if "tab_id" in tool["inputSchema"].get("required", [])}
        self.assertLessEqual({"browser.observe", "browser.release_tab", "browser.request_human_takeover"}, with_tab)
        self.assertFalse(with_tab & SESSION_TOOLS)
        # What names a session, and neither takes a tab nor is about the session, only reads the controller's records.
        self.assertEqual(
            with_session - with_tab - SESSION_TOOLS,
            {"browser.get_remote_access", "browser.list_agent_jobs", "browser.list_approvals"},
        )

    def test_the_smallest_selection_can_open_a_tab(self) -> None:
        names = {tool["name"] for tool in self.gateway(shared=True, tool_profile="lean").list_tools()}
        self.assertLessEqual({"browser.open_tab", "browser.list_tabs", "browser.release_tab"}, names)

    def test_nothing_changes_when_it_is_off(self) -> None:
        tools = {tool["name"]: tool for tool in self.gateway(shared=False, tool_profile="full").list_tools()}
        self.assertNotIn("browser.open_tab", tools)
        self.assertLessEqual({"browser.close_session", "browser.fork_session"}, set(tools))
        self.assertNotIn("tab_id", str(tools))

    def test_agents_are_told_to_open_their_own_tab(self) -> None:
        self.assertNotIn("open_tab", SERVER_INSTRUCTIONS)
        self.assertIn("browser.open_tab returns its tab_id", server_instructions({"browser.open_tab"}))


class ResourceTests(unittest.IsolatedAsyncioTestCase):
    def transport(self, *, shared: bool) -> McpHttpTransport:
        manager = SimpleNamespace(
            settings=SimpleNamespace(shared_session=shared),
            sessions={"shared-1": SimpleNamespace(owner=None)},
            capture_screenshot=AsyncMock(side_effect=AssertionError("read a tab nobody named")),
            get_session=AsyncMock(side_effect=AssertionError("read a tab nobody named")),
        )
        return McpHttpTransport(
            tool_gateway=SimpleNamespace(list_tools=lambda: []), server_name="t", server_version="0", manager=manager
        )

    async def test_a_resource_reads_no_tab_of_the_shared_session(self) -> None:
        transport = self.transport(shared=True)
        self.assertEqual({r["uri"] for r in await transport._list_resources()}, {"browser://sessions"})
        for resource in ("screenshot", "dom", "console", "network"):
            self.assertIsNone(await transport._read_resource(f"browser://shared-1/{resource}"))

    async def test_resources_are_listed_as_before_when_it_is_off(self) -> None:
        listed = {r["uri"] for r in await self.transport(shared=False)._list_resources()}
        self.assertIn("browser://shared-1/screenshot", listed)


class ApprovalTabTests(unittest.IsolatedAsyncioTestCase):
    async def test_an_approval_is_for_the_tab_it_was_asked_for_in(self) -> None:
        from app.approvals import ApprovalRequiredError
        from app.models import BrowserActionDecision

        with tempfile.TemporaryDirectory() as directory:
            manager = BrowserManager(_settings(Path(directory)))
            await manager.approvals.startup()
            action = BrowserActionDecision(action="click", selector="#pay", reason="pay", risk_category="payment")
            asked = {"session_id": "s", "kind": "payment", "action": action, "observation": None}
            first, second = Tab(Mock(), id="tab-1"), Tab(Mock(), id="tab-2")

            async def ask(tab: Tab) -> Any:
                with on_tab(tab):
                    return await manager.approvals.create_or_reuse_pending(reason="pay", **asked)

            one, again, two = await ask(first), await ask(first), await ask(second)
            self.assertEqual((one.id, one.tab_id), (again.id, "tab-1"))
            self.assertNotEqual(one.id, two.id)
            await manager.approvals.approve(one.id)
            required = {"approval_id": one.id, "session_id": "s", "kind": "payment", "action": action}
            for elsewhere in (second, None):
                with on_tab(elsewhere), self.assertRaises((PermissionError, ApprovalRequiredError)):
                    await manager.approvals.require_approved(**required)
            with on_tab(first):
                self.assertEqual((await manager.approvals.require_approved(**required)).id, one.id)


if __name__ == "__main__":
    unittest.main()
