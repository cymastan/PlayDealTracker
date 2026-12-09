import json
import os
import urllib.request

GIST_ID = "000562bade2581e3c4de33bc9902d9a8"
TOKEN = os.environ.get("GIST_TOKEN")

if not TOKEN:
    raise ValueError("找不到 GIST_TOKEN 環境變數！")

with open("deals.json", "r", encoding="utf-8") as f:
    deals_content = f.read()

url = f"https://api.github.com/gists/{GIST_ID}"
payload = {
    "description": "Google Play 限時免費與特價清單 (GitHub Actions 自動更新)",
    "files": {
        "deals.json": {
            "content": deals_content
        }
    }
}

req = urllib.request.Request(
    url,
    data=json.dumps(payload).encode("utf-8"),
    headers={
        "Authorization": f"Bearer {TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "Content-Type": "application/json"
    },
    method="PATCH"
)

with urllib.request.urlopen(req) as resp:
    if resp.status == 200:
        print("✅ 成功將最新 deals.json 同步至 GitHub Gist！")
    else:
        print(f"⚠️ 上傳狀態碼：{resp.status}")