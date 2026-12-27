"""SHARED_SESSION on a real Chromium: the whole controller, three agents at once, and a person at the same browser."""

from __future__ import annotations

import asyncio
import contextlib
import json
import subprocess
import tempfile
import threading
import urllib.request
from collections.abc import AsyncIterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.action_errors import BrowserActionError
from app.app_factory import build_controller_services, create_controller_app
from app.browser.services.shared_session import WATCH_SECONDS
from app.config import Settings
from app.main import handle_browser_action_error, handle_key_not_found
from app.middleware.http import install_controller_http_middleware
from app.routes.auth_profiles import create_auth_profiles_router
from app.routes.mcp import create_mcp_router
from app.routes.sessions import TakeoverRefusalWindows, create_sessions_router
from tests._chromium import chromium_executable, requires_chromium
from tests.test_browser_manager_create_session import _settings

pytestmark = [requires_chromium, pytest.mark.asyncio]

AGENTS = ("alice", "bob", "carol")
TAKEOVER = "takeover-" + "t" * 40
FORM = """<title>{name}</title><input id="box" autofocus><button id="go" onclick="n.textContent=+n.textContent+1">Go</button>
<p id="n">0</p><script>addEventListener('load', () => console.log('hello from {name}'))</script>
<a id="pop" href="/popup" target="_blank">open</a>"""
CAPTCHA = "<title>Just a moment...</title><p style='height:3000px'>Checking your browser.</p>"


class _Site(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        name = self.path.strip("/") or "home"
        body = (CAPTCHA if name == "captcha" else FORM.format(name=name)).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Set-Cookie", "login=yes; Path=/; Max-Age=9999")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: Any) -> None:
        pass


class Stack:
    def __init__(self, client: httpx.AsyncClient, services: Any, site: str, cdp: str) -> None:
        self.client, self.manager, self.site, self.cdp = client, services.manager, site, cdp

    async def raw(self, agent: str, tool: str, **arguments: Any) -> dict[str, Any]:
        answer = await self.client.post(
            "/mcp/tools/call",
            json={"name": f"browser.{tool}", "arguments": arguments},
            headers={"Authorization": f"Bearer {agent[0] * 40}"},
        )
        assert answer.status_code == 200, answer.text
        return answer.json()

    async def call(self, agent: str, tool: str, **arguments: Any) -> dict[str, Any]:
        answer = await self.raw(agent, tool, **arguments)
        assert not answer["isError"], answer
        return answer["structuredContent"]

    async def refused(self, agent: str, tool: str, **arguments: Any) -> dict[str, Any]:
        answer = await self.raw(agent, tool, **arguments)
        assert answer["isError"], answer
        return answer["structuredContent"]

    async def act(self, agent: str, tab: str, action: str, **fields: Any) -> dict[str, Any]:
        session_id = self.manager.shared.session_id
        decision = {"action": action, "reason": "test", "risk_category": "read", **fields}
        return await self.raw(agent, "execute_action", session_id=session_id, tab_id=tab, action=decision)

    async def rest(self, agent: str, method: str, path: str, **options: Any) -> httpx.Response:
        headers = {"Authorization": f"Bearer {agent[0] * 40}", **options.pop("headers", {})}
        path = f"/sessions/{self.manager.shared.session_id}{path}"
        return await self.client.request(method, path, headers=headers, **options)

    async def open(self, agent: str, page: str) -> str:
        return (await self.call(agent, "open_tab", url=f"{self.site}/{page}"))["tab_id"]

    def page(self, tab_id: str) -> Any:
        return self.manager.shared._by_id[tab_id].page

    def browser_tabs(self) -> list[dict[str, Any]]:
        """The tabs as the browser itself lists them, over no connection of ours."""
        with urllib.request.urlopen(f"{self.cdp}/json", timeout=5) as answer:  # noqa: S310 - our own Chromium
            return [target for target in json.load(answer) if target["type"] == "page"]


@contextlib.contextmanager
def _chromium(profile: str, port: int = 0):
    process = subprocess.Popen(  # noqa: S603 - the test's own browser
        [
            str(chromium_executable()),
            "--headless=new",
            "--no-sandbox",
            "--no-first-run",
            "--disable-background-timer-throttling",
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding",
            f"--remote-debugging-port={port}",
            f"--user-data-dir={profile}",
            "about:blank",
        ],
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        for line in process.stderr:
            if "DevTools listening on" in line:
                port = int(line.split("127.0.0.1:")[1].split("/")[0])
                break
        threading.Thread(target=process.stderr.read, daemon=True).start()
        yield SimpleNamespace(process=process, port=port, url=f"http://127.0.0.1:{port}")
    finally:
        process.terminate()
        process.wait(timeout=20)


def _shared_settings(root: Path, cdp: str, **extra: Any) -> Settings:
    base = _settings(root)
    return Settings(
        **{
            **{field.alias: getattr(base, name) for name, field in Settings.model_fields.items()
               if name in base.model_fields_set and field.alias},
            "SHARED_SESSION": True,
            "CDP_CONNECT_URL": cdp,
            "API_BEARER_TOKENS": ",".join(f"{agent}:{agent[0] * 40}" for agent in AGENTS),
            "TAKEOVER_TOKEN": TAKEOVER,
            "NETWORK_INSPECTOR_ENABLED": True,
            "ALLOWED_HOSTS": "*",
            "OCR_ENABLED": False,
            "MCP_TOOL_PROFILE": "full",
            **extra,
        }
    )


@contextlib.asynccontextmanager
async def _controller(root: Path, cdp: str, site: str, **extra: Any) -> AsyncIterator[Stack]:
    settings = _shared_settings(root, cdp, **extra)
    services = build_controller_services(settings, version="test")
    app = create_controller_app(services=services, version="test", lifespan=None)
    app.include_router(create_mcp_router(mcp_transport=services.mcp_transport, tool_gateway=services.tool_gateway))
    app.include_router(create_sessions_router(manager=services.manager, refusal_windows=TakeoverRefusalWindows()))
    app.include_router(create_auth_profiles_router(manager=services.manager, settings=settings))
    app.add_exception_handler(KeyError, handle_key_not_found)
    app.add_exception_handler(BrowserActionError, handle_browser_action_error)
    install_controller_http_middleware(app, settings=settings, rate_limiter=None, metrics=SimpleNamespace(enabled=False))
    await services.manager.startup()
    try:
        await services.manager.shared.ensure()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1", timeout=60) as client:
            yield Stack(client, services, site, cdp)
    finally:
        await services.manager.shutdown()


@pytest.fixture
def site():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


@pytest.fixture
def profile():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
        yield directory


async def test_three_agents_and_a_person_work_at_once(tmp_path: Path, site: str, profile: str) -> None:
    with _chromium(profile) as chromium:
        async with _controller(tmp_path, chromium.url, site) as stack:
            session = await stack.manager.shared.ensure()
            front = session.context.pages[0]
            await front.goto(f"{site}/person")
            hand = await front.context.new_cdp_session(front)
            tabs = await asyncio.gather(*(stack.open(agent, agent) for agent in AGENTS))
            assert len(set(tabs)) == 3

            texts = {agent: f"{agent} writes a sentence of its own" for agent in AGENTS}

            async def agent_works(agent: str, tab: str) -> None:
                assert not (await stack.act(agent, tab, "type", selector="#box", text=texts[agent]))["isError"]
                for _ in range(3):
                    assert not (await stack.act(agent, tab, "click", selector="#go"))["isError"]

            async def person_types() -> None:
                for character in "the person types too" * 3:
                    await hand.send("Input.insertText", {"text": character})
                    await asyncio.sleep(0.03)

            await asyncio.gather(person_types(), *(agent_works(a, t) for a, t in zip(AGENTS, tabs)))

            assert await front.locator("#box").input_value() == "the person types too" * 3
            assert await front.evaluate("document.visibilityState") == "visible"
            for agent, tab in zip(AGENTS, tabs):
                page = stack.page(tab)
                assert await page.locator("#box").input_value() == texts[agent]
                assert await page.locator("#n").text_content() == "3"
                # One profile: every tab has the same login.
                assert "login=yes" in await page.evaluate("document.cookie")
                # What a tab logs and loads is shown to its own agent only.
                console = await stack.call(agent, "get_console", session_id=session.id, tab_id=tab)
                assert [f"hello from {agent}"] == [entry["text"] for entry in console["items"]]
                log = await stack.call(agent, "get_network_log", session_id=session.id, tab_id=tab)
                assert {entry["url"].rsplit("/", 1)[1] for entry in log["entries"]} - {"favicon.ico"} == {agent}

        # The controller is gone, and nobody's tab with it.
        assert {tab["title"] for tab in stack.browser_tabs()} == {"person", *AGENTS}


async def test_a_tab_is_its_agents_until_released(tmp_path: Path, site: str, profile: str) -> None:
    with _chromium(profile) as chromium:
        async with _controller(tmp_path, chromium.url, site) as stack:
            session_id = stack.manager.shared.session_id
            tab = await stack.open("alice", "alice")

            answer = await stack.refused("bob", "observe", session_id=session_id)
            assert answer["code"] == "tab_required" and tab in {entry["tab_id"] for entry in answer["tabs"]}
            answer = await stack.refused("bob", "observe", session_id=session_id, tab_id=tab)
            assert (answer["code"], answer["in_use_by"]) == ("tab_in_use", "alice")
            assert (await stack.act("bob", tab, "click", selector="#go"))["structuredContent"]["code"] == "tab_in_use"
            # A web request is held to the same rules.
            assert (await stack.rest("bob", "GET", "/observe")).json()["code"] == "tab_required"
            answer = await stack.rest("bob", "GET", "/observe", headers={"X-Tab-Id": tab})
            assert (answer.status_code, answer.json()["code"]) == (409, "tab_in_use")
            answer = await stack.rest("alice", "GET", "/observe", headers={"X-Tab-Id": tab})
            assert answer.json()["title"] == "alice"
            click = {"json": {"selector": "#go"}, "headers": {"X-Tab-Id": tab}}
            assert (await stack.rest("alice", "POST", "/actions/click", **click)).status_code == 200
            assert await stack.page(tab).locator("#n").text_content() == "1"
            for method, path in (("DELETE", ""), ("POST", "/fork"), ("GET", "/auth-state")):
                assert (await stack.rest("alice", method, path)).json()["code"] == "not_in_shared_session"

            listed = {entry["tab_id"]: entry for entry in (await stack.rest("bob", "GET", "/tabs")).json()}
            assert listed[tab]["in_use_by"] == "alice" and listed[tab]["held"] is None

            await stack.call("alice", "release_tab", session_id=session_id, tab_id=tab)
            assert (await stack.call("bob", "observe", session_id=session_id, tab_id=tab))["title"] == "alice"
            assert (await stack.refused("alice", "close_tab", session_id=session_id, tab_id=tab))["code"] == "tab_in_use"
            await stack.call("bob", "close_tab", session_id=session_id, tab_id=tab)
            assert (await stack.refused("bob", "observe", session_id=session_id, tab_id=tab))["code"] == "unknown_tab"

            unknown = await stack.raw("alice", "close_session", session_id=session_id)
            assert unknown["isError"] and session_id in stack.manager.sessions


async def test_a_person_takes_one_tab_and_the_others_go_on(tmp_path: Path, site: str, profile: str) -> None:
    with _chromium(profile) as chromium:
        async with _controller(tmp_path, chromium.url, site) as stack:
            session_id = stack.manager.shared.session_id
            alices, bobs = await asyncio.gather(stack.open("alice", "alice"), stack.open("bob", "bob"))
            person = {"headers": {"X-Takeover-Token": TAKEOVER}}

            assert (await stack.rest("alice", "POST", f"/tabs/{alices}/take")).status_code == 403
            answer = await stack.rest("alice", "POST", f"/tabs/{alices}/take", **person)
            assert answer.json()["running_action_ended"] is True
            assert await stack.page(alices).evaluate("document.visibilityState") == "visible"
            assert (await stack.act("alice", alices, "click", selector="#go"))["structuredContent"]["code"] == "tab_held"
            assert not (await stack.act("bob", bobs, "click", selector="#go"))["isError"]
            assert (await stack.rest("alice", "POST", f"/tabs/{alices}/give-back")).status_code == 403
            assert (await stack.rest("alice", "POST", f"/tabs/{alices}/give-back", **person)).status_code == 200
            assert not (await stack.act("alice", alices, "click", selector="#go"))["isError"]

            # An agent that asks for a person, and one that meets a captcha, each hold their own tab only.
            await stack.call("alice", "request_human_takeover", session_id=session_id, tab_id=alices, reason="log in")
            assert not (await stack.act("bob", bobs, "click", selector="#go"))["isError"]
            answer = await stack.act("bob", bobs, "navigate", url=f"{site}/captcha")
            assert answer["structuredContent"]["code"] == "captcha_detected"
            held = {entry["tab_id"]: entry["held"] for entry in (await stack.rest("bob", "GET", "/tabs")).json()}
            assert held[alices] == "log in" and "challenge" in held[bobs].lower()
            # Nothing on the page says that the person solved it, and asks nobody a second time.
            await stack.rest("bob", "POST", f"/tabs/{bobs}/give-back", **person)
            answer = await stack.act("bob", bobs, "scroll", delta_y=10)
            assert not answer["isError"], answer

            audit = await stack.manager.list_audit_events(session_id=session_id, limit=100)
            events = [event for event in audit if event.get("event_type") == "tab_taken"]
            assert [event["details"]["tab_id"] for event in events] == [alices]


async def test_a_popup_is_its_openers(tmp_path: Path, site: str, profile: str) -> None:
    with _chromium(profile) as chromium:
        async with _controller(tmp_path, chromium.url, site) as stack:
            tab = await stack.open("alice", "alice")
            assert not (await stack.act("alice", tab, "click", selector="#pop"))["isError"]
            for _ in range(50):
                listed = (await stack.rest("bob", "GET", "/tabs")).json()
                popup = next((entry for entry in listed if entry["url"].endswith("/popup")), None)
                if popup is not None:
                    break
                await asyncio.sleep(0.1)
            assert popup is not None and popup["in_use_by"] == "alice"


def _person_opens(stack: Stack, url: str) -> str:
    """A tab the person opens, over no connection of ours: the id the browser gives it."""
    request = urllib.request.Request(f"{stack.cdp}/json/new?{url}", method="PUT")
    with urllib.request.urlopen(request, timeout=5) as answer:  # noqa: S310 - our own Chromium
        return json.load(answer)["id"]


async def _persons_page(stack: Stack, ending: str) -> Any:
    session = await stack.manager.shared.ensure()
    for _ in range(50):
        page = next((page for page in session.context.pages if page.url.endswith(ending)), None)
        if page is not None:
            return page
        await asyncio.sleep(0.1)
    raise AssertionError(f"no tab on {ending}")


async def test_the_persons_own_tabs_are_left_alone(tmp_path: Path, site: str, profile: str) -> None:
    with _chromium(profile) as chromium:
        async with _controller(tmp_path, chromium.url, site) as stack:
            # A tab the person opens has no opener to judge it, and a window it opens is the person's too.
            _person_opens(stack, f"{site}/person")
            person = await _persons_page(stack, "/person")
            await person.click("#pop")
            popup = await _persons_page(stack, "/popup")
            # One of the browser's own pages is on no list of hosts.
            _person_opens(stack, "chrome://version")
            own = await _persons_page(stack, "chrome://version/")
            await asyncio.sleep(1.5)
            assert popup.url.endswith("/popup") and own.url == "chrome://version/"
            assert {tab["url"] for tab in stack.browser_tabs()} >= {f"{site}/popup", "chrome://version/"}

            # Nor do they stop an agent's tab from loading, a blank or data: document of the person's included.
            _person_opens(stack, "data:text/html,<title>note</title>")
            await _persons_page(stack, "<title>note</title>")
            tab = await stack.open("alice", "alice")
            seen = await stack.call("alice", "observe", session_id=stack.manager.shared.session_id, tab_id=tab)
            assert seen["title"] == "alice", seen

            # An agent that takes a tab of the person's has it judged like its own: a browser page is not read.
            listed = (await stack.rest("alice", "GET", "/tabs")).json()
            taken = next(entry["tab_id"] for entry in listed if entry["url"].startswith("chrome://version"))
            await stack.refused("alice", "observe", session_id=stack.manager.shared.session_id, tab_id=taken)


async def test_an_approval_runs_only_in_the_tab_it_was_given_for(tmp_path: Path, site: str, profile: str) -> None:
    with _chromium(profile) as chromium:
        async with _controller(tmp_path, chromium.url, site) as stack:
            session_id = stack.manager.shared.session_id
            first, second = await stack.open("alice", "one"), await stack.open("alice", "two")
            script = {"session_id": session_id, "expression": "document.title = 'done'"}
            asked = await stack.raw("alice", "eval_js", tab_id=first, **script)
            approval = asked["structuredContent"]["approval"]
            assert approval["tab_id"] == first
            await stack.manager.approve(approval["id"], comment=None)

            answer = await stack.raw("alice", "eval_js", tab_id=second, approval_id=approval["id"], **script)
            assert answer["isError"] and await stack.page(second).title() == "two"
            await stack.call("alice", "eval_js", tab_id=first, approval_id=approval["id"], **script)
            assert await stack.page(first).title() == "done"


async def test_the_session_comes_back_with_its_browser(tmp_path: Path, site: str, profile: str) -> None:
    with _chromium(profile) as chromium:
        async with _controller(tmp_path, chromium.url, site) as stack:
            before = stack.manager.shared.session_id
            chromium.process.terminate()
            chromium.process.wait(timeout=20)
            await asyncio.sleep(WATCH_SECONDS)
            with _chromium(profile, chromium.port):
                for _ in range(100):
                    if stack.manager.shared._live() is not None and stack.manager.shared.session_id != before:
                        break
                    await asyncio.sleep(0.2)
                tab = await stack.open("alice", "alice")
                page = stack.page(tab)
                assert "login=yes" in await page.evaluate("document.cookie")


async def test_a_tab_keeps_its_id_when_the_controller_restarts(tmp_path: Path, site: str, profile: str) -> None:
    with _chromium(profile) as chromium:
        async with _controller(tmp_path / "a", chromium.url, site) as stack:
            tab = await stack.open("alice", "alice")
        async with _controller(tmp_path / "b", chromium.url, site) as stack:
            answer = await stack.call("bob", "observe", session_id=stack.manager.shared.session_id, tab_id=tab)
            assert answer["title"] == "alice"
