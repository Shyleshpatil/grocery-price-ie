#!/usr/bin/env python3
"""GitHub-IP smoke test: ONE public page per Irish grocery shop.

Polite by design: 1 request per shop, honest User-Agent, delays between
shops, no login, no bot-protection bypass. Reports HTTP status, final URL,
response size, price/product markers, and challenge/block indicators.
Writes results.txt and prints the same to the workflow log.
"""
import gzip
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

SHOPS = [
    ("Tesco", "https://www.tesco.ie/shop/en-IE/search?query=tomato",
     ["tomato", "€", "clubcard"]),
    ("Aldi", "https://www.aldi.ie/products/fresh-food/vegetables/k/1588161416978075002?sort=price_asc&page=3",
     ["tomato", "€"]),
    ("SuperValu", "https://shop.supervalu.ie/sm/pickup/rsid/1709/categories/food-cupboard/tins-cans-packets-id-O200295",
     ["tomato", "€", "real rewards"]),
    ("Dunnes", "https://www.dunnesstoresgrocery.com/categories/tins-cans-packets/tinned-tomatoes-puree-id-48535",
     ["tomato", "€"]),
    ("Lidl", "https://www.lidl.ie/c/store/lidl-plus-offers/a10073407",
     ["€", "lidl plus"]),
]

CHALLENGE_MARKERS = [
    "just a moment", "attention required", "cf-challenge", "captcha",
    "are you a robot", "access denied", "bot detection", "verify you are human",
]

UA = "grocery-price-ie-smoke-test/0.1 (personal price-comparison project; 1 request)"


def fetch(url):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Encoding": "gzip",
        "Accept-Language": "en-IE,en;q=0.9",
    })
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            if resp.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            return resp.status, resp.geturl(), raw
    except urllib.error.HTTPError as e:
        raw = e.read() if e.fp else b""
        try:
            if e.headers.get("Content-Encoding") == "gzip" and raw:
                raw = gzip.decompress(raw)
        except Exception:
            pass
        return e.code, e.geturl(), raw


def main():
    lines = [f"Smoke test run (UTC): {datetime.now(timezone.utc).isoformat()}", ""]
    for i, (shop, url, markers) in enumerate(SHOPS):
        if i:
            time.sleep(3)
        try:
            status, final_url, raw = fetch(url)
            text = raw.decode("utf-8", "replace")
            low = text.lower()
            found = {m: low.count(m.lower()) for m in markers}
            challenges = [c for c in CHALLENGE_MARKERS if c in low]
            verdict = ("OK - prices visible" if status == 200 and found.get("€", 0) > 0
                       and not challenges else "CHECK - see details")
            lines += [
                f"## {shop}: {verdict}",
                f"- requested: {url}",
                f"- status: {status}",
                f"- final_url: {final_url}",
                f"- bytes: {len(raw)}",
                f"- markers: {found}",
                f"- challenge_markers: {challenges or 'none'}",
                "",
            ]
        except Exception as e:  # network error etc.
            lines += [f"## {shop}: ERROR", f"- requested: {url}",
                      f"- error: {type(e).__name__}: {e}", ""]
    out = "\n".join(lines)
    print(out)
    with open("results.txt", "w", encoding="utf-8") as f:
        f.write(out)


if __name__ == "__main__":
    main()
