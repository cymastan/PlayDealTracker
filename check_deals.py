import json
import re
import time
import urllib.parse
import requests
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright
from google_play_scraper import app as gp_app

GIST_RAW_URL = "https://gist.githubusercontent.com/cymastan/000562bade2581e3c4de33bc9902d9a8/raw/deals.json"
MAX_DEALS = 100


def extract_package_id(url: str) -> str:
    if not url:
        return ""
    parsed = urllib.parse.urlparse(url)
    qs = urllib.parse.parse_qs(parsed.query)
    if "id" in qs and qs["id"]:
        return qs["id"][0].strip()
    m = re.search(r"id=([a-zA-Z0-9._]+)", url)
    return m.group(1) if m else ""


def fetch_existing_deals() -> list:
    """從 Gist 抓回上一次的特價清單"""
    try:
        resp = requests.get(f"{GIST_RAW_URL}?t={int(time.time())}", timeout=15)
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, list):
                print(f"成功讀取線上舊資料：共 {len(data)} 筆")
                return data
    except Exception as e:
        print(f"讀取舊 Gist 失敗（將以新資料為主）：{e}")
    return []


def verify_and_enrich_from_play(pkg_id: str, fallback_item: dict = None) -> dict | None:
    """向 Google Play 查詢最新價格、開發者與評分，確認是否仍在限免或特價中"""
    if not pkg_id:
        return None
    try:
        info = gp_app(pkg_id, lang="zh-TW", country="tw")
        is_free = bool(info.get("free", False))
        on_sale = bool(info.get("sale", False))
        price_val = info.get("price", 0)
        original_price = info.get("originalPrice") or ""
        price_text = info.get("priceText") or ("$0" if is_free or price_val == 0 else f"${price_val}")

        # 判斷是否仍在限免或特價中（若為舊資料複查，必須確認仍在限免或特價才保留）
        still_deal = is_free or on_sale or (price_val == 0)
        if not still_deal:
            print(f"  [已恢復原價/剔除] {info.get('title', pkg_id)}")
            return None

        base = dict(fallback_item) if fallback_item else {}
        base["title"] = info.get("title") or base.get("title", "未命名應用")
        base["developer"] = info.get("developer") or base.get("developer", "未知開發者")
        base["category"] = info.get("genre") or base.get("category", "應用程式")
        score = info.get("score")
        base["rating"] = round(float(score), 1) if score else float(base.get("rating", 0.0))
        base["is_free"] = bool(is_free or price_val == 0)
        base["price"] = "$0" if base["is_free"] else str(price_text)
        base["original_price"] = str(original_price) if original_price else base.get("original_price", "")
        base["icon"] = info.get("icon") or base.get("icon", "")
        base["url"] = f"https://play.google.com/store/apps/details?id={pkg_id}"
        base["source"] = base.get("source", "Google Play 限免特價")
        return base
    except Exception as e:
        print(f"  [查詢 Play 失敗] {pkg_id}: {e}")
        return None


def scrape_new_appsales_deals() -> list:
    """使用 Playwright 抓取最新 AppSales 限免與特價清單"""
    scraped = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            locale="zh-TW",
        )
        page = context.new_page()

        urls = [
            ("https://www.app-sales.net/nowfree/", "AppSales 限時免費", True),
            ("https://www.app-sales.net/activesales/", "AppSales 限時特價", False),
        ]

        for target_url, source_label, default_free in urls:
            try:
                page.goto(target_url, wait_until="networkidle", timeout=45000)
                page.wait_for_timeout(2500)
                soup = BeautifulSoup(page.content(), "html.parser")

                for card in soup.select(".sale-list-item, .app-card, a[href*='play.google.com/store/apps/details']"):
                    link_el = card if card.name == "a" else card.select_one("a[href*='play.google.com/store/apps/details']")
                    if not link_el:
                        continue
                    play_url = link_el.get("href", "")
                    pkg_id = extract_package_id(play_url)
                    if not pkg_id:
                        continue

                    title_el = card.select_one(".app-name, .title, h3, h4")
                    title = title_el.get_text(strip=True) if title_el else pkg_id

                    img_el = card.select_one("img")
                    icon_url = (img_el.get("data-src") or img_el.get("src") or "") if img_el else ""

                    price_el = card.select_one(".price-new, .sale-price, .price")
                    price_str = price_el.get_text(strip=True) if price_el else ("$0" if default_free else "特價中")

                    old_el = card.select_one(".price-old, .old-price, del")
                    old_str = old_el.get_text(strip=True) if old_el else ""

                    scraped.append({
                        "package_id": pkg_id,
                        "title": title,
                        "developer": "",
                        "category": "應用程式",
                        "rating": 0.0,
                        "price": "$0" if default_free else price_str,
                        "original_price": old_str,
                        "is_free": default_free,
                        "source": source_label,
                        "icon": icon_url,
                        "url": f"https://play.google.com/store/apps/details?id={pkg_id}",
                    })
            except Exception as e:
                print(f"抓取 {target_url} 發生錯誤：{e}")

        browser.close()
    return scraped


def main():
    old_deals = fetch_existing_deals()
    raw_new_deals = scrape_new_appsales_deals()
    print(f"本次初步抓到新清單：{len(raw_new_deals)} 筆")

    merged_by_pkg = {}

    # 1. 處理新抓到的清單，並補齊開發者名稱與最新評分
    for item in raw_new_deals:
        pkg_id = item.get("package_id") or extract_package_id(item.get("url", ""))
        if not pkg_id or pkg_id in merged_by_pkg:
            continue
        enriched = verify_and_enrich_from_play(pkg_id, fallback_item=item)
        if enriched:
            merged_by_pkg[pkg_id] = enriched
        else:
            # 若 Play 查詢暫時超時，仍保留基本抓取資料並給預設開發者
            item["developer"] = item.get("developer") or "未知開發者"
            merged_by_pkg[pkg_id] = item
        time.sleep(0.3)

    # 2. 檢查上一次的舊資料：若不在這次新清單中，重新向 Play 確認是否還在特價中
    print("開始複查舊清單中是否還有正在特價的 APP...")
    for old_item in old_deals:
        if len(merged_by_pkg) >= MAX_DEALS:
            break
        pkg_id = old_item.get("package_id") or extract_package_id(old_item.get("url", ""))
        if not pkg_id or pkg_id in merged_by_pkg:
            continue

        verified = verify_and_enrich_from_play(pkg_id, fallback_item=old_item)
        if verified:
            print(f"  [仍在特價/保留] {verified['title']} ({verified['developer']})")
            merged_by_pkg[pkg_id] = verified
        time.sleep(0.3)

    # 3. 限制總數量最多 100 筆
    final_deals = list(merged_by_pkg.values())[:MAX_DEALS]
    print(f"最終輸出總筆數：{len(final_deals)} 筆（上限 {MAX_DEALS} 筆）")

    with open("deals.json", "w", encoding="utf-8") as f:
        json.dump(final_deals, f, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()