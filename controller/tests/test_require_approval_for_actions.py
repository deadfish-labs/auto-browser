"""REQUIRE_APPROVAL_FOR_ACTIONS: on (default) a post asks for approval, off it runs; uploads have their own setting."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

from app.approvals import ApprovalRequiredError
from app.browser import click_target
from app.browser.services import actions
from app.models import BrowserActionDecision
from tests.test_approval_spend import SESSION, SpendBase

PUBLISH = {"tag": "button", "type": "button", "role": "", "submits": False, "labels": ["Publish"]}


def _click(risk: str) -> BrowserActionDecision:
    return BrowserActionDecision(action="click", reason="publish it", selector="#publish", risk_category=risk)


class RequireApprovalForActionsTests(SpendBase):
    async def test_it_is_on_by_default(self) -> None:
        self.assertTrue(self.settings.require_approval_for_actions)
        self.assertTrue(self.settings.require_approval_for_uploads)

    async def test_on_a_click_on_publish_asks(self) -> None:
        with patch.object(actions, "read_click_target", AsyncMock(return_value=PUBLISH)):
            with self.assertRaises(ApprovalRequiredError) as asked:
                await self.manager.execute_decision(SESSION, _click("write"))

        self.assertEqual(asked.exception.approval.kind, "post")
        self.assertEqual(self.page.clicks, 0)

    async def test_off_a_click_on_publish_passes(self) -> None:
        self.settings.require_approval_for_actions = False
        # The press would be read again at the pointer: it must not be refused there either.
        press = AsyncMock(side_effect=click_target.PressNeedsApproval("post", "click"))
        with (
            patch.object(actions, "read_click_target", AsyncMock(return_value=PUBLISH)),
            patch.object(actions, "refuse_press_not_asked_about", press),
        ):
            for risk in ("write", "post"):
                await self.manager.execute_decision(SESSION, _click(risk))

        self.assertEqual(self.page.clicks, 2)
        press.assert_not_awaited()
        self.assertEqual(await self.manager.list_approvals(), [])

    async def test_off_a_governed_tool_call_of_a_post_passes(self) -> None:
        self.settings.require_approval_for_actions = False
        action = {"action": "click", "reason": "publish it", "selector": "#publish", "risk_category": "post"}

        result = await self.call(
            "browser.execute_action", session_id=SESSION, workflow_profile="governed", action=action
        )

        self.assertFalse(result.isError, result.content[0].text)
        self.assertEqual(self.page.clicks, 1)
        self.assertEqual(await self.manager.list_approvals(), [])

    async def test_on_an_upload_asks(self) -> None:
        with self.assertRaises(ApprovalRequiredError) as asked:
            await self.manager.upload(SESSION, selector="#file", file_path="demo.txt", approved=False)

        self.assertEqual(asked.exception.approval.kind, "upload")

    async def test_off_an_upload_passes(self) -> None:
        self.settings.require_approval_for_actions = False
        self.settings.require_approval_for_uploads = False

        await self.manager.upload(SESSION, selector="#file", file_path="demo.txt", approved=False)

        self.assertEqual(await self.manager.list_approvals(), [])
