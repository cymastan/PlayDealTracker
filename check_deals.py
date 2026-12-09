import re
import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from playwright.sync_api import sync_playwright
from google_play_scraper import app

urls = [
    ("AppSales 限時免費專區", "https://www.app-sales.net/nowfree/"),
    ("AppSales 限時特價首頁", "https://www.app-sales.net/"),
    ("AppSales 熱門特價榜", "https://www.app-sales.net/mostpopular/"),
    ("Google Play 遊戲總榜", "https://play.google.com/store/games?hl=zh-TW&gl=TW"),
    ("Google Play 應用總榜", "https://play.google.com/store/apps?hl=zh-TW&gl=TW"),
    ("Google Play 角色扮演遊戲", "https://play.google.com/store/apps/category/GAME_ROLE_PLAYING?hl=zh-TW&gl=TW"),
    ("Google Play 策略遊戲", "https://play.google.com/store/apps/category/GAME_STRATEGY?hl=zh-TW&gl=TW"),
    ("Google Play 冒險遊戲", "https://play.google.com/store/apps/category/GAME_ADVENTURE?hl=zh-TW&gl=TW"),
    ("Google Play 個人化/圖示包", "https://play.google.com/store/apps/category/PERSONALIZATION?hl=zh-TW&gl=TW"),
    ("Google Play 實用工具", "https://play.google.com/store/apps/category/TOOLS?hl=zh-TW&gl=TW"),
]

found_candidates = {}

print("🚀 啟動擴大範圍掃描引擎（多分類榜單 ＋ 深度捲動 ＋ 多執行緒極速查詢）...\n")

with sync_playwright() as p:
    try:
        browser = p.chromium.launch(channel="chrome", headless=True)
    except Exception:
        browser = p.chromium.launch(channel="msedge", headless=True)

    page = browser.new_page(locale="zh-TW")

    for name, url in urls:
        try:
            print(f"📡 正在掃描：{name} ...")
            page.goto(url, wait_until="domcontentloaded", timeout=25000)
            page.wait_for_timeout(1500)

            # 若為 Google Play，切換至「熱門付費項目」展開打折榜單
            if "play.google.com" in url:
                paid_tab = page.get_by_text("熱門付費項目", exact=True)
                if paid_tab.count() > 0:
                    paid_tab.first.click()
                    page.wait_for_timeout(1200)

            # 深度往下捲動 7 次，並嘗試點擊「顯示更多 / More」按鈕以載入更多項目
            for _ in range(7):
                page.mouse.wheel(0, 2200)
                page.wait_for_timeout(600)
                more_btn = page.locator("button:has-text('More'), a:has-text('More'), button:has-text('顯示更多')").first
                if more_btn.count() > 0 and more_btn.is_visible():
                    try:
                        more_btn.click(timeout=1000)
                        page.wait_for_timeout(800)
                    except Exception:
                        pass

            if "nowfree" in url:
                for link in page.locator('a[href*="play.google.com/store/apps/details"]').all():
                    m = re.search(r"id=([a-zA-Z0-9._]+)", link.get_attribute("href") or "")
                    if m:
                        found_candidates[m.group(1)] = {"type": "FREE", "badge": "AppSales 限時免費"}

            elif "app-sales.net" in url:
                for link in page.locator('a[href*="play.google.com/store/apps/details"]').all():
                    m = re.search(r"id=([a-zA-Z0-9._]+)", link.get_attribute("href") or "")
                    if m and m.group(1) not in found_candidates:
                        found_candidates[m.group(1)] = {"type": "SALE", "badge": f"{name}"}

            else:
                rendered_html = page.content()
                for match in re.finditer(r"(\d{1,3}%\s*折扣)", rendered_html):
                    disc = match.group(1)
                    chunk = rendered_html[max(0, match.start() - 1500): match.end() + 1500]
                    pkg_m = re.search(r"/store/apps/details\?id=([a-zA-Z0-9._]+)", chunk)
                    if pkg_m:
                        pkg_id = pkg_m.group(1)
                        found_candidates[pkg_id] = {"type": "SALE", "badge": f"{name} ({disc})"}

        except Exception as e:
            print(f"⚠️ 掃描 [{name}] 時略過：{e}")

    browser.close()

print(f"\n📋 畫面掃描完成！共鎖定 {len(found_candidates)} 款不重複候選 APP，啟動 10 執行緒查詢台灣區價格...\n")

def fetch_tw_detail(pkg_id, meta):
    try:
        info = app(pkg_id, lang="zh-TW", country="tw")
        price = info.get("price", 0)
        currency = info.get("currency", "TWD")
        title = info.get("title", pkg_id)
        store_url = info.get("url", "")
        icon = info.get("icon", "")
        genre = info.get("genre", "其他")
        score = round(info.get("score") or 0, 1)
        developer = info.get("developer", "")

        return {
            "appId": pkg_id,
            "title": title,
            "developer": developer,
            "genre": genre,
            "score": score,
            "price": price,
            "currency": currency,
            "isFreeNow": (price == 0),
            "badge": meta["badge"],
            "icon": icon,
            "url": store_url
        }
    except Exception:
        return None

final_deals = []
with ThreadPoolExecutor(max_workers=10) as executor:
    futures = {
        executor.submit(fetch_tw_detail, pkg_id, meta): pkg_id
        for pkg_id, meta in found_candidates.items()
    }
    for future in as_completed(futures):
        res = future.result()
        if res:
            final_deals.append(res)

# 排序：限時免費 ($0) 排在最前面，其次依價格由低到高排列
final_deals.sort(key=lambda x: (not x["isFreeNow"], x["price"]))

for idx, item in enumerate(final_deals, 1):
    tag = "🔥 限時免費 ($0)" if item["isFreeNow"] else f"🏷️ 限時特價 (${item['price']} {item['currency']})"
    print(f"[{idx:03d}] {tag} | {item['title']} ({item['genre']} ★{item['score']})")
    print(f"      來源：{item['badge']} | 連結：{item['url']}")

with open("deals.json", "w", encoding="utf-8") as f:
    json.dump(final_deals, f, ensure_ascii=False, indent=2)

free_cnt = sum(1 for d in final_deals if d["isFreeNow"])
sale_cnt = len(final_deals) - free_cnt
print("\n" + "=" * 68)
print(f"🎉 擴大掃描完成！共取得 {len(final_deals)} 筆有效資料（🔥 限時免費 {free_cnt} 筆 ＋ 🏷️ 限時特價 {sale_cnt} 筆）")
print("💾 已完整儲存至 D:\\Desktop\\PlayDealTracker\\deals.json")
print("=" * 68)