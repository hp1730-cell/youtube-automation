"""YouTube の鍵（リフレッシュトークン）に付いている権限だけを表示する。鍵そのものは表示しない。"""
import os, requests
r = requests.post("https://oauth2.googleapis.com/token", timeout=30, data={
    "client_id": os.getenv("YT_CLIENT_ID"), "client_secret": os.getenv("YT_CLIENT_SECRET"),
    "refresh_token": os.getenv("YT_REFRESH_TOKEN"), "grant_type": "refresh_token"})
print("status", r.status_code)
print("SCOPES:", r.json().get("scope", r.json().get("error")))
