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
DEFAULT_USD_TO_TWD = 33.0
MAX_BUNDLE_PAGES = 15  # 每次最多展開幾個開發者合輯子頁面，避免執行過久


def get_usd_to_twd_rate() -> float:
    """取得最新美元兌台幣匯率（用於備援美元價格換算）"""
    try:
        resp = requests.get("https://open.er-api.com/v6/latest/USD", timeout=10)
        if resp.status_code == 200:
            rate = resp.json().get("rates", {}).get("TWD")
            if rate and float(rate) > 0:
                print(f"取得即時匯率：1 USD = {rate} TWD")
                return float(rate)
    except Exception as e:
        print(f"取得即時匯率失敗，使用預設匯率 {DEFAULT_USD_TO_TWD}：{e}")
    return DEFAULT_USD_TO_TWD


def format_to_twd(raw_val, currency: str = "TWD", usd_rate: float = DEFAULT_USD_TO_TWD) -> str:
    """將價格統一格式化為台幣整數（NT$XX）"""
    if raw_val is None:
        return ""
    s = str(raw_val).strip()
    if not s:
        return ""

    upper_s = s.upper()
    if any(k in upper_s for k in ["FREE", "免費", "限免"]):
        return "NT$0"

    # 兼容歐美逗號小數點（如 3,68 $ -> 3.68）
    normalized_num = s
    if re.search(r"\d+,\d{2}(?!\d)", s) and "." not in s:
        normalized_num = s.replace(",", ".")

    num_match = re.search(r"(\d+(?:,\d{3})*(?:\.\d+)?)", normalized_num)
    if not num_match:
        return s

    amount = float(num_match.group(1).replace(",", ""))
    if amount == 0:
        return "NT$0"

    is_twd = ("NT$" in upper_s) or ("TWD" in upper_s) or (currency.upper() == "TWD" and "US$" not in upper_s and "$" not in upper_s)
    if not is_twd:
        amount = amount * usd_rate

    twd_int = int(round(amount))
    return f"NT${twd_int:,}"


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


def verify_and_enrich_from_play(
    pkg_id: str,
    usd_rate: float,
    fallback_item: dict = None,
    is_new_scrape: bool = False
) -> dict | None:
    """向台灣 Google Play 查詢最新台幣價格、開發者與評分"""
    if not pkg_id:
        return None
    try:
        info = gp_app(pkg_id, lang="zh-TW", country="tw")
        is_free = bool(info.get("free", False))
        on_sale = bool(info.get("sale", False))
        price_val = info.get("price", 0)
        currency = info.get("currency") or "TWD"
        original_price = info.get("originalPrice") or ""

        still_deal = is_free or on_sale or (price_val == 0)

        # 如果是舊資料複查，必須確認 Play 商店仍顯示免費或特價才保留
        if not is_new_scrape and not still_deal:
            print(f"  [舊資料已恢復原價/剔除] {info.get('title', pkg_id)}")
            return None

        base = dict(fallback_item) if fallback_item else {}
        base["package_id"] = pkg_id
        base["title"] = info.get("title") or base.get("title", "未命名應用")
        base["developer"] = info.get("developer") or base.get("developer", "未知開發者")
        base["category"] = info.get("genre") or base.get("category", "應用程式")
        score = info.get("score")
        base["rating"] = round(float(score), 1) if score else float(base.get("rating", 0.0))

        # 判斷是否免費
        final_is_free = bool(is_free or price_val == 0 or base.get("is_free", False))
        base["is_free"] = final_is_free

        if final_is_free:
            base["price"] = "NT$0"
        else:
            # 台灣 Play 商店有價格就用台灣台幣價，否則沿用 AppSales 換算的台幣價
            if price_val and float(price_val) > 0:
                base["price"] = format_to_twd(price_val, currency=currency, usd_rate=usd_rate)
            elif not base.get("price"):
                base["price"] = "特價中"

        raw_orig = original_price if original_price else base.get("original_price", "")
        if raw_orig:
            base["original_price"] = format_to_twd(
                raw_orig,
                currency=currency if original_price else "TWD",
                usd_rate=usd_rate
            )
        else:
            base["original_price"] = ""

        base["icon"] = info.get("icon") or base.get("icon", "")
        base["url"] = f"https://play.google.com/store/apps/details?id={pkg_id}"
        base["source"] = base.get("source", "Google Play 限免特價")
        return base
    except Exception as e:
        print(f"  [查詢台灣 Play 失敗] {pkg_id}: {e}")
        # 若為新抓到的資料，即使台灣商店查不到仍保留 AppSales 原始資訊
        if is_new_scrape and fallback_item:
            fallback_item["developer"] = fallback_item.get("developer") or "未知開發者"
            return fallback_item
        return None


def scroll_to_load_more(page, scroll_times: int = 6):
    """模擬向下捲動，觸發 AppSales 載入更多歷史特價"""
    for _ in range(scroll_times):
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        page.wait_for_timeout(1500)


def scrape_new_appsales_deals(usd_rate: float) -> list:
    """使用 Playwright 抓取最新 AppSales 限免與特價清單（含自動捲動與開發者合輯展開）"""
    scraped = []
    seen_pkgs = set()
    bundle_links = []  # 儲存 (合輯網址, 來源標籤, 是否限免)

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
                print(f"正在載入 {target_url} 並自動向下捲動載入更多...")
                page.goto(target_url, wait_until="networkidle", timeout=45000)
                page.wait_for_timeout(2000)
                scroll_to_load_more(page, scroll_times=6)

                soup = BeautifulSoup(page.content(), "html.parser")

                # 1. 抓取直接連向 Google Play 的卡片
                for card in soup.select(".sale-list-item, .app-card, a[href*='play.google.com/store/apps/details']"):
                    link_el = card if card.name == "a" else card.select_one("a[href*='play.google.com/store/apps/details']")
                    if not link_el:
                        continue
                    play_url = link_el.get("href", "")
                    pkg_id = extract_package_id(play_url)
                    if not pkg_id or pkg_id in seen_pkgs:
                        continue
                    seen_pkgs.add(pkg_id)

                    title_el = card.select_one(".app-name, .title, h3, h4")
                    title = title_el.get_text(strip=True) if title_el else pkg_id

                    img_el = card.select_one("img")
                    icon_url = (img_el.get("data-src") or img_el.get("src") or "") if img_el else ""

                    price_el = card.select_one(".price-new, .sale-price, .price")
                    raw_price = price_el.get_text(strip=True) if price_el else ("NT$0" if default_free else "特價中")
                    twd_price = "NT$0" if default_free else format_to_twd(raw_price, currency="USD", usd_rate=usd_rate)

                    old_el = card.select_one(".price-old, .old-price, del")
                    raw_old = old_el.get_text(strip=True) if old_el else ""
                    twd_old = format_to_twd(raw_old, currency="USD", usd_rate=usd_rate) if raw_old else ""

                    scraped.append({
                        "package_id": pkg_id,
                        "title": title,
                        "developer": "",
                        "category": "應用程式",
                        "rating": 0.0,
                        "price": twd_price,
                        "original_price": twd_old,
                        "is_free": default_free,
                        "source": source_label,
                        "icon": icon_url,
                        "url": f"https://play.google.com/store/apps/details?id={pkg_id}",
                    })

                # 2. 收集站內「開發者合輯」子頁面連結（如 /collection/ 或 /developer/）
                for a_tag in soup.select("a[href]"):
                    href = a_tag.get("href", "")
                    if any(k in href for k in ["/collection/", "/developer/", "/sale/"]):
                        full_bundle_url = urllib.parse.urljoin("https://www.app-sales.net", href)
                        if full_bundle_url not in [b[0] for b in bundle_links]:
                            bundle_links.append((full_bundle_url, f"{source_label} (合輯)", default_free))

            except Exception as e:
                print(f"抓取 {target_url} 發生錯誤：{e}")

        # 3. 逐一進入開發者合輯子頁面抓出裡面的所有 APP
        print(f"偵測到 {len(bundle_links)} 個開發者合輯連結，準備展開前 {min(len(bundle_links), MAX_BUNDLE_PAGES)} 個...")
        for bundle_url, bundle_source, default_free in bundle_links[:MAX_BUNDLE_PAGES]:
            try:
                page.goto(bundle_url, wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(1500)
                b_soup = BeautifulSoup(page.content(), "html.parser")
                for link_el in b_soup.select("a[href*='play.google.com/store/apps/details']"):
                    pkg_id = extract_package_id(link_el.get("href", ""))
                    if not pkg_id or pkg_id in seen_pkgs:
                        continue
                    seen_pkgs.add(pkg_id)
                    scraped.append({
                        "package_id": pkg_id,
                        "title": pkg_id,
                        "developer": "",
                        "category": "應用程式",
                        "rating": 0.0,
                        "price": "NT$0" if default_free else "特價中",
                        "original_price": "",
                        "is_free": default_free,
                        "source": bundle_source,
                        "icon": "",
                        "url": f"https://play.google.com/store/apps/details?id={pkg_id}",
                    })
            except Exception as e:
                print(f"展開合輯 {bundle_url} 失敗：{e}")

        browser.close()
    return scraped


def main():
    usd_rate = get_usd_to_twd_rate()
    old_deals = fetch_existing_deals()
    raw_new_deals = scrape_new_appsales_deals(usd_rate)
    print(f"本次完整掃描抓到新清單：{len(raw_new_deals)} 筆")

    merged_by_pkg = {}

    # 1. 處理新抓到的清單，補齊台灣 Play 商店台幣價格與開發者
    for item in raw_new_deals:
        if len(merged_by_pkg) >= MAX_DEALS:
            break
        pkg_id = item.get("package_id") or extract_package_id(item.get("url", ""))
        if not pkg_id or pkg_id in merged_by_pkg:
            continue
        enriched = verify_and_enrich_from_play(
            pkg_id,
            usd_rate=usd_rate,
            fallback_item=item,
            is_new_scrape=True
        )
        if enriched:
            merged_by_pkg[pkg_id] = enriched
        time.sleep(0.25)

    # 2. 複查舊清單中是否仍在特價（補滿至 100 筆上限）
    print("開始複查舊清單中是否還有正在特價的 APP...")
    for old_item in old_deals:
        if len(merged_by_pkg) >= MAX_DEALS:
            break
        pkg_id = old_item.get("package_id") or extract_package_id(old_item.get("url", ""))
        if not pkg_id or pkg_id in merged_by_pkg:
            continue

        verified = verify_and_enrich_from_play(
            pkg_id,
            usd_rate=usd_rate,
            fallback_item=old_item,
            is_new_scrape=False
        )
        if verified:
            print(f"  [仍在特價/保留] {verified['title']} ({verified['price']})")
            merged_by_pkg[pkg_id] = verified
        time.sleep(0.25)

    # 3. 限制總數量最多 100 筆
    final_deals = list(merged_by_pkg.values())[:MAX_DEALS]
    print(f"最終輸出總筆數：{len(final_deals)} 筆（上限 {MAX_DEALS} 筆）")

    with open("deals.json", "w", encoding="utf-8") as f:
        json.dump(final_deals, f, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()