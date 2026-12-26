"""Exercise the Deskline home screen in isolation, without a live desktop or system clipboard."""

import sys
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


WEB = Path(__file__).resolve().parent / "web"
ORIGIN = "http://127.0.0.1:8188"
LINK = "https://deskline.example/?invite=sample"
DEVICE = {"session_id": "viewer-1", "device_label": "Office phone", "peer_ip": "192.0.2.8"}


def test_web_portal():
    info = dict(
        is_local_host=True, host_os="Windows", numeric_id="412038729165",
        formatted_id="412 038 729 165", require_approval=True, pin_required=False,
        invite_active=True, invite_url=LINK, wan_state="disabled", port=8088,
        lan_ips=["127.0.0.1", "192.0.2.20"], active_sessions=[],
    )
    errors = []
    reject_changes = False

    def respond(route):
        request = route.request
        path = urlsplit(request.url).path
        if path == "/":
            return route.fulfill(path=WEB / "index.html")
        if path.startswith("/web/"):
            asset = (WEB / path.removeprefix("/web/")).resolve()
            assert asset.is_relative_to(WEB)
            return route.fulfill(path=asset)
        if path == "/api/qr":
            return route.fulfill(path=WEB / "icons/icon-192.png")
        if request.method == "POST":
            if reject_changes:
                return route.fulfill(status=403, json={"error": "Access denied"})
            if path == "/api/security/mode":
                payload = request.post_data_json
                if "pin" in payload:
                    info["pin_required"] = bool(payload["pin"])
                else:
                    info["require_approval"] = payload["require_approval"]
            elif path == "/api/invite/revoke":
                info.update(invite_active=False, invite_url="")
            elif path == "/api/invite/regenerate":
                info.update(invite_active=True, invite_url=LINK + "2", invite_require_approval=True)
            elif path == "/api/sessions/options":
                changes = request.post_data_json
                assert changes["session_id"] == DEVICE["session_id"]
                info["active_sessions"][0].update(changes)
                return route.fulfill(json={"sessions": info["active_sessions"]})
            else:
                raise AssertionError(f"Unexpected action {path}")
        return route.fulfill(json=info)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="msedge" if sys.platform == "win32" else None)
        context = browser.new_context(color_scheme="light", viewport={"width": 1366, "height": 768})
        context.route("**/*", respond)
        context.add_init_script("""
            Object.defineProperty(navigator, "clipboard", {
                value: {writeText: async text => {window.copied = text;}}
            });
            // Never contact a WebSocket server, even if one is listening locally.
            window.WebSocket = class { static OPEN = 1; readyState = 1; close() {} };
        """)
        page = context.new_page()
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.set_default_timeout(7000)
        page.goto(ORIGIN)
        find = page.locator
        expect(find("#btn-copy-host-id")).to_be_enabled()
        page.evaluate("document.fonts.ready")
        assert find("#view-home").evaluate("e => e.scrollHeight <= e.clientHeight + 1")
        find("#btn-copy-host-id").click()
        assert page.evaluate("window.copied") == info["formatted_id"]

        find("#btn-theme").click()
        page.evaluate("""localStorage.setItem('opendesk_recent_hosts_v1', JSON.stringify([
            {id: '987654321012', os: 'Windows', ts: Date.now()},
            {id: '192.0.2.44:8088', os: 'Windows', ts: Date.now()}
        ]))""")
        page.reload()
        expect(find("html")).to_have_attribute("data-theme", "dark")
        expect(find("#recent-hosts-list .recent-row")).to_have_count(2)
        find("#recent-hosts-list .btn-icon").first.click()
        expect(find("#recent-hosts-list .recent-row")).to_have_count(1)
        find("#btn-clear-recent").click()
        expect(find("#recent-empty")).to_be_visible()
        find("#btn-help").click()
        expect(find("#help-modal")).to_be_visible()
        page.keyboard.press("Escape")
        expect(find("#btn-help")).to_be_focused()

        for width, height in [(844, 390), (768, 1024), (390, 844), (320, 640)]:
            page.set_viewport_size({"width": width, "height": height})
            assert find("#view-home").evaluate("e => e.scrollWidth <= e.clientWidth"), width

        find("#pin-disclosure summary").click()
        find("#remote-pin-input").fill("1234")
        find("#btn-toggle-pin-eye").click()
        expect(find("#remote-pin-input")).to_have_attribute("type", "text")
        find("#pin-disclosure summary").click()
        expect(find("#remote-pin-input")).to_have_value("")
        expect(find("#remote-pin-input")).to_have_attribute("type", "password")

        find("#btn-copy-invite").click()
        assert page.evaluate("window.copied") == LINK
        find("#btn-invite-options").click()
        find("#btn-revoke-invite").click()
        expect(find("#btn-copy-invite")).to_have_text("Create invite link")
        find("#btn-copy-invite").click()
        find("#btn-regenerate-invite").click()
        expect(find("#invite-note")).to_contain_text("requires your approval")
        find("#btn-copy-invite").click()
        assert page.evaluate("window.copied") == LINK + "2"

        find("#toggle-require-approval").click()
        expect(find("#approval-setting-desc")).to_contain_text("without asking")
        reject_changes = True
        find("#toggle-require-approval").click()
        expect(find("#toggle-require-approval")).to_be_enabled()
        expect(find("#toggle-require-approval")).not_to_be_checked()
        reject_changes = False
        find("#pin-settings summary").click()
        find("#host-pin-input").fill("1234")
        find("#btn-save-host-security").click()
        expect(find("#host-pin-state")).to_have_text("Set")
        find("#pin-settings summary").click()
        find("#btn-save-host-security").click()
        expect(find("#host-pin-state")).to_have_text("Set")
        find("#btn-remove-host-pin").click()
        expect(find("#host-pin-state")).to_have_text("Not set")
        find("#btn-toggle-share").click()
        expect(find("#share-collapsible-body")).to_contain_text("192.0.2.20")
        expect(find("#share-collapsible-body")).not_to_contain_text("127.0.0.1")

        info["active_sessions"] = [DEVICE.copy()]
        page.reload()
        mute = find("#active-sessions-list").get_by_role("button", name="Mute", exact=True)
        mute.focus()
        with page.expect_response(ORIGIN + "/api/status"):
            info["active_sessions"][0]["duration_sec"] = 65
        expect(find("#active-sessions-list")).to_contain_text("01:05")
        expect(mute).to_be_focused()
        mute.click()
        expect(find("#active-sessions-list")).to_contain_text("Unmute")

        info.update(invite_active=False, invite_url="", invite_status="expired", active_sessions=[])
        page.reload()
        expect(find("#invite-note")).to_contain_text("expired")
        info.update(is_local_host=False, invite_active=False, invite_url="", active_sessions=[])
        page.reload()
        expect(find("#btn-mobile-connect-self")).to_contain_text("Open this computer")
        for selector in ("#private-share-panel", "#security-host-controls", "#card-active-sessions"):
            expect(find(selector)).to_be_hidden()
        assert not errors, errors
        browser.close()


if __name__ == "__main__":
    test_web_portal()
    print("Deskline home screen checks passed.")
