from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Protocol

import requests

from core.safety import ApprovalRequiredError, is_tool_approved, redact_secrets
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
        dns_resolver: Callable[[str], list[str]] | None = None,
    ):
        self.headless = headless
        self.cdp_url = (cdp_url or "").strip()
        self.persistent_profile = persistent_profile
        self._dns_resolver = dns_resolver
        # Pin sync_playwright onto one dedicated thread so FastAPI worker threads never break greenlet affinity.
        self._pw_exec = ThreadPoolExecutor(max_workers=1, thread_name_prefix="brady-pw")
        self._pw = None
        self._browser = None
        self._context = None
        self._page = None
        self._attached_cdp = False

    def _run_on_pw_thread(self, fn: Callable[[], Any]) -> Any:
        return self._pw_exec.submit(fn).result(timeout=45.0)

    def _install_ssrf_guard(self, page) -> None:
        try:
            def _guard(route):
                req_url = str(route.request.url or "").lower()
                if req_url.startswith(("ws://", "wss://", "file://", "ftp://")):
                    route.abort("blockedbyclient")
                    return
                if req_url.startswith(("http://", "https://")):
                    try:
                        validate_public_url(route.request.url, dns_resolver=self._dns_resolver)
                    except (PermissionError, ValueError):
                        route.abort("blockedbyclient")
                        return
                route.continue_()

            page.route("**/*", _guard)
        except Exception:
            pass

    def _install_context_guards(self, ctx) -> None:
        try:
            for p in list(getattr(ctx, "pages", None) or []):
                if not p.is_closed():
                    self._install_ssrf_guard(p)
            ctx.on("page", lambda new_p: self._install_ssrf_guard(new_p))
        except Exception:
            pass

    @staticmethod
    def _pick_safe_page(ctx):
        blocked = ("devtools://", "chrome://", "edge://", "brave://")
        sensitive = ("1password", "bitwarden", "keepass", "lastpass", "bank")
        pages = list(getattr(ctx, "pages", None) or [])
        for p in pages:
            try:
                if p.is_closed():
                    continue
                u = (p.url or "").lower()
                t = (p.title() or "").lower()
                if u.startswith(blocked) or any(tok in t for tok in sensitive):
                    continue
                return p
            except Exception:
                continue
        return ctx.new_page()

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

    def _ensure_page_unsafe(self):
        if self._page is not None:
            try:
                if not self._page.is_closed():
                    return self._page
            except Exception:
                pass
            self._page = None
        if self._context is not None:
            try:
                self._page = self._pick_safe_page(self._context)
                self._install_ssrf_guard(self._page)
                return self._page
            except Exception:
                self._context = None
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
                    self._install_context_guards(ctx)
                    self._page = self._pick_safe_page(ctx)
                    self._install_ssrf_guard(self._page)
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
                    self._page = self._pick_safe_page(self._context)
                    self._install_ssrf_guard(self._page)
                    return self._page
                except Exception:
                    self._context = None

            try:
                self._browser = self._pw.chromium.launch(channel="chrome", headless=self.headless)
            except Exception:
                self._browser = self._pw.chromium.launch(headless=self.headless)
            self._page = self._browser.new_page()
            self._install_ssrf_guard(self._page)
            return self._page
        except Exception:
            self._close_unsafe()
            raise

    def goto(self, url: str) -> dict[str, Any]:
        def _op():
            page = self._ensure_page_unsafe()
            page.goto(url, wait_until="domcontentloaded", timeout=15000)
            return {"url": page.url, "title": page.title()}

        return self._run_on_pw_thread(_op)

    def peek_element_label(self, selector: str) -> str:
        def _op():
            page = self._ensure_page_unsafe()
            try:
                loc = page.locator(selector).first
                parts = loc.evaluate(
                    """(el) => [
                        el.getAttribute('aria-label') || '',
                        el.getAttribute('title') || '',
                        el.getAttribute('value') || '',
                        el.innerText || '',
                        el.getAttribute('name') || ''
                    ].join(' ').trim().slice(0, 200)"""
                )
                return str(parts or "")
            except Exception:
                return ""

        return self._run_on_pw_thread(_op)

    def click(self, selector: str) -> dict[str, Any]:
        def _op():
            page = self._ensure_page_unsafe()
            page.click(selector, timeout=10000)
            return {"url": page.url, "clicked": selector}

        return self._run_on_pw_thread(_op)

    def fill(self, selector: str, text: str, press_enter: bool = False) -> dict[str, Any]:
        def _op():
            page = self._ensure_page_unsafe()
            page.fill(selector, text, timeout=10000)
            if press_enter:
                page.press(selector, "Enter", timeout=5000)
            return {"url": page.url, "selector": selector, "pressed_enter": press_enter}

        return self._run_on_pw_thread(_op)

    def press_key(self, key: str) -> dict[str, Any]:
        def _op():
            page = self._ensure_page_unsafe()
            page.keyboard.press(key)
            return {"url": page.url, "key": key}

        return self._run_on_pw_thread(_op)

    def get_page_snapshot(self) -> dict[str, Any]:
        def _op():
            page = self._ensure_page_unsafe()
            text = page.inner_text("body") if page.locator("body").count() > 0 else ""
            interactive: list[str] = []
            try:
                raw_items = page.evaluate(
                    """() => {
                        const els = Array.from(document.querySelectorAll('a,button,input,textarea,select,[role="button"],[role="textbox"]'));
                        return els.slice(0, 30).map((el, i) => {
                            const tag = el.tagName.toLowerCase();
                            const inputType = (el.getAttribute('type') || '').toLowerCase();
                            const isSecret = inputType === 'password' || inputType === 'hidden';
                            const rawVal = isSecret ? '' : (el.value || '');
                            const label = (el.getAttribute('aria-label') || el.getAttribute('placeholder') || el.innerText || rawVal || '').trim().replace(/\\s+/g, ' ').slice(0, 60);
                            const id = el.id ? '#' + el.id : '';
                            return `[${i + 1}] ${tag}${id} "${label}"`;
                        });
                    }"""
                )
                if isinstance(raw_items, list):
                    interactive = [str(x) for x in raw_items]
            except Exception:
                pass
            return {"url": page.url, "title": page.title(), "text": text, "interactive_elements": interactive}

        return self._run_on_pw_thread(_op)

    def _close_unsafe(self) -> None:
        try:
            if self._page is not None:
                try:
                    self._page.unroute("**/*")
                except Exception:
                    pass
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

    def close(self) -> None:
        try:
            self._run_on_pw_thread(self._close_unsafe)
        finally:
            try:
                self._pw_exec.shutdown(wait=False)
            except Exception:
                pass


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
            self._driver = PlaywrightBrowserDriver(
                headless=self._headless,
                cdp_url=self._cdp_url,
                dns_resolver=self._dns_resolver,
            )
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
        clean_sel = selector.strip()
        from tools.uia_tools import is_sensitive_ui_label

        if not is_tool_approved():
            if is_sensitive_ui_label(clean_sel):
                raise ApprovalRequiredError(
                    f"Clicking sensitive browser control '{clean_sel}' requires explicit user confirmation."
                )
            driver = self._get_driver()
            peek_fn = getattr(driver, "peek_element_label", None)
            if callable(peek_fn):
                label = str(peek_fn(clean_sel) or "").strip()
                if is_sensitive_ui_label(label):
                    raise ApprovalRequiredError(
                        f"Clicking sensitive browser control '{label[:60]}' requires explicit user confirmation."
                    )
        res = self._get_driver().click(clean_sel)
        return {
            "clicked": clean_sel,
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
        clean_sel = selector.strip()
        if press_enter and not is_tool_approved():
            from tools.uia_tools import is_sensitive_ui_label

            if is_sensitive_ui_label(clean_sel):
                raise ApprovalRequiredError(
                    f"Submitting sensitive browser input '{clean_sel}' requires explicit user confirmation."
                )
        res = self._get_driver().fill(
            clean_sel,
            text,
            press_enter=bool(press_enter),
        )
        return {
            "typed": True,
            "selector": clean_sel,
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
        out: dict[str, Any] = {
            "url": str(snap.get("url", "")),
            "title": redact_secrets(str(snap.get("title", ""))),
            "content": quarantine_web_text(raw_text),
        }
        if snap.get("interactive_elements"):
            safe_els = "\n".join(redact_secrets(str(el)) for el in snap["interactive_elements"])
            out["interactive_elements"] = quarantine_web_text(safe_els)
        return out

    def close(self) -> dict[str, Any]:
        if self._driver is not None:
            self._driver.close()
        return {"closed": True}
