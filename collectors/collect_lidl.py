#!/usr/bin/env python3
"""Collect published Lidl Ireland offer/category prices.

Lidl Ireland does not publish a full grocery catalogue online. It publishes
offer pages (Lidl Plus, Super Savers, Big Brands, seasonal/middle-aisle
campaigns under /c/store/...) and food category landing pages (/h/...),
each embedding product cards as JSON in `data-grid-data` attributes.
This collector reads only those public pages: no login, no bypass,
~1 request/second, honest User-Agent.

Coverage is therefore PARTIAL by design (offers + category highlights,
not the whole range) and must be labelled as such in the app. Prices are
never invented: where Lidl publishes only a Lidl Plus price with no
shelf/regular price, `price` is set to that published price and
`price_note` says the shelf price was not published.

Only items in store on the checked date are kept: future-dated offers
(e.g. next week's Lidl Plus / Super Savers, which Lidl publishes early)
and future-only Lidl Plus prices are skipped and counted, so a price in
the output is a price valid on `checked_date`.

Only grocery-relevant categories are kept (food, drink, household
cleaning/laundry, beauty/body care, pet). Lidl's middle-aisle campaign
pages (tools, clothing, bathroom, fitness, toys...) are still fetched
for discovery, but their non-grocery cards are skipped and counted.

Output: ~/workspace/grocery-price-app/data/lidl.json (list of products)
Schema per product:
  shop, name, brand, pack_size, price (EUR shelf float),
  loyalty_price (Lidl Plus EUR float or null), unit_price (string/null),
  category, section, image, url, checked_date,
  valid_from, valid_to, offer_text, price_note
"""

import html
import json
import re
import time
import urllib.error
import urllib.request
from collections import Counter
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import urljoin

try:
    from zoneinfo import ZoneInfo

    DUBLIN = ZoneInfo("Europe/Dublin")
except Exception:  # pragma: no cover - tzdata missing
    DUBLIN = timezone.utc

BASE = "https://www.lidl.ie"
USER_AGENT = "grocery-price-ie/0.1 (personal price-comparison project)"
DELAY_SECONDS = 1.1  # polite: ~1 request/second
MAX_PAGES = 40
OUT_PATH = Path(__file__).resolve().parent.parent / "data" / "lidl.json"

SEED_URLS = [
    f"{BASE}/c/store/lidl-plus-offers/a10073407",
    f"{BASE}/",
]

# Food & drink category landing pages (/h/...) linked from the homepage
# nav. Non-food categories (tools, clothing, ...) are not collected.
FOOD_CATEGORY_SLUGS = {
    "bakery",
    "cereals-spreads",
    "cheese-dairy-eggs",
    "coffee-tea-cocoa",
    "confectionery-snacks",
    "drinks",
    "fish-seafood",
    "food-cupboard",
    "frozen-food-frozen-food",
    "fruit-vegetables",
    "meat-poultry",
    "oils-condiments-sauces",
    "ready-made-meals",
    "wine-beer-spirits",
}

# Grocery-relevant category prefixes (Lidl "wonCategoryPrimary" paths,
# after stripping "Worlds of need/"). Everything else is middle-aisle
# non-grocery (DIY tools, fashion, sport, toys, appliances...).
GROCERY_CATEGORY_PREFIXES = (
    "Food and near food",
    "Wine, beer, and spirits",
    "Kitchen & Household/Household cleaning",
    "Kitchen & Household/Washing & ironing",
    "Kitchen & Household/Cooking & Baking",
    "Living & Furnishing/Beauty & body care",
    "Pet",
    "Health",
)

GRID_DATA_RE = re.compile(r'data-grid-data="([^"]+)"')
STORE_LINK_RE = re.compile(r'href="(/c/store/[^"#?]+)"')
CATEGORY_LINK_RE = re.compile(r'href="(/h/([^/"]+)/[^"#?]+)"')
PACK_RE = re.compile(
    r"\b(\d+(?:[.,]\d+)?\s?(?:kg|g|ml|cl|l|pack|pk))\b", re.IGNORECASE
)
UNIT_PRICE_RE = re.compile(
    r"€\s?[\d.,]+\s*/\s*(?:kg|g|l|ml|each|100\s?g|100\s?ml)", re.IGNORECASE
)


def today_dublin() -> date:
    return datetime.now(DUBLIN).date()


def fetch(url: str) -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept-Language": "en-IE,en;q=0.9",
            "Accept": "text/html",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        charset = resp.headers.get_content_charset() or "utf-8"
        return resp.read().decode(charset, errors="ignore")


def discover_pages(seed_html: dict) -> list:
    """Offer pages (/c/store/*) + food category pages (/h/*) from seeds."""
    store_pages, category_pages = set(), set()
    for page_html in seed_html.values():
        for path in STORE_LINK_RE.findall(page_html):
            store_pages.add(urljoin(BASE, path))
        for path, slug in CATEGORY_LINK_RE.findall(page_html):
            if slug in FOOD_CATEGORY_SLUGS:
                category_pages.add(urljoin(BASE, path))
    # Lidl Plus first, then the other offer pages, then categories,
    # then the homepage itself (its cards are usually duplicates).
    ordered = [SEED_URLS[0]]
    ordered += sorted(store_pages - {SEED_URLS[0]})
    ordered += sorted(category_pages)
    ordered += [SEED_URLS[1]]
    seen, pages = set(), []
    for url in ordered:
        if url not in seen:
            seen.add(url)
            pages.append(url)
    return pages[:MAX_PAGES]


def price_dict(node) -> dict:
    """Normalise Lidl's price nodes.

    currentPrice is flat: {"price": 8.99, "oldPrice": ..., ...}
    currentLidlPlusPrice is nested: {"price": {"price": 0.49, ...},
    "lidlPlusText": "With Lidl Plus", "highlightText": "-55%"}
    """
    if not isinstance(node, dict):
        return {}
    inner = node.get("price")
    return inner if isinstance(inner, dict) else node


def as_float(value):
    return float(value) if isinstance(value, (int, float)) else None


def epoch_to_date(value):
    if not isinstance(value, (int, float)):
        return None
    return datetime.fromtimestamp(value, DUBLIN).date()


def iso_date(value):
    """Date part of an ISO timestamp string, or None."""
    if isinstance(value, str) and len(value) >= 10:
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return None
    return None


def clean_name(obj: dict, brand) -> str:
    name = (obj.get("fullTitle") or obj.get("title") or "").strip()
    name = re.sub(r"\s+", " ", name)
    # Lidl sometimes duplicates the brand: "FINISH FINISH All In 1 Tabs".
    if brand and name.lower().startswith(f"{brand} {brand}".lower()):
        name = name[len(brand) + 1 :].strip()
    return name


def extract_pack_size(name: str, description: str):
    match = PACK_RE.search(name)
    if match:
        return match.group(1).replace(" ", "").lower()
    if description:
        # Only trust a size that leads the description ("750ml | Alc...")
        # or a pot size ("20G per 200G Pot"); avoid e.g. protein grams
        # and "150kg weight capacity" on non-food items.
        match = re.match(r"\s*(\d+(?:[.,]\d+)?\s?(?:kg|g|ml|cl|l))\b", description, re.I)
        if match:
            return match.group(1).replace(" ", "").lower()
        match = re.search(r"\bper\s+(\d+(?:[.,]\d+)?\s?(?:kg|g|ml|l))\s+pot\b", description, re.I)
        if match:
            return match.group(1).replace(" ", "").lower() + " pot"
        match = re.search(r"\b(\d+)\s+piece\s+set\b", description, re.I)
        if match:
            return f"{match.group(1)} piece"
    return None


def extract_unit_price(*price_nodes, description=""):
    for node in price_nodes:
        base = (node or {}).get("basePrice") or {}
        text = base.get("text") if isinstance(base, dict) else None
        # basePrice.text is usually a return-deposit note, not a unit
        # price; only keep it if it really looks like €x/unit.
        if text and UNIT_PRICE_RE.search(text):
            return text.strip()
    if description:
        match = UNIT_PRICE_RE.search(description)
        if match:
            return match.group(0)
    return None


def parse_product(obj: dict, page_url: str, checked: date, skipped: Counter):
    """Return a product dict, or None (counting the skip reason)."""
    name_brand = (obj.get("brand") or {}).get("name")
    name = clean_name(obj, name_brand)
    if not name:
        skipped["no_name"] += 1
        return None

    # --- validity: only prices in store on the checked date ---
    store_start = epoch_to_date(obj.get("storeStartDate"))
    store_end = epoch_to_date(obj.get("storeEndDate"))
    badges = ((obj.get("stockAvailability") or {}).get("badgeInfo") or {}).get(
        "badges"
    ) or []
    if store_start and store_start > checked:
        skipped["future_offer_not_yet_in_store"] += 1
        return None
    if any("FUTURE" in (b.get("type") or "") for b in badges):
        skipped["future_offer_not_yet_in_store"] += 1
        return None
    if store_end and store_end < checked:
        skipped["expired_offer"] += 1
        return None

    # --- prices ---
    regions = obj.get("regionsPrices") or {}
    region = next(iter(regions.values()), {}) if isinstance(regions, dict) else {}
    if not isinstance(region, dict):
        region = {}
    current = price_dict(region.get("currentPrice"))
    lidl_plus_node = region.get("currentLidlPlusPrice") or {}
    lidl_plus = price_dict(lidl_plus_node)
    top_price = price_dict(obj.get("price"))

    loyalty_price = as_float(lidl_plus.get("price"))
    if loyalty_price is None and obj.get("lidlPlus"):
        first = obj["lidlPlus"][0] if isinstance(obj["lidlPlus"], list) else {}
        loyalty_price = as_float(price_dict(first).get("price"))

    # Shelf (non-Lidl-Plus) price, in order of trust:
    # 1. currentPrice - the regular price Lidl publishes alongside.
    # 2. top-level price, when it is not just the Lidl Plus price.
    # 3. the crossed-out old/deleted price on the Lidl Plus offer
    #    (verified on product pages: "Lemons €1.09, With Lidl Plus €0.49").
    shelf = as_float(current.get("price"))
    price_note = None
    if shelf is None:
        top = as_float(top_price.get("price"))
        if top is not None and top != loyalty_price:
            shelf = top
    if shelf is None and loyalty_price is not None:
        old = as_float(lidl_plus.get("oldPrice"))
        if old is None:
            old = as_float((lidl_plus.get("discount") or {}).get("deletedPrice"))
        if old is not None and old != loyalty_price:
            shelf = old
    if shelf is not None and loyalty_price is not None and loyalty_price > shelf:
        # A Lidl Plus price above the supposed shelf price means that
        # "currentPrice" record is not the displayed regular price
        # (seen on multibuy items whose product page shows only
        # "With Lidl Plus €4.99"). Trust the displayed Lidl Plus price.
        shelf = None
    if shelf is None and loyalty_price is not None:
        # Only a Lidl Plus price is published (e.g. "With Lidl Plus
        # €3.49", no regular price). Use it as the price, labelled.
        shelf = loyalty_price
        price_note = "shelf price not published; Lidl Plus price shown"
    if shelf is None:
        # Includes future-only Lidl Plus prices (not valid today).
        if region.get("futureLidlPlusPrices"):
            skipped["future_lidl_plus_price_only"] += 1
        else:
            skipped["no_published_price"] += 1
        return None

    price_end = iso_date(current.get("endDate")) or iso_date(lidl_plus.get("endDate"))
    if price_end and price_end < checked:
        skipped["expired_offer"] += 1
        return None

    keyfacts = obj.get("keyfacts") or {}
    description = re.sub(r"<[^>]+>", " ", keyfacts.get("description") or "")
    description = html.unescape(re.sub(r"\s+", " ", description)).strip()

    category = keyfacts.get("wonCategoryPrimary") or obj.get("category") or ""
    category = category.replace("Worlds of need/", "").strip() or None
    if not category or not category.startswith(GROCERY_CATEGORY_PREFIXES):
        skipped["non_grocery_category"] += 1
        return None
    section = obj.get("listName") or page_url.replace(BASE, "")
    canonical = obj.get("canonicalUrl") or obj.get("canonicalPath")
    offer_text = None
    if isinstance(lidl_plus_node, dict):
        offer_text = lidl_plus_node.get("highlightText")
    if not offer_text:
        offer_text = (lidl_plus.get("discount") or {}).get("discountText")

    return {
        "shop": "Lidl",
        "name": name,
        "brand": name_brand,
        "pack_size": extract_pack_size(name, description),
        "price": round(shelf, 2),
        "loyalty_price": round(loyalty_price, 2) if loyalty_price is not None else None,
        "unit_price": extract_unit_price(current, lidl_plus, top_price, description=description),
        "category": category,
        "section": section,
        "image": obj.get("image"),
        "url": urljoin(BASE, canonical) if canonical else page_url,
        "checked_date": checked.isoformat(),
        "valid_from": store_start.isoformat() if store_start else None,
        "valid_to": (store_end or price_end).isoformat() if (store_end or price_end) else None,
        "offer_text": offer_text,
        "price_note": price_note,
    }


def main() -> int:
    checked = today_dublin()
    skipped = Counter()
    page_counts = {}

    # Fetch seeds first (for discovery), then every discovered page.
    html_by_url = {}
    for url in SEED_URLS:
        if html_by_url:
            time.sleep(DELAY_SECONDS)
        try:
            html_by_url[url] = fetch(url)
        except (urllib.error.URLError, TimeoutError) as exc:
            print(f"WARN seed failed {url}: {exc}")
    pages = discover_pages(html_by_url)
    print(f"Discovered {len(pages)} pages to collect")

    raw = 0
    products = {}
    deadline = time.monotonic() + 1200
    for url in pages:
        if time.monotonic() > deadline:
            print('note: time cap reached; returning partial data')
            break
        if url not in html_by_url:
            time.sleep(DELAY_SECONDS)
            try:
                html_by_url[url] = fetch(url)
            except (urllib.error.URLError, TimeoutError) as exc:
                print(f"WARN page failed {url}: {exc}")
                page_counts[url] = 0
                continue
        cards = GRID_DATA_RE.findall(html_by_url[url])
        kept = 0
        for card in cards:
            raw += 1
            try:
                obj = json.loads(html.unescape(card))
            except json.JSONDecodeError:
                skipped["unparseable_card"] += 1
                continue
            product = parse_product(obj, url, checked, skipped)
            if product is None:
                continue
            kept += 1
            key = (product["name"].lower(), product["price"])
            existing = products.get(key)
            if existing is None:
                products[key] = product
            else:
                # Same name+price seen again: fill any missing fields.
                for field, value in product.items():
                    if existing.get(field) in (None, "") and value not in (None, ""):
                        existing[field] = value
        page_counts[url] = kept
        print(f"{url}  cards={len(cards)} kept={kept}", flush=True)
        if products:
            OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
            OUT_PATH.write_text(json.dumps(sorted(products.values(), key=lambda p: ((p["category"] or ""), p["name"].lower())), indent=2, ensure_ascii=False) + "\n")

    result = sorted(
        products.values(), key=lambda p: ((p["category"] or ""), p["name"].lower())
    )
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n")

    print(f"\nWrote {len(result)} products to {OUT_PATH}")
    print(f"Raw cards seen: {raw}; skipped: {dict(skipped)}")
    print(
        "With Lidl Plus price:",
        sum(1 for p in result if p["loyalty_price"] is not None),
        "| Lidl-Plus-only (no shelf published):",
        sum(1 for p in result if p["price_note"]),
        "| with pack_size:",
        sum(1 for p in result if p["pack_size"]),
        "| with unit_price:",
        sum(1 for p in result if p["unit_price"]),
    )
    print("By section:", dict(Counter(p["section"] for p in result).most_common()))
    print("By category:", dict(Counter(p["category"] for p in result).most_common(15)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
