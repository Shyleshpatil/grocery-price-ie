#!/usr/bin/env python3
"""Collect SuperValu Ireland prices (one pinned store) to JSON.

Source: public, server-rendered category pages on shop.supervalu.ie for
store rsid 1709 (no login). Each listing page embeds a
``window.__PRELOADED_STATE__`` JSON blob whose ``search.productCardDictionary``
holds the 30 product cards on that page, including brand, shelf price,
unit price, image, category breadcrumb and Real Rewards (loyalty) pricing
(``hasLoyaltyDiscount`` / ``subtotalWithLoyalty`` /
``subtotalWithoutLoyalty``). We parse that embedded state rather than
scraping rendered card markup, which is far more reliable for loyalty
prices: when a Real Rewards price applies, the card's headline ``price``
is the loyalty price and ``subtotalWithoutLoyalty`` is the shelf price,
so shelf and loyalty are taken from those two fields respectively.

Politeness: stdlib only, honest User-Agent, at most ~1 request/second
(request starts are spaced by --delay), no login, no bot-protection
bypass. Pagination follows the site's own ``?page=N&skip=M`` scheme
(30 items/page).

Discovery: the category tree is read from the nav of a seed category
page (``categories/...-id-XXXX`` links). Top-level (O100xxx) pages are
landing pages with no products, so we walk their second-level
(O200xxx) categories under the broad departments in DEPARTMENTS below
(fresh, dairy, bakery, meat, cupboard incl. crisps/snacks and foods of
the world, drinks, frozen, household, ...). Categories are visited
breadth-first (page 1 of every category, then page 2 of every
category, ...) so that if a time/product cap cuts the run short, every
aisle is still represented rather than a few aisles being complete.

Output: JSON list at data/supervalu.json (relative to this repo layout:
../data/supervalu.json from collectors/), one object per product,
deduped by product id (SKU). Progress and a category breakdown are
printed; the output file is also written periodically during the run
so a killed run still leaves usable partial data.
"""

import argparse
import gzip
import html as html_lib
import json
import re
import sys
import time
import urllib.error
import urllib.request
from collections import Counter, deque
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

UA = "grocery-price-ie/0.1 (personal price-comparison project)"
BASE = "https://shop.supervalu.ie"
DEFAULT_RSID = "1709"
SEED_PATH = "/categories/food-cupboard/tins-cans-packets-id-O200295"
PAGE_SIZE = 30

# Broad departments to walk: top-level category slug -> display label.
# Snacks/crisps and world foods live under food-cupboard
# (crisps-snacks-nuts-popcorn, foods-of-the-world), so they are covered.
# Deliberately excluded: baby, beauty/personal care, health & wellness,
# pets, wine/beer/spirits, newsagent/tobacconist.
DEPARTMENTS = [
    ("fruit-vegetables", "Fruit & Vegetables"),
    ("milk-yogurt-butter-eggs", "Milk, Yogurt, Butter & Eggs"),
    ("bakery", "Bakery"),
    ("meat-poultry", "Meat & Poultry"),
    ("fish-seafood", "Fish & Seafood"),
    ("deli-counter", "Deli Counter"),
    ("cheese", "Cheese"),
    ("chilled-food", "Chilled Food"),
    ("food-cupboard", "Food Cupboard"),
    ("drinks", "Drinks"),
    ("frozen-foods", "Frozen Foods"),
    ("household-cleaning", "Household & Cleaning"),
]

# Second-level categories to visit first within their department
# (staples / likely search terms), everything else in nav order.
PRIORITY_SLUGS = [
    "fruit", "vegetables", "potatoes", "salads",
    "fresh-milk", "eggs", "butter-spreads", "yogurts",
    "bread", "fresh-in-store-bakery",
    "chicken-poultry", "beef", "pork", "bacon",
    "crisps-snacks-nuts-popcorn", "foods-of-the-world", "coffee", "tea",
    "tins-cans-packets", "rice-pasta-noodles", "breakfast-cereals",
    "biscuits", "chocolate-sweets", "condiments-table-sauces",
    "packet-sauces-stocks-herbs", "oils",
    "soft-drinks", "juice", "water",
    "frozen-chips-potato-onion-rings", "frozen-vegetables",
    "frozen-poultry", "ice-cream-desserts",
    "laundry", "cleaning", "toilet-rolls", "kitchen-rolls",
]

EURO_RE = re.compile(r"€\s*([0-9]+(?:[.,][0-9]{1,2})?)")
ANCHOR_RE = re.compile(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', re.S)
TAG_RE = re.compile(r"<[^>]+>")
# /categories/<top>/<second>-id-O200295  (nav links are relative, no rsid)
CATEGORY_LINK_RE = re.compile(
    r"^(?:https://shop\.supervalu\.ie)?(?:/sm/pickup/rsid/\d+)?"
    r"/categories/([^/]+)/([^/]+)-id-(O\d+)$"
)
PRODUCT_LINK_RE = re.compile(r"/product/[^\"']*-id-(\d+)$")


def parse_euro(value):
    """'€1.25' -> 1.25 ; ''/None -> None."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return round(float(value), 2)
    m = EURO_RE.search(str(value))
    if not m:
        return None
    return round(float(m.group(1).replace(",", ".")), 2)


def clean_text(text):
    return re.sub(r"\s+", " ", html_lib.unescape(TAG_RE.sub(" ", text or ""))).strip()


def slugify(name):
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return slug or "product"


class Fetcher:
    """Polite fetcher: spaces request starts by `delay` seconds."""

    def __init__(self, delay=1.0, timeout=30):
        self.delay = delay
        self.timeout = timeout
        self.requests = 0
        self.errors = 0
        self._last_start = 0.0

    def fetch(self, url):
        """Return page text, or None on failure (after small retries)."""
        for attempt in range(3):
            wait = self._last_start + self.delay - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last_start = time.monotonic()
            self.requests += 1
            req = urllib.request.Request(url, headers={
                "User-Agent": UA,
                "Accept": "text/html,application/xhtml+xml",
                "Accept-Encoding": "gzip",
                "Accept-Language": "en-IE,en;q=0.9",
            })
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    raw = resp.read()
                    if resp.headers.get("Content-Encoding") == "gzip":
                        raw = gzip.decompress(raw)
                    return raw.decode("utf-8", "replace")
            except urllib.error.HTTPError as e:
                print(f"  HTTP {e.code} for {url}", flush=True)
                if e.code in (403, 404):
                    self.errors += 1
                    return None  # do not retry / do not try to bypass
                if attempt < 2:
                    time.sleep(5 * (attempt + 1))  # 429/5xx: back off
            except Exception as e:  # network error, timeout, ...
                print(f"  {type(e).__name__}: {e} for {url}", flush=True)
                if attempt < 2:
                    time.sleep(5 * (attempt + 1))
        self.errors += 1
        return None


def extract_state(page_html):
    """Parse window.__PRELOADED_STATE__ JSON from a listing page."""
    marker = "window.__PRELOADED_STATE__="
    idx = page_html.find(marker)
    if idx < 0:
        return None
    start = page_html.find("{", idx)
    if start < 0:
        return None
    try:
        state, _ = json.JSONDecoder().raw_decode(page_html[start:])
    except json.JSONDecodeError:
        return None
    return state


def discover_categories(seed_html):
    """Second-level categories under DEPARTMENTS, from the seed page nav.

    Returns list of dicts {top, top_label, slug, label, path} in
    breadth-first visiting order (round-robin across departments,
    priority slugs first within a department).
    """
    wanted = dict(DEPARTMENTS)
    by_top = {top: [] for top, _ in DEPARTMENTS}
    seen = set()
    for href, text in ANCHOR_RE.findall(seed_html):
        m = CATEGORY_LINK_RE.match(href.strip())
        if not m:
            continue
        top, slug, cat_id = m.groups()
        if top not in wanted or not cat_id.startswith("O200"):
            continue
        if cat_id in seen:
            continue
        seen.add(cat_id)
        by_top[top].append({
            "top": top,
            "top_label": wanted[top],
            "slug": slug,
            "label": clean_text(text) or slug.replace("-", " ").title(),
            "path": f"/categories/{top}/{slug}-id-{cat_id}",
            "cat_id": cat_id,
        })

    def priority(cat):
        try:
            return PRIORITY_SLUGS.index(cat["slug"])
        except ValueError:
            return len(PRIORITY_SLUGS)

    for top in by_top:
        # stable sort: priority slugs first, rest keep nav order
        by_top[top].sort(key=priority)

    ordered = []
    queues = [deque(by_top[top]) for top, _ in DEPARTMENTS]
    while any(queues):
        for q in queues:
            if q:
                ordered.append(q.popleft())
    return ordered


def extract_pack_size(name, card):
    """Pack size from the name, e.g. 'Heinz Baked Beans (200 g)' -> '200 g',
    'Batchelors Beans 3 Pack (225 g)' -> '3 Pack (225 g)'."""
    paren = re.search(r"\(([^)]*\d[^)]*)\)\s*$", name)
    multipack = re.search(r"(\d+\s*(?:pack|pk|pc|pcs))\b", name, re.I)
    if paren and multipack and multipack.group(1).lower() not in paren.group(1).lower():
        return f"{multipack.group(1)} ({paren.group(1).strip()})"
    if paren:
        return paren.group(1).strip()
    if multipack:
        return multipack.group(1)
    m = re.search(r"(\d+(?:\.\d+)?\s*(?:kg|g|ml|cl|l))\b", name, re.I)
    if m:
        return m.group(1)
    attrs = card.get("attributes") or {}
    pack = attrs.get("Pack Size")
    unit = attrs.get("Unit")
    if pack:
        pack = pack[0] if isinstance(pack, list) else pack
        unit = (unit[0] if isinstance(unit, list) else unit) if unit else ""
        return f"{pack} {unit}".strip()
    return None


def card_to_product(sku, card, walked_category, product_urls, rsid, checked_date):
    name = clean_text(card.get("name") or "")
    if not name:
        return None

    loyalty_price = None
    loyalty_unit_price = None
    if card.get("hasLoyaltyDiscount"):
        # Headline price is the Real Rewards price; shelf price is the
        # without-loyalty subtotal. Cross-check with a loyaltyBased
        # promotion ("Rewards Price Only €1.25") when present.
        loyalty_price = parse_euro(card.get("subtotalWithLoyalty")) \
            or parse_euro(card.get("price"))
        price = parse_euro(card.get("subtotalWithoutLoyalty")) \
            or parse_euro(card.get("wasPrice"))
        unit_price = (card.get("unitPriceWithoutLoyalty")
                      or card.get("wasUnitPrice") or None)
        loyalty_unit_price = card.get("unitPriceWithLoyalty") \
            or card.get("unitPrice") or None
        if loyalty_price is not None and price is not None \
                and loyalty_price >= price:
            # Inconsistent card: trust neither as a loyalty saving.
            loyalty_price, loyalty_unit_price = None, None
            price = parse_euro(card.get("price"))
            unit_price = card.get("unitPrice") or None
    else:
        price = parse_euro(card.get("price"))
        unit_price = card.get("unitPrice") or None
    if price is None:
        return None

    was_price = parse_euro(card.get("wasPrice"))
    if was_price is not None and was_price <= price:
        was_price = None

    # Category: product's own breadcrumb (minus leading "Grocery/"),
    # falling back to the category we walked to find it.
    category = None
    for entry in (card.get("defaultCategory") or []) + (card.get("categories") or []):
        crumb = (entry.get("categoryBreadcrumb") or "").strip()
        if crumb and crumb != "Grocery":
            category = re.sub(r"^Grocery/", "", crumb)
            break
    if not category:
        category = walked_category

    image = None
    img = card.get("image") or {}
    if isinstance(img, dict):
        image = img.get("default") or img.get("cell") or img.get("details")

    url = product_urls.get(str(sku)) or (
        f"{BASE}/sm/pickup/rsid/{rsid}/product/{slugify(name)}-id-{sku}"
    )

    # Offer end date from a loyalty promotion, when shown. Note this
    # can be a Real Rewards multibuy (e.g. "3 for €10",
    # hasLoyaltyDiscount false, loyalty_price null) rather than a
    # single-item Rewards price, so don't use offer_end alone to
    # imply a loyalty saving; multibuy terms are not captured.
    offer_end = None
    for promo in card.get("promotions") or []:
        if promo.get("loyaltyBased") and promo.get("endDate"):
            offer_end = promo["endDate"]
            break

    return {
        "shop": "SuperValu",
        "id": str(sku),
        "name": name,
        "brand": (card.get("brand") or None),
        "pack_size": extract_pack_size(name, card),
        "price": price,
        "loyalty_price": loyalty_price,
        "unit_price": unit_price,
        "loyalty_unit_price": loyalty_unit_price,
        "was_price": was_price,
        "offer_end": offer_end,
        "category": category,
        "image": image,
        "url": url,
        "store": f"rsid {rsid}",
        "checked_date": checked_date,
    }


def parse_listing(page_html, walked_category, rsid, checked_date):
    """Return (products, total_items) from one category listing page."""
    state = extract_state(page_html)
    if not state:
        return [], None
    search = state.get("search") or {}
    cards = search.get("productCardDictionary") or {}
    ordered_ids = ((search.get("products") or {}).get("category") or [])
    if not ordered_ids:
        ordered_ids = list(cards.keys())
    pagination = ((search.get("pagination") or {}).get("category") or {})
    total = pagination.get("totalItems") or None

    product_urls = {}
    for href, _ in ANCHOR_RE.findall(page_html):
        m = PRODUCT_LINK_RE.search(href.strip())
        if m:
            product_urls[m.group(1)] = href.strip()

    products = []
    for sku in ordered_ids:
        card = cards.get(str(sku))
        if not card:
            continue
        product = card_to_product(
            sku, card, walked_category, product_urls, rsid, checked_date)
        if product:
            products.append(product)
    return products, total


def write_output(path, products):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(products, f, ensure_ascii=False, indent=1)
        f.write("\n")
    tmp.replace(path)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--rsid", default=DEFAULT_RSID,
                        help="SuperValu store id (default 1709)")
    parser.add_argument("--output", default=None,
                        help="output JSON path (default ../data/supervalu.json "
                             "relative to this script)")
    parser.add_argument("--delay", type=float, default=1.0,
                        help="minimum seconds between request starts")
    parser.add_argument("--max-seconds", type=float, default=1500,
                        help="stop starting new pages after this many seconds "
                             "(0 = no time cap)")
    parser.add_argument("--max-products", type=int, default=0,
                        help="stop after collecting this many products "
                             "(0 = no product cap)")
    parser.add_argument("--max-pages-per-category", type=int, default=0,
                        help="cap pages per category (0 = all pages)")
    args = parser.parse_args(argv)

    output = Path(args.output) if args.output else \
        Path(__file__).resolve().parent.parent / "data" / "supervalu.json"
    checked_date = datetime.now(ZoneInfo("Europe/Dublin")).date().isoformat()
    started = time.monotonic()
    fetcher = Fetcher(delay=args.delay)

    seed_url = f"{BASE}/sm/pickup/rsid/{args.rsid}{SEED_PATH}"
    print(f"SuperValu collector: store rsid {args.rsid}, seed {seed_url}",
          flush=True)
    seed_html = fetcher.fetch(seed_url)
    if not seed_html:
        print("ERROR: seed page fetch failed; nothing collected.", flush=True)
        return 1

    categories = discover_categories(seed_html)
    print(f"Discovered {len(categories)} second-level categories under "
          f"{len(DEPARTMENTS)} departments.", flush=True)
    if not categories:
        print("ERROR: no categories discovered in seed page nav.", flush=True)
        return 1

    # Breadth-first queue: (category, next_page, total_items_or_None).
    # The seed page itself is page 1 of tins-cans-packets; reuse it
    # instead of refetching.
    queue = deque((cat, 1, None) for cat in categories)
    seed_cache = {SEED_PATH: seed_html}
    products_by_id = {}
    category_totals = {}
    pages_done = 0
    capped_reason = None

    def elapsed():
        return time.monotonic() - started

    def sorted_products():
        return sorted(products_by_id.values(),
                      key=lambda p: (p["category"], p["name"].lower()))

    while queue:
        if args.max_seconds and elapsed() > args.max_seconds:
            capped_reason = f"time cap {args.max_seconds:.0f}s reached"
            break
        if args.max_products and len(products_by_id) >= args.max_products:
            capped_reason = f"product cap {args.max_products} reached"
            break
        cat, page, total = queue.popleft()
        if args.max_pages_per_category and page > args.max_pages_per_category:
            continue
        if total is not None and (page - 1) * PAGE_SIZE >= total:
            continue

        if page == 1 and cat["path"] in seed_cache:
            page_html = seed_cache.pop(cat["path"])
        else:
            url = f"{BASE}/sm/pickup/rsid/{args.rsid}{cat['path']}"
            if page > 1:
                url += f"?page={page}&skip={(page - 1) * PAGE_SIZE}"
            page_html = fetcher.fetch(url)
            if not page_html:
                continue
        pages_done += 1

        walked = f"{cat['top_label']}/{cat['label']}"
        products, page_total = parse_listing(
            page_html, walked, args.rsid, checked_date)
        if page_total is not None:
            total = page_total
            category_totals[cat["path"]] = total
        new = 0
        for product in products:
            if product["id"] not in products_by_id:
                products_by_id[product["id"]] = product
                new += 1

        # More pages? Trust totalItems when known; otherwise a full
        # page of 30 suggests another page exists.
        has_more = False
        if total is not None:
            has_more = page * PAGE_SIZE < total
        elif len(products) >= PAGE_SIZE:
            has_more = True
        if has_more and products:
            queue.append((cat, page + 1, total))

        if pages_done % 25 == 0:
            print(f"  {pages_done} pages, {fetcher.requests} requests, "
                  f"{len(products_by_id)} products, {elapsed():.0f}s elapsed, "
                  f"{len(queue)} category-pages queued", flush=True)
            write_output(output, sorted_products())

    products = sorted_products()
    write_output(output, products)

    loyalty = sum(1 for p in products if p["loyalty_price"] is not None)
    print(f"\nCollected {len(products)} products "
          f"({loyalty} with a Real Rewards loyalty price) "
          f"from {pages_done} pages / {fetcher.requests} requests "
          f"({fetcher.errors} failed) in {elapsed():.0f}s.")
    if capped_reason:
        print(f"CAPPED: {capped_reason}; {len(queue)} category-pages "
              f"were still queued, so coverage is partial.")
    if category_totals:
        print(f"Sum of category totalItems seen: {sum(category_totals.values())} "
              f"across {len(category_totals)} categories "
              f"(before dedupe; categories overlap).")
    print(f"Wrote {output}")

    print("\nCategory breakdown (by department):")
    by_department = Counter(p["category"].split("/")[0] for p in products)
    for dept, count in by_department.most_common():
        print(f"  {dept}: {count}")
    print("\nCategory breakdown (by second level):")
    by_second = Counter(
        "/".join(p["category"].split("/")[:2]) for p in products)
    for cat_name, count in by_second.most_common():
        print(f"  {cat_name}: {count}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
