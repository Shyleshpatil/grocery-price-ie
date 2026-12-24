#!/usr/bin/env python3
"""Aldi Ireland price collector for the grocery-price-ie app.

Walks the leaf (subcategory) pages of aldi.ie/products and extracts every
product tile: brand, name, pack size, price, unit (comparison) price, image,
URL. Output: JSON list at ../data/aldi.json (relative to this file).

Design notes (verified against aldi.ie markup, 2026-12-23):
- Category tree is discovered from the nav links on https://www.aldi.ie/products
  (/products/<department>/<subcategory>/k/<id>). A hardcoded snapshot of that
  tree is kept as a fallback if discovery finds too little.
- Cross-cutting departments (food, savers, specially-selected,
  higher-protein-food-drink, vegetarian-plant-based) are skipped: their
  products also appear under a real department, and walking them would only
  add duplicates with worse category labels.
- Listing pages are server-rendered, 30 tiles/page, ?page=N pagination.
  Product tile markup uses stable data-test attributes
  (product-tile__brandname / __name / __unit-of-measurement /
  __comparison-price / __price), which is what the parser keys on.
- Aldi has no loyalty scheme, so loyalty_price is always null. A was_price
  is captured when a tile shows a discount.
- Polite by design: honest User-Agent, ~1 request/second, no login, no
  bypass attempts. On HTTP 403/429 the run aborts immediately (that IP is
  being refused; retrying would just hammer) and any existing data file is
  left untouched.

Known environment result: GitHub Actions runners get HTTP 200 (smoke test
2026-12-23); some datacentre IPs get Akamai 403. Run from GitHub Actions or
a home connection.

Usage:
    python3 collect_aldi.py [--out PATH] [--max-requests N]
                            [--max-pages-per-category N] [--delay SECONDS]
                            [--limit-categories N]   (smoke runs)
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
from collections import Counter
from datetime import date
from pathlib import Path

BASE = "https://www.aldi.ie"
USER_AGENT = "grocery-price-ie/0.1 (personal price-comparison project)"

# Departments that merely re-list products from real departments.
SKIP_DEPARTMENTS = {
    "food",
    "savers",
    "specially-selected",
    "higher-protein-food-drink",
    "vegetarian-plant-based",
}

# Walk food departments first so that, when a product appears in several
# categories, the first (most meaningful) category label wins on dedupe.
DEPARTMENT_ORDER = [
    "fresh-food",
    "bakery",
    "chilled-food",
    "food-cupboard",
    "drinks",
    "frozen-food",
    "alcohol",
    "christmas-new-year",
    "baby-toddler",
    "health-beauty",
    "home-essentials",
    "pet-care",
    "specialbuys",
]

# Snapshot of the leaf-category tree from aldi.ie/products (2026-12-18/23),
# used only if live discovery fails. Discovery is the primary source.
FALLBACK_LEAF_CATEGORIES = [
    "/products/alcohol/beers-ciders/k/1588161416978080001",
    "/products/alcohol/no-low-alcohol/k/1588161416978080008",
    "/products/alcohol/port-sherry-fortified-wine/k/1588161416978080007",
    "/products/alcohol/prosecco-champagne-sparkling-wine/k/1588161416978080006",
    "/products/alcohol/red-wine/k/1588161416978080003",
    "/products/alcohol/rose-wine/k/1588161416978080004",
    "/products/alcohol/spirits-liqueurs/k/1588161416978080002",
    "/products/alcohol/white-wine/k/1588161416978080005",
    "/products/baby-toddler/baby-food-pouches-pots/k/1588161416978082001",
    "/products/baby-toddler/baby-formula/k/1588161416978082003",
    "/products/baby-toddler/baby-snacks-finger-food/k/1588161416978082002",
    "/products/baby-toddler/nappies/k/1588161416978082004",
    "/products/baby-toddler/wipes-creams-nappy-sacks/k/1588161416978082005",
    "/products/bakery/bagels/k/1588161416978074008",
    "/products/bakery/bread-rolls/k/1588161416978074002",
    "/products/bakery/bread/k/1588161416978074001",
    "/products/bakery/breakfast-pastries/k/1588161416978074005",
    "/products/bakery/cakes/k/1588161416978074003",
    "/products/bakery/scones-teacakes/k/1588161416978074006",
    "/products/bakery/sweet-treats/k/1588161416978074004",
    "/products/bakery/wraps-naans-pittas-thins/k/1588161416978074007",
    "/products/chilled-food/cheese/k/1588161416978076004",
    "/products/chilled-food/chilled-desserts/k/1588161416978076006",
    "/products/chilled-food/chilled-meats/k/1588161416978076011",
    "/products/chilled-food/dairy/k/1588161416978076002",
    "/products/chilled-food/eggs/k/1588161416978076003",
    "/products/chilled-food/food-to-go/k/1588161416978076013",
    "/products/chilled-food/meat-substitutes/k/1588161421882054",
    "/products/chilled-food/milk/k/1588161416978076001",
    "/products/chilled-food/party-food-pies-salads/k/1588161416978076012",
    "/products/chilled-food/pizza-pasta-garlic-bread/k/1588161416978076008",
    "/products/chilled-food/ready-meals/k/1588161416978076007",
    "/products/chilled-food/sides-starters/k/1588161416978076009",
    "/products/chilled-food/soups/k/1588161416978076010",
    "/products/chilled-food/yogurts/k/1588161416978076005",
    "/products/christmas-new-year/cheeseboard/k/1588161427774149",
    "/products/christmas-new-year/christmas-new-year/k/1588161427774147",
    "/products/christmas-new-year/desserts-sweet-treats/k/1588161427774153",
    "/products/christmas-new-year/drinks/k/1588161427774154",
    "/products/christmas-new-year/mains/k/1588161427774151",
    "/products/christmas-new-year/party-food/k/1588161427774148",
    "/products/christmas-new-year/sides-trimmings-sauces/k/1588161427774152",
    "/products/christmas-new-year/starters/k/1588161427774150",
    "/products/christmas-new-year/turkey/k/1588161439063067",
    "/products/christmas-new-year/vegan/k/1588161427774157",
    "/products/christmas-new-year/vegetarian/k/1588161427774156",
    "/products/drinks/coffee/k/1588161416978079002",
    "/products/drinks/hot-chocolate-malted-drinks/k/1588161416978079003",
    "/products/drinks/soft-drinks-juices/k/1588161416978079004",
    "/products/drinks/tea/k/1588161416978079001",
    "/products/drinks/tonic-mixers/k/1588161416978079006",
    "/products/drinks/water/k/1588161416978079005",
    "/products/food-cupboard/biscuits-crackers/k/1588161416978078001",
    "/products/food-cupboard/cereals-snack-bars/k/1588161416978078002",
    "/products/food-cupboard/chocolate-sweets/k/1588161416978078003",
    "/products/food-cupboard/crisps-snacks/k/1588161416978078004",
    "/products/food-cupboard/desserts/k/1588161416978078005",
    "/products/food-cupboard/herbs-spices/k/1588161416978078007",
    "/products/food-cupboard/jams-spreads-syrups/k/1588161416978078006",
    "/products/food-cupboard/rice-pasta-noodles/k/1588161416978078008",
    "/products/food-cupboard/sauces-oils-dressings/k/1588161416978078010",
    "/products/food-cupboard/seeds-nuts-dried-fruits/k/1588161416978078009",
    "/products/food-cupboard/sugar-home-baking/k/1588161416978078011",
    "/products/food-cupboard/tins-cans-packets/k/1588161416978078012",
    "/products/fresh-food/bacon-sausages/k/1588161416978075007",
    "/products/fresh-food/beef/k/1588161416978075005",
    "/products/fresh-food/breaded-fish-fishcakes/k/1588161416978075013",
    "/products/fresh-food/fish/k/1588161416978075011",
    "/products/fresh-food/fruit/k/1588161416978075001",
    "/products/fresh-food/game-venison/k/1588161416978075009",
    "/products/fresh-food/lamb/k/1588161416978075008",
    "/products/fresh-food/pork-ham/k/1588161416978075006",
    "/products/fresh-food/poultry/k/1588161416978075004",
    "/products/fresh-food/pudding-stuffing/k/1588161416978075010",
    "/products/fresh-food/seafood-prawns/k/1588161416978075012",
    "/products/fresh-food/stir-fry-vegetables-sauce-noodles/k/1588161416978075003",
    "/products/fresh-food/vegetables/k/1588161416978075002",
    "/products/frozen-food/chips-potato/k/1588161416978081003",
    "/products/frozen-food/fish-seafood/k/1588161416978081002",
    "/products/frozen-food/frozen-vegetarian-food/k/1588161421882053",
    "/products/frozen-food/fruit-smoothies/k/1588161416978081008",
    "/products/frozen-food/ice-cream-desserts/k/1588161416978081009",
    "/products/frozen-food/meat-poultry/k/1588161416978081001",
    "/products/frozen-food/party-food-snacks-pies/k/1588161416978081007",
    "/products/frozen-food/pizzas-garlic-bread/k/1588161416978081006",
    "/products/frozen-food/ready-meals/k/1588161416978081005",
    "/products/frozen-food/vegetables-sides/k/1588161416978081004",
    "/products/health-beauty/bath-shower-soap/k/1588161416978083001",
    "/products/health-beauty/bladder-weakness/k/1588161416978083002",
    "/products/health-beauty/cotton-wool-buds/k/1588161416978083003",
    "/products/health-beauty/dental-care/k/1588161416978083004",
    "/products/health-beauty/deodorants/k/1588161416978083005",
    "/products/health-beauty/medicine/k/1588161416978083010",
    "/products/health-beauty/period-products/k/1588161416978083006",
    "/products/health-beauty/shampoo-hair-care/k/1588161416978083008",
    "/products/health-beauty/shaving-hair-removal/k/1588161416978083009",
    "/products/health-beauty/skin-care/k/1588161416978083007",
    "/products/health-beauty/vitamins-supplements/k/1588161416978083011",
    "/products/home-essentials/air-fresheners/k/1588161416978084009",
    "/products/home-essentials/batteries/k/1588161416978084010",
    "/products/home-essentials/candles-reed-diffusers/k/1588161416978084011",
    "/products/home-essentials/carrier-bags/k/1588161416978084012",
    "/products/home-essentials/dishwashing/k/1588161416978084003",
    "/products/home-essentials/flowers/k/1588161416978084001",
    "/products/home-essentials/food-bags-foil-cling-film/k/1588161416978084004",
    "/products/home-essentials/house-cleaning/k/1588161416978084005",
    "/products/home-essentials/laundry/k/1588161416978084006",
    "/products/home-essentials/toilet-roll-kitchen-roll-tissues/k/1588161416978084007",
    "/products/pet-care/cat-food/k/1588161416978085001",
    "/products/pet-care/cat-litter/k/1588161416978085003",
    "/products/pet-care/cat-treats/k/1588161416978085002",
    "/products/pet-care/dog-accessories/k/1588161416978085006",
    "/products/pet-care/dog-food/k/1588161416978085004",
    "/products/pet-care/dog-treats/k/1588161416978085005",
    "/products/specialbuys/clothing/k/1588161418944159",
    "/products/specialbuys/electricals/k/1588161418944161",
    "/products/specialbuys/garden/k/1588161418944166",
    "/products/specialbuys/gifts-for-grown-ups/k/1588161418944150",
    "/products/specialbuys/gifts-for-kids/k/1588161418944151",
    "/products/specialbuys/gifts-for-pets/k/1588161418944152",
    "/products/specialbuys/health-and-beauty/k/1588161418944162",
    "/products/specialbuys/hobbies-and-crafts/k/1588161418944163",
    "/products/specialbuys/home-gifts/k/1588161418944153",
    "/products/specialbuys/home/k/1588161418944164",
    "/products/specialbuys/kitchen/k/1588161418944165",
    "/products/specialbuys/motoring-and-travel/k/1588161418944167",
    "/products/specialbuys/pets/k/1588161418943103",
    "/products/specialbuys/plants-flowers/k/1588161416584090",
    "/products/specialbuys/sports-and-leisure/k/1588161418944168",
    "/products/specialbuys/stationary/k/1588161435234145",
    "/products/specialbuys/toys/k/1588161418944169",
]

CATEGORY_LINK_RE = re.compile(r'href="(/products/([a-z0-9-]+)(?:/([a-z0-9-]+))?/k/\d+)"')
TILE_SPLIT_RE = re.compile(r'(?=<div id="product-tile-)')
TILE_ID_RE = re.compile(r'<div id="product-tile-(\d+)"')
PRODUCT_LINK_RE = re.compile(r'href="(/product/[^"]+)"')
IMAGE_RE = re.compile(r'<img class="base-image"[^>]*\bsrc="([^"]+)"')
PAGE_LINK_RE = re.compile(r'[?&]page=(\d+)')
EURO_RE = re.compile(r"€\s*([\d,]+\.\d{2})")


def field_re(test_name):
    """Regex for the <p> text inside a data-test element of a product tile."""
    return re.compile(
        r'data-test="%s"[^>]*>(?:<!---->)?\s*(?:<p[^>]*>([^<]*)</p>)?' % re.escape(test_name)
    )


BRAND_RE = field_re("product-tile__brandname")
NAME_RE = field_re("product-tile__name")
PACK_RE = field_re("product-tile__unit-of-measurement")
UNIT_PRICE_RE = field_re("product-tile__comparison-price")
PRICE_BLOCK_RE = re.compile(r'data-test="product-tile__price">(.*?)</a>', re.S)
DISCOUNTED_RE = re.compile(r'base-price__discounted"[^>]*>\s*€\s*([\d,]+\.\d{2})')
WAS_PRICE_RE = re.compile(r'base-price__was-price">.*?<del[^>]*>\s*€\s*([\d,]+\.\d{2})', re.S)


class BlockedError(RuntimeError):
    """The site refused this client (403/429). Abort, don't retry."""


class Fetcher:
    def __init__(self, delay=1.0, max_requests=700):
        self.delay = delay
        self.max_requests = max_requests
        self.requests_made = 0
        self._last_request_at = 0.0

    def fetch(self, url):
        """GET url as text. Retries transient failures; aborts on 403/429."""
        if self.requests_made >= self.max_requests:
            raise RuntimeError(f"request cap reached ({self.max_requests})")
        last_error = None
        for attempt in range(3):
            wait = self.delay - (time.monotonic() - self._last_request_at)
            if wait > 0:
                time.sleep(wait)
            self._last_request_at = time.monotonic()
            self.requests_made += 1
            request = urllib.request.Request(
                url,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "text/html,application/xhtml+xml",
                    "Accept-Language": "en-IE,en;q=0.9",
                    "Accept-Encoding": "gzip",
                },
            )
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    raw = response.read()
                    if response.headers.get("Content-Encoding") == "gzip":
                        raw = gzip.decompress(raw)
                    return raw.decode("utf-8", errors="replace")
            except urllib.error.HTTPError as error:
                if error.code in (403, 429):
                    raise BlockedError(
                        f"HTTP {error.code} from {url} — this IP/client is being "
                        "refused by Aldi (Akamai). Not retrying. Run from GitHub "
                        "Actions or a home connection instead."
                    ) from error
                if error.code == 404:
                    return ""  # stale category link; caller treats as empty
                last_error = error
            except (urllib.error.URLError, TimeoutError, OSError) as error:
                last_error = error
            if attempt < 2:
                time.sleep(5 * (attempt + 1))
        raise RuntimeError(f"failed to fetch {url}: {last_error}")


def clean_text(value):
    if value is None:
        return None
    value = html_lib.unescape(value).strip()
    return value or None


def humanise(slug):
    return " ".join(word.capitalize() for word in slug.split("-"))


def category_label(path):
    """'/products/fresh-food/vegetables/k/123' -> 'Fresh Food / Vegetables'."""
    parts = [p for p in path.split("/") if p]
    # parts: ['products', department, subcategory?, 'k', id]
    slugs = parts[1:-2] if len(parts) >= 4 else parts[1:]
    labels = []
    for slug in slugs:
        label = humanise(slug)
        if not labels or labels[-1] != label:
            labels.append(label)
    return " / ".join(labels)


def discover_categories(fetcher):
    """Return ordered leaf-category paths, discovered from /products nav."""
    page = fetcher.fetch(BASE + "/products")
    leaves = {}
    departments_with_leaves = set()
    top_level = {}
    for path, department, subcategory in CATEGORY_LINK_RE.findall(page):
        if department in SKIP_DEPARTMENTS:
            continue
        if subcategory:
            leaves[path] = department
            departments_with_leaves.add(department)
        else:
            top_level[path] = department
    # A department with no subcategories in the nav is walked as-is.
    for path, department in top_level.items():
        if department not in departments_with_leaves:
            leaves[path] = department

    if len(leaves) < 20:
        print(
            f"warning: live discovery found only {len(leaves)} categories; "
            "using hardcoded fallback tree",
            file=sys.stderr,
        )
        leaves = {
            path: path.split("/")[2] for path in FALLBACK_LEAF_CATEGORIES
        }

    def sort_key(item):
        path, department = item
        rank = (
            DEPARTMENT_ORDER.index(department)
            if department in DEPARTMENT_ORDER
            else len(DEPARTMENT_ORDER)
        )
        return (rank, path)

    return [path for path, _ in sorted(leaves.items(), key=sort_key)]


def parse_tiles(page_html, category, checked_date):
    """Extract product dicts from one listing page."""
    products = []
    for chunk in TILE_SPLIT_RE.split(page_html)[1:]:
        id_match = TILE_ID_RE.search(chunk)
        link_match = PRODUCT_LINK_RE.search(chunk)
        if not id_match or not link_match:
            continue
        name_match = NAME_RE.search(chunk)
        name = clean_text(name_match.group(1)) if name_match else None
        if not name:
            continue

        price = None
        was_price = None
        block_match = PRICE_BLOCK_RE.search(chunk)
        if block_match:
            block = block_match.group(1)
            discounted = DISCOUNTED_RE.search(block)
            was = WAS_PRICE_RE.search(block)
            if discounted:
                price = float(discounted.group(1).replace(",", ""))
            else:
                # Regular price; exclude any was-price amount.
                block_without_was = re.sub(
                    r'<span class="base-price__was-price">.*?</span>', "", block, flags=re.S
                )
                regular = EURO_RE.search(block_without_was)
                if regular:
                    price = float(regular.group(1).replace(",", ""))
            if was:
                was_price = float(was.group(1).replace(",", ""))
        if price is None:
            continue  # a tile without a price is not usable price data

        brand_match = BRAND_RE.search(chunk)
        pack_match = PACK_RE.search(chunk)
        unit_match = UNIT_PRICE_RE.search(chunk)
        image_match = IMAGE_RE.search(chunk)

        unit_price = clean_text(unit_match.group(1)) if unit_match else None
        if unit_price:
            unit_price = unit_price.strip("()").strip() or None

        products.append(
            {
                "shop": "Aldi",
                "id": id_match.group(1),
                "name": name,
                "brand": clean_text(brand_match.group(1)) if brand_match else None,
                "pack_size": clean_text(pack_match.group(1)) if pack_match else None,
                "price": price,
                "loyalty_price": None,
                "was_price": was_price,
                "unit_price": unit_price,
                "category": category,
                "image": html_lib.unescape(image_match.group(1)) if image_match else None,
                "url": BASE + link_match.group(1),
                "checked_date": checked_date,
            }
        )
    return products


def collect(fetcher, max_pages_per_category, limit_categories=None, deadline=None, on_progress=None):
    checked_date = date.today().isoformat()
    categories = discover_categories(fetcher)
    if limit_categories:
        categories = categories[:limit_categories]
    print(f"walking {len(categories)} leaf categories")

    products_by_id = {}
    capped = []
    for path in categories:
        if deadline and time.monotonic() > deadline:
            print('note: time cap reached; returning partial data')
            break
        label = category_label(path)
        page_number = 1
        max_page = 1
        category_new = 0
        while page_number <= max_page:
            if deadline and time.monotonic() > deadline:
                print('note: time cap reached mid-category; returning partial data')
                if on_progress and products_by_id:
                    on_progress(sorted(products_by_id.values(), key=lambda p: (p["category"], p["name"].lower())))
                return sorted(products_by_id.values(), key=lambda p: (p["category"], p["name"].lower()))
            if page_number > max_pages_per_category:
                capped.append(path)
                break
            url = f"{BASE}{path}?page={page_number}"
            page_html = fetcher.fetch(url)
            if page_number == 1 and page_html:
                page_numbers = [int(n) for n in PAGE_LINK_RE.findall(page_html)]
                if page_numbers:
                    max_page = max(page_numbers)
            tiles = parse_tiles(page_html, label, checked_date) if page_html else []
            new_tiles = [t for t in tiles if t["id"] not in products_by_id]
            for tile in new_tiles:
                products_by_id[tile["id"]] = tile
            category_new += len(new_tiles)
            if not tiles or (page_number > 1 and not new_tiles):
                break
            page_number += 1
        print(f"  {label}: +{category_new} new (total {len(products_by_id)})", flush=True)
        if on_progress:
            on_progress(sorted(products_by_id.values(), key=lambda p: (p["category"], p["name"].lower())))

    if capped:
        print(f"note: page cap hit for {len(capped)} categories: {capped}")
    return sorted(products_by_id.values(), key=lambda p: (p["category"], p["name"].lower()))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--out",
        type=Path,
        default=Path(__file__).resolve().parent.parent / "data" / "aldi.json",
        help="output JSON path (default: ../data/aldi.json relative to this file)",
    )
    parser.add_argument("--max-requests", type=int, default=700)
    parser.add_argument("--max-pages-per-category", type=int, default=50)
    parser.add_argument("--delay", type=float, default=1.0, help="seconds between requests")
    parser.add_argument("--max-seconds", type=float, default=1500, help="time cap; partial data written")
    parser.add_argument(
        "--limit-categories",
        type=int,
        default=None,
        help="only walk the first N categories (smoke runs)",
    )
    args = parser.parse_args(argv)

    fetcher = Fetcher(delay=args.delay, max_requests=args.max_requests)
    started = time.monotonic()
    try:
        def _partial(prods):
            if prods:
                args.out.parent.mkdir(parents=True, exist_ok=True)
                args.out.write_text(json.dumps(prods, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        products = collect(fetcher, args.max_pages_per_category, args.limit_categories,
                           deadline=started + args.max_seconds if args.max_seconds else None,
                           on_progress=_partial)
    except BlockedError as error:
        print(f"BLOCKED: {error}", file=sys.stderr)
        print(
            f"requests made: {fetcher.requests_made}; existing data file left untouched",
            file=sys.stderr,
        )
        return 2

    if not products:
        print("error: collected 0 products; not overwriting data file", file=sys.stderr)
        return 1

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(products, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    elapsed = time.monotonic() - started
    print(f"\nwrote {len(products)} products to {args.out}")
    print(f"requests: {fetcher.requests_made}, runtime: {elapsed:.0f}s")
    print("category breakdown:")
    for category, count in Counter(p["category"] for p in products).most_common():
        print(f"  {count:5d}  {category}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
