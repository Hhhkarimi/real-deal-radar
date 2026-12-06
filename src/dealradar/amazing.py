"""Publish a daily file of new, active offers from Digikala's Amazing feed."""

import datetime as dt
import http.client
import json
import os
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from zoneinfo import ZoneInfo

from .core import History, UTC, money
from .hunter import HuntMemory, channel_key
from .report import fa_money, write_reports
from .showcase import item_key
from .sources import dk_listing, fetch

FEED_URL = "https://api.digikala.com/amazing/v1/page/0?sort=4&page={page}&no_widgets=1"
PAGE_ERRORS = (RuntimeError, OSError, http.client.HTTPException, ValueError, KeyError, TypeError, AttributeError)


def listing_offer(product, observed_at):
    price = product.get("price") or (product.get("default_variant") or {}).get("price") or {}
    if price.get("is_incredible") is not True or product.get("status") != "marketable":
        return None
    timer = price.get("discount_timer", price.get("timer"))
    if price.get("order_limit", 1) <= 0 or price.get("is_locked_for_digiplus") or timer == 0:
        return None
    product_id, title = product["id"], product["title_fa"]
    if type(product_id) is not int or product_id <= 0 or not isinstance(title, str) or not title.strip():
        raise ValueError("Invalid Amazing product ID or title")
    selling_price = round(money(price["selling_price"]) / 10)
    discount = price["discount_percent"]
    if not selling_price or type(discount) not in (int, float) or not 0 < discount <= 100:
        raise ValueError("Invalid Amazing sale price or discount")
    expires_at = observed_at + dt.timedelta(seconds=timer) if timer is not None else None
    return dict(candidate=dict(
        product_key=f"dkp:{product_id}", product_id=product_id, title=title,
        url=f"https://www.digikala.com/product/dkp-{product_id}/", price_toman=selling_price,
        discount_percent=discount, expires_at=expires_at.isoformat() if expires_at else None,
    ))


def read_page(page, deadline, *, attempts=1):
    page_deadline = min(deadline, time.monotonic() + 15)
    products, total_pages = dk_listing(json.loads(fetch(
        FEED_URL.format(page=page), attempts=attempts, deadline=page_deadline,
    )))
    return products, total_pages, dt.datetime.now(UTC)


def collect_amazing():
    deadline = time.monotonic() + 720
    offers, errors = {}, []
    coverage = dict(pages_expected=None, pages_read=0, cards_read=0)

    def record(products, observed_at):
        coverage["pages_read"] += 1
        coverage["cards_read"] += len(products)
        for product in products:
            try:
                row = listing_offer(product, observed_at)
                if row:
                    offers.setdefault(row["candidate"]["product_key"], row)
            except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
                errors.append("Digikala Amazing product has invalid listing data")

    try:
        products, total_pages, observed_at = read_page(1, deadline, attempts=2)
        if type(total_pages) is not int or not 0 <= total_pages <= 1000 or (products and not total_pages):
            raise ValueError("Invalid Amazing page count")
    except PAGE_ERRORS as error:
        return [], [f"Digikala Amazing page 1: {error}"], coverage
    coverage["pages_expected"] = total_pages
    record(products, observed_at)

    pages = list(range(2, total_pages + 1))
    failures = {}
    with ThreadPoolExecutor(max_workers=5) as pool:
        for _ in range(2):
            blocked = False
            for start in range(0, len(pages), 5):
                batch = {}
                for page in pages[start:start + 5]:
                    if time.monotonic() >= deadline:
                        break
                    # Space out page requests while allowing slow replies to overlap.
                    time.sleep(min(1, max(0, deadline - time.monotonic())))
                    batch[page] = pool.submit(read_page, page, deadline)
                for page, result in batch.items():
                    try:
                        products, _, observed_at = result.result()
                        record(products, observed_at)
                        failures.pop(page, None)
                    except PAGE_ERRORS as error:
                        failures[page] = error
                        blocked |= any(f"HTTP {code}" in str(error) for code in (403, 429, 490))
                if blocked or time.monotonic() >= deadline:
                    break
            if blocked or not failures or time.monotonic() >= deadline:
                break
            pages = list(failures)
    errors.extend(f"Digikala Amazing page {page}: {error}" for page, error in failures.items())
    if time.monotonic() >= deadline and coverage["pages_read"] < total_pages:
        errors.append("Digikala collection time budget exhausted; some pages were not read")
    return list(offers.values()), errors, coverage


def previously_sent(memory):
    seen = {product for (product,) in memory.db.execute(
        "SELECT product FROM hunt_deliveries WHERE channel=? "
        "UNION SELECT product FROM hunt_attempts WHERE channel=?", (memory.channel, memory.channel),
    )}
    if memory.db.execute("SELECT 1 FROM sqlite_master WHERE name='showcase_items'").fetchone():
        hashes = {key for (key,) in memory.db.execute(
            "SELECT item FROM showcase_items WHERE channel=?", (memory.channel,),
        )}
        # Older delivery receipts hash the product, variant and warranty.
        # The price history retains those fields even when the variant changes.
        if hashes:
            for (key,) in memory.db.execute("SELECT DISTINCT key FROM prices WHERE key LIKE ?", ('["dkp:%',)):
                product, variant, warranty, _ = json.loads(key)
                if item_key(dict(product_key=product, variant_key=variant, warranty_key=warranty)) in hashes:
                    seen.add(product)
    return seen


def document_request(token, channel, caption, filename, content):
    boundary = uuid.uuid4().hex
    fields = "".join(
        f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'
        for name, value in (("chat_id", channel), ("caption", caption))
    )
    header = (f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="{filename}"\r\n'
              "Content-Type: text/html; charset=utf-8\r\n\r\n")
    return urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendDocument",
        data=(fields + header).encode() + content + f"\r\n--{boundary}--\r\n".encode(),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )


def publish_document(report, memory, config, document, *, opener=None):
    rows = report["advertised_offers"]
    if not rows:
        return dict(status="skipped", reason="no_new_offers", sent=0)
    settings = config["telegram"]
    token = os.environ.get(settings.get("token_env", "TELEGRAM_BOT_TOKEN"))
    channel = os.environ.get(settings.get("chat_id_env", "TELEGRAM_CHAT_ID"))
    if not token or not channel:
        report["errors"].append("Telegram channel post not sent: missing environment credentials")
        return dict(status="failed", reason="missing_credentials", sent=0)
    day = dt.datetime.now(ZoneInfo(config["timezone"])).date()
    caption = f"شگفت‌انگیزهای جدید دیجی‌کالا · {fa_money(len(rows))} کالا\n{day:%Y-%m-%d}"
    if report["errors"]:
        caption += "\nدریافت فهرست امروز کامل نبود."
    request = document_request(token, channel, caption, f"digikala-amazing-{day}.html", document.read_bytes())
    opener = opener or urllib.request.urlopen
    kind = "amazing"
    memory.start(rows, dt.datetime.now(UTC), kind)
    for attempt in range(2):
        try:
            with opener(request, timeout=45) as response:
                answer = json.load(response)
            message_id = (answer.get("result") or {}).get("message_id")
            if answer.get("ok") is True and type(message_id) is int and message_id > 0:
                memory.confirm(rows, dt.datetime.now(UTC), kind, message_id)
                return dict(status="sent", sent=len(rows))
            if answer.get("ok") is False:
                memory.clear_attempt(rows)
            break
        except urllib.error.HTTPError as error:
            if error.code == 429 and attempt == 0:
                retry_after = error.headers.get("Retry-After", "")
                time.sleep(min(int(retry_after), 30) if retry_after.isdigit() else 5)
                continue
            if 400 <= error.code < 500 and error.code != 408:
                memory.clear_attempt(rows)
            break
        except (OSError, http.client.HTTPException, ValueError, AttributeError):
            # A response can be lost after acceptance. Keep the pending receipt
            # to avoid sending the same file's products again on the next run.
            break
    report["errors"].append("Telegram deal delivery failed or was unconfirmed; inspect report before retrying")
    return dict(status="failed", reason="delivery_unconfirmed", sent=0)


def run_daily(config, *, send=True):
    offers, errors, coverage = collect_amazing()
    now = dt.datetime.now(UTC)
    active = [row for row in offers if not row["candidate"]["expires_at"]
              or dt.datetime.fromisoformat(row["candidate"]["expires_at"]) > now]
    history = History(config["_base"] / config["database"])
    try:
        memory = HuntMemory(history, channel_key(config))
        seen = previously_sent(memory)
        new = [row for row in active if row["candidate"]["product_key"] not in seen]
        new.sort(key=lambda row: row["candidate"]["discount_percent"], reverse=True)
        coverage.update(active=len(active), already_seen=len(active) - len(new), new=len(new))
        report = dict(generated_at=now.isoformat(), interval_hours=24, max_items=len(new),
                      candidate_count=len(active), demo=False, daily_amazing=True, amazing_coverage=coverage,
                      deals=[], advertised_offers=new, audit=[], errors=errors,
                      telegram_delivery=dict(status="preview", sent=0))
        destination = config["_base"] / config["output_dir"]
        write_reports(report, destination, config["timezone"])
        if send:
            report["telegram_delivery"] = publish_document(report, memory, config, destination / "index.html")
            write_reports(report, destination, config["timezone"])
        return report
    finally:
        history.close()
