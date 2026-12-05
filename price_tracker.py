"""
Stock tracker for Ajio product pages.

What it does:
- Opens each product page in products.json with a headless browser
- Decides if the product is IN STOCK or OUT OF STOCK
- Sends a Telegram message when it comes BACK in stock
  (only once per restock, so no spam every 30 minutes)
- Sends a warning if the page can't be read many times in a row
  (for example, if Ajio blocks the check)
"""

import json
import os
import re
import sys
import time
import random
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE_DIR = Path(__file__).parent
PRODUCTS_FILE = BASE_DIR / "products.json"
STATE_FILE = BASE_DIR / "last_prices.json"

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

# After this many failed reads in a row, send one warning message.
FAILURES_BEFORE_WARNING = 6

OUT_OF_STOCK_PHRASES = [
    "out of stock",
    "sold out",
    "currently unavailable",
    "notify me",
    "this product is unavailable",
]


def load_json(path, default):
    if path.exists():
        try:
            data = json.loads(path.read_text())
            if isinstance(default, dict) and not isinstance(data, dict):
                return default
            return data
        except Exception:
            return default
    return default


def save_json(path, data):
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False))


def send_telegram_message(text):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("Telegram credentials missing, message not sent:")
        print(text)
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    data = urllib.parse.urlencode(
        {"chat_id": TELEGRAM_CHAT_ID, "text": text}
    ).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=15) as r:
            r.read()
    except Exception as e:
        print(f"Failed to send Telegram message: {e}")


BAD_SIZE_CLASS = re.compile(
    r"out-?of-?stock|disabled|unavailable|sold-?out|no-?stock|strike|cross",
    re.I,
)


def check_size_stock(page, size, price):
    """
    Click one size (for example "32") and see if the page then says
    OUT OF STOCK or shows an Add to Bag button.
    Returns (status, reason, price)
    """
    loc = page.locator(
        "xpath=//*[contains(normalize-space(text()),'Select Size')]"
        f"/following::*[normalize-space(text())='{size}'][1]"
    )
    if loc.count() == 0:
        loc = page.get_by_text(str(size), exact=True)
    if loc.count() == 0:
        return "unknown", f"size {size} not found on page", price

    el = loc.first
    try:
        info = el.evaluate(
            "e => [e.className && e.className.toString ? e.className.toString() : '',"
            " e.parentElement && e.parentElement.className ? e.parentElement.className.toString() : '',"
            " e.getAttribute('aria-disabled') || '', e.disabled ? 'disabled' : ''].join(' | ')"
        )
    except Exception:
        info = ""
    print(f"  Size {size} element info: {info}")

    if BAD_SIZE_CLASS.search(info):
        return "out_of_stock", f"size {size} is marked unavailable", price

    try:
        el.click(timeout=5000)
    except Exception as e:
        print(f"  Could not click size {size}: {e}")
    page.wait_for_timeout(2500)

    try:
        body2 = page.inner_text("body").lower()
    except Exception:
        return "unknown", "could not read page after choosing size", price

    for phrase in OUT_OF_STOCK_PHRASES:
        if phrase in body2:
            return "out_of_stock", f"size {size}: page says '{phrase}'", price
    if "add to bag" in body2 or "add to cart" in body2:
        return "in_stock", f"size {size}: Add to Bag button found", price
    return "unknown", f"size {size}: no clear stock signal", price



def check_stock(page, url, size=None):
    """
    Returns (status, reason, price)
    status is one of: "in_stock", "out_of_stock", "unknown"
    """
    page.goto(url, wait_until="domcontentloaded", timeout=60000)
    try:
        page.wait_for_load_state("networkidle", timeout=20000)
    except Exception:
        pass
    # Ajio draws the page with JavaScript: wait up to 30s for the product to appear
    for _ in range(15):
        try:
            txt = page.inner_text("body").lower()
        except Exception:
            txt = ""
        if len(txt) >= 300 and ("select size" in txt or "add to bag" in txt or "out of stock" in txt):
            break
        page.wait_for_timeout(2000)

    title = ""
    try:
        title = page.title()
    except Exception:
        pass
    print(f"  Page title: {title}")

    try:
        body = page.inner_text("body").lower()
    except Exception:
        return "unknown", "could not read page text", None

    # Blocked or empty page
    if len(body) < 300 or "access denied" in body or "captcha" in body:
        snippet = " ".join(body.split())[:300]
        print(f"  PAGE TEXT SEEN ({len(body)} characters): {snippet}")
        return "unknown", "page looks blocked or empty", None

    # Price (just for the message)
    price = None
    m = re.search(r"₹\s?([\d,]{3,})", body)
    if m:
        price = m.group(1)

    # If a size was asked for, check only that size
    if size:
        return check_size_stock(page, size, price)

    # 1) Structured data says so
    for script in page.query_selector_all('script[type="application/ld+json"]'):
        try:
            raw = script.inner_text()
        except Exception:
            continue
        if "OutOfStock" in raw or "SoldOut" in raw:
            return "out_of_stock", "structured data says OutOfStock", price
        if "InStock" in raw:
            return "in_stock", "structured data says InStock", price

    # 2) Visible text says it is out of stock
    for phrase in OUT_OF_STOCK_PHRASES:
        if phrase in body:
            return "out_of_stock", f"page says '{phrase}'", price

    # 3) A working Add to Bag button means in stock
    if "add to bag" in body or "add to cart" in body:
        return "in_stock", "Add to Bag button found", price

    return "unknown", "no clear stock signal on page", price


def main():
    products = load_json(PRODUCTS_FILE, [])
    state = load_json(STATE_FILE, {})

    if not products:
        print("No products in products.json")
        return 0

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=USER_AGENT,
            locale="en-IN",
            timezone_id="Asia/Kolkata",
            viewport={"width": 1366, "height": 768},
        )
        page = context.new_page()

        for product in products:
            name = product["name"]
            url = product["url"]
            key = url
            print(f"Checking: {name}")

            prev = state.get(key, {})
            fail_count = prev.get("fail_count", 0)
            last_status = prev.get("status")  # "in_stock" / "out_of_stock" / None

            try:
                status, reason, price = check_stock(page, url, product.get("size"))
            except Exception as e:
                status, reason, price = "unknown", f"error loading page: {e}", None

            print(f"  Result: {status} ({reason})")

            if status == "unknown":
                fail_count += 1
                if fail_count == FAILURES_BEFORE_WARNING:
                    send_telegram_message(
                        f"⚠️ Stock tracker can't read this page ({reason}).\n"
                        f"It may be blocking the check.\n\n{name}\n{url}"
                    )
                state[key] = {**prev, "name": name, "fail_count": fail_count,
                              "last_checked": datetime.now(timezone.utc).isoformat()}
                time.sleep(random.uniform(3, 6))
                continue

            # Back in stock? (was out of stock, or this is the very first check and it's in stock)
            if status == "in_stock" and last_status != "in_stock":
                price_text = f"\nPrice: ₹{price}" if price else ""
                size_text = f"\nSize: {product['size']}" if product.get("size") else ""
                send_telegram_message(
                    f"✅ Back in stock!\n\n{name}{size_text}{price_text}\n\n{url}"
                )
                print("  Back in stock, alert sent.")

            state[key] = {
                "name": name,
                "status": status,
                "fail_count": 0,
                "last_checked": datetime.now(timezone.utc).isoformat(),
            }
            time.sleep(random.uniform(3, 6))

        browser.close()

    save_json(STATE_FILE, state)
    print("Done.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
