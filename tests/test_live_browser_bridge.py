"""Unit tests for TWiN's Bridge + Persistent Live CDP runtime routing, sidebar fallback, and structured errors."""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from gchat_mcp import auth, hosting, policy, server, twin_bridge_client, vault  # noqa: E402
from gchat_mcp.browser_bridge import LiveBrowserUnavailableError, PersistentCDPBridge  # noqa: E402
from gchat_mcp.client import GoogleChatClient, WebSessionExpiredError  # noqa: E402


def _http_json(port: int, path: str, *, method: str = "GET", payload: dict[str, Any] | None = None, headers: dict[str, str] | None = None) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req_headers = {"Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=req_headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=5.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_twin_bridge_locator_last_and_ping(tmp_path: Path) -> None:
    client = twin_bridge_client.TwinBridgeClient(mcp_id="test", session_id="s1")
    with mock.patch.object(client, "dispatch", side_effect=RuntimeError("timed out")):
        assert client.ping(timeout=0.5) is False
    with mock.patch.object(client, "dispatch", return_value={"ok": True}):
        assert client.ping(timeout=0.5) is True

    page = twin_bridge_client.TwinBridgePage(client, 42, initial_url="https://chat.google.com/u/0/")
    last_loc = page.locator('div[role="textbox"][contenteditable="true"]').last
    calls: list[tuple[str, dict[str, Any]]] = []

    def _fake_dispatch(action: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        calls.append((action, dict(params or {})))
        if action == "scripting.action" and (params or {}).get("action") == "query_selectors":
            return {"result": {"count": 3, "visible": True, "enabled": True}}
        return {"result": {"ok": True}}

    with mock.patch.object(client, "dispatch", side_effect=_fake_dispatch):
        last_loc.fill("Hello TWiN")
    fill_calls = [p for a, p in calls if a == "scripting.action" and p.get("action") == "dom_fill"]
    assert len(fill_calls) == 1
    assert fill_calls[0]["args"]["index"] == 2
    assert fill_calls[0]["args"]["value"] == "Hello TWiN"


def test_persistent_bridge_prefers_twin_bridge_when_ping_ok(tmp_path: Path) -> None:
    bridge = PersistentCDPBridge(state_dir=tmp_path)
    fake_page = mock.MagicMock()
    fake_page.is_closed.return_value = False
    fake_ctx = mock.MagicMock()

    with (
        mock.patch.object(twin_bridge_client, "ensure_twin_bridge_session", return_value={"session_id": "s1", "browser": "chrome", "profile_directory": "Default"}),
        mock.patch.object(twin_bridge_client.TwinBridgeClient, "ping", return_value=True),
        mock.patch.object(twin_bridge_client.TwinBridgeClient, "open_context_and_page", return_value=(fake_ctx, fake_page, False)),
        mock.patch("gchat_mcp.browser_bridge.set_agent_control_indicator") as mock_ind,
    ):
        res = bridge.run_on_live_tab(
            "chrome",
            lambda _ctx, _pg, transport: {"transport": transport},
            target_url="https://chat.google.com/u/0/",
            status_text="Listing spaces…",
        )
        assert res == {"transport": "twin_bridge"}
        assert mock_ind.call_count >= 2
    bridge.close()


def test_persistent_bridge_falls_back_to_live_cdp_when_twin_ping_times_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge = PersistentCDPBridge(state_dir=tmp_path)
    fake_page = mock.MagicMock()
    fake_page.is_closed.return_value = False
    fake_page.url = "https://chat.google.com/u/0/"
    fake_ctx = mock.MagicMock()
    fake_ctx.pages = [fake_page]
    fake_browser = mock.MagicMock()
    fake_browser.is_connected.return_value = True
    fake_browser.contexts = [fake_ctx]
    fake_pw = mock.MagicMock()
    fake_pw.chromium.connect_over_cdp.return_value = fake_browser

    with (
        mock.patch.object(twin_bridge_client, "ensure_twin_bridge_session", return_value={"session_id": "s1", "browser": "chrome"}),
        mock.patch.object(twin_bridge_client.TwinBridgeClient, "ping", return_value=False),
        mock.patch.object(bridge, "_start_playwright_clean", return_value=fake_pw),
        mock.patch("gchat_mcp.browser_bridge.detect_live_browser_cdp", return_value={"port": 9222, "ws_url": "ws://127.0.0.1:9222/devtools/browser/abc"}),
        mock.patch("gchat_mcp.browser_bridge.bring_browser_window_to_front"),
        mock.patch("gchat_mcp.browser_bridge.set_agent_control_indicator"),
        mock.patch("gchat_mcp.browser_bridge.clear_agent_control_indicator"),
    ):
        # By default, when TWiN's Bridge is installed/connected, NEVER silently fall back to CDP prompt
        monkeypatch.delenv("ROSHI_ALLOW_CDP_FALLBACK", raising=False)
        with pytest.raises(twin_bridge_client.TwinBridgeInstalledButUnavailableError):
            bridge.run_on_live_tab(
                "chrome",
                lambda _ctx, _pg, transport: {"transport": transport},
                target_url="https://chat.google.com/u/0/",
                profile_directory="Default",
                account_hint="jane@example.com",
            )
        fake_pw.chromium.connect_over_cdp.assert_not_called()

        # When ROSHI_ALLOW_CDP_FALLBACK=1 is explicitly enabled, fall back cleanly to live CDP
        monkeypatch.setenv("ROSHI_ALLOW_CDP_FALLBACK", "1")
        res = bridge.run_on_live_tab(
            "chrome",
            lambda _ctx, _pg, transport: {"transport": transport},
            target_url="https://chat.google.com/u/0/",
            profile_directory="Default",
            account_hint="jane@example.com",
        )
        assert res == {"transport": "live_browser_cdp"}
        fake_pw.chromium.connect_over_cdp.assert_called_once()
    bridge.close()


def test_persistent_bridge_403_opens_remote_debugging_and_raises_permission_error(tmp_path: Path) -> None:
    bridge = PersistentCDPBridge(state_dir=tmp_path)
    fake_pw = mock.MagicMock()
    fake_pw.chromium.connect_over_cdp.side_effect = RuntimeError("WebSocket error: 403 Forbidden")

    with (
        mock.patch.object(twin_bridge_client, "ensure_twin_bridge_session", return_value=None),
        mock.patch.object(bridge, "_start_playwright_clean", return_value=fake_pw),
        mock.patch("gchat_mcp.browser_bridge.detect_live_browser_cdp", return_value={"port": 9222, "ws_url": "ws://127.0.0.1:9222/devtools/browser/abc"}),
        mock.patch("gchat_mcp.browser_bridge.bring_browser_window_to_front"),
        mock.patch(
            "gchat_mcp.browser_bridge.open_remote_debugging_setup",
            return_value={"browser": "chrome", "browser_name": "Google Chrome", "inspect_url": "chrome://inspect/#remote-debugging"},
        ) as mock_setup,
    ):
        with pytest.raises(PermissionError, match="403"):
            bridge.run_on_live_tab("chrome", lambda _c, _p, _t: None)
        mock_setup.assert_called_once_with("chrome", state_dir=tmp_path, force_open=True)
    bridge.close()


def test_web_send_message_resolves_space_name_from_live_sidebar_without_headless(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    vault_dir = tmp_path / "vault"
    store = auth.AccountStore(state_dir=state_dir)
    pol = policy.PrivacyPolicy(path=state_dir / "privacy_policy.json")
    chat_vault = vault.ChatVault(vault_dir=vault_dir, policy=pol)

    prof = store.upsert_account(
        auth.AccountProfile(
            alias="flashevangelist_gmail.com",
            mode="web",
            email="flashevangelist@gmail.com",
            extra={"auth_source": "live_browser_cdp", "browser": "chrome"},
        ),
        make_default=True,
    )

    fake_page = mock.MagicMock()
    fake_page.url = "https://chat.google.com/u/0/app/chat/TWIN123"
    fake_box = mock.MagicMock()
    fake_page.locator.return_value.last = fake_box
    fake_group_loc = mock.MagicMock()
    fake_group_loc.count.return_value = 1
    fake_group_loc.is_visible.return_value = True
    fake_page.locator.return_value.first = fake_group_loc
    fake_page.evaluate.side_effect = lambda script, arg=None: (
        "https://chat.google.com/u/0/app/chat/TWIN123"
        if "location.href" in str(script) and "DataTransfer" not in str(script)
        else {"ok": True, "len": len(arg["text"])} if isinstance(arg, dict) and "text" in arg
        else {"found": True, "clicked": True, "wasDisabled": False} if "Send message" in str(script)
        else {"found": True, "cleared": True, "len": 0}
    )

    fake_ctx = mock.MagicMock()
    fake_ctx.cookies.return_value = [{"name": "SAPISID", "value": "live-sapisid", "domain": ".google.com", "path": "/"}]

    mock_bridge = mock.MagicMock()
    mock_bridge.run_on_live_tab.side_effect = lambda _b, cb, **_kw: cb(fake_ctx, fake_page, "live_browser_cdp")

    client = GoogleChatClient(
        store=store,
        policy=pol,
        vault=chat_vault,
        cdp_bridge=mock_bridge,
        allow_daemon_proxy=False,
    )

    live_spaces = [
        {
            "space_id": "spaces/TWIN123",
            "web_group_id": "space/TWIN123",
            "display_name": "TWiN",
            "space_type": "SPACE",
        }
    ]
    with mock.patch.object(client, "_extract_web_spaces", return_value=live_spaces):
        # Empty vault -> send_message(dry_run=True) resolves "TWiN" via live list_spaces
        prev = client.send_message(space="TWiN", text="Slide deck", account=prof.alias, dry_run=True)
        assert prev["dry_run"] is True
        assert prev["space_id"] == "spaces/TWIN123"
        assert prev["space_name"] == "TWiN"

        # Clear vault to verify _web_send_message_once's own live sidebar fallback!
        with chat_vault._connect() as conn:
            conn.execute("DELETE FROM spaces")
            conn.commit()
        sent = client._web_send_message_once(prof, "TWiN", "Slide deck")
        assert sent["status"] == "sent_via_web"
        assert sent["space_id"] == "spaces/TWIN123"
        assert sent["send_method"] == "clipboard_paste"
        assert sent["compose_cleared"] is True


def test_live_browser_session_expired_does_not_loop_45s_headless(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    vault_dir = tmp_path / "vault"
    store = auth.AccountStore(state_dir=state_dir)
    pol = policy.PrivacyPolicy(path=state_dir / "privacy_policy.json")
    chat_vault = vault.ChatVault(vault_dir=vault_dir, policy=pol)
    store.upsert_account(
        auth.AccountProfile(
            alias="flashevangelist_gmail.com",
            mode="web",
            email="flashevangelist@gmail.com",
            extra={"auth_source": "live_browser_cdp", "browser": "chrome"},
        ),
        make_default=True,
    )
    client = GoogleChatClient(store=store, policy=pol, vault=chat_vault, allow_daemon_proxy=False)

    with (
        mock.patch.object(
            client,
            "_web_list_spaces_once",
            side_effect=WebSessionExpiredError("Signed out in Chrome", from_live_browser=True),
        ),
        mock.patch("gchat_mcp.client.refresh_web_session") as mock_refresh,
    ):
        with pytest.raises(PermissionError, match="Signed out in Chrome"):
            client.list_spaces(account="flashevangelist_gmail.com")
        mock_refresh.assert_not_called()


def test_server_tools_return_structured_error_json(tmp_path: Path) -> None:
    with (
        mock.patch.object(server.vault, "list_spaces", return_value=[]),
        mock.patch.object(
            server.client,
            "list_spaces",
            side_effect=PermissionError("Remote debugging is not active"),
        ),
    ):
        res_list = server.list_spaces(account="flashevangelist_gmail.com", source="live")
        assert res_list["status"] == "error"
        assert res_list["error_type"] == "PermissionError"
        assert "Remote debugging" in res_list["error"]
        assert res_list["action_required"] == "reauth_or_enable_remote_debugging"
        assert res_list["spaces"] == []

    with mock.patch.object(
        server.client,
        "send_message",
        side_effect=PermissionError("Remote debugging is not active"),
    ):
        res_send = server.send_message(space="TWiN", text="hi", account="flashevangelist_gmail.com", dry_run=False)
        assert res_send["status"] == "error"
        assert res_send["error_type"] == "PermissionError"
        assert res_send["dry_run"] is False
        assert res_send["space"] == "TWiN"


def test_hosting_bridge_endpoints_and_loopback_guard(tmp_path: Path) -> None:
    mgr = hosting.HostingManager(state_dir=tmp_path)
    try:
        st = mgr.start(port=0, sync_server_manager=False)
        port = st["port"]

        code_st, body_st = _http_json(port, "/api/v1/bridge/status")
        assert code_st == 200
        assert body_st["status"] == "ok"
        assert "connected" in body_st["bridge"]

        # Non-loopback rejected with 403
        code_lan, _ = _http_json(
            port,
            "/api/v1/bridge/execute",
            method="POST",
            payload={"op": "list_spaces"},
            headers={"X-Forwarded-For": "192.168.1.99"},
        )
        assert code_lan == 403

        with mock.patch.object(mgr._cdp_bridge, "run_on_live_tab") as _:
            with mock.patch("gchat_mcp.client.GoogleChatClient.list_spaces", return_value={"count": 1, "spaces": [{"space_id": "spaces/T1", "display_name": "TWiN"}]}):
                code_ex, body_ex = _http_json(
                    port,
                    "/api/v1/bridge/execute",
                    method="POST",
                    payload={"op": "list_spaces", "account": "flashevangelist_gmail.com"},
                )
                assert code_ex == 200
                assert body_ex["result"]["count"] == 1
    finally:
        mgr.stop()
