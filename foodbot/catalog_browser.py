from __future__ import annotations

import asyncio
import logging
import random
import time
from pathlib import Path
from shutil import which

from playwright.async_api import Browser, BrowserContext, Page, Playwright, async_playwright

from foodbot.catalog_models import BrowserPageSnapshot
from foodbot.catalog_parser import extract_discovery_urls_from_html, extract_store_urls_from_html
from foodbot.config import CatalogConfig
from foodbot.retry import async_retry


USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/132.0.0.0 Safari/537.36"
)


class DoorDashBrowserClient:
    def __init__(
        self,
        config: CatalogConfig,
        artifacts_dir: Path,
        logger: logging.Logger,
    ) -> None:
        self.config = config
        self.artifacts_dir = artifacts_dir
        self.logger = logger
        self.notes: list[str] = []
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._rate_limit_lock = asyncio.Lock()
        self._last_request_started = 0.0

    async def __aenter__(self) -> "DoorDashBrowserClient":
        self._playwright = await async_playwright().start()
        executable_path = _resolve_browser_path(self.config.browser_executable_path)
        self.logger.info("Launching browser for DoorDash catalog scrape.")
        self._browser = await self._playwright.chromium.launch(
            headless=self.config.headless,
            executable_path=executable_path,
            args=["--disable-blink-features=AutomationControlled"],
        )
        self._context = await self._browser.new_context(
            user_agent=USER_AGENT,
            locale="en-US",
            viewport={"width": 1400, "height": 2200},
            extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
        )
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        if self._context is not None:
            await self._context.close()
        if self._browser is not None:
            await self._browser.close()
        if self._playwright is not None:
            await self._playwright.stop()

    async def try_set_delivery_address(self, address: str, seed_url: str) -> bool:
        if not address.strip():
            return False

        async def operation() -> bool:
            page = await self._new_page()
            try:
                await page.goto(seed_url, wait_until="domcontentloaded", timeout=self.config.page_timeout_ms)
                await page.wait_for_timeout(self.config.settle_timeout_ms)
                await self._strip_overlay(page)
                locator = page.locator('input[placeholder="Enter Your Address"]')
                if await locator.count() == 0:
                    self.notes.append("Exact address context skipped: address input was not available on the seed page.")
                    return False
                await locator.evaluate("(el) => el.focus()")
                await locator.fill(address)
                await locator.press("Enter")
                await page.wait_for_timeout(max(5000, self.config.settle_timeout_ms))
                body_text = await self._safe_body_text(page)
                if "Enter address\nto see delivery time" not in body_text:
                    self.notes.append("Exact address context applied successfully.")
                    return True
                return False
            finally:
                await page.close()

        try:
            return await async_retry(
                operation,
                attempts=self.config.retry_attempts,
                initial_delay_seconds=self.config.retry_backoff_seconds,
                backoff_multiplier=self.config.retry_backoff_multiplier,
                label=f"set delivery address on {seed_url}",
                logger=self.logger,
            )
        except Exception as exc:  # pragma: no cover - best effort path
            self.logger.warning("Address context attempt failed: %s", exc)
            self.notes.append(
                "Exact address context could not be established; falling back to anonymous SEO discovery pages."
            )
            return False

    async def fetch_discovery_page(
        self,
        url: str,
        artifact_name: str,
    ) -> BrowserPageSnapshot:
        return await self._fetch_page(
            url=url,
            artifact_name=artifact_name,
            scroll_rounds=self.config.discovery_scroll_rounds,
        )

    async def fetch_store_pages(
        self,
        urls: list[str],
        concurrency: int,
    ) -> list[BrowserPageSnapshot]:
        semaphore = asyncio.Semaphore(max(1, concurrency))
        results: list[tuple[int, BrowserPageSnapshot]] = []
        total_urls = len(urls)

        async def worker(index: int, url: str) -> None:
            async with semaphore:
                try:
                    snapshot = await self._fetch_page(
                        url=url,
                        artifact_name=f"stores/{index:04d}.html",
                        scroll_rounds=0,
                    )
                except Exception as exc:
                    self.logger.warning("Store page fetch failed for %s: %s", url, exc)
                    self.notes.append(f"Store page fetch failed: {url} ({exc})")
                    return
                self.logger.info("Fetched store page %s/%s: %s", index, total_urls, snapshot.final_url)
                results.append((index, snapshot))

        await asyncio.gather(*(worker(index, url) for index, url in enumerate(urls, start=1)))
        return [snapshot for _, snapshot in sorted(results, key=lambda item: item[0])]

    async def _fetch_page(
        self,
        url: str,
        artifact_name: str,
        scroll_rounds: int,
    ) -> BrowserPageSnapshot:
        async def operation() -> BrowserPageSnapshot:
            page = await self._new_page()
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=self.config.page_timeout_ms)
                await page.wait_for_timeout(self.config.settle_timeout_ms)
                store_urls = set(await _urls_from_dom(page, "a[href*='/store/']"))
                discovery_urls = set(await _urls_from_dom(page, "a[href*='/food-delivery/'], a[href*='/cuisine/'], a[href*='/restaurants-near-me']"))
                for _ in range(scroll_rounds):
                    await page.evaluate("window.scrollBy(0, Math.max(window.innerHeight * 0.9, 900));")
                    await page.wait_for_timeout(self.config.discovery_scroll_pause_ms)
                    store_urls.update(await _urls_from_dom(page, "a[href*='/store/']"))
                    discovery_urls.update(
                        await _urls_from_dom(
                            page,
                            "a[href*='/food-delivery/'], a[href*='/cuisine/'], a[href*='/restaurants-near-me']",
                        )
                    )
                html = await page.content()
                body_text = await self._safe_body_text(page)
                final_url = page.url
                if not store_urls:
                    store_urls.update(extract_store_urls_from_html(final_url, html))
                if not discovery_urls:
                    discovery_urls.update(extract_discovery_urls_from_html(final_url, html))
                artifact_path = self._write_artifact(artifact_name, html)
                return BrowserPageSnapshot(
                    requested_url=url,
                    final_url=final_url,
                    title=await page.title(),
                    html=html,
                    body_text=body_text,
                    store_urls=sorted(store_urls),
                    discovery_urls=sorted(discovery_urls),
                    artifact_path=artifact_path,
                )
            finally:
                await page.close()

        return await async_retry(
            operation,
            attempts=self.config.retry_attempts,
            initial_delay_seconds=self.config.retry_backoff_seconds,
            backoff_multiplier=self.config.retry_backoff_multiplier,
            label=f"fetch {url}",
            logger=self.logger,
        )

    async def _new_page(self) -> Page:
        if self._context is None:
            raise RuntimeError("Browser context is not initialized.")
        await self._apply_rate_limit()
        return await self._context.new_page()

    async def _apply_rate_limit(self) -> None:
        async with self._rate_limit_lock:
            delay = random.uniform(self.config.min_delay_seconds, self.config.max_delay_seconds)
            now = time.monotonic()
            wait_seconds = max(0.0, (self._last_request_started + delay) - now)
            if wait_seconds:
                await asyncio.sleep(wait_seconds)
            self._last_request_started = time.monotonic()

    async def _safe_body_text(self, page: Page) -> str:
        try:
            return await page.locator("body").inner_text(timeout=5000)
        except Exception:
            return ""

    async def _strip_overlay(self, page: Page) -> None:
        await page.evaluate(
            """
            () => {
              document.querySelectorAll('[data-testid="turnstile/overlay"]').forEach((node) => {
                node.style.pointerEvents = 'none';
                node.style.opacity = '0';
              });
            }
            """
        )

    def _write_artifact(self, artifact_name: str, html: str) -> Path | None:
        if not self.config.write_html_artifacts:
            return None
        artifact_path = self.artifacts_dir / artifact_name
        artifact_path.parent.mkdir(parents=True, exist_ok=True)
        artifact_path.write_text(html, encoding="utf-8")
        return artifact_path


async def _urls_from_dom(page: Page, selector: str) -> list[str]:
    return await page.locator(selector).evaluate_all(
        """
        (elements) => elements
          .map((element) => element.href || element.getAttribute('href') || '')
          .filter((value) => value && value.includes('doordash.com'))
        """
    )


def _resolve_browser_path(raw_path: str | None) -> str | None:
    if raw_path:
        path = Path(raw_path)
        if path.exists():
            return str(path)
    for candidate in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable"):
        resolved = which(candidate)
        if resolved:
            return resolved
    return None
