import json
import os
import time
from urllib.parse import quote, urlparse, parse_qs, urlencode, urlunparse
import requests
from playwright.sync_api import sync_playwright
from playwright_stealth import stealth_sync

# --- CONFIGURATION ---
PRIMARY_STORE_ID = "1388138"
SECONDARY_STORE_ID = "1404886"
LAT = 12.95161  # Replace with your exact Google Maps latitude
LNG = 80.14097  # Replace with your exact Google Maps longitude

SEARCH_QUERIES = ["Chocolates"]
TOP_N = 10
MIN_DISCOUNT_PERCENT = 40

STATE_FILE = "state.json"
TTL_SECONDS = 2 * 24 * 60 * 60  # Auto-flush entries after 48 hours

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")


def load_price_state():
    if not os.path.exists(STATE_FILE):
        return {}
    with open(STATE_FILE, "r", encoding="utf-8") as f:
        try:
            data = json.load(f)
            if not isinstance(data, dict):
                return {}
        except json.JSONDecodeError:
            return {}

    now = int(time.time())
    return {
        sku: info
        for sku, info in data.items()
        if isinstance(info, dict) and (now - info.get("ts", 0)) < TTL_SECONDS
    }


def save_price_state(state_dict):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state_dict, f, indent=2)


def parse_products(api_json):
    items = []
    cards = api_json.get("data", {}).get("cards", [])
    for card_wrapper in cards:
        card_body = card_wrapper.get("card", {}).get("card", {})
        info_style = card_body.get("gridElements", {}).get("infoWithStyle", {})
        raw_items = info_style.get("items") or card_body.get("items") or []

        for item in raw_items:
            if not item.get("inStock", False):
                continue

            variations = item.get("variations", [])
            if not variations:
                continue

            var = next((v for v in variations if v.get("listingVariant")), variations[0])
            price_info = var.get("price", {})

            mrp = int(price_info.get("mrp", {}).get("units", 0))
            offer_price = int(price_info.get("offerPrice", {}).get("units", 0))
            if mrp <= 0 or offer_price <= 0:
                continue

            discount_pct = round(((mrp - offer_price) / mrp) * 100)
            offer_label = price_info.get("offerApplied", {}).get("listingDescription", f"{discount_pct}% OFF")

            items.append({
                "sku_id": var.get("skuId", item.get("productId")),
                "name": item.get("displayName", "Unknown Item"),
                "qty": var.get("quantityDescription", ""),
                "mrp": mrp,
                "offer_price": offer_price,
                "discount_pct": discount_pct,
                "offer_label": offer_label,
            })
    return items


def send_telegram(message):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        raise RuntimeError("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID environment variables.")

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    resp = requests.post(url, json=payload, timeout=15)
    resp.raise_for_status()


def run_instamart_check():
    price_state = load_price_state()
    now = int(time.time())
    any_new_deals_sent = False

    with sync_playwright() as p:
        # headless=False runs inside xvfb virtual display on GitHub Actions
        browser = p.chromium.launch(
            headless=False,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
                "--disable-dev-shm-usage",
            ],
        )
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            geolocation={"latitude": LAT, "longitude": LNG},
            permissions=["geolocation"],
            viewport={"width": 1280, "height": 800},
        )

        user_loc = {
            "lat": LAT,
            "lng": LNG,
            "address": "Kiran Gents PG, Chennai",
            "area": "Chromepet",
            "city": "Chennai",
        }
        context.add_cookies([
            {
                "name": "userLocation",
                "value": quote(json.dumps(user_loc)),
                "domain": ".swiggy.com",
                "path": "/",
            }
        ])

        page = context.new_page()
        stealth_sync(page)

        print("Loading Swiggy Instamart homepage...")
        page.goto("https://www.swiggy.com/instamart", wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(5000)
        print("Page title after warmup:", page.title())

        def intercept_search(route):
            req = route.request
            parsed = urlparse(req.url)
            qs = parse_qs(parsed.query, keep_blank_values=True)
            qs["storeId"] = [PRIMARY_STORE_ID]
            qs["primaryStoreId"] = [PRIMARY_STORE_ID]
            qs["secondaryStoreId"] = [SECONDARY_STORE_ID]
            new_url = urlunparse(parsed._replace(query=urlencode(qs, doseq=True)))

            post_data = req.post_data
            if req.method == "POST" and post_data:
                try:
                    body = json.loads(post_data)
                    body["sortAttribute"] = "discountPercentHighToLow"
                    post_data = json.dumps(body)
                except Exception:
                    pass

            route.continue_(url=new_url, post_data=post_data)

        page.route("**/api/instamart/search/v2**", intercept_search)

        for idx_q, query in enumerate(SEARCH_QUERIES):
            if idx_q > 0:
                page.wait_for_timeout(2000)

            print(f"Checking query: {query}")
            search_url = f"https://www.swiggy.com/instamart/search?custom_back=true&query={quote(query)}"

            try:
                with page.expect_response(
                    lambda res: "/api/instamart/search/v2" in res.url and res.status == 200,
                    timeout=45000,
                ) as response_info:
                    page.goto(search_url, wait_until="domcontentloaded", timeout=45000)
            except Exception as e:
                print(f"Search timed out. Current URL: {page.url} | Title: {page.title()}")
                raise e

            data = response_info.value.json()
            products = parse_products(data)
            products.sort(key=lambda x: x["discount_pct"], reverse=True)
            print(f"Parsed {len(products)} in-stock items for '{query}'.")

            top_deals = [item for item in products[:TOP_N] if item["discount_pct"] >= MIN_DISCOUNT_PERCENT]
            new_or_dropped = []

            for item in top_deals:
                state_key = f"{PRIMARY_STORE_ID}_{item['sku_id']}"
                curr_price = item["offer_price"]
                prev_entry = price_state.get(state_key)

                if prev_entry is None:
                    item["alert_tag"] = "NEW"
                    new_or_dropped.append(item)
                elif curr_price < prev_entry["price"]:
                    item["alert_tag"] = f"DROP from ₹{prev_entry['price']}"
                    new_or_dropped.append(item)

                price_state[state_key] = {"price": curr_price, "ts": now}

            if new_or_dropped:
                any_new_deals_sent = True
                lines = [f"🔥 <b>Instamart Deals ({query})</b>\n"]
                for i, d in enumerate(new_or_dropped, 1):
                    lines.append(
                        f"{i}. <b>[{d['alert_tag']}]</b> {d['name']} ({d['qty']})\n"
                        f"   ₹{d['offer_price']} <s>₹{d['mrp']}</s> — <b>{d['offer_label']}</b>"
                    )
                lines.append(f"\n🔗 <a href='{search_url}'>Open {query} on Instamart</a>")
                send_telegram("\n".join(lines))

        browser.close()

    if not any_new_deals_sent:
        send_telegram("No new discounted items added.")

    save_price_state(price_state)


if __name__ == "__main__":
    run_instamart_check()
