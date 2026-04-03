from __future__ import annotations

import html
import json
import re
from typing import Any
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from foodbot.catalog_models import MenuItem, MenuSection, ParsedStore


STORE_LINK_RE = re.compile(r"/(?:en/)?store/")
RAW_STORE_URL_RE = re.compile(r"/(?:en/)?store/[A-Za-z0-9%\\-_/]+(?:\\?[A-Za-z0-9=&_%.-]+)?")
STORE_PATH_PREFIXES = ("/store/", "/en/store/")
DISCOVERY_PATH_MARKERS = ("/restaurants-near-me", "/food-delivery/", "/cuisine/")
INACTIVE_TEXT_MARKERS = (
    "not available on doordash right now",
    "store is not active",
    "temporarily unavailable",
)


def normalize_store_url(raw_url: str) -> str:
    parsed = urlparse(raw_url)
    scheme = parsed.scheme or "https"
    netloc = parsed.netloc or "www.doordash.com"
    path = parsed.path.replace("/en/store/", "/store/")
    return f"{scheme}://{netloc}{path.rstrip('/')}/"


def extract_platform_store_id(store_url: str) -> str | None:
    path_segments = [segment for segment in urlparse(store_url).path.split("/") if segment]
    for segment in reversed(path_segments):
        if segment.isdigit():
            return segment
        match = re.search(r"(\d+)$", segment)
        if match:
            return match.group(1)
    return None


def extract_store_urls_from_html(source_url: str, html_text: str) -> list[str]:
    discovered: list[str] = []
    seen: set[str] = set()

    soup = BeautifulSoup(html_text, "html.parser")
    for anchor in soup.find_all("a", href=True):
        _append_store_url(source_url, anchor["href"].strip(), discovered, seen)

    for raw_match in RAW_STORE_URL_RE.findall(html_text):
        _append_store_url(source_url, raw_match, discovered, seen)

    return discovered


def extract_discovery_urls_from_html(source_url: str, html_text: str) -> list[str]:
    soup = BeautifulSoup(html_text, "html.parser")
    discovered: list[str] = []
    seen: set[str] = set()
    for anchor in soup.find_all("a", href=True):
        href = anchor["href"].strip()
        absolute = urljoin(source_url, href)
        parsed = urlparse(absolute)
        if "doordash.com" not in parsed.netloc:
            continue
        if not any(marker in parsed.path for marker in DISCOVERY_PATH_MARKERS):
            continue
        clean = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
        if clean in seen:
            continue
        seen.add(clean)
        discovered.append(clean)
    return discovered


def parse_store_page(html_text: str, final_url: str, title: str) -> ParsedStore | None:
    soup = BeautifulSoup(html_text, "html.parser")
    body_text = _body_text(soup)
    json_ld_payloads = _extract_json_ld_payloads(soup)
    restaurant_payload = _find_restaurant_payload(json_ld_payloads)
    if not restaurant_payload:
        return None

    menu_sections = _extract_menu_sections(restaurant_payload.get("hasMenu"))
    cuisine_labels = _extract_cuisine_labels(restaurant_payload.get("servesCuisine"))
    platform_store_id = extract_platform_store_id(final_url)
    address = _extract_address(restaurant_payload.get("address"))
    latitude, longitude = _extract_coordinates(restaurant_payload.get("geo"))

    store_payload = dict(restaurant_payload)
    store_payload.pop("hasMenu", None)
    raw_store_payload = {
        "final_url": final_url,
        "title": title,
        "json_ld_restaurant": store_payload,
        "json_ld_count": len(json_ld_payloads),
        "body_excerpt": body_text[:8000],
    }
    raw_menu_payload = {
        "source": "application/ld+json",
        "menu": restaurant_payload.get("hasMenu"),
        "normalized_sections": [section.to_dict() for section in menu_sections],
    }

    return ParsedStore(
        platform_name="doordash",
        platform_store_id=platform_store_id,
        store_url=final_url,
        canonical_store_url=normalize_store_url(final_url),
        name=_clean_text(str(restaurant_payload.get("name") or "").strip()) or _fallback_name_from_title(title),
        address=address,
        latitude=latitude,
        longitude=longitude,
        is_active=not any(marker in body_text.lower() for marker in INACTIVE_TEXT_MARKERS),
        cuisine_labels=cuisine_labels,
        explicit_price_tier=_extract_price_tier(restaurant_payload.get("priceRange")),
        menu_sections=menu_sections,
        raw_store_payload=raw_store_payload,
        raw_menu_payload=raw_menu_payload,
    )


def _body_text(soup: BeautifulSoup) -> str:
    lines = [line.strip() for line in soup.get_text("\n").splitlines()]
    return "\n".join(line for line in lines if line)


def _extract_json_ld_payloads(soup: BeautifulSoup) -> list[Any]:
    payloads: list[Any] = []
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        text = script.string or script.get_text()
        if not text:
            continue
        try:
            payloads.append(json.loads(text))
        except json.JSONDecodeError:
            continue
    return payloads


def _find_restaurant_payload(payloads: list[Any]) -> dict[str, Any]:
    for payload in payloads:
        for node in _iter_nodes(payload):
            node_type = node.get("@type")
            if node_type == "Restaurant":
                return node
            if isinstance(node_type, list) and "Restaurant" in node_type:
                return node
    return {}


def _iter_nodes(value: Any) -> list[dict[str, Any]]:
    nodes: list[dict[str, Any]] = []
    if isinstance(value, dict):
        nodes.append(value)
        for nested in value.values():
            nodes.extend(_iter_nodes(nested))
    elif isinstance(value, list):
        for item in value:
            nodes.extend(_iter_nodes(item))
    return nodes


def _extract_address(address_value: Any) -> str:
    if isinstance(address_value, str):
        return _clean_text(address_value)
    if not isinstance(address_value, dict):
        return ""
    parts = [
        address_value.get("streetAddress"),
        address_value.get("addressLocality"),
        address_value.get("addressRegion"),
        address_value.get("postalCode"),
    ]
    return _clean_text(", ".join(str(part).strip() for part in parts if part))


def _extract_coordinates(geo_value: Any) -> tuple[float | None, float | None]:
    if not isinstance(geo_value, dict):
        return None, None
    try:
        latitude = float(geo_value["latitude"])
        longitude = float(geo_value["longitude"])
    except (KeyError, TypeError, ValueError):
        return None, None
    return latitude, longitude


def _extract_price_tier(price_range: Any) -> int | None:
    if isinstance(price_range, str) and price_range:
        price_tier = price_range.count("$")
        if price_tier:
            return max(1, min(4, price_tier))
    return None


def _extract_cuisine_labels(value: Any) -> list[str]:
    raw_labels: list[str] = []
    if isinstance(value, str):
        raw_labels.extend(re.split(r"[,/]| and ", value))
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, str):
                raw_labels.extend(re.split(r"[,/]| and ", item))

    labels: list[str] = []
    seen: set[str] = set()
    for label in raw_labels:
        cleaned = _clean_text(label)
        if not cleaned:
            continue
        lowered = cleaned.lower()
        if lowered in seen:
            continue
        seen.add(lowered)
        labels.append(cleaned)
    return labels


def _extract_menu_sections(menu_value: Any) -> list[MenuSection]:
    sections: list[MenuSection] = []
    seen: set[tuple[str, tuple[str, ...]]] = set()

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            if "hasMenuItem" in value:
                name = _clean_text(str(value.get("name") or "Menu"))
                items = _extract_menu_items(value.get("hasMenuItem"))
                key = (name.lower(), tuple(item.name.lower() for item in items[:5]))
                if items and key not in seen:
                    seen.add(key)
                    sections.append(MenuSection(name=name or "Menu", items=items))
            for nested in value.values():
                walk(nested)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(menu_value)
    return sections


def _extract_menu_items(value: Any) -> list[MenuItem]:
    items: list[MenuItem] = []
    if isinstance(value, list):
        for item in value:
            if isinstance(item, dict):
                maybe_item = _menu_item_from_dict(item)
                if maybe_item is not None:
                    items.append(maybe_item)
    elif isinstance(value, dict):
        maybe_item = _menu_item_from_dict(value)
        if maybe_item is not None:
            items.append(maybe_item)
    return items


def _append_store_url(source_url: str, raw_href: str, discovered: list[str], seen: set[str]) -> None:
    href = raw_href.replace("\\/", "/").rstrip("\\").strip()
    if not href or not STORE_LINK_RE.search(href):
        return

    absolute = urljoin(source_url, href)
    parsed = urlparse(absolute)
    if "doordash.com" not in parsed.netloc:
        return
    if not parsed.path.startswith(STORE_PATH_PREFIXES):
        return

    normalized = normalize_store_url(absolute)
    if extract_platform_store_id(normalized) is None:
        return
    if normalized in seen:
        return

    seen.add(normalized)
    discovered.append(normalized)


def _menu_item_from_dict(payload: dict[str, Any]) -> MenuItem | None:
    name = _clean_text(str(payload.get("name") or "").strip())
    if not name:
        return None
    description = _clean_text(str(payload.get("description") or "").strip())
    price_text = None
    price = None
    offers = payload.get("offers")
    if isinstance(offers, dict):
        price_text = str(offers.get("price") or "").strip() or None
    elif isinstance(offers, list):
        for offer in offers:
            if isinstance(offer, dict) and offer.get("price"):
                price_text = str(offer["price"]).strip()
                break
    if price_text:
        match = re.search(r"(\d+(?:\.\d+)?)", price_text)
        if match:
            try:
                price = float(match.group(1))
            except ValueError:
                price = None
    return MenuItem(
        name=name,
        description=description,
        price=price,
        price_text=price_text,
    )


def _fallback_name_from_title(title: str) -> str:
    clean_title = _clean_text(title)
    if not clean_title:
        return ""
    return clean_title.split("|", maxsplit=1)[0].replace("Order ", "", 1).strip()


def _clean_text(value: str) -> str:
    cleaned = html.unescape(value)
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned.strip()
