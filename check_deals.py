import json
import re
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright
from google_play_scraper import app as gp_app

GIST_RAW_URL = "https://gist.githubusercontent.com/cymastan/000562bade2581e3c4de33bc9902d9a8/raw/deals.json"
MAX_FREE_DEALS = 100   # 限免最多保留前 100 筆
MAX_SALE_DEALS = 100   # 特價最多保留前 100 筆
DEFAULT_USD_TO_TWD = 33.0
MAX_DETAIL_PAGES = 160 # 最多深入解析幾個站內詳情/合輯子頁面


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

    is_twd = (
        ("NT$" in upper_s)
        or ("TWD" in upper_s)
        or (currency.upper() == "TWD" and "US$" not in upper_s and "$" not in upper_s)
    )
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

        # 舊資料複查時，必須確認 Play 商店仍顯示免費或特價才保留
        if not is_new_scrape and not still_deal:
            return None

        base = dict(fallback_item) if fallback_item else {}
        base["package_id"] = pkg_id
        base["title"] = info.get("title") or base.get("title", "未命名應用")
        base["developer"] = info.get("developer") or base.get("developer", "未知開發者")
        base["category"] = info.get("genre") or base.get("category", "應用程式")
        score = info.get("score")
        base["rating"] = round(float(score), 1) if score else float(base.get("rating", 0.0))

        final_is_free = bool(is_free or price_val == 0 or base.get("is_free", False))
        base["is_free"] = final_is_free

        if final_is_free:
            base["price"] = "NT$0"
        else:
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
    except Exception:
        if is_new_scrape and fallback_item:
            fallback_item["developer"] = fallback_item.get("developer") or "未知開發者"
            return fallback_item
        return None


def parse_listing_soup(
    soup: BeautifulSoup,
    source_label: str,
    default_free: bool,
    usd_rate: float,
    seen_pkgs: set,
    scraped: list,
    internal_links: list,
    seen_internal_urls: set
):
    """解析列表頁面的直接 Play 連結與站內詳情/合輯連結"""
    # 1. 直接連向 Google Play 的項目
    for card in soup.select(".sale-list-item, .app-card, a[href*='play.google.com/store/apps/details']"):
        link_el = card if card.name == "a" else card.select_one("a[href*='play.google.com/store/apps/details']")
        if not link_el:
            continue
        pkg_id = extract_package_id(link_el.get("href", ""))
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

    # 2. 收集站內單品頁（/sales/）與開發者合輯頁（/collection/、/developer/）
    for a_tag in soup.select("a[href]"):
        href = a_tag.get("href", "")
        if any(k in href for k in ["/sales/", "/collection/", "/developer/"]):
            full_url = urllib.parse.urljoin("https://www.app-sales.net", href).split("#")[0]
            if full_url not in seen_internal_urls:
                seen_internal_urls.add(full_url)
                is_bundle = ("/collection/" in href) or ("/developer/" in href)
                lbl = f"{source_label} (合輯)" if is_bundle else source_label
                internal_links.append((full_url, lbl, default_free))


def scrape_new_appsales_deals(usd_rate: float) -> list:
    """跨分頁抓取 AppSales 限免（前 100+）與特價（前 100+）清單"""
    scraped = []
    seen_pkgs = set()
    internal_links = []
    seen_internal_urls = set()

    # 分別抓取多頁限免與多頁特價
    targets = [
        ("https://www.app-sales.net/nowfree/", "AppSales 限時免費", True, 6),
        ("https://www.app-sales.net/activesales/", "AppSales 限時特價", False, 8),
        ("https://www.app-sales.net/highlights/", "AppSales 精選特價", False, 3),
    ]

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            locale="zh-TW",
        )
        page = context.new_page()

        for base_url, source_label, default_free, max_pages in targets:
            for page_num in range(1, max_pages + 1):
                # 檢查該分類是否已累積足夠候選數量（保留緩衝以防部分下架）
                free_so_far = sum(1 for x in scraped if x["is_free"])
                sale_so_far = sum(1 for x in scraped if not x["is_free"])
                if default_free and free_so_far >= MAX_FREE_DEALS + 25:
                    break
                if not default_free and sale_so_far >= MAX_SALE_DEALS + 35:
                    break

                page_url = base_url if page_num == 1 else f"{base_url}?page={page_num}"
                try:
                    print(f"正在抓取分頁：{page_url}")
                    page.goto(page_url, wait_until="domcontentloaded", timeout=35000)
                    page.wait_for_timeout(1800)
                    before_count = len(seen_pkgs) + len(seen_internal_urls)
                    soup = BeautifulSoup(page.content(), "html.parser")
                    parse_listing_soup(
                        soup,
                        source_label,
                        default_free,
                        usd_rate,
                        seen_pkgs,
                        scraped,
                        internal_links,
                        seen_internal_urls
                    )
                    after_count = len(seen_pkgs) + len(seen_internal_urls)
                    # 若這一頁完全沒有新項目，代表已到底部
                    if after_count == before_count:
                        print(f"  {page_url} 無更多新項目，提前結束此分類翻頁")
                        break
                except Exception as e:
                    print(f"抓取 {page_url} 發生錯誤：{e}")
                    break

        # 深入解析站內詳情頁與開發者合輯頁，補齊包名
        print(f"共收集到 {len(internal_links)} 個站內詳情/合輯連結，準備展開前 {min(len(internal_links), MAX_DETAIL_PAGES)} 個...")
        for detail_url, detail_source, default_free in internal_links[:MAX_DETAIL_PAGES]:
            free_so_far = sum(1 for x in scraped if x["is_free"])
            sale_so_far = sum(1 for x in scraped if not x["is_free"])
            if default_free and free_so_far >= MAX_FREE_DEALS + 25:
                continue
            if not default_free and sale_so_far >= MAX_SALE_DEALS + 35:
                continue

            try:
                page.goto(detail_url, wait_until="domcontentloaded", timeout=25000)
                page.wait_for_timeout(1000)
                d_soup = BeautifulSoup(page.content(), "html.parser")

                price_el = d_soup.select_one(".price-new, .sale-price, .price")
                raw_price = price_el.get_text(strip=True) if price_el else ("NT$0" if default_free else "特價中")
                twd_price = "NT$0" if default_free else format_to_twd(raw_price, currency="USD", usd_rate=usd_rate)

                old_el = d_soup.select_one(".price-old, .old-price, del")
                raw_old = old_el.get_text(strip=True) if old_el else ""
                twd_old = format_to_twd(raw_old, currency="USD", usd_rate=usd_rate) if raw_old else ""

                for link_el in d_soup.select("a[href*='play.google.com/store/apps/details']"):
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
                        "price": twd_price,
                        "original_price": twd_old,
                        "is_free": default_free,
                        "source": detail_source,
                        "icon": "",
                        "url": f"https://play.google.com/store/apps/details?id={pkg_id}",
                    })
            except Exception as e:
                print(f"展開 {detail_url} 失敗：{e}")

        browser.close()
    return scraped


def enrich_batch_parallel(items: list, usd_rate: float, is_new_scrape: bool) -> list:
    """使用多執行緒平行向台灣 Play 商店查詢資料，大幅縮短執行時間"""
    if not items:
        return []
    results = [None] * len(items)
    with ThreadPoolExecutor(max_workers=5) as executor:
        future_to_idx = {
            executor.submit(
                verify_and_enrich_from_play,
                item.get("package_id") or extract_package_id(item.get("url", "")),
                usd_rate,
                item,
                is_new_scrape
            ): idx
            for idx, item in enumerate(items)
        }
        for future in as_completed(future_to_idx):
            idx = future_to_idx[future]
            try:
                results[idx] = future.result()
            except Exception:
                results[idx] = None
    return [r for r in results if r is not None]


def main():
    usd_rate = get_usd_to_twd_rate()
    old_deals = fetch_existing_deals()
    raw_new_deals = scrape_new_appsales_deals(usd_rate)
    print(f"本次跨頁掃描共抓到新候選：{len(raw_new_deals)} 筆")

    # 去重候選項目
    unique_new_items = []
    seen_new_pkgs = set()
    for item in raw_new_deals:
        pkg_id = item.get("package_id") or extract_package_id(item.get("url", ""))
        if pkg_id and pkg_id not in seen_new_pkgs:
            seen_new_pkgs.add(pkg_id)
            unique_new_items.append(item)

    # 1. 平行向台灣 Google Play 補齊最新價格與開發者
    print("正在向台灣 Google Play 查詢台幣價格與開發者資訊...")
    enriched_new = enrich_batch_parallel(unique_new_items, usd_rate=usd_rate, is_new_scrape=True)

    free_list = []
    sale_list = []
    added_pkgs = set()

    for deal in enriched_new:
        pkg_id = deal["package_id"]
        if pkg_id in added_pkgs:
            continue
        if deal["is_free"]:
            if len(free_list) < MAX_FREE_DEALS:
                free_list.append(deal)
                added_pkgs.add(pkg_id)
        else:
            if len(sale_list) < MAX_SALE_DEALS:
                sale_list.append(deal)
                added_pkgs.add(pkg_id)

    # 2. 若限免或特價尚未滿 100 筆，從舊清單複查仍在特價的項目補滿
    if len(free_list) < MAX_FREE_DEALS or len(sale_list) < MAX_SALE_DEALS:
        old_candidates = [
            o for o in old_deals
            if (o.get("package_id") or extract_package_id(o.get("url", ""))) not in added_pkgs
        ]
        if old_candidates:
            print(f"正在複查舊清單（共 {len(old_candidates)} 筆）以補齊限免/特價名額...")
            verified_old = enrich_batch_parallel(old_candidates, usd_rate=usd_rate, is_new_scrape=False)
            for deal in verified_old:
                pkg_id = deal["package_id"]
                if pkg_id in added_pkgs:
                    continue
                if deal["is_free"] and len(free_list) < MAX_FREE_DEALS:
                    free_list.append(deal)
                    added_pkgs.add(pkg_id)
                elif not deal["is_free"] and len(sale_list) < MAX_SALE_DEALS:
                    sale_list.append(deal)
                    added_pkgs.add(pkg_id)

    final_deals = free_list + sale_list
    print(f"最終輸出：限免 {len(free_list)} 筆 ＋ 特價 {len(sale_list)} 筆 ＝ 總計 {len(final_deals)} 筆")

    with open("deals.json", "w", encoding="utf-8") as f:
        json.dump(final_deals, f, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()