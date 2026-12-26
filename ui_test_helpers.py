"""Shared Playwright helpers for the Deskline web UI end-to-end tests."""


async def open_session_settings(page, tab: str = "general") -> None:
    """Open the in-session Settings panel on the given tab (general, picture or stats)."""
    if not await page.locator("#session-menu-sheet.open").count():
        await page.click("#btn-session-options")
        await page.wait_for_selector("#session-menu-sheet.open", timeout=5000)
    await page.click(f"#sheet-tab-{tab}")


async def close_session_settings(page) -> None:
    await page.click("#btn-close-session-sheet")
    await page.wait_for_function(
        "() => !document.getElementById('session-menu-sheet').classList.contains('open')", timeout=5000
    )


async def select_picture_setting(page, selector: str, value: str) -> None:
    """Change one Picture setting the way a person does: open Settings, pick a value, close."""
    await open_session_settings(page, "picture")
    await page.select_option(selector, value)
    await close_session_settings(page)


async def set_editor_options(page, is_open: bool) -> None:
    """Show or hide the Options panel of the touch layout editor."""
    if await page.locator("#customizer-more-panel").is_visible() != is_open:
        await page.click("#btn-customizer-more")
