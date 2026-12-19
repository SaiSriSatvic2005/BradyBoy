from pathlib import Path
from typing import Any, Callable, Protocol

import requests

from core.safety import redact_secrets
from tools.browser_tools import quarantine_web_text, validate_public_url


class LiveBrowserDriver(Protocol):
    """Protocol for an interactive browser driver (Playwright or injectable test driver)."""

    def goto(self, url: str) -> dict[str, Any]: ...
    def click(self, selector: str) -> dict[str, Any]: ...
    def fill(self, selector: str, text: str, press_enter: bool = False) -> dict[str, Any]: ...
    def press_key(self, key: str) -> dict[str, Any]: ...
    def get_page_snapshot(self) -> dict[str, Any]: ...
    def close(self) -> None: ...


class PlaywrightBrowserDriver:
    """Lazy Playwright Chromium/Chrome driver with auto CDP attach and persistent login profile."""

    def __init__(
        self,
        headless: bool = False,
        cdp_url: str = "",
        persistent_profile: bool = True,
    ):
        self.headless = headless
        self.cdp_url = (cdp_url or "").strip()
        self.persistent_profile = persistent_profile
        self._pw = None
        self._browser = None
        self._context = None
        self._page = None
        self._attached_cdp = False

    def _discover_cdp_url(self) -> str:
        if self.cdp_url:
            return self.cdp_url
        try:
            resp = requests.get("http://127.0.0.1:9222/json/version", timeout=0.4)
            if resp.status_code == 200:
                return "http://127.0.0.1:9222"
        except Exception:
            pass
        return ""

    def _ensure_page(self):
        if self._page is not None:
            return self._page
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as error:
            raise RuntimeError(
                "Playwright is not installed. Run '.\\.venv\\Scripts\\pip.exe install playwright && playwright install chromium' "
                "to enable live interactive browser control."
            ) from error

        self._pw = sync_playwright().start()
        try:
            resolved_cdp = self._discover_cdp_url()
            if resolved_cdp:
                try:
                    self._browser = self._pw.chromium.connect_over_cdp(resolved_cdp)
                    self._attached_cdp = True
                    ctx = self._browser.contexts[0] if self._browser.contexts else self._browser.new_context()
                    self._context = ctx
                    self._page = ctx.pages[0] if ctx.pages else ctx.new_page()
                    return self._page
                except Exception:
                    self._attached_cdp = False

            if self.persistent_profile and not self.headless:
                profile_dir = Path.home() / ".cache" / "brady" / "chrome_profile"
                profile_dir.mkdir(parents=True, exist_ok=True)
                try:
                    self._context = self._pw.chromium.launch_persistent_context(
                        str(profile_dir),
                        channel="chrome",
                        headless=False,
                    )
                    self._page = self._context.pages[0] if self._context.pages else self._context.new_page()
                    return self._page
                except Exception:
                    self._context = None

            try:
                self._browser = self._pw.chromium.launch(channel="chrome", headless=self.headless)
            except Exception:
                self._browser = self._pw.chromium.launch(headless=self.headless)
            self._page = self._browser.new_page()
            return self._page
        except Exception:
            self.close()
            raise

    def goto(self, url: str) -> dict[str, Any]:
        page = self._ensure_page()
        page.goto(url, wait_until="domcontentloaded", timeout=15000)
        return {"url": page.url, "title": page.title()}

    def click(self, selector: str) -> dict[str, Any]:
        page = self._ensure_page()
        page.click(selector, timeout=10000)
        return {"url": page.url, "clicked": selector}

    def fill(self, selector: str, text: str, press_enter: bool = False) -> dict[str, Any]:
        page = self._ensure_page()
        page.fill(selector, text, timeout=10000)
        if press_enter:
            page.press(selector, "Enter", timeout=5000)
        return {"url": page.url, "selector": selector, "pressed_enter": press_enter}

    def press_key(self, key: str) -> dict[str, Any]:
        page = self._ensure_page()
        page.keyboard.press(key)
        return {"url": page.url, "key": key}

    def get_page_snapshot(self) -> dict[str, Any]:
        page = self._ensure_page()
        text = page.inner_text("body") if page.locator("body").count() > 0 else ""
        return {"url": page.url, "title": page.title(), "text": text}

    def close(self) -> None:
        try:
            if self._context is not None and not self._attached_cdp and self._browser is None:
                self._context.close()
            if self._browser is not None and not self._attached_cdp:
                self._browser.close()
        finally:
            self._context = None
            self._browser = None
            self._page = None
            self._attached_cdp = False
            if self._pw is not None:
                self._pw.stop()
                self._pw = None


class LiveBrowserSession:
    """Safe stateful browser controller enforcing SSRF checks and prompt-injection quarantine."""

    def __init__(
        self,
        driver: LiveBrowserDriver | None = None,
        dns_resolver: Callable[[str], list[str]] | None = None,
        headless: bool = False,
        cdp_url: str = "",
    ):
        self._driver = driver
        self._headless = headless
        self._cdp_url = cdp_url
        self._dns_resolver = dns_resolver

    def _get_driver(self) -> LiveBrowserDriver:
        if self._driver is None:
            self._driver = PlaywrightBrowserDriver(headless=self._headless, cdp_url=self._cdp_url)
        return self._driver

    def navigate(self, url: str) -> dict[str, Any]:
        safe_url = validate_public_url(url, dns_resolver=self._dns_resolver)
        res = self._get_driver().goto(safe_url)
        final_url = str(res.get("url") or safe_url)
        if final_url != safe_url:
            validate_public_url(final_url, dns_resolver=self._dns_resolver)
        return {
            "navigated": True,
            "url": final_url,
            "title": redact_secrets(str(res.get("title", ""))),
        }

    def click(self, selector: str) -> dict[str, Any]:
        if not isinstance(selector, str) or not selector.strip():
            raise ValueError("CSS selector cannot be empty.")
        res = self._get_driver().click(selector.strip())
        return {
            "clicked": selector.strip(),
            "url": res.get("url", ""),
        }

    def type_text(
        self,
        selector: str,
        text: str,
        press_enter: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(selector, str) or not selector.strip():
            raise ValueError("CSS selector cannot be empty.")
        if not isinstance(text, str):
            raise ValueError("text must be a string.")
        if len(text) > 2000:
            raise ValueError("text exceeds 2000 character safety cap.")
        res = self._get_driver().fill(
            selector.strip(),
            text,
            press_enter=bool(press_enter),
        )
        return {
            "typed": True,
            "selector": selector.strip(),
            "chars": len(text),
            "pressed_enter": bool(press_enter),
            "url": res.get("url", ""),
        }

    def press_key(self, key: str) -> dict[str, Any]:
        if not isinstance(key, str) or not key.strip():
            raise ValueError("Key cannot be empty.")
        res = self._get_driver().press_key(key.strip())
        return {"pressed": key.strip(), "url": res.get("url", "")}

    def fill_form_batch(self, fields: dict[str, str] | list[dict[str, Any]]) -> dict[str, Any]:
        """Populate up to 25 form CSS selectors in one turn without clicking Submit (cursor-parked review)."""
        pairs: list[tuple[str, str]] = []
        if isinstance(fields, dict):
            pairs = [(str(k or "").strip(), "" if v is None else str(v)) for k, v in fields.items()]
        elif isinstance(fields, list):
            for entry in fields:
                if isinstance(entry, dict):
                    pairs.append((str(entry.get("selector") or "").strip(), "" if entry.get("value") is None else str(entry.get("value"))))
        else:
            raise ValueError("fields must map CSS selectors to string values.")

        if not (1 <= len(pairs) <= 25):
            raise ValueError("fields must include between 1 and 25 form entries.")
        driver = self._get_driver()
        filled_selectors: list[str] = []
        last_url = ""
        for sel, val in pairs:
            if not sel:
                raise ValueError("Form field CSS selector cannot be empty.")
            if len(val) > 2000:
                raise ValueError(f"Value for selector '{sel}' exceeds 2000 character cap.")
            res = driver.fill(sel, val, press_enter=False)
            last_url = str(res.get("url", last_url))
            filled_selectors.append(sel)
        return {
            "filled_count": len(filled_selectors),
            "selectors": filled_selectors,
            "draft_only": True,
            "cursor_parked": True,
            "submitted": False,
            "url": last_url,
        }

    def read_page(self, max_chars: int = 4000) -> dict[str, Any]:
        if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars < 100 or max_chars > 20000:
            raise ValueError("max_chars must be an integer between 100 and 20000.")
        snap = self._get_driver().get_page_snapshot()
        raw_text = redact_secrets(str(snap.get("text", "")))[:max_chars]
        return {
            "url": str(snap.get("url", "")),
            "title": redact_secrets(str(snap.get("title", ""))),
            "content": quarantine_web_text(raw_text),
        }

    def close(self) -> dict[str, Any]:
        if self._driver is not None:
            self._driver.close()
        return {"closed": True}
