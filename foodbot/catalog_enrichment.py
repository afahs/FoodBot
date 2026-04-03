from __future__ import annotations

import math
import re
import statistics
from collections import Counter

from foodbot.catalog_models import AttributeInference, ParsedStore, VegetarianInference


GENERIC_CUISINES = {
    "food",
    "restaurant",
    "restaurants",
    "american",
    "fast food",
    "healthy",
}
CUISINE_RULES: dict[str, tuple[str, ...]] = {
    "Indian": ("paneer", "naan", "tikka", "masala", "biryani", "samosa", "chana", "saag", "dal"),
    "Mediterranean": ("falafel", "shawarma", "gyro", "hummus", "tabbouleh", "kebab"),
    "Mexican": ("burrito", "taco", "quesadilla", "enchilada", "pozole", "al pastor"),
    "Italian": ("pasta", "risotto", "parmigiana", "margherita", "alfredo", "lasagna"),
    "Japanese": ("sushi", "ramen", "udon", "teriyaki", "katsu", "donburi"),
    "Chinese": ("dumpling", "kung pao", "mapo", "chow mein", "fried rice", "szechuan"),
    "Thai": ("pad thai", "green curry", "tom yum", "satay", "larb"),
    "Korean": ("bibimbap", "bulgogi", "kimchi", "tteokbokki", "kimbap"),
    "Vietnamese": ("pho", "banh mi", "bun", "spring roll"),
    "Ethiopian": ("injera", "doro wat", "tibs", "shiro"),
    "Middle Eastern": ("kebab", "shawarma", "falafel", "labneh", "manaeesh"),
    "Burgers": ("burger", "fries", "shake"),
    "Pizza": ("pizza", "calzone", "stromboli"),
    "Sandwiches": ("sandwich", "sub", "panini", "hoagie"),
    "Salads": ("salad", "grain bowl", "caesar"),
}
VEGETARIAN_SECTION_KEYWORDS = (
    "vegetarian",
    "vegan",
    "veggie",
    "plant based",
    "plant-based",
    "meatless",
)
VEGETARIAN_EXPLICIT_KEYWORDS = (
    " vegetarian",
    " vegan",
    "(v)",
    "(vg)",
    "veggie",
    "plant based",
    "plant-based",
    "impossible",
    "beyond ",
)
VEGETARIAN_MAIN_KEYWORDS = (
    "tofu",
    "paneer",
    "falafel",
    "chana",
    "saag",
    "eggplant",
    "aubergine",
    "jackfruit",
    "tempeh",
    "veggie burger",
    "vegetable curry",
    "mushroom burger",
)
LOW_SIGNAL_VEGETARIAN_KEYWORDS = (
    "salad",
    "fries",
    "chips",
    "rice",
    "bread",
    "naan",
    "soup",
    "side",
)
PRICE_TIER_THRESHOLDS = (
    (10.0, 1),
    (18.0, 2),
    (30.0, 3),
)


def infer_attributes(parsed_store: ParsedStore) -> AttributeInference:
    cuisine, secondary_cuisines, cuisine_confidence = _infer_cuisine(parsed_store)
    vegetarian = _infer_vegetarian(parsed_store)
    price_tier, price_confidence = _infer_price_tier(parsed_store)
    confidence_inputs = [value for value in (cuisine_confidence, price_confidence, vegetarian.score) if value > 0]
    confidence = round(sum(confidence_inputs) / len(confidence_inputs), 3) if confidence_inputs else 0.0
    return AttributeInference(
        cuisine=cuisine,
        secondary_cuisines=secondary_cuisines,
        price_tier=price_tier,
        vegetarian=vegetarian,
        confidence=confidence,
    )


def _infer_cuisine(parsed_store: ParsedStore) -> tuple[str | None, list[str], float]:
    explicit = [_normalize_cuisine_label(label) for label in parsed_store.cuisine_labels]
    explicit = [label for label in explicit if label]
    if explicit:
        primary = explicit[0]
        secondary = explicit[1:4]
        confidence = 0.92 if primary.lower() not in GENERIC_CUISINES else 0.7
        return primary, secondary, confidence

    corpus_parts = [parsed_store.name]
    for section in parsed_store.menu_sections:
        corpus_parts.append(section.name)
        for item in section.items[:30]:
            corpus_parts.append(item.name)
            corpus_parts.append(item.description)
    corpus = _normalize_text(" ".join(corpus_parts))

    scores: Counter[str] = Counter()
    for cuisine, keywords in CUISINE_RULES.items():
        for keyword in keywords:
            if keyword in corpus:
                scores[cuisine] += 1

    if not scores:
        return None, [], 0.0

    ranked = [name for name, _ in scores.most_common(3)]
    top_score = scores[ranked[0]]
    confidence = min(0.8, 0.35 + (top_score * 0.12))
    return ranked[0], ranked[1:], round(confidence, 3)


def _normalize_cuisine_label(label: str) -> str | None:
    cleaned = re.sub(r"\s+", " ", label).strip(" ,/")
    if not cleaned:
        return None
    titled = cleaned.title()
    if titled.lower() == "Veggie":
        return "Vegetarian"
    return titled


def _infer_price_tier(parsed_store: ParsedStore) -> tuple[int | None, float]:
    if parsed_store.explicit_price_tier is not None:
        return parsed_store.explicit_price_tier, 1.0

    prices: list[float] = []
    for section in parsed_store.menu_sections:
        for item in section.items:
            if item.price is not None and item.price > 0:
                prices.append(item.price)

    if not prices:
        return None, 0.0

    median_price = statistics.median(prices)
    for threshold, tier in PRICE_TIER_THRESHOLDS:
        if median_price < threshold:
            return tier, 0.7
    return 4, 0.7


def _infer_vegetarian(parsed_store: ParsedStore) -> VegetarianInference:
    section_hits: list[str] = []
    explicit_hits: list[str] = []
    main_hits: list[str] = []
    low_signal_hits: list[str] = []
    total_items = 0

    for section in parsed_store.menu_sections:
        section_text = _normalize_text(section.name)
        if any(keyword in section_text for keyword in VEGETARIAN_SECTION_KEYWORDS):
            section_hits.append(section.name)
        for item in section.items:
            total_items += 1
            item_text = _normalize_text(f"{item.name} {item.description}")
            if any(keyword in item_text for keyword in VEGETARIAN_EXPLICIT_KEYWORDS):
                explicit_hits.append(item.name)
                continue
            if any(keyword in item_text for keyword in VEGETARIAN_MAIN_KEYWORDS):
                main_hits.append(item.name)
                continue
            if any(keyword in item_text for keyword in LOW_SIGNAL_VEGETARIAN_KEYWORDS):
                low_signal_hits.append(item.name)

    score = 0.0
    if section_hits:
        score += min(0.55, 0.38 + (0.08 * len(section_hits)))
    if explicit_hits:
        score += min(0.24, 0.06 * len(explicit_hits))
    if main_hits:
        score += min(0.28, 0.05 * len(main_hits))

    qualifying_count = len(set(explicit_hits + main_hits))
    if total_items and qualifying_count:
        score += min(0.16, qualifying_count / max(8.0, total_items))

    if not section_hits and not explicit_hits and not main_hits and low_signal_hits:
        score = min(0.2, 0.06 * len(low_signal_hits))

    if low_signal_hits and not section_hits and not explicit_hits and not main_hits:
        label = "weak" if score > 0 else "unknown"
    elif score >= 0.75:
        label = "strong"
    elif score >= 0.45:
        label = "medium"
    elif score > 0.0:
        label = "weak"
    else:
        label = "unknown"

    evidence = {
        "section_hits": section_hits[:10],
        "explicit_hits": explicit_hits[:15],
        "main_hits": main_hits[:15],
        "low_signal_hits": low_signal_hits[:15],
        "menu_section_count": len(parsed_store.menu_sections),
        "menu_item_count": total_items,
        "score_components": {
            "section_bonus": round(min(0.55, 0.38 + (0.08 * len(section_hits))) if section_hits else 0.0, 3),
            "explicit_bonus": round(min(0.24, 0.06 * len(explicit_hits)) if explicit_hits else 0.0, 3),
            "main_bonus": round(min(0.28, 0.05 * len(main_hits)) if main_hits else 0.0, 3),
        },
    }
    score = round(max(0.0, min(1.0, score)), 3)
    return VegetarianInference(score=score, label=label, evidence=evidence)


def _normalize_text(value: str) -> str:
    lowered = value.lower()
    lowered = re.sub(r"[^a-z0-9+()' -]+", " ", lowered)
    lowered = re.sub(r"\s+", " ", lowered)
    return lowered.strip()
