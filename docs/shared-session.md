# Shared session

`SHARED_SESSION=true` makes the controller serve one permanent session on a Chrome you started yourself. Many agents
work in it at the same time, each in a tab of its own, and a person can use the same browser window meanwhile. Every
tab has the same logins, because the session is that Chrome's own profile.

Run one Chrome and one controller for each set of logins that must stay apart.

## Setting it up

Start Chrome (or Chromium) with a profile folder and a debugging port that only this machine can reach:

```bash
chromium --user-data-dir=/path/to/profile \
  --remote-debugging-address=127.0.0.1 --remote-debugging-port=9222 \
  --disable-background-timer-throttling --disable-backgrounding-occluded-windows --disable-renderer-backgrounding
```

The last three flags keep pages running at full speed in the tabs that are not on the screen. Then start the
controller with:

```bash
CDP_CONNECT_URL=http://127.0.0.1:9222
SHARED_SESSION=true
# One credential for each agent: it is how the controller tells who works in a tab.
API_BEARER_TOKENS=alice:<token>,bob:<token>
# Known to people only. It proves a person when they take a tab or give it back.
TAKEOVER_TOKEN=<token>
```

| Setting | Default | Meaning |
|---|---|---|
| `SHARED_SESSION` | `false` | One permanent session on the `CDP_CONNECT_URL` Chrome |
| `SHARED_SESSION_IDLE_SECONDS` | `300` | How long an agent may leave its tab unused before another agent can take it |

Startup is refused without `CDP_CONNECT_URL`, and together with `SESSION_ISOLATION_MODE=docker_ephemeral`,
`ENABLE_TRACING=true`, `AGENT_IDENTITY` or `HUMAN_LIKE_INPUT=true`. The human-like pointer is off: it moves one step for
each frame the browser draws.

The session is made when the controller starts, and again when the browser comes back after a restart. Nothing the
controller does closes the profile or a tab, except an agent that closes its own tab.

## Working in a tab

- `browser.open_tab` opens a tab behind the one on the screen and returns its `tab_id`. The id stays the same when the
  controller restarts.
- `browser.list_tabs` shows every tab with its `tab_id`, title, URL, `in_use_by` (the agent working in it) and `held`
  (why it waits for a person).
- Every other page tool needs a `tab_id`. A call without one, or with one that is not open, gets the list of tabs.
- The first call an agent makes in a free tab takes the tab. Another agent is then refused, with the name of the agent
  that has it. The tab is free again after `browser.release_tab`, or once it is idle.
- `browser.activate_tab` takes a free tab without doing anything in it. It does not change the screen.
- A window a tab opens belongs to the same agent as the tab.
- The console, page errors, failed requests and network log an agent reads are those of its own tab.
- An approval is for the tab it was asked for in, and audit entries carry the `tab_id`.

Web requests follow the same rules. Send the tab in the `X-Tab-Id` header or the `tab_id` query parameter.

These tools are not served, because they act on the whole browser, or in the background without a tab: `close_session`,
`fork_session`, `share_session`, `enable_shadow_browse`, `cdp_attach`, `set_viewport`, `stop_trace`, `save_auth_profile`,
`save_auth_state`, agent runs, cron jobs that start one, and `harness.start_convergence`.

The MCP resources of a session (`browser://<session>/screenshot`, `dom`, `console`, `network`) are not served either:
a resource names no tab. Read a tab with the tools.

## The person

A person uses the browser window as they would any other. Agents work in tabs behind it and do not take the keyboard.

A tab that no agent has taken, and that no agent opened, is the person's. The controller does not judge it: it is
never sent to a blank page, a window it opens is the person's too, and it does not stop an agent's tab from loading.
That holds for the browser's own pages (`chrome://settings`) and for a blank or `data:` document as well. An agent
that takes such a tab has it judged like its own from then on, so it cannot read a page that is on no list.

`browser.request_human_takeover`, and a captcha the controller meets, hold one tab: its agent waits and the other tabs
go on. The dashboard lists the tabs of the session with a button for each, **I take this tab** and **Give it back**. The
API has the same:

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" -H "X-Takeover-Token: $TAKEOVER_TOKEN" \
  "$CONTROLLER/sessions/$SESSION_ID/tabs/$TAB_ID/take"        # or /give-back
```

Taking a tab waits for the action already running in it, then brings the tab to the front. The caller proves they are
a person with the takeover token, or with a credential listed in `API_ADMIN_OPERATORS`.

## Limits

- Callers without a credential of their own in `API_BEARER_TOKENS` count as one agent, and can work in each other's
  tabs.
- Agents that share one credential are one agent too: `in_use_by` shows the same name for all of them, and they
  share that credential's request limit (`REQUEST_RATE_LIMIT_REQUESTS`).
- A free tab is any agent's to take, a tab the person opened included: it can go to another page in it, or close it.
  A person keeps a tab by taking it.
- Agents share the logins. One agent can sign out a site for all of them, or change the cookies.
- The controller does not know when a person clicks in a tab they have not taken. An agent working in that tab goes on.
- Who has a tab, and which tabs are held, is kept in memory. A restart of the controller forgets it.
- `ALLOWED_HOSTS` stops a navigation to a host off the list before it is sent, in every tab of the browser, the
  person's included. Its default allows `example.com` and this machine only, so set it before the first start: to
  every site the person and the agents use, or to `*`. With `*` an agent can also open addresses of this machine and
  its network.
- A window that a page opens can come to the front of the screen, as in any browser.
- Downloads are listed for the whole session.
- `POST /approvals/{id}/approve` needs only a bearer credential, as in any other session: an agent that can call the web
  API can approve for itself. Where that matters, give agents the MCP endpoint only, and a named credential that
  `APPROVAL_REFUSE_SELF_APPROVAL_OPERATORS` lists: a person then approves with another credential.
