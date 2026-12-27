"""SHARED_SESSION: one permanent session on the browser of one business, which many agents and a person use at once.

The browser is a normal Chromium with its own profile, started outside the controller (CDP_CONNECT_URL). The session is
that profile, so every tab has the same logins. An agent names the tab it works in (tab_id) on each call, and has that
tab to itself until it releases it or leaves it idle. A person can take one tab at any time, and the others go on.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import time
import weakref
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any

from playwright.async_api import Error as PlaywrightError

from ...action_errors import BrowserActionError, SessionNotFoundError
from ...audit import get_current_operator
from ...session_ownership import SYSTEM_SOURCE, as_system, verified_operator
from ...tab_scope import Tab, bind_for_this_task, current_tab, on_tab, refuse_held_tab
from ...utils import error_text_for_log

if TYPE_CHECKING:
    from ...browser_manager import BrowserSession

logger = logging.getLogger(__name__)

# Every caller no named credential proves is this one holder: they cannot be told apart.
UNNAMED = "an unnamed caller"
WATCH_SECONDS = 2.0
NEW_TAB_SECONDS = 10.0
# How long a person who takes a tab waits for the action already running in it.
HOLD_WAIT_SECONDS = 20.0
CLOSED_REASON = "browser_reconnected"

# What a shared session has no use for, or must not let one agent do to the others' logins.
WITHHELD_TOOLS = frozenset(
    {
        "browser.cdp_attach",
        "browser.close_session",
        "browser.create_cron_job",
        "browser.enable_shadow_browse",
        "browser.fork_session",
        "browser.queue_agent_run",
        "browser.queue_agent_step",
        "browser.resume_agent_job",
        "browser.save_auth_profile",
        "browser.save_auth_state",
        "browser.set_viewport",
        "browser.share_session",
        "browser.stop_trace",
        "browser.trigger_cron_job",
        "harness.start_convergence",
    }
)
# Tools that take a session_id and work on no tab. Any other tool that takes a session_id needs a tab_id, so a tool
# added later is refused without one rather than run in somebody's tab.
SESSION_TOOLS = frozenset(
    {
        "browser.export_witness_bundle",
        "browser.get_session",
        "browser.list_downloads",
        "browser.list_tabs",
        "browser.open_tab",
        "browser.read_download",
        "browser.revoke_session_share",
        "browser.save_memory_profile",
        "browser.verify_witness",
    }
)

_S = "/sessions/{session_id}"
SESSION_ROUTES = frozenset(
    {
        ("GET", _S),
        ("GET", f"{_S}/audit"),
        ("GET", f"{_S}/downloads"),
        ("GET", f"{_S}/events"),
        ("GET", f"{_S}/export-script"),
        ("GET", f"{_S}/replay"),
        ("GET", f"{_S}/tabs"),
        ("GET", f"{_S}/trace"),
        ("GET", f"{_S}/witness"),
        ("GET", f"{_S}/witness/bundle"),
        ("GET", f"{_S}/witness/verify"),
        ("POST", f"{_S}/tabs/open"),
    }
)
# For the person only: an agent that could call them would give itself the tab it was refused.
PERSON_ROUTES = frozenset(
    {
        ("POST", f"{_S}/tabs/{{tab_id}}/take"),
        ("POST", f"{_S}/tabs/{{tab_id}}/give-back"),
    }
)
WITHHELD_ROUTES = frozenset(
    {
        ("DELETE", _S),
        ("GET", f"{_S}/auth-state"),
        ("GET", f"{_S}/cdp/element"),
        ("POST", f"{_S}/cdp/raw"),
        ("POST", f"{_S}/agent/jobs/run"),
        ("POST", f"{_S}/agent/jobs/step"),
        ("POST", f"{_S}/agent/run"),
        ("POST", f"{_S}/agent/step"),
        ("POST", f"{_S}/auth-profiles"),
        ("POST", f"{_S}/fork"),
        ("POST", f"{_S}/shadow-browse"),
        ("POST", f"{_S}/share"),
        ("POST", f"{_S}/storage-state"),
        ("POST", f"{_S}/tabs/activate"),
        ("POST", f"{_S}/tabs/close"),
        ("POST", "/agent/jobs/{job_id}/resume"),
        ("POST", "/crons"),
        ("POST", "/crons/{job_id}/trigger"),
    }
)
PERSON_REQUIRED = (
    "This is for the person at the browser: use a credential API_ADMIN_OPERATORS lists, or send the takeover token in "
    "the X-Takeover-Token header."
)


def shared_mode(manager: Any) -> bool:
    return getattr(getattr(manager, "settings", None), "shared_session", False) is True


def _me() -> str:
    return verified_operator() or UNNAMED


class SharedSessionService:
    def __init__(self, manager: Any) -> None:
        self.manager = manager
        self.session_id: str | None = None
        self._tabs: weakref.WeakKeyDictionary[Any, Tab] = weakref.WeakKeyDictionary()
        self._by_id: dict[str, Tab] = {}
        self._starting = asyncio.Lock()
        self._opening = 0
        self._watcher: asyncio.Task[None] | None = None

    @property
    def enabled(self) -> bool:
        return shared_mode(self.manager)

    # ── The one session ──────────────────────────────────────────────────────

    async def start(self) -> None:
        """Make the session now if the browser is up, and again whenever the browser comes back."""
        self._watcher = asyncio.create_task(self._watch())

    async def stop(self) -> None:
        watcher, self._watcher = self._watcher, None
        if watcher is not None:
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watcher

    async def _watch(self) -> None:
        failing = False
        while True:
            try:
                await self.ensure()
                failing = False
            except Exception as exc:
                if not failing:  # once, not every WATCH_SECONDS while the browser is down
                    logger.warning("the shared session waits for its browser: %s", error_text_for_log(exc))
                failing = True
            await asyncio.sleep(WATCH_SECONDS)

    def _live(self) -> "BrowserSession | None":
        session = self.manager.sessions.get(self.session_id) if self.session_id else None
        if session is None or session.closing or session.browser is None or not session.browser.is_connected():
            return None
        return session

    async def ensure(self) -> "BrowserSession":
        session = self._live()
        if session is not None:
            return session
        async with self._starting:
            session = self._live()
            if session is not None:
                return session
            with as_system():
                if self.session_id in self.manager.sessions:
                    # Its browser went away: the record is closed, the profile and its tabs are not touched.
                    with contextlib.suppress(SessionNotFoundError):
                        await self.manager.close_session(self.session_id, reason=CLOSED_REASON)
                created = await self.manager.session_lifecycle.create(name="shared")
            self.session_id = created["id"]
            logger.info("shared session %s is ready", self.session_id)
            return self.manager.sessions[self.session_id]

    async def create(self, *, start_url: str | None, **unsupported: Any) -> dict[str, Any]:
        """create_session: the one session, and a tab of the caller's own when it names a start_url."""
        given = sorted(name for name, value in unsupported.items() if value)
        if given:
            raise ValueError(f"The shared session is permanent and takes no {', '.join(given)}")
        session = await self.ensure()
        opened = await self.open_tab(session.id, start_url) if start_url else {}
        return {**await self.manager._session_summary(session), **opened}

    def refuse_close(self) -> None:
        if get_current_operator().source != SYSTEM_SOURCE:
            raise PermissionError("The shared session is permanent: release or close your own tab instead")

    # ── Tabs and who has them ────────────────────────────────────────────────

    def tab_of(self, page: Any) -> Tab:
        tab = self._tabs.get(page)
        if tab is None:
            tab = self._tabs[page] = Tab(page)
        return tab

    async def tab_id_of_request(self, request: Any) -> str | None:
        """The tab a request came from, so its log entry is shown to that tab's agent only; None for a worker's."""
        try:
            tab = self.tab_of(request.frame.page)
        except PlaywrightError:
            return None
        if tab.id is None:
            await self._identify(tab)
        return tab.id

    def popup_opened(self, opener: Any, popup: Any) -> None:
        """A window a tab opened is its holder's, or its person's, as the tab is."""
        source, tab = self.tab_of(opener), self.tab_of(popup)
        tab.holder, tab.used_at, tab.held = source.holder, time.monotonic(), source.held
        tab.by_agent = not self.persons(opener)

    def persons(self, page: Any) -> bool:
        """Whether the page is the person's: no agent has it, and none opened it.

        Where the person goes is theirs. The controller does not judge such a page, never sends it to a blank one,
        and does not count it against what the agents' tabs load: a tab the person opens has no opener to clear it,
        and a browser's own pages (chrome://) are on no list. An agent that takes the tab has it judged from then on.
        """
        if not self.enabled:
            return False
        tab = self.tab_of(page)
        return tab.holder is None and not tab.by_agent

    async def tabs(self, session: "BrowserSession") -> list[Tab]:
        """The session's open tabs, each with its id."""
        tabs = [self.tab_of(page) for page in self.manager.tabs.pages(session) if not page.is_closed()]
        await asyncio.gather(*(self._identify(tab) for tab in tabs if tab.id is None))
        named = {tab.id: tab for tab in tabs if tab.id is not None}
        self._by_id = named
        return list(named.values())

    async def _identify(self, tab: Tab) -> None:
        target = await self.manager.request_gates.target_id_of(tab.page)
        if target is None or tab.id is not None:
            return
        tab.id = f"tab-{target[:12].lower()}"
        before = self._by_id.get(tab.id)
        if before is not None and before is not tab:
            # The same tab, seen through a new connection to the browser.
            tab.holder, tab.used_at, tab.held = before.holder, before.used_at, before.held
            tab.cleared_url, tab.by_agent = before.cleared_url, before.by_agent

    def _in_use_by(self, tab: Tab) -> str | None:
        if tab.holder is None:
            return None
        idle = time.monotonic() - tab.used_at
        # A tab a person has stays its agent's, however long the person takes.
        if tab.held is None and not tab.lock.locked() and idle >= self.manager.settings.shared_session_idle_seconds:
            return None
        return tab.holder

    async def describe(self, tabs: list[dict[str, Any]], pages: list[Any], session: "BrowserSession") -> None:
        """Add to a tab list what an agent chooses by. The position of a tab changes, so no index is given."""
        await self.tabs(session)
        for entry, page in zip(tabs, pages):
            tab = self.tab_of(page)
            entry.update(tab_id=tab.id, in_use_by=self._in_use_by(tab), held=tab.held)

    async def find(self, session: "BrowserSession", tab_id: Any, action: str | None = None) -> Tab:
        tab = next((tab for tab in await self.tabs(session) if tab.id == tab_id), None)
        if tab is not None:
            return tab
        missing = tab_id is None
        raise BrowserActionError(
            "Name the tab to work in: pass tab_id, one of tabs, or open your own with browser.open_tab."
            if missing
            else "No open tab has that tab_id. Pass one of tabs, or open your own with browser.open_tab.",
            code="tab_required" if missing else "unknown_tab",
            action=action,
            status_code=400 if missing else 404,
            retryable=True,
            details={"tabs": await self.manager.list_tabs(session.id)},
        )

    def _refuse_anothers(self, tab: Tab, agent: str, action: str | None) -> None:
        holder = self._in_use_by(tab)
        if holder is not None and holder != agent:
            raise BrowserActionError(
                f"{tab.id} is in use by {holder}. Use another tab, or open your own with browser.open_tab.",
                code="tab_in_use",
                action=action,
                status_code=409,
                retryable=True,
                details={"tab_id": tab.id, "in_use_by": holder},
            )

    def _claim(self, tab: Tab, action: str | None) -> None:
        self._refuse_anothers(tab, _me(), action)
        tab.holder, tab.used_at = _me(), time.monotonic()

    async def take(self, session_id: str, tab_id: Any, action: str | None = None, *, claim: bool = True) -> Tab:
        """The tab a call named, once the caller may work in it."""
        session = await self.manager.get_session(session_id)
        tab = await self.find(session, tab_id, action)
        with on_tab(tab):
            refuse_held_tab(action)
        if claim:
            self._claim(tab, action)
        await self._keep_drawing(tab)
        return tab

    async def _keep_drawing(self, tab: Tab) -> None:
        """Have the browser draw an agent's tab while another is on the screen.

        It stops drawing a tab nobody sees, and a screenshot of one then waited for a frame that never came (about one
        in five, measured on Chromium 156 and 159). A screencast keeps it drawing; its frames are never acknowledged,
        so the browser sends two small ones and no more.
        """
        if tab.drawing is not None:
            return
        try:
            tab.drawing = await tab.page.context.new_cdp_session(tab.page)
            await tab.drawing.send(
                "Page.startScreencast", {"format": "jpeg", "quality": 1, "maxWidth": 16, "maxHeight": 16}
            )
        except PlaywrightError as exc:  # the tab closed or crashed: the call itself says so
            tab.drawing = None
            logger.debug("could not keep %s drawing: %s", tab.id, error_text_for_log(exc))

    @contextlib.asynccontextmanager
    async def use(
        self, session_id: str, tab_id: Any, action: str | None = None, *, claim: bool = True
    ) -> AsyncIterator[Tab]:
        """Run a call in the tab it named, which becomes (and stays) the caller's."""
        tab = await self.take(session_id, tab_id, action, claim=claim)
        try:
            with on_tab(tab):
                yield tab
        finally:
            if claim and tab.holder == _me():
                tab.used_at = time.monotonic()

    @contextlib.asynccontextmanager
    async def for_approval(self, approval: Any) -> AsyncIterator[None]:
        """Run an approved action in the tab it was approved for, on behalf of the agent that asked."""
        if not self.enabled or approval.tab_id is None:
            yield
            return
        async with self.use(approval.session_id, approval.tab_id, "execute_approval", claim=False) as tab:
            self._refuse_anothers(tab, approval.owner or UNNAMED, "execute_approval")
            yield

    async def open_tab(self, session_id: str, url: str | None) -> dict[str, Any]:
        """A new tab of the caller's own, behind the tab on the screen."""
        if url:
            self.manager._assert_url_allowed(url)  # refused before a tab exists
        opened = await self.manager.tabs.open(session_id, None, False)
        session = await self.manager.get_session(session_id)
        tab = await self.find(session, opened["tab_id"], "open_tab")
        self._claim(tab, "open_tab")
        if url:
            # In the tab's own lock, so a slow page holds up nobody else.
            try:
                async with self.use(session_id, tab.id, "open_tab"):
                    await self.manager.navigate(session_id, url)
            except BaseException:
                with contextlib.suppress(Exception):
                    await tab.page.close()
                raise
        return {"tab_id": tab.id, "tabs": await self.manager.list_tabs(session_id)}

    def being_opened(self, page: Any) -> bool:
        """Whether a blank page may be one an agent is opening right now, before it is known to be ours: it must not
        count against what the other agents' tabs load meanwhile."""
        return self._opening > 0 and page.url in ("", "about:blank") and self.manager.page_provenance.held_for_verdict(page)

    async def new_background_page(self, session: "BrowserSession") -> Any:
        """A tab that does not come to the front. Known by its target id: another tab can open at the same moment."""
        self._opening += 1
        try:
            cdp = await session.browser.new_browser_cdp_session()
            try:
                made = await cdp.send("Target.createTarget", {"url": "about:blank", "background": True})
            finally:
                await cdp.detach()
            gates, seen = self.manager.request_gates, set()
            for _ in range(int(NEW_TAB_SECONDS / 0.05)):
                for page in list(session.context.pages):
                    if page not in seen:
                        if await gates.target_id_of(page) == made["targetId"]:
                            self.manager.page_provenance.opened_by_controller(page)
                            self.tab_of(page).by_agent = True
                            return page
                        seen.add(page)
                await asyncio.sleep(0.05)
        finally:
            self._opening -= 1
        raise BrowserActionError("The browser did not open the tab in time.", action="open_tab", retryable=True)

    async def release_tab(self, session_id: str) -> dict[str, Any]:
        tab = current_tab()
        tab.holder = None
        return {"tab_id": tab.id, "released": True}

    async def close_tab(self, session_id: str) -> dict[str, Any]:
        tab = current_tab()
        async with tab.lock:
            refuse_held_tab("close_tab")
            with on_tab(None):
                await self.manager.tabs.close(session_id, page=tab.page)
        return {"tab_id": tab.id, "closed": True}

    # ── The person ───────────────────────────────────────────────────────────

    async def hold(self, reason: str) -> None:
        """An agent asks for a person, or met a captcha: its tab waits for one."""
        tab = current_tab()
        tab.held = reason

    async def person_takes(self, session_id: str, tab_id: str) -> dict[str, Any]:
        session = await self.manager.get_session(session_id)
        tab = await self.find(session, tab_id, "take_tab")
        tab.held = "taken by a person"
        with on_tab(tab):
            try:
                await asyncio.wait_for(tab.lock.acquire(), timeout=HOLD_WAIT_SECONDS)
                tab.lock.release()
                free = True
            except TimeoutError:
                free = False
            await tab.page.bring_to_front()
            await self._audit(session_id, "tab_taken", "take_tab")
        return {"tab_id": tab.id, "held": tab.held, "running_action_ended": free}

    async def person_gives_back(self, session_id: str, tab_id: str) -> dict[str, Any]:
        session = await self.manager.get_session(session_id)
        tab = await self.find(session, tab_id, "give_back_tab")
        tab.held, tab.cleared_url, tab.used_at = None, tab.page.url, time.monotonic()
        with on_tab(tab):
            await self._audit(session_id, "tab_given_back", "give_back_tab")
        return {"tab_id": tab.id, "held": None}

    async def _audit(self, session_id: str, event_type: str, action: str) -> None:
        await self.manager.audit.append(event_type=event_type, status="ok", action=action, session_id=session_id)

    def challenge_was_solved(self) -> bool:
        """Whether a person gave this tab back on the page it is still on."""
        tab = current_tab()
        return tab is not None and tab.cleared_url is not None and tab.cleared_url == tab.page.url

    # ── Web requests ─────────────────────────────────────────────────────────

    async def guard_request(self, *, method: str, route: str | None, session_id: str | None, tab_id: str | None,
                            takeover_token: str | None) -> None:
        """What a web request may do: the same rules as a tool call, since agents hold a bearer token too."""
        key = (method, route)
        if key in WITHHELD_ROUTES:
            raise BrowserActionError(
                "The shared session does not offer this.", code="not_in_shared_session", status_code=409
            )
        if key in PERSON_ROUTES:
            self._require_person(takeover_token)
            return
        if session_id is None or key in SESSION_ROUTES or route is None or not route.startswith(_S):
            return
        bind_for_this_task(await self.take(session_id, tab_id))

    def _require_person(self, takeover_token: str | None) -> None:
        settings = self.manager.settings
        expected = settings.takeover_token or ""
        presented = (takeover_token or "").strip(" \t")
        if expected and hmac.compare_digest(presented.encode("utf-8"), expected.encode("utf-8")):
            return
        if verified_operator() in settings.api_admin_operator_ids:
            return
        raise BrowserActionError(PERSON_REQUIRED, code="person_required", status_code=403)
