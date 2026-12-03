"""
Trip price watcher: Wizz Air KUT->ROM + Booking.com Rome hotels.
Runs 3x/day from GitHub Actions (or locally), appends results to data/history.json
and emails a bargain alert via Gmail SMTP.

Env vars (GitHub repo secrets):
  GMAIL_USER          your gmail address (sender)
  GMAIL_APP_PASSWORD  16-char Google app password
  NOTIFY_TO           recipient (defaults to GMAIL_USER)
"""
import asyncio
import json
import os
import re
import smtplib
import ssl
import sys
import urllib.request
from datetime import datetime, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from html import escape as html_escape
from pathlib import Path
from zoneinfo import ZoneInfo

from playwright.async_api import async_playwright

ROOT = Path(__file__).resolve().parent.parent
CFG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
HISTORY = ROOT / "data" / "history.json"
DEBUG = ROOT / "debug"
TZ = ZoneInfo(CFG.get("timezone", "Asia/Tbilisi"))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


# ---------------------------------------------------------------- helpers
def flight_url(f):
    return (f"https://www.wizzair.com/en-gb/booking/select-flight/"
            f"{f['origin']}/{f['destination']}/{f['depart']}/{f['return']}/"
            f"{f['adults']}/0/0/null")


def hotel_url(h):
    nflt = ["review_score=80", "distance=5000"]  # 8+ and <5 km; exact km filtered below
    if h.get("breakfast_included"):
        nflt.insert(0, "mealplan=1")
    q = {
        "ss": h["city"], "dest_id": h["dest_id"], "dest_type": "city",
        "checkin": h["checkin"], "checkout": h["checkout"],
        "group_adults": h["adults"], "no_rooms": h["rooms"], "group_children": 0,
        "selected_currency": "GEL", "lang": "en-gb", "order": "price",
        "nflt": ";".join(nflt),
    }
    from urllib.parse import urlencode
    return "https://www.booking.com/searchresults.en-gb.html?" + urlencode(q)


_fx_cache = {}


def to_gel(amount, currency):
    """Convert to GEL using a free, keyless rate API (only if site didn't give GEL)."""
    if amount is None:
        return None
    currency = (currency or "GEL").upper()
    if currency == "GEL":
        return round(float(amount), 2)
    if currency not in _fx_cache:
        with urllib.request.urlopen(f"https://open.er-api.com/v6/latest/{currency}", timeout=20) as r:
            _fx_cache[currency] = json.load(r)["rates"]["GEL"]
    return round(float(amount) * _fx_cache[currency], 2)


def parse_money(text):
    """'GEL 1,234' / '₾1 234.50' -> 1234.5"""
    if not text:
        return None
    m = re.search(r"\d[\d,\s  ]*(?:\.\d+)?", text)
    if not m:
        return None
    return float(re.sub(r"[,\s  ]", "", m.group(0)))


def parse_km(text):
    """'1.2 km from centre' -> 1.2 ; '650 m from centre' -> 0.65"""
    if not text:
        return None
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(km|m)\b", text)
    if not m:
        return None
    v = float(m.group(1).replace(",", "."))
    return v if m.group(2) == "km" else v / 1000


def parse_score(text):
    if not text:
        return None
    m = re.search(r"\b(10(?:[.,]0)?|\d[.,]\d)\b", text)
    return float(m.group(1).replace(",", ".")) if m else None


async def new_context(browser):
    ctx = await browser.new_context(
        user_agent=UA, locale="en-GB", timezone_id="Asia/Tbilisi",
        viewport={"width": 1366, "height": 900},
    )
    await ctx.add_init_script("Object.defineProperty(navigator,'webdriver',{get:()=>undefined})")
    return ctx


async def click_if_present(page, selectors):
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if await loc.is_visible(timeout=1500):
                await loc.click(timeout=3000)
                return True
        except Exception:
            pass
    return False


async def snap(page, name):
    try:
        DEBUG.mkdir(exist_ok=True)
        await page.screenshot(path=str(DEBUG / f"{name}.png"), full_page=False)
    except Exception:
        pass


# ---------------------------------------------------------------- flight
def cheapest_fare(flights):
    best = None
    for fl in flights or []:
        for fare in fl.get("fares", []) or []:
            if fare.get("wdc"):          # skip Wizz Discount Club member-only fares
                continue
            p = fare.get("discountedPrice") or fare.get("basePrice") or {}
            amt = p.get("amount")
            if amt is None or amt <= 0:
                continue
            if best is None or amt < best[0]:
                best = (amt, p.get("currencyCode", "GEL"), fl.get("departureDateTime"))
    return best


async def check_flight(browser):
    f = CFG["flight"]
    url = flight_url(f)
    res = {"ok": False, "url": url, "error": None}
    ctx = await new_context(browser)
    page = await ctx.new_page()
    captured = []

    async def on_response(resp):
        if "/api/search/search" in resp.url.lower() and resp.request.method == "POST":
            try:
                captured.append(await resp.json())
            except Exception:
                pass

    page.on("response", on_response)
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=90_000)
        await click_if_present(page, ["#onetrust-accept-btn-handler",
                                      "button:has-text('Accept all')",
                                      "button:has-text('Accept')"])
        for _ in range(60):
            if captured:
                break
            await page.wait_for_timeout(1000)
        if not captured:
            raise RuntimeError("Wizz Air search API response not captured (blocked or page changed)")

        data = captured[-1]
        out = cheapest_fare(data.get("outboundFlights"))
        ret = cheapest_fare(data.get("returnFlights"))
        if not out or not ret:
            raise RuntimeError("No fares found for one of the directions (sold out or no flight that day)")

        mult = f["adults"] if f.get("api_price_is_per_person", True) else 1
        out_gel = to_gel(out[0], out[1])
        ret_gel = to_gel(ret[0], ret[1])
        total = round((out_gel + ret_gel) * mult, 2)
        res.update(ok=True, currency_source=out[1], outbound_pp=out_gel, return_pp=ret_gel,
                   outbound_time=out[2], return_time=ret[2], total_gel=total,
                   bargain=total <= f["max_total_gel"])
    except Exception as e:
        res["error"] = str(e)[:300]
        await snap(page, "flight_error")
    finally:
        await ctx.close()
    return res


# ---------------------------------------------------------------- hotel
async def check_hotel(browser):
    h = CFG["hotel"]
    url = hotel_url(h)
    res = {"ok": False, "url": url, "error": None}
    ctx = await new_context(browser)
    page = await ctx.new_page()
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=90_000)
        await click_if_present(page, ["#onetrust-accept-btn-handler",
                                      "button:has-text('Accept')"])
        await page.keyboard.press("Escape")  # close sign-in popup if any
        await page.wait_for_selector('[data-testid="property-card"]', timeout=45_000)
        for _ in range(3):  # load a few more cards
            await page.mouse.wheel(0, 4000)
            await page.wait_for_timeout(1200)

        cards = await page.eval_on_selector_all('[data-testid="property-card"]', """
          cards => cards.map(c => {
            const t = s => (c.querySelector(s)?.innerText || '').trim();
            const a = c.querySelector('a[data-testid="title-link"]');
            return {
              name: t('[data-testid="title"]'),
              price: t('[data-testid="price-and-discounted-price"]'),
              taxes: t('[data-testid="taxes-and-charges"]'),
              distance: t('[data-testid="distance"]'),
              score: t('[data-testid="review-score"]'),
              text: c.innerText,
              href: a ? a.href : ''
            };
          })
        """)

        hotels = []
        for c in cards:
            price = parse_money(c["price"])
            if price is None:
                continue
            tax_txt = c["taxes"].lower()
            taxes = 0.0 if (not tax_txt or "include" in tax_txt) else (parse_money(c["taxes"]) or 0.0)
            km = parse_km(c["distance"])
            score = parse_score(c["score"])
            # the URL already filters on "breakfast included"; this is a second sanity check
            breakfast = "breakfast" in c["text"].lower()
            link = c["href"].split("?")[0] if c["href"] else url
            if c["href"]:
                link += (f"?checkin={h['checkin']}&checkout={h['checkout']}"
                         f"&group_adults={h['adults']}&no_rooms={h['rooms']}&selected_currency=GEL")
            hotels.append({"name": c["name"], "total_gel": round(price + taxes, 2),
                           "km": km, "rating": score, "breakfast": breakfast, "url": link})

        good = [x for x in hotels
                if x["km"] is not None and x["km"] <= h["max_km"]
                and x["rating"] is not None and x["rating"] >= h["min_review"]
                and (x["breakfast"] or not h.get("breakfast_included"))]
        good.sort(key=lambda x: x["total_gel"])
        bargains = [x for x in good if x["total_gel"] <= h["max_total_gel"]]
        res.update(ok=True, scanned=len(hotels), matching=len(good),
                   cheapest=good[0] if good else None,
                   bargains=bargains[:8])
        if not hotels:
            res.update(ok=False, error="No hotel cards parsed (page layout changed or blocked)")
    except Exception as e:
        res["error"] = str(e)[:300]
        await snap(page, "hotel_error")
    finally:
        await ctx.close()
    return res


# ---------------------------------------------------------------- email
def send_email(subject, html):
    user = os.getenv("GMAIL_USER")
    pwd = os.getenv("GMAIL_APP_PASSWORD")
    to = os.getenv("NOTIFY_TO") or user
    if not user or not pwd:
        print("! GMAIL_USER / GMAIL_APP_PASSWORD not set; skipping email:", subject)
        return False
    msg = MIMEMultipart("alternative")
    msg["Subject"], msg["From"], msg["To"] = subject, user, to
    msg.attach(MIMEText(html, "html", "utf-8"))
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context()) as s:
        s.login(user, pwd)
        s.sendmail(user, [to], msg.as_string())
    print("✉ sent:", subject)
    return True


def should_notify(prev, price, now):
    if not prev:
        return True
    if price < prev["price"] - 1:
        return True
    last = datetime.fromisoformat(prev["ts"])
    return now - last >= timedelta(hours=CFG.get("renotify_hours", 24))


def notify(history, flight, hotel, now):
    n = history.setdefault("notified", {})
    if flight.get("ok") and flight.get("bargain") and should_notify(n.get("flight"), flight["total_gel"], now):
        html = f"""
        <h2>Hey Giorgi, Bargain price for this trip ✈️</h2>
        <p><b>{flight['total_gel']:.0f} GEL</b> total for {CFG['flight']['adults']} people
        (Kutaisi ⇄ Rome, {CFG['flight']['depart']} → {CFG['flight']['return']}).
        Your target: ≤ {CFG['flight']['max_total_gel']} GEL.</p>
        <p>Outbound {flight['outbound_pp']:.0f} GEL/person · Return {flight['return_pp']:.0f} GEL/person</p>
        <p><a href="{html_escape(flight['url'])}">👉 Open on Wizz Air</a></p>
        <p style="color:#888">Price before bags/seat/admin fee, so double-check at checkout.</p>"""
        if send_email(f"Hey Giorgi, Bargain price for this trip ✈️ {flight['total_gel']:.0f} GEL", html):
            n["flight"] = {"ts": now.isoformat(), "price": flight["total_gel"]}

    if hotel.get("ok") and hotel.get("bargains"):
        best = hotel["bargains"][0]["total_gel"]
        if should_notify(n.get("hotel"), best, now):
            rows = "".join(
                f"<li><a href='{html_escape(x['url'])}'>{html_escape(x['name'])}</a>:<b>{x['total_gel']:.0f} GEL</b> total · "
                f"⭐ {x['rating']} · {x['km']:.1f} km from centre · breakfast ✔</li>"
                for x in hotel["bargains"])
            html = f"""
            <h2>Hey bargain deal man 🏨</h2>
            <p>Rome hotels for 2 people, {CFG['hotel']['checkin']} → {CFG['hotel']['checkout']},
            under {CFG['hotel']['max_total_gel']} GEL incl. taxes, rating 8+, ≤ {CFG['hotel']['max_km']} km from centre:</p>
            <ul>{rows}</ul>
            <p><a href="{html_escape(hotel['url'])}">See the full filtered search on Booking.com</a></p>"""
            if send_email(f"Hey bargain deal man 🏨 Rome hotel from {best:.0f} GEL", html):
                n["hotel"] = {"ts": now.isoformat(), "price": best}


# ---------------------------------------------------------------- main
async def main():
    now = datetime.now(TZ).replace(microsecond=0)
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True, args=["--disable-blink-features=AutomationControlled"])
        flight = await check_flight(browser)
        hotel = await check_hotel(browser)
        await browser.close()

    print("FLIGHT:", json.dumps(flight, ensure_ascii=False))
    print("HOTEL :", json.dumps({k: v for k, v in hotel.items() if k != "bargains"}, ensure_ascii=False))

    history = json.loads(HISTORY.read_text(encoding="utf-8")) if HISTORY.exists() else {"checks": []}
    history.setdefault("checks", []).append({"ts": now.isoformat(), "flight": flight, "hotel": hotel})
    history["checks"] = history["checks"][-400:]
    try:
        notify(history, flight, hotel, now)
    except Exception as e:
        print("! email failed:", e)
    history["config"] = {"flight": CFG["flight"], "hotel": CFG["hotel"]}
    HISTORY.write_text(json.dumps(history, ensure_ascii=False, indent=1), encoding="utf-8")

    if not flight["ok"] and not hotel["ok"]:
        sys.exit(1)  # makes the GitHub run red so you notice


if __name__ == "__main__":
    asyncio.run(main())
