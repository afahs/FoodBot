from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote_plus, urljoin, urlparse

import requests
from bs4 import BeautifulSoup


USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/132.0.0.0 Safari/537.36"
)
VEGETARIAN_KEYWORDS = ("vegetarian", "veggie", "tofu", "paneer", "falafel", "vegan")


@dataclass(slots=True)
class ScrapedStore:
    name: str
    address: str
    latitude: float | None
    longitude: float | None
    doordash_url: str
    doordash_store_id: str | None
    vegetarian_evidence: str | None
    cuisine: str | None
    price_tier: int | None
    tags: list[str]


class DoorDashScraper:
    def __init__(
        self,
        timeout_seconds: int = 20,
        session: requests.Session | None = None,
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self.session = session or requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT})

    def discover_store_urls(self, search_urls: list[str]) -> list[str]:
        discovered: list[str] = []
        seen: set[str] = set()

        for search_url in search_urls:
            try:
                soup = self._fetch_soup(search_url)
            except requests.RequestException:
                continue
            for anchor in soup.find_all("a", href=True):
                href = anchor["href"]
                if "/store/" not in href:
                    continue
                absolute = self._normalize_store_url(urljoin(search_url, href))
                if absolute not in seen:
                    seen.add(absolute)
                    discovered.append(absolute)

        return discovered

    def build_search_url_for_address(self, address: str) -> str:
        encoded = quote_plus(address.strip())
        return f"https://www.doordash.com/consumer/search/?location={encoded}"

    def scrape_store_urls(self, store_urls: list[str]) -> list[ScrapedStore]:
        stores: list[ScrapedStore] = []
        for store_url in store_urls:
            try:
                store = self.scrape_store(self._normalize_store_url(store_url))
            except requests.RequestException:
                continue
            if store is not None:
                stores.append(store)
        return stores

    def scrape_store(self, store_url: str) -> ScrapedStore | None:
        store, _ = self.scrape_store_with_links(store_url)
        return store

    def scrape_store_with_links(self, store_url: str) -> tuple[ScrapedStore | None, list[str]]:
        store_url = self._normalize_store_url(store_url)
        soup = self._fetch_soup(store_url)
        linked_store_urls = self._extract_store_links(store_url, soup)
        json_ld_payloads = self._extract_json_ld_payloads(soup)
        metadata = self._find_restaurant_metadata(json_ld_payloads)
        visible_lines = self._visible_lines(soup)

        name = self._extract_name(metadata) or self._fallback_name_from_title(soup)
        if not name:
            return None, linked_store_urls

        vegetarian_evidence = self._find_vegetarian_evidence(visible_lines)

        address = self._extract_address(metadata)
        latitude, longitude = self._extract_coordinates(metadata)
        cuisine = self._extract_cuisine(metadata)
        price_tier = self._extract_price_tier(metadata)

        return (
            ScrapedStore(
                name=name,
                address=address,
                latitude=latitude,
                longitude=longitude,
                doordash_url=store_url,
                doordash_store_id=self._extract_store_id(store_url),
                vegetarian_evidence=vegetarian_evidence,
                cuisine=cuisine,
                price_tier=price_tier,
                tags=[],
            ),
            linked_store_urls,
        )

    def _normalize_store_url(self, url: str) -> str:
        parsed = urlparse(url)
        if "doordash.com" not in parsed.netloc:
            return url
        path = parsed.path
        if path.startswith("/store/"):
            return url.replace("/store/", "/en/store/", 1)
        return url

    def _fetch_soup(self, url: str) -> BeautifulSoup:
        response = self.session.get(url, timeout=self.timeout_seconds)
        response.raise_for_status()
        return BeautifulSoup(response.text, "html.parser")

    def _extract_store_links(self, source_url: str, soup: BeautifulSoup) -> list[str]:
        links: list[str] = []
        seen: set[str] = set()
        for anchor in soup.find_all("a", href=True):
            href = anchor["href"]
            if "/store/" not in href:
                continue
            absolute = self._normalize_store_url(urljoin(source_url, href))
            if "doordash.com" not in urlparse(absolute).netloc:
                continue
            if absolute not in seen:
                seen.add(absolute)
                links.append(absolute)
        return links

    def _extract_json_ld_payloads(self, soup: BeautifulSoup) -> list[Any]:
        payloads: list[Any] = []
        for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
            if not script.string:
                continue
            try:
                payloads.append(json.loads(script.string))
            except json.JSONDecodeError:
                continue
        return payloads

    def _find_restaurant_metadata(self, payloads: list[Any]) -> dict[str, Any]:
        for payload in payloads:
            for node in self._iter_json_nodes(payload):
                node_type = node.get("@type")
                if node_type == "Restaurant":
                    return node
                if isinstance(node_type, list) and "Restaurant" in node_type:
                    return node
        return {}

    def _iter_json_nodes(self, value: Any) -> list[dict[str, Any]]:
        nodes: list[dict[str, Any]] = []
        if isinstance(value, dict):
            nodes.append(value)
            for nested in value.values():
                nodes.extend(self._iter_json_nodes(nested))
        elif isinstance(value, list):
            for item in value:
                nodes.extend(self._iter_json_nodes(item))
        return nodes

    def _visible_lines(self, soup: BeautifulSoup) -> list[str]:
        text = soup.get_text("\n")
        raw_lines = [line.strip() for line in text.splitlines()]
        return [line for line in raw_lines if line]

    def _find_vegetarian_evidence(self, visible_lines: list[str]) -> str | None:
        for line in visible_lines:
            lowered = line.lower()
            if any(keyword in lowered for keyword in VEGETARIAN_KEYWORDS):
                compact = re.sub(r"\s+", " ", line)
                return compact[:160]
        return None

    def _extract_name(self, metadata: dict[str, Any]) -> str | None:
        name = metadata.get("name")
        return name.strip() if isinstance(name, str) and name.strip() else None

    def _fallback_name_from_title(self, soup: BeautifulSoup) -> str | None:
        if soup.title and soup.title.string:
            title = soup.title.string.strip()
            if title:
                return title.split("|", maxsplit=1)[0].strip()
        return None

    def _extract_address(self, metadata: dict[str, Any]) -> str:
        address = metadata.get("address")
        if isinstance(address, str):
            return address
        if isinstance(address, dict):
            parts = [
                address.get("streetAddress"),
                address.get("addressLocality"),
                address.get("addressRegion"),
                address.get("postalCode"),
            ]
            return ", ".join(part for part in parts if part)
        return ""

    def _extract_coordinates(self, metadata: dict[str, Any]) -> tuple[float | None, float | None]:
        geo = metadata.get("geo")
        if not isinstance(geo, dict):
            return None, None

        latitude = geo.get("latitude")
        longitude = geo.get("longitude")
        try:
            return float(latitude), float(longitude)
        except (TypeError, ValueError):
            return None, None

    def _extract_cuisine(self, metadata: dict[str, Any]) -> str | None:
        cuisine = metadata.get("servesCuisine")
        if isinstance(cuisine, list):
            cleaned = [item for item in cuisine if isinstance(item, str) and item.strip()]
            return ", ".join(cleaned) if cleaned else None
        if isinstance(cuisine, str) and cuisine.strip():
            return cuisine.strip()
        return None

    def _extract_price_tier(self, metadata: dict[str, Any]) -> int | None:
        price_range = metadata.get("priceRange")
        if isinstance(price_range, str):
            dollars = price_range.count("$")
            return dollars or None
        return None

    def _extract_store_id(self, store_url: str) -> str | None:
        path = urlparse(store_url).path.rstrip("/")
        if not path:
            return None
        slug = path.split("/")[-1]
        return slug or None
