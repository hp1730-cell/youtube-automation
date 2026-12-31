"""YouTube 動画の自動生成エンジン

  1. 台本     : ① Google 検索で企画の事実を集めた「取材メモ」を作成
               ② 取材メモをもとに Gemini（構造化出力）で台本を執筆
               ③ 別の視点で「企画との一致度・具体性」を採点し、基準未満なら指摘を渡して書き直し
  2. 音声     : VOICEVOX（使えない場合は gTTS）でシーンごとにナレーションを合成
  3. 画像     : Pollinations で 1シーン1枚生成（失敗時は Pixabay → 代替画像）
  4. 映像     : 中心基準のゆっくりしたズーム／パン、シーン間クロスフェード、日本語字幕、章ラベル、
               解説キャラ（表情切り替え・声に合わせた揺れ）
  5. 書き出し : フレームを ffmpeg に直接流し込み、BGM（任意）と音量調整をかけて MP4 化
  出力: work/final.mp4, thumbnail.jpg, metadata.json, script.json, research.md, review.json
"""
import io
import os
import re
import sys
import json
import time
import wave
import random
import logging
import subprocess
import traceback
import urllib.parse
from pathlib import Path

import numpy as np
import requests
from PIL import Image, ImageChops, ImageDraw, ImageEnhance, ImageFilter, ImageFont
from pydantic import BaseModel, Field

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("YouTubeAuto")

# ============================== 設定 ==============================
WORK = Path(os.getenv("WORK_DIR", "work"))
IMG_DIR = WORK / "images"
AUDIO_DIR = WORK / "audio"

W, H = 1920, 1080
FPS = int(os.getenv("VIDEO_FPS", "30"))
SR = 24000                 # 音声のサンプリングレート
SCENE_GAP = 0.35           # シーン間の無音（秒）
FADE = 0.6                 # クロスフェード（秒）
SRC_SCALE = 1.18           # ズーム・パン用に元画像を少し大きめに用意する倍率

TARGET_MINUTES = float(os.getenv("TARGET_MINUTES", "8"))
CHARS_PER_MIN = int(os.getenv("CHARS_PER_MIN", "375"))  # 1分あたりのナレーション文字数の目安（VOICEVOX 1.05倍速）
TARGET_CHARS = int(TARGET_MINUTES * CHARS_PER_MIN)

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
# 使う Gemini モデル（左から順に試す）。使えないモデルは自動で飛ばし、
# エラーに書かれた後継モデルや、API の一覧から見つけた新しい flash 系モデルに自動で切り替える。
GEMINI_MODELS = [m.strip() for m in os.getenv("GEMINI_MODELS", "gemini-3.8-flash,gemini-3.5-flash-lite").split(",") if m.strip()]
GEMINI_BUDGET_SEC = float(os.getenv("GEMINI_BUDGET_SEC", "300"))  # 1回の呼び出しで Gemini を待つ時間の上限（秒）

# Gemini が使えないとき（混雑・上限超過）の予備。企画案と同じ Groq の無料枠を使う
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
# 任意：OpenRouter の無料モデル（openrouter.ai で無料登録・カード不要。Secrets に OPENROUTER_API_KEY）
OPENROUTER_API_KEY = (os.getenv("OPENROUTER_API_KEY") or "").strip() or None
OPENROUTER_MODELS = [m.strip() for m in (os.getenv("OPENROUTER_MODELS") or "").split(",") if m.strip()]
# Groq の予備モデル（左から順に試す）。実際に使えるものだけを API の一覧で確かめてから使う
GROQ_MODELS = [m.strip() for m in (os.getenv("GROQ_MODELS") or
               "openai/gpt-oss-120b,openai/gpt-oss-20b,qwen/qwen3-32b,moonshotai/kimi-k2-instruct,"
               "meta-llama/llama-4-maverick-17b-128e-instruct,llama-3.3-70b-versatile").split(",") if m.strip()]
GEMINI_TIMEOUT_SEC = int(os.getenv("GEMINI_TIMEOUT_SEC", "480"))  # これ以上返事がなければあきらめて次へ（固まり防止）
GROQ_TPM = int(os.getenv("GROQ_TPM", "8000"))                      # 無料枠の1分あたりのトークン上限（送る量＋返す量）

PIXABAY_API_KEY = os.getenv("PIXABAY_API_KEY")
# 任意（動画素材をもっと増やしたいとき。無料・カード不要）。貼り付け時に混ざった空白・改行・全角文字は取り除く
PEXELS_API_KEY = re.sub(r"[^A-Za-z0-9]", "", os.getenv("PEXELS_API_KEY") or "") or None
POLLINATIONS_TOKEN = os.getenv("POLLINATIONS_TOKEN")
POLLINATIONS_MODEL = os.getenv("POLLINATIONS_MODEL", "flux")
IMAGE_INTERVAL = float(os.getenv("IMAGE_INTERVAL", "1"))   # 画像 API の呼び出し間隔（秒）
# 映像の取り寄せ先（左から順に試す）。まず動画素材、なければ写真。
#   wikimedia_video = 実物の映像（艦船・機体など。米軍などの公開映像が多い）
#   pixabay_video / pexels_video = 無料の動画素材（街・海・お金・暮らしなど一般的な場面）
#   wikimedia = 実物の写真、pixabay = 写真素材、ai = AI生成（初期設定では使わない）
IMAGE_SOURCES = [x.strip() for x in (os.getenv("IMAGE_SOURCES") or
                 "wikimedia_video,pixabay_video,pexels_video,wikimedia,pixabay").split(",") if x.strip()]
CLIP_MAX_MB = 120   # これより大きい動画ファイルは取り寄せない
UA = {"User-Agent": "youtube-automation/1.0 (https://github.com/hp1730-cell/youtube-automation)"}
IMAGE_STYLE = os.getenv(
    "IMAGE_STYLE",
    "anime style illustration, detailed background art, soft cinematic lighting, "
    "harmonious color palette, clean lines, no text, no letters, no watermark",
)

VOICEVOX_URL = os.getenv("VOICEVOX_URL", "http://localhost:50021")
VOICEVOX_SPEAKER = int(os.getenv("VOICEVOX_SPEAKER") or "12")  # 12 = 白上虎太郎（ふつう）。Variables で変更可
VOICEVOX_SPEED = float(os.getenv("VOICEVOX_SPEED", "1.05"))  # 視聴者の中心が50代以上なので、少しゆっくりめ
TTS_ENGINE = os.getenv("TTS_ENGINE", "voicevox")               # voicevox / gtts

SUB_FONT_SIZE = int(os.getenv("SUB_FONT_SIZE", "64"))          # 本編の字幕の大きさ（見やすさ重視で大きめ）
SHORT_SUB_FONT_SIZE = int(os.getenv("SHORT_SUB_FONT_SIZE", "72"))  # ショートの字幕の大きさ
FONT_PATH = os.getenv("FONT_PATH", "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc")
BGM_PATH = Path(os.getenv("BGM_PATH", "assets/bgm.mp3"))
BGM_VOLUME = float(os.getenv("BGM_VOLUME", "0.10"))

INPUT_TITLE = (os.getenv("INPUT_VIDEO_TITLE") or "").strip()
INPUT_PLAN = (os.getenv("INPUT_PLAN_TEXT") or "").strip()
CHANNEL_THEME = os.getenv("CHANNEL_THEME") or "幅広いジャンルの雑学・解説"

CAMERA_MOTIONS = ("zoom_in", "zoom_out", "pan_left", "pan_right")
EXPRESSIONS = ("normal", "smile", "surprised", "thinking")
# 実際に使う表情。ここにない表情は「通常（口パクあり）」で喋らせる。例: normal だけにすると、ずっと喋っている見た目になる
CHAR_EXPRESSIONS = {e.strip() for e in (os.getenv("CHAR_EXPRESSIONS") or "normal").split(",") if e.strip()}

# 解説キャラクター（assets/character/*.png があれば画面右下に表示）
CHARACTER_DIR = Path(os.getenv("CHARACTER_DIR", "assets/character"))
CHARACTER_HEIGHT = int(os.getenv("CHARACTER_HEIGHT", "430"))
CHAR_OUTLINE = os.getenv("CHAR_OUTLINE", "false").lower() == "true"  # キャラの周りの白フチ（既定はなし）
TALK_SCALE = float(os.getenv("TALK_SCALE", "1.12"))  # 口パク素材と表情素材の顔の大きさを揃える倍率
MOUTHS = ("a", "i", "u", "e", "o", "n")

# 台本の品質チェック（企画との一致度・具体性）の合格ライン（10点満点）
MIN_RELEVANCE = int(os.getenv("MIN_RELEVANCE", "8"))
MIN_SPECIFICITY = int(os.getenv("MIN_SPECIFICITY", "7"))
SCRIPT_ROUNDS = int(os.getenv("SCRIPT_ROUNDS", "3"))


# ============================== 1. 台本 ==============================

class Scene(BaseModel):
    narration: str = Field(description="日本語のナレーション。話し言葉で1〜3文、40〜90文字。")
    image_prompt: str = Field(description="このシーンの挿絵を描くための英語プロンプト。被写体・場所・構図・光を具体的に。文字は含めない。")
    search_keyword: str = Field(description="このシーンに映す実物の写真を探す英語の検索語。写っている物そのものを"
                                            "具体的な名詞で（例: JMSDF destroyer Izumo, F-35 fighter jet, "
                                            "Kashiwazaki-Kariwa Nuclear Power Plant, Japanese yen banknotes）。")
    video_keyword: str = Field(default="", description="動画素材を探す英語の検索語。動きのある一般的な場面を2〜4語で"
                                                      "（例: warship sailing at sea, fighter jet takeoff, busy Tokyo street）。")
    camera: str = Field(description="zoom_in, zoom_out, pan_left, pan_right のいずれか。")
    expression: str = Field(description="このシーンでの解説キャラの表情。normal, smile, surprised, thinking のいずれか。")


class Chapter(BaseModel):
    title: str = Field(description="章のタイトル（日本語、15文字以内）")
    scenes: list[Scene]


class Script(BaseModel):
    video_title: str = Field(description="YouTube の動画タイトル（日本語、20〜32文字）。【初心者向け】【徹底解説】などの飾りや"
                                         "ハッシュタグは付けない。視聴者が「自分に関係ある」「なぜ？」と思う短い言い方にする")
    description: str = Field(description="動画の概要欄の本文（日本語、3〜5行）")
    tags: list[str] = Field(description="YouTube のタグ 8〜15個")
    thumbnail_text: str = Field(description="サムネイルに大きく載せる2行のコピー。1行目と2行目を改行(\\n)で区切り、各行2〜7文字。"
                                            "単語の途中で改行しない。思わずクリックしたくなる強い言葉（例: スマホが\\n危ない！）")
    topic_keyword: str = Field(default="", description="動画全体のテーマを表す英語の検索語2〜4語（例: Japanese Imperial Family / "
                                                      "Tokyo Imperial Palace / Japanese national budget）。映像探しの最後の手がかりに使う")
    thumbnail_prompt: str = Field(description="サムネイル用の挿絵の英語プロンプト。動画の主題そのもの（例: スマホの話ならスマートフォン本体、"
                                              "お金の話なら紙幣や財布）を画面の左〜中央に大きくはっきり描く。明るく高コントラストで、背景はシンプル。"
                                              "画面の右側3分の1は人物を置くので主題を置かない。人物・文字・ロゴは描かない。")
    chapters: list[Chapter]


class Review(BaseModel):
    relevance: int = Field(description="企画（タイトル・つかみ・構成）にどれだけ沿っているか。1〜10")
    specificity: int = Field(description="具体的な事実・数字・事例がどれだけ含まれ、中身があるか。1〜10")
    issues: list[str] = Field(description="改善すべき具体的な問題点（日本語）。企画から逸れている箇所、抽象的で中身のない箇所、繰り返し、事実の誤りの疑いなど")
    off_topic_scenes: list[int] = Field(description="企画と関係が薄い、または中身のないシーンの番号")


def plan_text() -> str:
    return INPUT_PLAN or f"テーマ: {INPUT_TITLE or 'おまかせ（視聴者が驚く身近な雑学）'}"


def gemini_client():
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY が設定されていません。")
    from google import genai
    from google.genai import types
    # 返事が来ないまま何時間も固まらないよう、1回の問い合わせに時間制限を付ける（単位はミリ秒）
    return genai.Client(api_key=GEMINI_API_KEY, http_options=types.HttpOptions(timeout=GEMINI_TIMEOUT_SEC * 1000))


_DEAD_MODELS: set[str] = set()      # 404 などで使えなかったモデル
_GEMINI_SKIP_UNTIL = 0.0             # Gemini が混雑・上限超過で全滅したら、しばらく Groq を直接使う
_DISCOVERED = False                  # API のモデル一覧をもう調べたか


def _discover_models(client) -> list[str]:
    """API のモデル一覧から、文章生成に使える flash 系モデルを新しい順に返す（上位4つまで）。"""
    found = []
    try:
        for m in client.models.list():
            name = (m.name or "").removeprefix("models/")
            actions = getattr(m, "supported_actions", None) or []
            if name.startswith("gemini-") and "flash" in name and "generateContent" in actions and not any(
                    k in name for k in ("image", "tts", "audio", "live", "embedding", "preview", "exp", "omni")):
                found.append(name)
    except Exception as e:
        log.warning(f"モデル一覧の取得に失敗: {e}")

    def version(n: str):
        v = re.search(r"gemini-(\d+(?:\.\d+)?)", n)
        return (float(v.group(1)) if v else 0, "lite" not in n)
    found.sort(key=version, reverse=True)
    if found:
        log.info(f"使える可能性のあるモデル: {', '.join(found[:4])}")
    return found[:4]


def call_gemini(prompt: str, config, label: str, budget_sec: float = GEMINI_BUDGET_SEC, models: list | None = None):
    """モデルを順に試す。混雑（503）は間隔をあけて再試行、上限超過（429）は早めに次のモデルへ。
    1回の呼び出しで待つ時間の合計は budget_sec まで（GitHub Actions の無料枠を無駄にしないため）。"""
    global _DISCOVERED
    client = gemini_client()
    deadline = time.time() + budget_sec
    last_err = None
    queue = [m for m in (models or GEMINI_MODELS) if m not in _DEAD_MODELS]
    while queue and time.time() < deadline:
        model = queue.pop(0)
        if model in _DEAD_MODELS:
            continue
        for attempt in range(3):
            if time.time() >= deadline:
                break
            try:
                log.info(f"Gemini（{model}）: {label}（試行 {attempt + 1}）")
                resp = client.models.generate_content(model=model, contents=prompt, config=config)
                if models is None:  # 次回から最初にこのモデルを使う
                    if model in GEMINI_MODELS:
                        GEMINI_MODELS.remove(model)
                    GEMINI_MODELS.insert(0, model)
                return resp
            except Exception as e:
                last_err = e
                msg = str(e)
                log.warning(f"Gemini エラー: {msg[:200]}")
                if "404" in msg or "NOT_FOUND" in msg or "limit: 0" in msg or "limit:0" in msg:
                    # このモデルは使えない（終了済み・無料枠なし）。エラー文に後継モデルがあれば候補に足す
                    _DEAD_MODELS.add(model)
                    for nxt in re.findall(r"use models/([\w.\-]+)", msg):
                        if nxt not in _DEAD_MODELS and nxt not in queue:
                            log.info(f"エラーで案内された後継モデル {nxt} を試します。")
                            queue.insert(0, nxt)
                    break
                if "timed out" in msg.lower() or "timeout" in type(e).__name__.lower() \
                        or "disconnected" in msg.lower():
                    break  # 返事が来なかった：同じモデルで待ち直さず、次のモデル（だめなら Groq）へ
                if "429" in msg or "RESOURCE_EXHAUSTED" in msg:
                    if attempt >= 1:
                        break          # 上限超過は1回だけ待って再試行し、だめなら次のモデルへ
                    time.sleep(min(20, max(0, deadline - time.time())))
                    continue
                # 混雑（503）などは、1回だけ間隔をあけて再試行し、だめなら空いていることの多い軽いモデルへ
                if attempt >= 1:
                    break
                time.sleep(min(30, max(0, deadline - time.time())))
        if not queue and not _DISCOVERED and models is None and time.time() < deadline:
            _DISCOVERED = True  # 候補が尽きたら、API の一覧から探す（1回だけ）
            queue = [m for m in _discover_models(client) if m not in _DEAD_MODELS]
    raise RuntimeError(f"Gemini の呼び出しに失敗しました（{label}）: {last_err}")


# ---------- Groq（Gemini が使えないときの予備。無料枠あり） ----------

_GROQ_AVAILABLE: list[str] | None = None


def groq_models(client) -> list[str]:
    """GROQ_MODELS のうち、今 Groq で実際に使えるモデルだけを返す（廃止されたモデルで時間を無駄にしない）。"""
    global _GROQ_AVAILABLE
    if _GROQ_AVAILABLE is None:
        try:
            ids = {m.id for m in client.models.list().data}
            _GROQ_AVAILABLE = [m for m in GROQ_MODELS if m in ids]
            # 候補が廃止されても困らないよう、一覧にある他の文章生成モデルも後ろに足す（音声・安全判定用などは除く）
            extra = sorted(i for i in ids if i not in _GROQ_AVAILABLE and not re.search(
                r"whisper|tts|guard|playai|distil|orpheus|compound|prompt|safeguard|vision", i, re.I))
            _GROQ_AVAILABLE += extra
            _GROQ_AVAILABLE = _GROQ_AVAILABLE or GROQ_MODELS
            gone = [m for m in GROQ_MODELS if m not in ids]
            if gone:
                log.info(f"Groq で使えないモデルを外しました: {', '.join(gone)}")
        except Exception as e:
            log.warning(f"Groq のモデル一覧を取得できませんでした: {e}")
            _GROQ_AVAILABLE = GROQ_MODELS
        log.info(f"Groq で使うモデル: {', '.join(_GROQ_AVAILABLE)}")
    return _GROQ_AVAILABLE


def call_groq(prompt: str, label: str, temperature: float, json_mode: bool) -> str:
    if not GROQ_API_KEY:
        raise RuntimeError("GROQ_API_KEY が設定されていません。")
    from groq import Groq
    client = Groq(api_key=GROQ_API_KEY, timeout=300, max_retries=1)
    last_err = None
    # 送る量＋返す量が無料枠の上限を超えると 413 になるので、返す量の上限を文章の長さに合わせて決める
    prompt_tokens = int(len(prompt) * 0.9) + 200
    max_out = max(2048, min(16000, GROQ_TPM - prompt_tokens))
    for model in groq_models(client):
        use_json = json_mode
        for attempt in range(2):
            try:
                log.info(f"Groq（{model}）: {label}（試行 {attempt + 1}）")
                kwargs = {"response_format": {"type": "json_object"}} if use_json else {}
                r = client.chat.completions.create(
                    model=model, messages=[{"role": "user", "content": prompt}],
                    temperature=temperature, max_completion_tokens=max_out, **kwargs)
                text = (r.choices[0].message.content or "").strip()
                if text:
                    return text
            except Exception as e:
                last_err = e
                msg = str(e)
                log.warning(f"Groq エラー: {msg[:200]}")
                body = getattr(e, "body", None)
                err = body.get("error", body) if isinstance(body, dict) else None
                salvage = err.get("failed_generation") if isinstance(err, dict) else None
                if salvage and len(salvage) > 50:  # JSON の形が崩れただけなら、書けた中身を修復して使う
                    log.info("崩れた JSON を修復して使います。")
                    return salvage
                if "json_validate_failed" in msg and use_json:
                    use_json = False  # JSON モードの検査で落ちるなら、検査なしで書かせて後で修復する
                    continue
                if "413" in msg or "404" in msg or "does not exist" in msg or "429" in msg:
                    break  # このモデルでは無理（大きすぎる・廃止・1分あたりの上限）なので、すぐ次のモデルへ
                time.sleep(20)
    raise RuntimeError(f"Groq の呼び出しに失敗しました（{label}）: {last_err}")


# ---------- Gemma（Gemini と同じ鍵で使える Google の無料モデル。Gemini とは別の枠） ----------

_GEMMA: list[str] | None = None


def gemma_models() -> list[str]:
    """Gemini の鍵で使える Gemma のうち、大きいモデルから順に返す。"""
    global _GEMMA
    if _GEMMA is None:
        _GEMMA = []
        try:
            for m in gemini_client().models.list():
                name = (m.name or "").removeprefix("models/")
                actions = getattr(m, "supported_actions", None) or []
                size = re.search(r"-(\d+)b", name)
                if (name.startswith("gemma-") and "generateContent" in actions and not re.search(r"\dn-|-e\d+b", name)
                        and size and int(size.group(1)) >= 12):  # スマホ向けの小さいモデルは除く
                    _GEMMA.append(name)
        except Exception as e:
            log.warning(f"Gemma の一覧を取得できませんでした: {e}")

        def size(n: str):
            v = re.findall(r"(\d+(?:\.\d+)?)", n)
            return (float(v[0]) if v else 0, float(v[1]) if len(v) > 1 else 0)  # 世代, 大きさ
        _GEMMA.sort(key=size, reverse=True)
        if _GEMMA:
            log.info(f"Gemma で使うモデル: {', '.join(_GEMMA[:2])}")
    return _GEMMA[:2]


def call_gemma(prompt: str, label: str, temperature: float) -> str:
    from google.genai import types
    last = None
    for model in gemma_models():
        try:
            log.info(f"Gemma（{model}）: {label}")
            resp = gemini_client().models.generate_content(
                model=model, contents=prompt, config=types.GenerateContentConfig(temperature=temperature))
            if (resp.text or "").strip():
                return resp.text.strip()
        except Exception as e:
            last = e
            log.warning(f"Gemma エラー: {str(e)[:160]}")
    raise RuntimeError(f"Gemma の呼び出しに失敗しました（{label}）: {last}")


# ---------- OpenRouter（任意。無料モデルを使う） ----------

def call_openrouter(prompt: str, label: str, temperature: float) -> str:
    if not OPENROUTER_API_KEY:
        raise RuntimeError("OpenRouter の鍵が未設定")
    headers = {"Authorization": f"Bearer {OPENROUTER_API_KEY}"}
    models = OPENROUTER_MODELS
    if not models:  # 無料モデル（":free"）を一覧から選ぶ。文章の長い仕事に向く大きいものを優先
        try:
            data = requests.get("https://openrouter.ai/api/v1/models", headers=headers, timeout=30).json().get("data", [])
            free = [d for d in data if str(d.get("id", "")).endswith(":free")
                    and (d.get("context_length") or 0) >= 32000 and "vision" not in d["id"]]
            free.sort(key=lambda d: -(d.get("context_length") or 0))
            models = [d["id"] for d in free[:4]]
        except Exception as e:
            log.warning(f"OpenRouter のモデル一覧を取得できませんでした: {e}")
    last = None
    for model in models:
        try:
            log.info(f"OpenRouter（{model}）: {label}")
            r = requests.post("https://openrouter.ai/api/v1/chat/completions", headers=headers, timeout=300, json={
                "model": model, "temperature": temperature, "messages": [{"role": "user", "content": prompt}]})
            text = ((r.json().get("choices") or [{}])[0].get("message") or {}).get("content") or ""
            if r.ok and text.strip():
                return text.strip()
            last = f"{r.status_code} {r.text[:150]}"
        except Exception as e:
            last = e
        log.warning(f"OpenRouter エラー: {str(last)[:160]}")
    raise RuntimeError(f"OpenRouter の呼び出しに失敗しました（{label}）: {last}")


def call_backup(prompt: str, label: str, temperature: float, json_mode: bool) -> str:
    """Gemini が使えないときの予備：Gemma → OpenRouter（鍵があれば）→ Groq の順に試す。"""
    errors = []
    for name, fn in (("Gemma", lambda: call_gemma(prompt, label, temperature) if GEMINI_API_KEY else None),
                     ("OpenRouter", lambda: call_openrouter(prompt, label, temperature) if OPENROUTER_API_KEY else None),
                     ("Groq", lambda: call_groq(prompt, label, temperature, json_mode=json_mode))):
        try:
            text = fn()
            if text:
                return text
        except Exception as e:
            errors.append(f"{name}: {str(e)[:120]}")
    raise RuntimeError(f"予備の AI がどれも使えませんでした（{label}）: " + " / ".join(errors))


# ---------- 共通の呼び出し口：Gemini → だめなら予備（Gemma・OpenRouter・Groq） ----------

def _gemini_available() -> bool:
    if time.time() < _GEMINI_SKIP_UNTIL:
        log.info("Gemini は直前に使えなかったため、予備の AI を使います。")
        return False
    return bool(GEMINI_API_KEY)


def _gemini_failed(e: Exception) -> None:
    """Gemini が全モデルで失敗したら、10分間は試さずに Groq を使う（待ち時間の無駄を防ぐ）。"""
    global _GEMINI_SKIP_UNTIL
    _GEMINI_SKIP_UNTIL = time.time() + 600
    log.warning(f"Gemini が使えないため Groq に切り替えます: {str(e)[:150]}")


def _strip_code_fence(text: str) -> str:
    text = text.strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    return m.group(1).strip() if m else text


def llm_text(prompt: str, label: str, temperature: float = 0.3) -> str:
    if _gemini_available():
        from google.genai import types
        try:
            resp = call_gemini(prompt, types.GenerateContentConfig(temperature=temperature), label)
            if (resp.text or "").strip():
                return resp.text.strip()
        except Exception as e:
            _gemini_failed(e)
    return call_backup(prompt, label, temperature, json_mode=False)


def llm_json(prompt: str, schema: type[BaseModel], label: str, temperature: float = 0.7):
    if _gemini_available():
        from google.genai import types
        try:
            config = types.GenerateContentConfig(response_mime_type="application/json",
                                                 response_schema=schema, temperature=temperature)
            resp = call_gemini(prompt, config, label)
            return resp.parsed if resp.parsed is not None else schema.model_validate_json(resp.text)
        except Exception as e:
            _gemini_failed(e)
    from json_repair import repair_json
    schema_text = json.dumps(schema.model_json_schema(), ensure_ascii=False)
    full = (f"{prompt}\n\n# 出力形式\n次の JSON スキーマに従う JSON オブジェクトだけを出力してください。"
            f"説明文やコードブロックは付けないこと。\n{schema_text}")
    last_err = None
    for _ in range(2):
        raw = call_backup(full, label, temperature, json_mode=True)
        try:
            return schema.model_validate_json(repair_json(_strip_code_fence(raw)))
        except Exception as e:
            last_err = e
            log.warning(f"予備の AI の出力を読み取れませんでした: {str(e)[:150]}")
    raise RuntimeError(f"{label} に失敗しました: {last_err}")


# ---------- 1-1. リサーチ：台本の「中身」になる事実を先に集める ----------

def web_search_snippets(max_chars: int = 6000) -> str:
    """無料の検索（DuckDuckGo）で、企画に関する検索結果の要約文を集める。APIキー不要。"""
    try:
        try:
            from ddgs import DDGS
        except ImportError:
            from duckduckgo_search import DDGS
    except ImportError:
        log.warning("検索ライブラリ（ddgs）がないため、Web 検索をスキップします。")
        return ""
    title = INPUT_TITLE or re.sub(r"[*【】企画\d]", "", plan_text().splitlines()[0]).strip()
    outline = [re.sub(r"^[\s　\d.、．]+", "", l).strip() for l in plan_text().splitlines()
               if re.match(r"^[\s　]*\d+[.．、]", l)]
    queries = [title] + [f"{title} {o}" for o in outline[:4]]
    seen, lines = set(), []
    try:
        with DDGS() as ddgs:
            for q in queries:
                try:
                    for r in ddgs.text(q, region="jp-jp", max_results=6) or []:
                        url = r.get("href") or r.get("url") or ""
                        if url in seen:
                            continue
                        seen.add(url)
                        lines.append(f"- {r.get('title', '')}：{r.get('body', '')}（{url}）")
                except Exception as e:
                    log.warning(f"検索に失敗（{q}）: {str(e)[:120]}")
                time.sleep(2)
    except Exception as e:
        log.warning(f"Web 検索に失敗しました: {str(e)[:150]}")
    text = "\n".join(lines)[:max_chars]
    log.info(f"Web 検索結果: {len(lines)}件")
    return text


def wikipedia_articles(max_chars: int = 12000) -> str:
    """日本語版ウィキペディアから、企画に関係する記事の本文を集める（無料・鍵不要）。
    検索結果の短い要約文だけでは材料が足りず、台本が薄くなるのを防ぐ。"""
    ua = {"User-Agent": "youtube-automation/1.0 (https://github.com/hp1730-cell/youtube-automation)"}
    api = "https://ja.wikipedia.org/w/api.php"
    title = INPUT_TITLE or re.sub(r"[*【】企画\d]", "", plan_text().splitlines()[0]).strip()
    outline = [re.sub(r"^[\s　\d.、．]+", "", l).strip() for l in plan_text().splitlines()
               if re.match(r"^[\s　]*\d+[.．、]", l)]
    pages, out, total = [], [], 0
    for q in [title] + outline[:4]:
        q = re.sub(r"[！!？?「」『』【】…]", " ", q)[:80]
        try:
            res = requests.get(api, headers=ua, timeout=20, params={
                "action": "query", "list": "search", "srsearch": q, "srlimit": 2, "format": "json"}).json()
            for hit in res.get("query", {}).get("search", []):
                if hit["title"] not in pages and not re.search(r"一覧|曖昧さ回避", hit["title"]):
                    pages.append(hit["title"])
        except Exception as e:
            log.warning(f"ウィキペディアの検索に失敗（{q}）: {str(e)[:100]}")
        time.sleep(1)
    for name in pages[:5]:
        try:
            res = requests.get(api, headers=ua, timeout=20, params={
                "action": "query", "prop": "extracts", "explaintext": 1, "titles": name, "format": "json"}).json()
            text = next(iter(res.get("query", {}).get("pages", {}).values()), {}).get("extract", "")
            text = re.sub(r"\n{2,}", "\n", text)
            text = re.split(r"\n== (脚注|出典|参考文献|関連項目|外部リンク) ==", text)[0][:4000]
            if len(text) > 200:
                out.append(f"## ウィキペディア「{name}」\n{text}")
                total += len(text)
        except Exception as e:
            log.warning(f"ウィキペディアの記事を取得できませんでした（{name}）: {str(e)[:100]}")
        if total >= max_chars:
            break
        time.sleep(1)
    log.info(f"ウィキペディア: {len(out)}記事・{total}文字（{', '.join(pages[:5])}）")
    return "\n\n".join(out)[:max_chars]


def research_topic() -> str:
    """企画に関する具体的な事実を集めた「取材メモ」を作る。
    台本を書く前に材料を揃えることで、抽象的で中身のない台本になるのを防ぐ。
    ① Gemini の Google 検索（無料枠で使えれば）→ ② 無料の Web 検索結果＋AI のまとめ、の順に試す。"""
    from google.genai import types
    rules = """# 取材メモの要件
- 企画の構成（章）ごとに見出しを立てる。
- 各見出しの下に、具体的な事実を箇条書きで6〜10個。数字・年・人物・場所・具体的な事例・意外なエピソードを優先する。
- 視聴者が「へえ」と思う意外な事実を、全体で5つ以上含める。
- 諸説ある内容は「諸説あり」と明記する。確認できなかったことは書かない。
- 各事実の末尾に、情報源のサイト名を（）で付ける。
- 日本語で書く。"""
    base = f"次の YouTube 動画企画の台本を書くための「取材メモ」を作ってください。\n\n# 企画\n{plan_text()}\n\n"

    # ① Google 検索付き：無料枠では使えないことが多いので、1モデル・短時間だけ試す
    try:
        config = types.GenerateContentConfig(tools=[types.Tool(google_search=types.GoogleSearch())],
                                             temperature=0.3)
        resp = call_gemini(base + "Google 検索で調べ、企画の各章で使える具体的な材料を集めてください。\n\n" + rules,
                           config, "企画のリサーチ（Google 検索）", budget_sec=60, models=GEMINI_MODELS[:1])
        notes = (resp.text or "").strip()
        if len(notes) > 300:
            log.info(f"取材メモ（Google 検索）: {len(notes)}文字")
            return notes
    except Exception as e:
        log.warning(f"Google 検索付きのリサーチは使えませんでした（別の方法で続行）: {str(e)[:120]}")

    # ② ウィキペディアの記事本文＋無料の Web 検索結果をもとに、AI にまとめさせる
    wiki = wikipedia_articles()
    snippets = web_search_snippets()
    if snippets or wiki:
        prompt = (base + "以下のウィキペディアの記事本文と Web 検索結果を主な材料にし、足りない部分はあなたの確かな知識で"
                  "補ってください。材料と矛盾することは書かないでください。記事本文にある具体的な数字・年・人物名・"
                  "エピソードを、できるだけ多く拾ってください。\n\n# ウィキペディアの記事本文\n" + (wiki or "（なし）")
                  + "\n\n# Web 検索結果\n" + (snippets or "（なし）") + "\n\n" + rules)
    else:
        prompt = base + "あなたの確かな知識をもとに、企画の各章で使える具体的な材料を集めてください。\n\n" + rules
    notes = llm_text(prompt, "企画のリサーチ")
    log.info(f"取材メモ: {len(notes)}文字")
    return notes


# ---------- 1-2. 台本の執筆 ----------

def build_script_prompt(research: str, feedback: str = "") -> str:
    return f"""あなたは日本の人気YouTube解説チャンネルの構成作家です。
次の企画と取材メモをもとに、約{TARGET_MINUTES:.0f}分の動画台本を作成してください。

# 企画（この内容から絶対に逸れないこと）
{plan_text()}

# 取材メモ（台本の事実はここから使う）
{research}

# チャンネルの方向性
{CHANNEL_THEME}

# 内容の要件（最重要）
- 企画のタイトル・つかみ・構成に忠実に従う。章は企画の構成の順番どおりに対応させる。
- すべてのシーンに、取材メモにある具体的な情報（数字・固有名詞・事例・エピソード）を最低1つ入れる。
- 「いかがでしたか」「様々な」「色々な」「重要です」のような、中身のない言い回しやつなぎだけのシーンは作らない。
- 前のシーンと同じことを言い換えて繰り返さない。1シーンごとに新しい情報を1つ進める。
- 取材メモにない事実を作らない。諸説あるものは断定しない。
- 政治を扱うときは中立を守る。特定の政党・政治家を応援も批判もせず、賛否が分かれる点は両方の主な理由を同じ重さで紹介し、
  判断は視聴者に任せる。事実（決定・数字・発言の記録）と意見・見通しを分けて話す。
- 天皇家・皇室を扱うときは敬称を正しく付け、敬意のある言葉づかいにする。公式発表や歴史として確かなことだけを扱い、
  私生活のうわさや憶測は入れない。宮中祭祀などの神道の行事は、意味や歴史を説明するにとどめ、特定の宗教を過度にほめたり、
  他の宗教を下げたりしない。
- 特定の政党・政治団体・政治家を宣伝したり、ほめたたえたり、けなしたりしない。特定の個人・集団・国・民族・思想を
  おとしめる表現も使わない（音声に使っている VOICEVOX のキャラクターの利用規約でも禁止されている）。
- 健康・お金・法律の話は、一般的な知識の紹介にとどめ、個人への診断・治療・投資の指示のような言い方をしない。
  解説キャラを医師や専門家のように名乗らせない。健康の話では最後に「気になる症状は医師に相談を」と一言添える。
- 取材メモ（ウィキペディアやニュースなど）の文章をそのまま写さず、事実だけを使って自分の言葉で書く。

# 動画タイトル（video_title）の要件
- 20〜32文字。【初心者向け】【2026年最新】【徹底解説】のような飾り、「〜を徹底解説」「〜とは？」で終わる説明調は使わない。
- このチャンネルで伸びたタイトルの言い方にならう：「12月に手取りが減る恐怖の理由」「天皇陛下が極寒の中で臨む真夜中の秘儀」
  「PC感染の時に電源を切ってはダメな理由」「60代から始める最強の血管を守る食事」。
- 具体的な数字・意外な事実・「あなたの暮らしに関係ある」ことを1つ入れ、答えは書かずに続きを気にさせる。
- ただし、台本の中身で裏付けられない言葉は使わない（公開されている行事を「秘密」と呼ぶ、台本に出てこない数字や
  「税金の謎」を付け足す、など）。タイトルと中身がずれると、視聴者がすぐ離れてチャンネルの評価が下がる。

# 構成・話し方の要件
- ナレーションはすべて自然な日本語の話し言葉（です・ます調）。音声合成で読み上げるため、
  記号・絵文字・括弧書きは使わない。
- FBI・NATO・AI・GDP などの英字の略語や固有名詞は、カタカナにせず英字のまま書く（読み方はプログラム側で調整する）。
- 数字は算用数字で書く（例: 1.5倍、65本、2024年、3000万円）。漢数字は「一番」「一緒」のような言葉の中だけで使う。
- ナレーションの合計は約{TARGET_CHARS}文字（±10%）。これが動画の長さを決めるので必ず守る。
- 冒頭の2〜3シーンで、企画の「つかみ」の内容を使って視聴者の興味を強く引く。
- 章は4〜6個。各章は6〜10シーン。1シーンのナレーションは1〜3文、40〜90文字。
- 最後の章は、前の章の内容をくり返すまとめにせず、最後に1つ「へえ」と思う事実を足して締める。
  高評価とチャンネル登録のお願いは、最後のシーンで1回だけ短く入れる（途中には入れない）。
- expression は解説キャラの表情。通常の説明→normal、意外な事実→surprised、楽しい話題や締め→smile、
  問いかけや考察→thinking。normal のときだけ口が動くので、全体の6割以上は normal にし、
  ほかの表情は印象的な場面に絞って使う。

# 画像プロンプトの要件
- image_prompt は英語で、そのシーンのナレーション内容が一目で分かる具体的な場面を描写する。
  （例: 年号の話ならその時代の街並み、数字の比較なら比較対象そのもの）
- 文字・ロゴ・実在の有名人・既存アニメのキャラクターは含めない。
- 同じ人物が繰り返し登場する場合は、毎回同じ外見の説明（年齢・髪型・服装）を入れる。
- search_keyword は、実物の写真を探すための英語の検索語。シーンの主役になる「物・場所・機体・建物」の正式名称を具体的に
  （例: JMSDF destroyer Izumo / F-35A Lightning II / Kashiwazaki-Kariwa Nuclear Power Plant / Bank of Japan building）。
  抽象的な話（心・お金の考え方など）は、その場面を表す身近な物（例: stack of Japanese yen coins, calendar on desk, sunrise over city）。
  人物の顔写真、スポーツの試合、ロゴになる語は避ける。
- video_keyword は、動画素材を探す英語3〜5語。search_keyword と同じ「そのシーンの主役の言葉」（固有名詞や具体的な物の名前）を
  必ず入れ、そこに動きや様子を足す。日本の場所・行事・組織なら Japan か地名も必ず入れる。
  主役の言葉が入らない一般的な言葉だけ（historic stone building / art museum interior / ancient temple など）にしない。
  （例: Tokyo Imperial Palace moat / Shosoin treasure house Nara / JMSDF destroyer sailing / Japanese yen coins falling）。
- camera は単調にならないよう、zoom_in / zoom_out / pan_left / pan_right を織り交ぜる。
{feedback}"""


# ---------- 1-3. 品質チェック：企画とズレていないか・中身があるかを別の目で採点 ----------

def review_script(script: Script, research: str) -> Review:
    numbered, no = [], 0
    for ch in script.chapters:
        numbered.append(f"\n## {ch.title}")
        for s in ch.scenes:
            no += 1
            numbered.append(f"[{no}] {s.narration}")
    prompt = f"""あなたは厳しい YouTube 動画の編集長です。次の台本を、企画と取材メモに照らして採点してください。
甘い採点はしないでください。企画から逸れた内容、抽象的で中身のないシーン、繰り返しは厳しく減点します。

# 企画
{plan_text()}

# 取材メモ
{research[:6000]}

# 台本（動画タイトル: {script.video_title}）
{chr(10).join(numbered)}"""
    return llm_json(prompt, Review, "台本の品質チェック", temperature=0.2)


def count_chars(script: Script) -> int:
    return sum(len(s.narration) for c in script.chapters for s in c.scenes)


def generate_script() -> tuple[Script, Review, str]:
    log.info("=== 企画 ===\n" + plan_text()[:1500])
    research = research_topic()
    (WORK / "research.md").write_text(research, encoding="utf-8")

    best, best_review, best_score, feedback = None, None, -999, ""
    for rnd in range(1, SCRIPT_ROUNDS + 1):
        try:
            script = clean_script(llm_json(build_script_prompt(research, feedback), Script, f"台本の執筆（{rnd}回目）"))
        except Exception as e:
            if best is not None:  # 書き直しに失敗しても、それまでの最良の台本で進める
                log.warning(f"台本の書き直しに失敗したため、前回までの台本を使います: {str(e)[:150]}")
                break
            raise
        n = count_chars(script)
        try:
            review = review_script(script, research)
        except Exception as e:  # 採点だけ失敗した場合は、台本はそのまま使う
            log.warning(f"品質チェックに失敗したため、採点なしで進めます: {str(e)[:150]}")
            review = Review(relevance=0, specificity=0, issues=["品質チェックを実行できませんでした"], off_topic_scenes=[])
            if best is None:
                best, best_review = script, review
            break
        length_ok = n >= TARGET_CHARS * 0.8
        score = review.relevance + review.specificity - (0 if length_ok else 3)
        log.info(f"台本 {rnd}回目: {len(script.chapters)}章 / {sum(len(c.scenes) for c in script.chapters)}シーン / "
                 f"{n}文字（目標 {TARGET_CHARS}） / 企画との一致 {review.relevance} / 具体性 {review.specificity}")
        for issue in review.issues[:8]:
            log.info(f"  指摘: {issue}")
        if score > best_score:
            best, best_review, best_score = script, review, score
        if review.relevance >= MIN_RELEVANCE and review.specificity >= MIN_SPECIFICITY and length_ok:
            break
        # 指摘を次の執筆にフィードバックして書き直させる
        lines = ["\n# 前回の台本への編集長からの指摘（すべて直すこと）"]
        lines += [f"- {i}" for i in review.issues[:10]]
        if review.off_topic_scenes:
            lines.append(f"- 前回の {', '.join(map(str, review.off_topic_scenes[:15]))} 番のシーンは"
                         "企画と関係が薄いか中身がありませんでした。同じ失敗をしないこと。")
        if not length_ok:
            lines.append(f"- ナレーション合計が{n}文字で短すぎます。取材メモの事実を使って約{TARGET_CHARS}文字にしてください。")
        feedback = "\n".join(lines)
    best = expand_script(best, research)
    return best, best_review, research


MIN_SCRIPT_RATIO = float(os.getenv("MIN_SCRIPT_RATIO", "0.6"))  # 目標のこの割合に届かない台本では動画を作らない
GOOD_SCORE = (7, 6)    # 企画との一致・具体性がこれ以上なら合格。届かなければ時間をおいて書き直す
FLOOR_SCORE = (5, 5)   # 書き直してもこれを下回る台本では、動画を作らない
SCRIPT_RETRY_WAIT_MIN = int(os.getenv("SCRIPT_RETRY_WAIT_MIN", "25"))  # AI が混んでいるとき、やり直すまで待つ分数


def generate_script_checked():
    """台本を書く。AI（Gemini）の混雑で予備の AI に切り替わり、台本が短くなったときは、
    時間をおいて書き直す（最大2回）。それでも短ければ、3分程度の薄い動画は作らずに中止する。"""
    global _GEMINI_SKIP_UNTIL
    best = None
    last_err = None
    for attempt in range(3):
        try:
            script, review, research = generate_script()
        except Exception as e:  # AI がどれも使えなかった：すぐ失敗にせず、時間をおいて書き直す
            last_err = e
            log.warning(f"台本を書けませんでした: {str(e)[:200]}")
            if attempt == 2:
                break
            notify_discord(f"⏳ AI が混み合っていて台本を書けませんでした。{SCRIPT_RETRY_WAIT_MIN}分待って書き直します"
                           f"（{attempt + 1}/2回目）。")
            time.sleep(SCRIPT_RETRY_WAIT_MIN * 60)
            _GEMINI_SKIP_UNTIL = 0.0
            continue
        n = count_chars(script)
        scored = review.relevance > 0 or review.specificity > 0  # 採点できなかったときは点数で判断しない
        good = not scored or (review.relevance >= GOOD_SCORE[0] and review.specificity >= GOOD_SCORE[1])
        floor = not scored or (review.relevance >= FLOOR_SCORE[0] and review.specificity >= FLOOR_SCORE[1])
        long_ok = n >= TARGET_CHARS * MIN_SCRIPT_RATIO
        rank = (long_ok and floor, review.relevance + review.specificity, n)
        if best is None or rank > best[3]:
            best = (script, review, research, rank)
        if long_ok and good:
            return script, review, research
        if attempt == 2:
            break
        why = (f"台本が短くなりました（{n}文字・約{n / CHARS_PER_MIN:.0f}分）" if not long_ok else
               f"台本の中身が薄くなりました（企画との一致 {review.relevance}/10・具体性 {review.specificity}/10）")
        log.warning(f"{why}。{SCRIPT_RETRY_WAIT_MIN}分待って書き直します。")
        notify_discord(f"⏳ AI が混み合っていて{why}。{SCRIPT_RETRY_WAIT_MIN}分待って書き直します（{attempt + 1}/2回目）。")
        time.sleep(SCRIPT_RETRY_WAIT_MIN * 60)
        _GEMINI_SKIP_UNTIL = 0.0  # もう一度 Gemini から試す
    if best is None:
        raise RuntimeError(f"AI が混み合っていて、台本を書けませんでした（{str(last_err)[:150]}）。"
                           "時間をおいて同じ企画で作り直してください。")
    if best[3][0]:  # 合格点には届かないが、最低ラインは超えている：一番良い台本で作る
        log.warning("合格点に届く台本は書けませんでしたが、最低ラインは超えているため一番良い台本で作ります。")
        return best[0], best[1], best[2]
    n = count_chars(best[0])
    if n >= TARGET_CHARS * MIN_SCRIPT_RATIO:
        raise RuntimeError(f"台本の中身が薄いため、動画を作らずに中止しました（企画との一致 {best[1].relevance}/10・"
                           f"具体性 {best[1].specificity}/10）。別の企画を選ぶか、時間をおいて作り直してください。")
    raise RuntimeError(f"AI が混み合っていて、十分な長さの台本を書けませんでした（{n}文字 / 目標 {TARGET_CHARS}文字）。"
                       "短い動画は作らずに中止しました。時間をおいて同じ企画で作り直してください。")


EXPAND_MAX_RATIO = float(os.getenv("EXPAND_MAX_RATIO", "1.5"))


def expand_script(script: Script, research: str) -> Script:
    """台本が目標の文字数に届かないとき、短い章から順に1章ずつ書き足す。
    AI は長い文章を一度に書くと短くまとめがちなので、章単位に分けて確実に長さを出す。"""
    written = count_chars(script)
    # 書いた分の1.5倍までしか伸ばさない（それ以上は同じことの言い換え＝水増しになり、中身が薄くなる）
    goal = min(TARGET_CHARS * 0.9, written * EXPAND_MAX_RATIO)
    for rnd in range(2):
        total = count_chars(script)
        if total >= goal:
            break
        per_ch = goal / max(1, len(script.chapters))
        log.info(f"台本が短いため章ごとに書き足します（{total}文字 / 目標 {TARGET_CHARS}文字、{rnd + 1}回目）")
        titles = "\n".join(f"{i + 1}. {c.title}" for i, c in enumerate(script.chapters))
        order = sorted(range(len(script.chapters)),
                       key=lambda i: sum(len(x.narration) for x in script.chapters[i].scenes))
        for i in order:
            if count_chars(script) >= goal:
                break
            ch = script.chapters[i]
            cur = sum(len(x.narration) for x in ch.scenes)
            if cur >= per_ch * 0.9:
                continue
            want = int(min(per_ch, cur * EXPAND_MAX_RATIO))
            prev_tail = script.chapters[i - 1].scenes[-1].narration if i > 0 else "（動画の冒頭）"
            next_head = script.chapters[i + 1].scenes[0].narration if i + 1 < len(script.chapters) else "（動画の締め）"
            current = "\n".join(f"- {x.narration}" for x in ch.scenes)
            prompt = f"""あなたは日本の人気YouTube解説チャンネルの構成作家です。
次の動画台本のうち「第{i + 1}章 {ch.title}」だけを、内容を深掘りして書き直してください。

# 企画
{plan_text()}

# 動画全体の章立て
{titles}

# 取材メモ（事実はここから使う）
{research[:8000]}

# 今の第{i + 1}章のナレーション（{cur}文字。短すぎるので書き足す）
{current}

# 直前の章の最後のセリフ
{prev_tail}

# 直後の章の最初のセリフ
{next_head}

# 要件
- 第{i + 1}章のナレーション合計を約{want}文字にする（{int(want * 0.9)}〜{int(want * 1.15)}文字）。これを必ず守る。
- 今の内容は残したうえで、取材メモにあるまだ使っていない具体的な事実（数字・事例・エピソード・理由）を足して深掘りする。
- 同じことを言い換えて繰り返す、抽象的なまとめを足す、などの水増しは禁止。足す事実が取材メモにないなら、無理に伸ばさず短いままでよい。
- 他の章の内容と重複させない。前後の章とつながるようにする。
- 1シーンは1〜3文、40〜90文字。シーン数は{max(6, round(want / 65))}前後。
- ナレーションは自然な日本語の話し言葉（です・ます調）。記号・絵文字・括弧書きは使わない。
- 数字は算用数字で書く（例: 1.5倍、65本、2024年）。
- expression は normal / smile / surprised / thinking のいずれか（6割以上 normal）。
- camera は zoom_in / zoom_out / pan_left / pan_right を織り交ぜる。
- image_prompt は英語で、そのシーンの内容が一目で分かる具体的な場面。文字・ロゴ・実在の有名人は含めない。
- search_keyword は、実物の写真を探すための英語の検索語。シーンの主役になる「物・場所・機体・建物」の正式名称を具体的に
  （例: JMSDF destroyer Izumo / F-35A Lightning II / Kashiwazaki-Kariwa Nuclear Power Plant / Bank of Japan building）。
  抽象的な話（心・お金の考え方など）は、その場面を表す身近な物（例: stack of Japanese yen coins, calendar on desk, sunrise over city）。
  人物の顔写真、スポーツの試合、ロゴになる語は避ける。
- video_keyword は、動画素材を探す英語3〜5語。search_keyword と同じ「そのシーンの主役の言葉」（固有名詞や具体的な物の名前）を
  必ず入れ、そこに動きや様子を足す。日本の場所・行事・組織なら Japan か地名も必ず入れる。
  主役の言葉が入らない一般的な言葉だけ（historic stone building / art museum interior / ancient temple など）にしない。
  （例: Tokyo Imperial Palace moat / Shosoin treasure house Nara / JMSDF destroyer sailing / Japanese yen coins falling）。
- title は「{ch.title}」のままにする。"""
            try:
                new = llm_json(prompt, Chapter, f"第{i + 1}章の書き足し", temperature=0.7)
                tmp = clean_script(Script(video_title=script.video_title, description="", tags=[],
                                          thumbnail_text="", thumbnail_prompt="", chapters=[new]))
                new_ch = tmp.chapters[0]
                new_len = sum(len(x.narration) for x in new_ch.scenes)
                if new_len > cur:
                    new_ch.title = ch.title
                    script.chapters[i] = new_ch
                    log.info(f"  第{i + 1}章: {cur} → {new_len}文字")
            except Exception as e:
                log.warning(f"  第{i + 1}章の書き足しに失敗（元のまま）: {str(e)[:150]}")
    log.info(f"台本の最終的な長さ: {count_chars(script)}文字（目標 {TARGET_CHARS}文字、"
             f"約{count_chars(script) / CHARS_PER_MIN:.1f}分の見込み）")
    return script


def clean_script(script: Script) -> Script:
    """読み上げに不要な記号の除去、空シーンの削除、camera・expression の正規化。"""
    for ch in script.chapters:
        cleaned = []
        for s in ch.scenes:
            s.narration = re.sub(r"[\"“”「」『』（）()【】\[\]*#＊＃~〜]", "", s.narration).strip()
            if len(s.narration) < 2:
                continue
            if s.camera not in CAMERA_MOTIONS:
                s.camera = random.choice(CAMERA_MOTIONS)
            if s.expression not in EXPRESSIONS:
                s.expression = "normal"
            cleaned.append(s)
        ch.scenes = cleaned
    script.chapters = [c for c in script.chapters if c.scenes]
    if not script.chapters:
        raise RuntimeError("台本にシーンがありません。")
    return script


def notify_discord(text: str) -> None:
    if not (os.getenv("DISCORD_BOT_TOKEN") and os.getenv("DISCORD_CHANNEL_ID")):
        return
    try:
        from discord_utils import post_message
        post_message(text)
    except Exception as e:
        log.warning(f"Discord 通知に失敗: {e}")


# ============================== 2. 音声 ==============================

def decode_audio(path_or_bytes, tempo: float = 1.0) -> np.ndarray:
    """任意の音声を ffmpeg で 24kHz モノラル float32 に変換する。"""
    cmd = ["ffmpeg", "-v", "error", "-i", "pipe:0" if isinstance(path_or_bytes, bytes) else str(path_or_bytes)]
    if tempo != 1.0:
        cmd += ["-filter:a", f"atempo={tempo}"]
    cmd += ["-f", "f32le", "-ac", "1", "-ar", str(SR), "pipe:1"]
    out = subprocess.run(cmd, input=path_or_bytes if isinstance(path_or_bytes, bytes) else None,
                         capture_output=True, check=True).stdout
    return np.frombuffer(out, dtype=np.float32).copy()


# 読み上げ用の書き換え（字幕には影響しない）。音声合成が読み間違えやすい言葉を直す
_READING_FIXES = [
    # 「役立った方は」「ご覧になった方も」のように、動詞のあとの「方」で人を指すときは「かた」と読ませる。
    # 「〜した方がいい」（ほう）は「が」が続くので対象外
    (re.compile(r"(?<=[たるいうくすつぬむぶぐてだ])方(?=(は|も|へ|には|にも|や|の|から|ぜひ|、))"), "かた"),
    (re.compile(r"(?<=[ご御])覧になった方"), "らんになったかた"),
]

# 1文字ずつではなく、単語として読む英字の略語（それ以外の FBI・CIA・GDP などは1文字ずつ読まれる）
_ACRONYM_WORDS = {
    "NATO": "ナトー", "NASA": "ナサ", "JAXA": "ジャクサ", "UNESCO": "ユネスコ", "UNICEF": "ユニセフ",
    "OPEC": "オペック", "ASEAN": "アセアン", "APEC": "エーペック", "OECD": "オーイーシーディー",
    "COVID": "コビッド", "WHO": "ダブリューエイチオー", "JR": "ジェイアール", "SNS": "エスエヌエス",
    "ICBM": "アイシービーエム", "SLBM": "エスエルビーエム", "AEGIS": "イージス", "RIMPAC": "リムパック",
    "QUAD": "クアッド", "TikTok": "ティックトック", "YouTube": "ユーチューブ", "iPhone": "アイフォーン",
    "Google": "グーグル", "Apple": "アップル", "Amazon": "アマゾン", "Netflix": "ネットフリックス",
    "ChatGPT": "チャットジーピーティー", "OpenAI": "オープンエーアイ",
}
_ACRONYM_RE = re.compile(r"(?<![A-Za-z])(" + "|".join(sorted(map(re.escape, _ACRONYM_WORDS), key=len, reverse=True)) + r")(?![A-Za-z])")


def reading_fix(text: str) -> str:
    for pat, rep in _READING_FIXES:
        text = pat.sub(rep, text)
    return _ACRONYM_RE.sub(lambda m: _ACRONYM_WORDS[m.group(1)], text)


# 声優名（VirVox Project の規約の表記例「VOICEVOX:玄野武宏(CV:ガロ)」に合わせてクレジットに入れる）
VOICE_CV = {"白上虎太郎": "可愛ユウ", "玄野武宏": "ガロ", "青山龍星": "みみっく=わんだぁぼっくす"}


class TTS:
    def __init__(self):
        self.engine = "gtts"
        self.credit = ""
        if TTS_ENGINE == "voicevox" and self._wait_voicevox():
            self.engine = "voicevox"
            name = self._speaker_name()
            cv = VOICE_CV.get(name.split("（")[0].split("(")[0])
            self.credit = f"VOICEVOX:{name}" + (f"(CV:{cv})" if cv else "")
        log.info(f"音声エンジン: {self.engine} {self.credit}")

    def _wait_voicevox(self, timeout: int = 240) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if requests.get(f"{VOICEVOX_URL}/version", timeout=5).ok:
                    return True
            except requests.RequestException:
                pass
            time.sleep(3)
        log.warning("VOICEVOX に接続できなかったため gTTS を使用します。")
        return False

    def _speaker_name(self) -> str:
        try:
            for sp in requests.get(f"{VOICEVOX_URL}/speakers", timeout=10).json():
                if any(st["id"] == VOICEVOX_SPEAKER for st in sp["styles"]):
                    return sp["name"]
        except Exception:
            pass
        return "白上虎太郎"

    speed = VOICEVOX_SPEED  # ショートでは一時的に速くする

    def synth(self, text: str) -> tuple[np.ndarray, list | None]:
        """音声と口パク用のタイミング [(開始秒, 終了秒, 口の形), ...] を返す。
        口の形は a/i/u/e/o/n（n=閉じ）。gTTS ではタイミングが取れないため None。"""
        text = reading_fix(text)  # 読み間違えやすい言葉を、読み上げ用だけ書き換える（字幕は元のまま）
        for attempt in range(3):
            try:
                if self.engine == "voicevox":
                    return self._synth_voicevox(text)
                return self._synth_gtts(text), None
            except Exception as e:
                log.warning(f"音声合成に失敗（{attempt + 1}回目）: {e}")
                time.sleep(3)
        log.error(f"音声合成をあきらめ、無音にします: {text[:30]}")
        return np.zeros(int(SR * max(2.0, len(text) / 6)), dtype=np.float32), []

    def _synth_voicevox(self, text: str) -> tuple[np.ndarray, list]:
        q = requests.post(f"{VOICEVOX_URL}/audio_query",
                          params={"text": text, "speaker": VOICEVOX_SPEAKER}, timeout=120)
        q.raise_for_status()
        query = q.json()
        query.update({"speedScale": self.speed, "outputSamplingRate": SR, "outputStereo": False,
                      "prePhonemeLength": 0.05, "postPhonemeLength": 0.05})
        r = requests.post(f"{VOICEVOX_URL}/synthesis", params={"speaker": VOICEVOX_SPEAKER},
                          json=query, timeout=300)
        r.raise_for_status()
        with wave.open(io.BytesIO(r.content)) as wf:
            pcm = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16)
            rate = wf.getframerate()
        audio = decode_audio(r.content) if rate != SR else pcm.astype(np.float32) / 32768.0
        return audio, visemes_from_query(query, len(audio) / SR)

    def _synth_gtts(self, text: str) -> np.ndarray:
        from gtts import gTTS
        buf = io.BytesIO()
        gTTS(text=text, lang="ja").write_to_fp(buf)
        return decode_audio(buf.getvalue(), tempo=1.2)  # gTTS はゆっくりなので少し速める


CLOSED_CONSONANTS = {"m", "my", "b", "by", "p", "py"}  # 唇を閉じて発音する子音


def visemes_from_query(query: dict, actual_dur: float) -> list:
    """VOICEVOX の audio_query（モーラごとの子音・母音の長さ）から口の形のタイミングを作る。"""
    speed = query.get("speedScale", 1.0) or 1.0
    t = query.get("prePhonemeLength", 0.1) / speed
    vis = []
    for ap in query.get("accent_phrases", []):
        for m in ap.get("moras", []):
            vowel = (m.get("vowel") or "").lower()
            shape = vowel if vowel in ("a", "i", "u", "e", "o") else "n"   # N（ん）・cl（っ）は閉じ
            cons = (m.get("consonant_length") or 0) / speed
            if cons > 0:
                vis.append((t, t + cons, "n" if m.get("consonant") in CLOSED_CONSONANTS else shape))
                t += cons
            vl = (m.get("vowel_length") or 0) / speed
            vis.append((t, t + vl, shape))
            t += vl
        pm = ap.get("pause_mora")
        if pm:
            d = (pm.get("vowel_length") or 0) / speed
            vis.append((t, t + d, "n"))
            t += d
    total = t + query.get("postPhonemeLength", 0.1) / speed
    if total > 0 and actual_dur > 0:  # 実際の音声の長さとのズレを補正
        k = actual_dur / total
        vis = [(a * k, b * k, sh) for a, b, sh in vis]
    return vis


def write_wav(path: Path, audio: np.ndarray) -> None:
    pcm = (np.clip(audio, -1, 1) * 32767).astype(np.int16)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SR)
        wf.writeframes(pcm.tobytes())


def main_subtitle_layout() -> tuple:
    """本編の字幕のフォント・横幅・行数（キャラがいるときは、キャラと重ならない幅）。"""
    font = load_font(SUB_FONT_SIZE)
    char = Character(CHARACTER_HEIGHT)
    width = (W - char.width - 30) - 80 if char.enabled else 1640
    return font, width, 2


def synth_with_subtitles(tts: "TTS", text: str, font, width: int, max_lines: int):
    """字幕1枚ぶんずつ音声を作ってつなげる。字幕の切り替わりと音声の区切りが必ず一致する。
    戻り値: (音声, 口パクのタイミング, [(開始秒, 終了秒, 字幕), ...])"""
    parts = subtitle_chunks(text, font, width, max_lines)
    audios, visemes, subs, t = [], [], [], 0.0
    for part in parts:
        audio, vis = tts.synth(part)
        dur = len(audio) / SR
        audios.append(audio)
        subs.append((t, t + dur, part))
        if visemes is not None:
            visemes = None if vis is None else visemes + [(a + t, b + t, sh) for a, b, sh in vis]
        t += dur
    return np.concatenate(audios), visemes, subs


def build_timeline(script: Script, tts: TTS) -> tuple[list[dict], Path]:
    """シーンごとに音声を作り、開始時刻・長さを確定させる（音声と映像が必ず一致する）。"""
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    timeline, pieces, t = [], [], 0.0
    gap = np.zeros(int(SR * SCENE_GAP), dtype=np.float32)
    total = sum(len(c.scenes) for c in script.chapters)
    font, width, lines = main_subtitle_layout()
    for ci, ch in enumerate(script.chapters):
        for si, sc in enumerate(ch.scenes):
            audio, visemes, sub_parts = synth_with_subtitles(tts, sc.narration, font, width, lines)
            voice_dur = len(audio) / SR
            pieces += [audio, gap]
            dur = voice_dur + SCENE_GAP
            timeline.append({
                "index": len(timeline), "chapter": ci, "chapter_title": ch.title,
                "start": t, "duration": dur, "voice_duration": voice_dur,
                "narration": sc.narration, "image_prompt": sc.image_prompt,
                "search_keyword": sc.search_keyword, "video_keyword": sc.video_keyword or sc.search_keyword,
                "camera": sc.camera,
                "expression": sc.expression, "visemes": visemes, "sub_parts": sub_parts,
            })
            t += dur
            log.info(f"音声 {len(timeline)}/{total}: {voice_dur:.1f}秒")
    narration = np.concatenate(pieces)
    path = WORK / "narration.wav"
    write_wav(path, narration)
    chars = sum(len(x["narration"]) for x in timeline)
    log.info(f"ナレーション合計: {t / 60:.1f}分（{chars}文字、実測 {chars / max(t / 60, 0.01):.0f}文字/分。"
             f"長さがずれる場合は CHARS_PER_MIN をこの値にしてください）")
    return timeline, path


# ============================== 3. 画像 ==============================

def prepare_image(raw: bytes) -> Image.Image:
    """中央を基準に 16:9 にクロップし、ズーム余白込みのサイズにリサイズする（引き伸ばしで歪ませない）。"""
    img = Image.open(io.BytesIO(raw)).convert("RGB")
    w, h = img.size
    target = W / H
    if w / h > target:
        nw = int(h * target)
        img = img.crop(((w - nw) // 2, 0, (w - nw) // 2 + nw, h))
    else:
        nh = int(w / target)
        img = img.crop((0, (h - nh) // 2, w, (h - nh) // 2 + nh))
    return img.resize((int(W * SRC_SCALE), int(H * SRC_SCALE)), Image.LANCZOS)


def placeholder_image(seed: int) -> Image.Image:
    """すべての取得に失敗したときの代替画像（単色の灰色ではなく、ぼかしたグラデーション）。"""
    rng = random.Random(seed)
    c1 = tuple(rng.randint(20, 90) for _ in range(3))
    c2 = tuple(rng.randint(90, 180) for _ in range(3))
    sw, sh = int(W * SRC_SCALE), int(H * SRC_SCALE)
    grad = np.linspace(0, 1, sw)[None, :, None]
    arr = (np.array(c1) * (1 - grad) + np.array(c2) * grad).repeat(sh, axis=0)
    return Image.fromarray(arr.astype(np.uint8)).filter(ImageFilter.GaussianBlur(40))


def fetch_pollinations(prompt: str, seed: int) -> bytes | None:
    url = "https://image.pollinations.ai/prompt/" + urllib.parse.quote(f"{prompt}, {IMAGE_STYLE}", safe="")
    params = {"width": W, "height": H, "nologo": "true", "seed": seed, "model": POLLINATIONS_MODEL}
    headers = {"Authorization": f"Bearer {POLLINATIONS_TOKEN}"} if POLLINATIONS_TOKEN else {}
    for attempt in range(3):
        try:
            res = requests.get(url, params=params, headers=headers, timeout=150)
            if res.status_code == 200 and res.headers.get("content-type", "").startswith("image") \
                    and len(res.content) > 20_000:
                return res.content
            if res.status_code == 429:
                log.warning("画像生成のレート制限。30秒待機します。")
                time.sleep(30)
                continue
            log.warning(f"画像生成エラー {res.status_code}")
        except requests.RequestException as e:
            log.warning(f"画像生成タイムアウト等: {e}")
        time.sleep(5 * (attempt + 1))
    return None


PHOTO_CREDITS: dict[str, str] = {}   # 使った写真の出典（説明欄に載せる）。キーは画像のURL
USED_SOURCES: set[str] = set()       # 実際に使った取り寄せ先
# 図・地図・ロゴ・古い文書など、「写真」ではないものを名前で除く
NOT_PHOTO = re.compile(r"map|logo|flag|diagram|chart|graph|coat.of.arms|emblem|seal|insignia|plan|drawing|sketch|"
                       r"stamp|document|scan|poster|cover|signature|icon|screenshot|\.svg|\.pdf|\.tif", re.I)
# 使ってよいライセンス：CC0・パブリックドメイン・CC BY（表示のみ）。
# CC BY-SA（継承）は、使った動画全体を同じライセンスで公開する義務が生じうるため、収益化する動画では使わない。
FREE_LICENSE = re.compile(r"^(cc0( 1\.0)?|cc by( [\d.]+)?( [a-z]+)?|public domain|pd(-\S+)?)$", re.I)


def _strip_html(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", text or "")).strip()


# 見ればすぐ分かる有名な場所。ナレーションがその場所の話でないのに映ると、「皇居の話なのに金閣寺」のような
# 明らかな間違いになるので、素材のタグや題名にこれが入っていたら使わない。
#   (素材側の英語の言葉, その場所を指す日本語)
LANDMARKS = [
    (("kinkaku", "kinkakuji", "golden pavilion"), ("金閣",)),
    (("ginkaku", "ginkakuji", "silver pavilion"), ("銀閣",)),
    (("kiyomizu",), ("清水",)),
    (("fushimi", "inari"), ("伏見", "稲荷")),
    (("todaiji", "todai-ji", "daibutsu", "great buddha", "big buddha"), ("東大寺", "大仏")),
    (("kamakura",), ("鎌倉",)),
    (("himeji",), ("姫路",)),
    (("osaka castle",), ("大阪城",)),
    (("nagoya castle",), ("名古屋城",)),
    (("matsumoto castle",), ("松本城",)),
    (("sensoji", "senso-ji", "asakusa", "kaminarimon"), ("浅草", "雷門")),
    (("itsukushima", "miyajima"), ("厳島", "宮島")),
    (("tokyo tower",), ("東京タワー",)),
    (("skytree",), ("スカイツリー",)),
    (("mount fuji", "mt fuji", "mt. fuji", "fujisan"), ("富士",)),
    (("meiji jingu", "meiji shrine"), ("明治神宮",)),
    (("nikko", "toshogu"), ("日光", "東照宮")),
    (("ise jingu", "ise shrine"), ("伊勢",)),
    (("izumo taisha",), ("出雲大社",)),
    (("kyoto",), ("京都",)),
    (("nara",), ("奈良",)),
    (("hiroshima", "atomic bomb dome"), ("広島", "原爆")),
    (("shibuya", "shinjuku", "ginza", "akihabara"), ("渋谷", "新宿", "銀座", "秋葉原")),
    # 日本の話で外国の建物が映るのも間違いになる
    (("china", "chinese", "beijing", "forbidden city", "great wall", "shanghai", "hong kong"), ("中国", "北京", "香港")),
    (("korea", "korean", "seoul", "gyeongbokgung"), ("韓国", "朝鮮", "ソウル")),
    (("thailand", "thai", "bangkok", "vietnam", "cambodia", "angkor", "bali", "india", "nepal"),
     ("タイ", "ベトナム", "カンボジア", "インド", "ネパール")),
    (("buckingham", "versailles", "london", "paris", "eiffel", "new york", "white house"),
     ("イギリス", "英国", "フランス", "パリ", "ロンドン", "アメリカ", "米国", "ホワイトハウス")),
    (("spain", "spanish", "tenerife", "canary", "canarias", "madrid", "barcelona", "andalusia", "portugal", "lisbon",
      "italy", "italian", "rome", "venice", "florence", "greece", "greek", "santorini", "germany", "german",
      "austria", "prague", "croatia", "turkey", "istanbul", "morocco", "egypt", "mexico", "brazil", "peru",
      "russia", "moscow", "europe", "european", "medieval", "gothic", "castle europe", "scotland", "ireland",
      "netherlands", "amsterdam", "switzerland", "malta", "dubai", "arab", "mosque", "cathedral", "church", "chapel",
      "usa", "america", "american", "california", "canada", "australia", "africa", "african"),
     ("スペイン", "ポルトガル", "イタリア", "ギリシャ", "ドイツ", "トルコ", "エジプト", "メキシコ", "ロシア", "ヨーロッパ",
      "欧州", "教会", "大聖堂", "アメリカ", "米国", "カナダ", "オーストラリア", "アフリカ", "中東", "ドバイ", "海外", "外国")),
]
# 建物・街・風景の映像は、日本のものだとタグで分かるものだけを使う（タグに国がないと外国の映像が多い）
PLACE_WORDS = {"castle", "fortress", "fort", "palace", "temple", "shrine", "pagoda", "building", "architecture", "ruins",
               "ruin", "city", "town", "village", "street", "harbor", "harbour", "port", "coast", "beach", "landscape",
               "skyline", "bridge", "garden", "monument", "tower", "market", "square", "house", "mansion", "gate",
               "wall", "fortification", "cityscape", "downtown", "landmark", "heritage", "historic", "historical"}
JAPAN_WORDS = {"japan", "japanese", "nippon", "nihon", "tokyo", "kyoto", "osaka", "nara", "hokkaido", "okinawa",
               "kamakura", "nikko", "hiroshima", "nagoya", "yokohama", "kobe", "sendai", "fukuoka", "kanazawa", "ise",
               "izumo", "edo", "samurai", "shinto", "torii", "kokyo", "imperial palace", "shosoin", "ryokan", "tatami",
               "shoji", "kimono", "zen", "sakura", "fuji"}


def not_japan_place(text: str) -> bool:
    """建物・街・風景の映像なのに、日本のものだと分からない（外国の映像の可能性が高い）なら True。"""
    low = " " + re.sub(r"[_\-,/.]", " ", (text or "").lower()) + " "
    words = set(low.split())
    is_place = bool(words & PLACE_WORDS)
    is_japan = any(re.search(r"(?<![a-z])" + re.escape(w) + r"(?![a-z])", low) for w in JAPAN_WORDS)
    abroad = any(j in SCENE_CONTEXT for j in ("海外", "外国", "世界の", "ヨーロッパ", "アメリカ", "中国", "韓国"))
    return is_place and not is_japan and not abroad
SCENE_CONTEXT = ""  # いま映像を探しているシーンの話（ナレーション・章・動画のタイトル）
STRICT_JAPAN = False  # True のとき（差し替えのとき）は、タグで日本の映像だと分かるものだけを使う
USED_KEYS: set[str] = set()  # この動画で使った素材（同じ素材を2回使わない）


def is_japan_text(text: str) -> bool:
    low = " " + re.sub(r"[_\-,/.]", " ", (text or "").lower()) + " "
    return any(re.search(r"(?<![a-z])" + re.escape(w) + r"(?![a-z])", low) for w in JAPAN_WORDS)


def blocked(key: str, tags: str) -> bool:
    """AI の確認で一度「関係ない」とされた素材と、差し替え時に日本と分からない素材を除く。"""
    return key in REJECTED or (STRICT_JAPAN and not is_japan_text(tags))


def wrong_place(text: str, keyword: str = "") -> str:
    """素材のタグ・題名に、このシーンで話していない有名な場所が入っていれば、その名前を返す。"""
    low = " " + re.sub(r"[_\-,/.]", " ", (text or "").lower()) + " "
    kw = (keyword or "").lower()
    for en, jp in LANDMARKS:
        for w in en:
            if re.search(r"(?<![a-z])" + re.escape(w) + r"(?![a-z])", low):
                if w in kw or any(j in SCENE_CONTEXT for j in jp):
                    break  # このシーンで実際にその場所の話をしている
                return w
    return ""


def fetch_wikimedia(keyword: str, used: set) -> tuple[bytes, str, str] | None:
    """Wikimedia Commons から、自由に使える横長の実写写真を探す。（画像, URL, 出典の一文）を返す。"""
    try:
        res = requests.get("https://commons.wikimedia.org/w/api.php", headers=UA, timeout=30, params={
            "action": "query", "format": "json", "generator": "search", "gsrnamespace": 6, "gsrlimit": 40,
            "gsrsearch": f"{keyword} filetype:bitmap", "prop": "imageinfo",
            "iiprop": "url|size|mime|extmetadata", "iiurlwidth": 1920,
            "iiextmetadatafilter": "Artist|LicenseShortName"})
        pages = sorted(res.json().get("query", {}).get("pages", {}).values(), key=lambda p: p.get("index", 99))
    except Exception as e:
        log.warning(f"Wikimedia エラー: {e}")
        return None
    for page in pages:
        info = (page.get("imageinfo") or [{}])[0]
        title = page.get("title", "")
        meta = info.get("extmetadata") if isinstance(info.get("extmetadata"), dict) else {}  # 情報がないと [] で返る
        lic = _strip_html(meta.get("LicenseShortName", {}).get("value", ""))
        url = info.get("thumburl") or info.get("url")
        if (info.get("mime") != "image/jpeg" or NOT_PHOTO.search(title) or wrong_place(title, keyword)
                or blocked(title, title)
                or not FREE_LICENSE.search(lic)
                or info.get("width", 0) < 1000 or info.get("width", 0) < info.get("height", 1) * 1.15
                or not url or title in used):
            continue
        try:
            data = requests.get(url, headers=UA, timeout=60).content
        except Exception as e:
            log.warning(f"Wikimedia の画像を取得できませんでした: {e}")
            continue
        artist = _strip_html(meta.get("Artist", {}).get("value", ""))[:60] or "不明"
        name = re.sub(r"\.jpe?g$", "", title.replace("File:", ""), flags=re.I)[:50]
        return data, url, f"{name} / {artist} / {lic}（Wikimedia Commons）", title
    return None


def fetch_pixabay(keyword: str, used: set) -> tuple[bytes, str, str] | None:
    """Pixabay の写真素材（イラストは使わない）。"""
    if not PIXABAY_API_KEY:
        return None
    try:
        res = requests.get("https://pixabay.com/api/", timeout=30, params={
            "key": PIXABAY_API_KEY, "q": keyword[:100], "image_type": "photo", "orientation": "horizontal",
            "safesearch": "true", "per_page": 50, "min_width": 1280})
        for hit in (res.json().get("hits", []) if res.ok else []):
            url, key = hit.get("largeImageURL"), f"pixabay_photo:{hit.get('id')}"
            if url and key not in used and not blocked(key, hit.get("tags", "")) and matches_subject(hit.get("tags", "")) \
                    and relevant(keyword, hit.get("tags", "")) >= 1 \
                    and not wrong_place(hit.get("tags", ""), keyword) and not not_japan_place(hit.get("tags", "")):
                return requests.get(url, timeout=60).content, url, "Pixabay", key
    except Exception as e:
        log.warning(f"Pixabay エラー: {e}")
    return None


def _download(url: str, dest: Path, headers: dict | None = None) -> bool:
    try:
        with requests.get(url, headers=headers or UA, timeout=120, stream=True) as r:
            r.raise_for_status()
            size = 0
            with open(dest, "wb") as f:
                for chunk in r.iter_content(1 << 20):
                    size += len(chunk)
                    if size > CLIP_MAX_MB << 20:
                        raise RuntimeError("ファイルが大きすぎます")
                    f.write(chunk)
        return True
    except Exception as e:
        log.warning(f"動画のダウンロードに失敗: {e}")
        dest.unlink(missing_ok=True)
        return False


def fetch_wikimedia_video(keyword: str, used: set, need: float) -> tuple[str, float, str] | None:
    """Wikimedia Commons の実物の映像。（URL, 長さ, 出典）を返す。"""
    try:
        res = requests.get("https://commons.wikimedia.org/w/api.php", headers=UA, timeout=30, params={
            "action": "query", "format": "json", "generator": "search", "gsrnamespace": 6, "gsrlimit": 40,
            "gsrsearch": f"{keyword} filetype:video", "prop": "imageinfo",
            "iiprop": "url|size|mime|extmetadata", "iiextmetadatafilter": "Artist|LicenseShortName"})
        pages = sorted(res.json().get("query", {}).get("pages", {}).values(), key=lambda p: p.get("index", 99))
    except Exception as e:
        log.warning(f"Wikimedia エラー: {e}")
        return None
    for page in pages:
        info = (page.get("imageinfo") or [{}])[0]
        title = page.get("title", "")
        meta = info.get("extmetadata") if isinstance(info.get("extmetadata"), dict) else {}  # 情報がないと [] で返る
        lic = _strip_html(meta.get("LicenseShortName", {}).get("value", ""))
        url, dur = info.get("url"), float(info.get("duration") or 0)
        if (not str(info.get("mime", "")).startswith("video/") or NOT_PHOTO.search(title) or wrong_place(title, keyword)
                or blocked(title, title)
                or not FREE_LICENSE.search(lic) or info.get("width", 0) < 1280
                or info.get("width", 0) < info.get("height", 1) * 1.2 or dur < min(need, 3)
                or info.get("size", 0) > CLIP_MAX_MB << 20 or not url or title in used):
            continue
        artist = _strip_html(meta.get("Artist", {}).get("value", ""))[:60] or "不明"
        name = re.sub(r"\.(webm|ogv|ogg|mpg|mpeg)$", "", title.replace("File:", ""), flags=re.I)[:50]
        return url, dur, f"{name} / {artist} / {lic}（Wikimedia Commons）", title
    return None


STOP_EN = {"a", "an", "the", "of", "in", "on", "at", "with", "and", "or", "for", "to", "from", "by", "over", "into",
           "close", "closeup", "up", "view", "shot", "footage", "video", "scene", "background", "slow", "motion",
           "modern", "old", "ancient", "traditional", "historical", "historic", "detailed", "beautiful", "people"}
_SEEN_TAGS: list[set] = []        # この動画で使った素材のタグ（ほぼ同じ映像を避ける）
_SEEN_USERS: dict[str, int] = {}  # 投稿者ごとの使用数（同じ人の連作＝似た映像が続くのを避ける）
MAX_PER_USER = 2


def _words(text: str) -> set[str]:
    out = set()
    for w in re.findall(r"[a-zA-Z]+", (text or "").lower()):
        if len(w) > 2 and w not in STOP_EN:
            out.add(w[:-1] if w.endswith("s") and len(w) > 4 else w)  # 複数形をそろえる
    return out


def relevant(keyword: str, tags: str) -> int:
    """検索語の中身の言葉が、素材のタグにいくつ入っているか（0 なら関係のない素材）。"""
    return len(_words(keyword) & _words(tags))


def near_duplicate(tags: str, user: str) -> bool:
    t = _words(tags)
    if user and _SEEN_USERS.get(user, 0) >= MAX_PER_USER:
        return True
    return any(t and len(t & o) / max(1, len(t | o)) >= 0.6 for o in _SEEN_TAGS)


def remember_clip(tags: str, user: str) -> None:
    log.info(f"　　素材のタグ: {tags[:80]}")  # 後から「何の映像だったか」を確かめられるように
    _SEEN_TAGS.append(_words(tags))
    if user:
        _SEEN_USERS[user] = _SEEN_USERS.get(user, 0) + 1


def fetch_pixabay_video(keyword: str, used: set, need: float) -> tuple[str, float, str] | None:
    if not PIXABAY_API_KEY:
        return None
    try:
        res = requests.get("https://pixabay.com/api/videos/", timeout=30, params={
            "key": PIXABAY_API_KEY, "q": keyword[:100], "safesearch": "true", "per_page": 50})
        hits = res.json().get("hits", []) if res.ok else []
    except Exception as e:
        log.warning(f"Pixabay エラー: {e}")
        return None
    # 検索語に合うもの（タグに中身の言葉が多いもの）を優先し、次に長さが足りるもの
    need_hits = 2 if len(_words(keyword)) >= 3 else 1
    hits.sort(key=lambda h: (-relevant(keyword, h.get("tags", "")), h.get("duration", 0) < need))
    for hit in hits:
        key = f"pixabay_video:{hit.get('id')}"  # 同じ動画のサイズ違いも「使用済み」として扱う
        tags, user = hit.get("tags", ""), f"pixabay:{hit.get('user_id')}"
        if (key in used or blocked(key, tags) or hit.get("duration", 0) < min(need, 3)
                or relevant(keyword, tags) < need_hits or not matches_subject(tags) or near_duplicate(tags, user)):
            continue  # 使用済み・短すぎる・検索語と関係ない・ほぼ同じ映像
        if (place := wrong_place(tags, keyword)) or not_japan_place(tags):
            log.info(f"　　× 話と違う場所・日本と分からない場所の映像なので使いません（{place or '国が不明'}）: {tags[:60]}")
            continue
        for size in ("medium", "large"):  # 1280〜1920 幅を優先（4K は重いので後回し）
            v = (hit.get("videos") or {}).get(size) or {}
            url = v.get("url")
            if url and v.get("width", 0) >= 1280 and v.get("width", 0) > v.get("height", 1):
                remember_clip(tags, user)
                return url, float(hit["duration"]), "Pixabay", key
    return None


def fetch_pexels_video(keyword: str, used: set, need: float) -> tuple[str, float, str] | None:
    if not PEXELS_API_KEY:
        return None
    try:
        res = requests.get("https://api.pexels.com/videos/search", timeout=30,
                           headers={"Authorization": PEXELS_API_KEY},
                           params={"query": keyword[:100], "per_page": 40, "orientation": "landscape"})
        videos = res.json().get("videos", []) if res.ok else []
    except Exception as e:
        log.warning(f"Pexels エラー: {e}")
        return None
    for v in sorted(videos, key=lambda v: v.get("duration", 0) < need):
        files = [f for f in v.get("video_files", []) if 1280 <= (f.get("width") or 0) <= 1920
                 and (f.get("width") or 0) > (f.get("height") or 1)]
        files.sort(key=lambda f: -(f.get("width") or 0))
        key = f"pexels:{v.get('id')}"
        tags = re.sub(r"[-/]", " ", str(v.get("url", "")))  # Pexels はページ URL に内容の言葉が入っている
        user = f"pexels:{(v.get('user') or {}).get('id')}"
        if (files and v.get("duration", 0) >= min(need, 3) and key not in used and not blocked(key, tags)
                and matches_subject(tags)
                and relevant(keyword, tags) >= 1 and not near_duplicate(tags, user) and not wrong_place(tags, keyword)
                and not not_japan_place(tags)):
            remember_clip(tags, user)
            return files[0]["link"], float(v["duration"]), "Pexels", key
    return None


def prepare_clip(src: Path, out: Path, start: float, dur: float) -> bool:
    """動画素材を 1920x1080・30fps・無音に整え、シーンの長さに切り出す（短ければ繰り返す）。"""
    cmd = ["ffmpeg", "-y", "-v", "error", "-stream_loop", "-1", "-ss", f"{start:.2f}", "-i", str(src),
           "-t", f"{dur:.2f}", "-an",
           "-vf", f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},fps={FPS},setsar=1,"
                  "eq=saturation=1.08:contrast=1.04",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", str(out)]
    try:
        subprocess.run(cmd, check=True, timeout=300)
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(out), "-frames:v", "1", "-q:v", "2",
                        str(out.with_suffix(".jpg"))], check=True, timeout=60)
        return out.exists() and out.with_suffix(".jpg").exists()
    except Exception as e:
        log.warning(f"動画素材の変換に失敗: {e}")
        out.unlink(missing_ok=True)
        return False


TOPIC_KEYWORD = ""  # 動画全体のテーマ（英語）。映像探しの最後の手がかり
CURRENT_SUBJECT = ""  # いま探しているシーンの主役の言葉。素材のタグにこれが1つも入っていなければ使わない


def matches_subject(tags: str) -> bool:
    """素材のタグに、シーンの主役の言葉（またはテーマの言葉）が入っているか。"""
    subj = _words(CURRENT_SUBJECT) - {"japan", "japanese"}
    if not subj:
        return True
    return bool(subj & _words(tags))


def subject_of(keyword: str, n: int = 3) -> str:
    """検索語から「主役の言葉」を取り出す（固有名詞を優先して最大 n 語）。例: Tokyo Imperial Palace gate → Tokyo Imperial Palace"""
    words = [w for w in (keyword or "").split() if w.lower() not in SMALL_WORDS and w.lower() not in STOP_EN]
    proper = [w for w in words if (w[:1].isupper() or re.search(r"\d|[A-Z]{2,}", w))
              and w.lower() not in ("japan", "japanese")]  # 「日本の」だけでは主役にならない
    pick = proper[:n] if proper else words[-n:]
    return " ".join(pick)


def scene_queries(t: dict) -> list[str]:
    """シーンの映像を探す検索語の候補。どの候補にも、必ずそのシーンの主役の言葉を入れる
    （「古い石の建物」のような、場面と関係ない一般的な言葉だけでは探さない）。"""
    subj = subject_of(t.get("search_keyword", ""))
    vk = (t.get("video_keyword") or "").strip()
    cands = []
    if vk:
        vk_words = _words(vk)
        cands.append(vk if (not subj or vk_words & _words(subj)) else f"{subj} {vk}")
    if t.get("search_keyword"):
        cands.append(" ".join(t["search_keyword"].split()[:5]))
    if subj:
        cands.append(subj)
    if TOPIC_KEYWORD and subj and not _words(subj) & _words(TOPIC_KEYWORD):
        cands.append(f"{TOPIC_KEYWORD} {subj.split()[-1]}")  # テーマ＋主役（例: Japanese Imperial Family carriage）
    if TOPIC_KEYWORD:
        cands.append(TOPIC_KEYWORD)  # 最後の手がかり：動画全体のテーマ
    cands = [" ".join(c.split()[:6]) for c in cands if c.strip()]
    if needs_japan(t):
        cands = [japan_query(c) for c in cands]
    return list(dict.fromkeys(cands))


def _kw_variants(keyword: str) -> list[str]:
    """（写真の検索用）検索語と、その主役の言葉だけの短い検索語。主役の言葉は必ず残す。"""
    words = (keyword or "").split()
    return list(dict.fromkeys(k for k in (" ".join(words[:5]), subject_of(keyword)) if k))


def concat_clips(parts: list[Path], out: Path, need: float) -> bool:
    """別々の素材をつないで1シーン分にする。足りない分は最後のコマで止めて埋める（同じ映像は繰り返さない）。"""
    lst = out.with_suffix(".txt")
    lst.write_text("".join(f"file '{p.resolve()}'\n" for p in parts), encoding="utf-8")
    cmd = ["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst),
           "-vf", f"tpad=stop_mode=clone:stop_duration={need:.2f},fps={FPS}", "-t", f"{need:.2f}", "-an",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", str(out)]
    try:
        subprocess.run(cmd, check=True, timeout=300)
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(out), "-frames:v", "1", "-q:v", "2",
                        str(out.with_suffix(".jpg"))], check=True, timeout=60)
        return True
    except Exception as e:
        log.warning(f"動画素材の結合に失敗: {e}")
        out.unlink(missing_ok=True)
        return False
    finally:
        lst.unlink(missing_ok=True)
        for p in parts:
            p.unlink(missing_ok=True)
            p.with_suffix(".jpg").unlink(missing_ok=True)


def needs_japan(t: dict) -> bool:
    """建物・街・風景・行事など「日本のどこか」が映るべきシーンか（検索語と話の中身で判断）。"""
    kw = f"{t.get('search_keyword', '')} {t.get('video_keyword', '')}".lower()
    return bool(set(re.findall(r"[a-z]+", kw)) & PLACE_WORDS) or any(
        w in t.get("narration", "") for w in ("皇居", "御所", "宮殿", "神社", "寺", "城", "街", "町", "村", "庁", "儀式", "行事"))


def japan_query(kw: str) -> str:
    """動画素材サイトの検索語に「Japan」を付ける（付けないと外国の映像ばかり返ってくる）。"""
    return kw if is_japan_text(kw) else f"Japan {kw}"


def get_scene_clip(t: dict, used: set, sources: list[str] | None = None) -> bool:
    """動画素材を探してシーン用に整える。素材が短ければ、別の素材をつないで埋める（同じ映像のループはしない）。
    成功すれば t["video"] と t["image"]（最初のコマ）を入れて True。"""
    need = t["duration"] + FADE + 0.3
    out = IMG_DIR / f"scene_{t['index']:03d}.mp4"
    if out.exists() and out.with_suffix(".jpg").exists():
        t["video"], t["image"] = str(out), str(out.with_suffix(".jpg"))
        return True
    global CURRENT_SUBJECT
    CURRENT_SUBJECT = f"{subject_of(t.get('search_keyword', ''))} {TOPIC_KEYWORD}"
    vkws = scene_queries(t)                      # 素材サイト用：どれも主役の言葉入り
    skws = _kw_variants(t["search_keyword"]) + ([TOPIC_KEYWORD] if TOPIC_KEYWORD else [])
    tries = []
    order = [s_ for s_ in (sources or IMAGE_SOURCES) if s_.endswith("_video")]
    if "wikimedia_video" in order and not is_specific(t["search_keyword"]) and not needs_japan(t):  # 一般的な場面は動画素材サイトを先に
        order.remove("wikimedia_video")
        order.append("wikimedia_video")
    for src in order:
        if src == "wikimedia_video":
            tries += [("Wikimedia", kw, fetch_wikimedia_video) for kw in skws if is_specific(kw) or needs_japan(t)]
        elif src == "pixabay_video":
            tries += [("Pixabay", kw, fetch_pixabay_video) for kw in vkws]
        elif src == "pexels_video":
            tries += [("Pexels", kw, fetch_pexels_video) for kw in vkws]

    parts, covered, labels = [], 0.0, []
    while covered < need - 0.1 and len(parts) < 3:
        rem = need - covered
        added = False
        for source, kw, fetch in tries:
            got = fetch(kw, used, rem)
            if not got:
                continue
            url, length, credit, key = got
            used.add(key)
            t.setdefault("clip_keys", []).append(key)
            raw = IMG_DIR / f"raw_{t['index']:03d}"
            if not _download(url, raw):
                continue
            start = 1.0 if length >= rem + 2 else 0.0  # 素材の最初のフェードインを飛ばす
            use = min(rem, max(length - start - 0.1, 0))
            if use < 1.5:  # 短すぎる素材は使わない
                raw.unlink(missing_ok=True)
                continue
            part = IMG_DIR / f"part_{t['index']:03d}_{len(parts)}.mp4"
            ok = prepare_clip(raw, part, start, use)
            raw.unlink(missing_ok=True)
            if not ok:
                continue
            USED_SOURCES.add(source)
            if source == "Wikimedia":
                PHOTO_CREDITS[url] = credit
            parts.append(part)
            labels.append(f"{source}「{kw}」")
            covered += use
            added = True
            break
        if not added:
            break
    if not parts:
        return False
    if not concat_clips(parts, out, need):
        return False
    log.info(f"　🎬 " + " ＋ ".join(labels) + (f"（最後の {need - covered:.1f}秒は静止）" if covered < need - 0.1 else ""))
    t["video"], t["image"] = str(out), str(out.with_suffix(".jpg"))
    return True


SMALL_WORDS = {"a", "an", "the", "on", "in", "at", "of", "for", "with", "to", "and", "or", "from", "by", "over",
               "under", "into", "near", "inside", "outside", "close", "up", "shot", "view", "closeup"}


def _shorter(keyword: str) -> str:
    """見つからないときの検索語：意味のある最後の2語だけにする（例: JMSDF destroyer Izumo → destroyer Izumo、
    pen on desk → pen desk）。「on desk」のような意味の薄い語にはしない。"""
    words = [w for w in keyword.split() if w.lower() not in SMALL_WORDS]
    short = " ".join(words[-2:])
    return short if len(words) >= 2 and short.lower() != keyword.lower() else ""


def is_specific(keyword: str) -> bool:
    """固有名詞（艦名・機体名・地名・組織名）を含む検索語か。例: JMSDF destroyer Izumo / F-35A / Tokyo station。
    「living room」のような一般的な語は、Wikimedia だと素人の映像ばかりになるので動画素材サイトを優先する。"""
    words = keyword.split()
    return any(re.search(r"\d|[A-Z]{2,}", w) or w[:1].isupper() for w in words)  # Shosoin・Tokyo など大文字始まりも固有名詞


LAST_IMAGE_KEY = ""


def get_scene_image(prompt: str, keyword: str, path: Path, seed: int, used: set | None = None) -> Path | None:
    """写真を探して保存する。どこにもなければ None（呼び出し側で前の絵を使い回す）。"""
    if path.exists():
        return path
    used = used if used is not None else set()
    tries = []
    for kw in dict.fromkeys(_kw_variants(keyword) + ([TOPIC_KEYWORD] if TOPIC_KEYWORD else [])):
        for src in IMAGE_SOURCES:
            if src == "wikimedia":
                tries.append(("Wikimedia", lambda kw=kw: fetch_wikimedia(kw, used)))
            elif src == "pixabay":
                tries.append(("Pixabay", lambda kw=kw: fetch_pixabay(kw, used)))
    if "ai" in IMAGE_SOURCES:
        tries.append(("AI", lambda: (lambda d: (d, f"ai:{seed}", "AI生成", f"ai:{seed}") if d else None)(
            fetch_pollinations(prompt, seed))))
    for source, fetch in tries:
        got = fetch()
        if not got:
            continue
        data, url, credit, key = got
        used.add(key)
        global LAST_IMAGE_KEY
        LAST_IMAGE_KEY = key
        try:
            prepare_image(data).save(path, "JPEG", quality=92)
        except Exception as e:
            log.warning(f"{source} の画像を読み込めませんでした: {e}")
            continue
        USED_SOURCES.add(source)
        if source == "Wikimedia":
            PHOTO_CREDITS[url] = credit
        log.info(f"　{source}: {keyword}")
        return path
    log.warning(f"写真が見つかりませんでした: {keyword}")
    return None


FOOTAGE_CHECK = os.getenv("FOOTAGE_CHECK", "true").lower() == "true"  # 選んだ映像を AI が目で見て確かめる
REJECTED: set[str] = set()   # AI の確認で「関係ない」とされた映像（二度と使わない）


class ShotVerdict(BaseModel):
    index: int = Field(description="シーン番号")
    ok: bool = Field(description="ナレーションの内容に合っていて、日本の話として不自然でなければ true")
    reason: str = Field(default="", description="NG の理由（短く）")
    better_keyword: str = Field(default="", description="NG のとき、合う映像を探すための英語の検索語（2〜5語。"
                                                        "日本の場所なら Japan や地名を入れる。例: Tokyo Imperial Palace gate）")


class ShotVerdicts(BaseModel):
    verdicts: list[ShotVerdict]


def _scene_frames(t: dict) -> bytes | None:
    """シーンの映像から2コマ（序盤・後半）を横に並べた小さな画像を作る（AI に見せる用）。"""
    try:
        frames = []
        if t.get("video"):
            for frac in (0.2, 0.7):
                tmp = IMG_DIR / f"chk_{t['index']:03d}_{int(frac * 10)}.jpg"
                subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{t['duration'] * frac:.2f}", "-i", t["video"],
                                "-frames:v", "1", "-vf", "scale=384:216", str(tmp)], check=True, timeout=60)
                frames.append(Image.open(tmp).convert("RGB"))
                tmp.unlink(missing_ok=True)
        else:
            frames.append(Image.open(t["image"]).convert("RGB").resize((384, 216)))
        sheet = Image.new("RGB", (384 * len(frames) + 8 * (len(frames) - 1), 216), (0, 0, 0))
        for i, f in enumerate(frames):
            sheet.paste(f, (i * 392, 0))
        buf = io.BytesIO()
        sheet.save(buf, "JPEG", quality=80)
        return buf.getvalue()
    except Exception as e:
        log.warning(f"確認用のコマを作れませんでした（シーン{t['index'] + 1}）: {e}")
        return None


def check_shots(timeline: list[dict], indices: list[int]) -> dict[int, tuple[str, str]]:
    """AI（Gemini）に映像のコマとナレーションを見せ、関係ない映像を見つける。{シーン番号: NG の理由} を返す。"""
    from google.genai import types
    bad: dict[int, str] = {}
    models = sorted(GEMINI_MODELS, key=lambda m: "lite" not in m)  # 軽いモデルから（無料枠を節約）
    for start in range(0, len(indices), 8):
        batch = [i for i in indices[start:start + 8]]
        parts = [f"""YouTube の解説動画（日本の視聴者向け。テーマ：{INPUT_TITLE}）の各シーンに使う映像を確認してください。
各シーンについて、ナレーションと、その映像から取り出した2コマの画像を渡します。
次のどれかにはっきり当てはまる映像だけ ok=false にしてください：
- ナレーションの内容と関係がない（例：皇室の歴史の話なのに、関係のない城・海・外国の街）
- 日本の話なのに、外国の建物・城・教会・街並み・風景が映っている
- 話している場所と違う有名な場所（例：皇居の話なのに金閣寺）
- 内容と矛盾する、不自然・不謹慎な映像
身近な物（書類・硬貨・手元・自然の風景など）や、話の雰囲気に合う日本の風景で、ナレーションと矛盾しなければ ok=true です。
ok=false にしたシーンには、合う映像を探すための英語の検索語（better_keyword）を付けてください。"""]
        for i in batch:
            t = timeline[i]
            img = _scene_frames(t)
            if img is None:
                continue
            parts.append(f"\n# シーン{i}\nナレーション：{t['narration']}")
            parts.append(types.Part.from_bytes(data=img, mime_type="image/jpeg"))
        if len(parts) <= 1:
            continue
        config = types.GenerateContentConfig(response_mime_type="application/json", response_schema=ShotVerdicts,
                                             temperature=0)
        try:
            resp = call_gemini(parts, config, f"映像の確認（{start + 1}〜{start + len(batch)}）", budget_sec=120,
                               models=models)
            data = ShotVerdicts.model_validate_json(resp.text or "{}")
            for v in data.verdicts:
                if not v.ok and v.index in batch:
                    bad[v.index] = (v.reason, v.better_keyword.strip())
        except Exception as e:
            log.warning(f"映像の確認ができませんでした（タグによるチェックだけで進めます）: {str(e)[:150]}")
            break
    return bad


def title_card(t: dict, ref: str | None) -> str:
    """どうしても合う映像がないシーン用：近くのシーンの映像をぼかした背景に、章の見出しを大きく出す画面。
    関係のない映像を流すより、内容が伝わる文字の画面にする。"""
    path = IMG_DIR / f"scene_{t['index']:03d}.jpg"
    try:
        try:
            bg = Image.open(ref).convert("RGB").resize((W, H))
        except Exception:
            bg = Image.new("RGB", (W, H), (25, 35, 55))
        bg = bg.filter(ImageFilter.GaussianBlur(28))
        bg = ImageEnhance.Brightness(bg).enhance(0.45)
        d = ImageDraw.Draw(bg)
        text = (t.get("chapter_title") or INPUT_TITLE or "")[:18]
        font = _fit_font(text, W - 240, 120, 60)
        w = d.textlength(text, font=font)
        d.text(((W - w) / 2, H * 0.38), text, font=font, fill=(255, 255, 255), stroke_width=4,
               stroke_fill=(0, 0, 0))
        bg.save(path, "JPEG", quality=92)
        t["card"] = True
    except Exception as e:
        log.warning(f"見出し画面を作れませんでした: {e}")
        placeholder_image(t["index"]).save(path, "JPEG", quality=92)
    return str(path)


def verify_footage(timeline: list[dict], base_seed: int) -> None:
    """選んだ映像を AI が目で見て確かめ、関係ないものは別の映像に差し替える（2回まで）。
    それでも合う映像がなければ、関係ない映像は流さずに見出しの画面にする。"""
    global SCENE_CONTEXT, STRICT_JAPAN
    if not FOOTAGE_CHECK or not GEMINI_API_KEY:
        return
    todo = list(range(len(timeline)))
    used = USED_KEYS
    for rnd in range(3):
        bad = check_shots(timeline, todo)
        if not bad:
            log.info(f"映像の確認：問題なし（{len(todo)}シーン）")
            return
        log.info(f"映像の確認：{len(bad)}シーンが話と合わないため差し替えます: "
                 + " / ".join(f"{i + 1}（{r[0][:30]}）" for i, r in sorted(bad.items())[:12]))
        for i in bad:
            t = timeline[i]
            for k in t.get("clip_keys", []):
                REJECTED.add(k)
            for suffix in (".mp4", ".jpg"):
                (IMG_DIR / f"scene_{t['index']:03d}{suffix}").unlink(missing_ok=True)
            t.pop("video", None)
            if rnd == 2:  # 差し替えても合わなかった：見出しの画面にする
                ok_near = [timeline[j] for j in sorted(range(len(timeline)), key=lambda j: abs(j - i))
                           if j not in bad and timeline[j].get("chapter") == t.get("chapter")]
                t["image"] = title_card(t, ok_near[0]["image"] if ok_near else None)
                log.info(f"　シーン{i + 1}：合う映像がないため、見出しの画面にしました")
                continue
            SCENE_CONTEXT = f"{INPUT_TITLE} {t.get('chapter_title', '')} {t.get('narration', '')}"
            better = bad[i][1]
            if better:  # AI が提案した検索語で探し直す
                t["search_keyword"] = t["video_keyword"] = better
            t["clip_keys"] = []
            # 差し替えでは、日本の場所の場面だけ「日本と分かる素材」に絞る（物や自然の場面は絞らない）
            STRICT_JAPAN = needs_japan(t)
            try:
                if not find_footage(t, used, base_seed):
                    t["image"] = title_card(t, None)
            finally:
                STRICT_JAPAN = False
        todo = sorted(bad)
    cards = [t["index"] + 1 for t in timeline if t.get("card")]
    log.info(f"映像の確認が終わりました（見出し画面 {len(cards)}シーン）。")
    if len(cards) >= 3:
        notify_discord(f"ℹ️ 合う映像が見つからず、{len(cards)}シーンを見出しの画面にしました（シーン {', '.join(map(str, cards[:12]))}）。")


def find_footage(t: dict, used: set, base_seed: int) -> bool:
    """シーンの映像を探す。日本の場所の場面は「本物の映像（Wikimedia）→ 本物の写真（Wikimedia）→ 日本と分かる素材」、
    それ以外は「動画素材 → 写真」の順。見つかれば t["image"]（と動画なら t["video"]）を入れて True。"""
    path = IMG_DIR / f"scene_{t['index']:03d}.jpg"
    global CURRENT_SUBJECT
    CURRENT_SUBJECT = f"{subject_of(t.get('search_keyword', ''))} {TOPIC_KEYWORD}"

    def photo(sources: list[str]) -> bool:
        global IMAGE_SOURCES
        keep = IMAGE_SOURCES
        IMAGE_SOURCES = [s_ for s_ in keep if s_ in sources] or sources
        try:
            got = get_scene_image(t["image_prompt"], t["search_keyword"], path, base_seed + t["index"], used)
        finally:
            IMAGE_SOURCES = keep
        if got:
            t["image"], t["clip_keys"] = str(got), [LAST_IMAGE_KEY]
            return True
        return False

    if needs_japan(t):
        return (get_scene_clip(t, used, ["wikimedia_video"]) or photo(["wikimedia"])
                or get_scene_clip(t, used, ["pixabay_video", "pexels_video"]) or photo(["pixabay"]))
    return get_scene_clip(t, used) or photo(["wikimedia", "pixabay"])


def generate_images(timeline: list[dict], base_seed: int) -> None:
    IMG_DIR.mkdir(parents=True, exist_ok=True)
    used = USED_KEYS         # 同じ素材を何度も使わない（差し替えのときも同じ一覧を使う）
    prev = None
    videos = 0
    global SCENE_CONTEXT
    for t in timeline:
        log.info(f"映像 {t['index'] + 1}/{len(timeline)}")
        SCENE_CONTEXT = f"{INPUT_TITLE} {t.get('chapter_title', '')} {t.get('narration', '')}"
        if find_footage(t, used, base_seed):
            if t.get("video"):
                videos += 1
            prev = prev or t["image"]
            time.sleep(IMAGE_INTERVAL)
            continue
        # 合う映像も写真もない：同じ映像の使い回しや関係ない映像はやめ、見出しの画面にする
        t["image"], t["clip_keys"] = title_card(t, prev), []
        time.sleep(IMAGE_INTERVAL)
    cards = sum(1 for t in timeline if t.get("card"))
    log.info(f"動画 {videos}・写真 {len(timeline) - videos - cards}・見出し画面 {cards}（全{len(timeline)}シーン）")


# ============================== 4. 映像 ==============================

def load_font(size: int) -> ImageFont.FreeTypeFont:
    for p in (FONT_PATH, "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
              "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"):
        if Path(p).exists():
            return ImageFont.truetype(p, size, index=0)  # index 0 = 日本語(JP)
    raise RuntimeError("日本語フォントが見つかりません。fonts-noto-cjk をインストールしてください。")


SUB_FONT = None
LABEL_FONT = None


_BUDOUX = None


def phrases(text: str) -> list[str]:
    """日本語を文節（「技術を」「進めますが」のようなまとまり）に分ける。
    BudouX が使えればそれを使い、なければ助詞や句読点の後ろで区切る簡易版を使う。"""
    global _BUDOUX
    if not text:
        return []
    if _BUDOUX is None:
        try:
            import budoux
            _BUDOUX = budoux.load_default_japanese_parser()
        except Exception:
            _BUDOUX = False
            log.warning("BudouX が使えないため、簡易的な文節の区切りを使います。")
    if _BUDOUX:
        parts = _BUDOUX.parse(text)
        if "".join(parts) == text:
            return parts
    # 簡易版：句読点のあと、または助詞のあとに漢字・カタカナ・英数字が続く位置で区切る
    # （「はるかに」の「は」のように、後ろがひらがなの場合は単語の途中なので区切らない）
    parts, cur = [], ""
    for i, ch in enumerate(text):
        cur += ch
        nxt = text[i + 1] if i + 1 < len(text) else ""
        if ch in "、。！？!?」』）" or (ch in "をはがにでとへもや" and re.match(r"[ァ-ヶ一-龠々A-Za-z0-9]", nxt or "")):
            parts.append(cur)
            cur = ""
    if cur:
        parts.append(cur)
    return parts or [text]


def _char_wrap(text: str, font, max_width: int) -> list[str]:
    """1文字単位の折り返し（1つの文節が1行に入りきらないときだけ使う）。"""
    lines, cur = [], ""
    for ch in text:
        if font.getlength(cur + ch) > max_width and cur:
            if ch in "、。！？」』）":
                cur += ch
                ch = ""
            lines.append(cur)
            cur = ch
        else:
            cur += ch
    if cur:
        lines.append(cur)
    return lines


def wrap_text(text: str, font, max_width: int) -> list[str]:
    """日本語を文節の切れ目で折り返す（「進｜めます」のように単語の途中で改行しない）。"""
    lines, cur = [], ""
    for ph in phrases(text):
        if font.getlength(cur + ph) <= max_width:
            cur += ph
            continue
        if cur:
            lines.append(cur)
            cur = ""
        if font.getlength(ph) <= max_width:
            cur = ph
        else:  # 1つの文節が長すぎるときだけ文字単位で折り返す
            parts = _char_wrap(ph, font, max_width)
            lines += parts[:-1]
            cur = parts[-1]
    if cur:
        lines.append(cur)
    return lines


# ---------- 字幕の漢数字 → 算用数字（表示だけ。読み上げは元の文のまま） ----------

_KDIGIT = {"〇": 0, "零": 0, "一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_KSMALL = {"十": 10, "百": 100, "千": 1000}
_KBIG = "万億兆"
_KNUM_CHARS = "〇零一二三四五六七八九十百千万億兆"
# 数字のあとに続くと「数量」と判断できる単位（1文字の漢数字はこれが続くときだけ変換する）
_COUNTERS = ("パーセント", "メートル", "キロ", "センチ", "ミリ", "トン", "ドル", "ユーロ", "ポイント", "カ月", "ヶ月", "か月",
             "%", "％", "年", "月", "日", "時間", "分", "秒", "歳", "才", "円", "人", "本", "個", "件", "回", "倍", "隻", "機",
             "台", "両", "名", "社", "国", "階", "位", "点", "割", "枚", "冊", "匹", "頭", "羽", "杯", "週", "度", "号", "条",
             "番目", "つ", "万", "億", "兆", "千", "百", "km", "kg", "m", "g")
# 変換すると意味が変わる・不自然になる言葉（そのまま漢字で残す）
_KEEP = ("一番", "一度", "一緒", "一方", "一部", "一般", "一時", "一体", "一気", "一斉", "一応", "一切", "一層", "一旦",
         "一生", "一定", "一致", "一流", "一種", "一面", "一見", "一瞬", "一言", "一同", "一家", "一行", "一員", "一環",
         "一目", "一人", "一つ", "一日中", "一年中", "唯一", "統一", "同一", "万一", "十分", "十字", "一石二鳥", "二人三脚",
         "三日坊主", "七五三", "八百屋", "八百長", "千差万別", "百聞", "一石", "四季", "四方", "八方", "二度と", "一向",
         "五月雨", "一長一短", "十人十色", "九死", "千載", "万全", "万能", "万歳", "億劫", "百貨", "千羽", "四六時中",
         "第一次世界大戦", "第二次世界大戦", "第一人者", "第一線", "第一印象")


def _parse_small(s: str) -> int:
    """「三千五百二十」や「二〇二四」のような、万未満の漢数字を数にする。"""
    if s and all(c in _KDIGIT for c in s):           # 位取りのない並び（二〇二四）
        return int("".join(str(_KDIGIT[c]) for c in s))
    total, cur = 0, 0
    for c in s:
        if c in _KDIGIT:
            cur = _KDIGIT[c]
        elif c in _KSMALL:
            total += (cur or 1) * _KSMALL[c]
            cur = 0
    return total + cur


def _kanji_to_arabic(s: str) -> str:
    """「一億二千万」→「1億2000万」、「六十五」→「65」。万・億・兆は単位として残す。"""
    out, buf = "", ""
    for c in s:
        if c in _KBIG:
            out += (str(_parse_small(buf)) if buf else "1") + c
            buf = ""
        else:
            buf += c
    if buf:
        out += str(_parse_small(buf))
    return out


def _overlaps_keep_word(text: str, s: int, e: int) -> bool:
    """text[s:e] が「一番」「十分」などの変換しない言葉と重なっているか。"""
    for k in _KEEP:
        start = text.find(k, max(0, s - len(k)))
        while start != -1 and start < e:
            if start + len(k) > s:
                return True
            start = text.find(k, start + 1)
    return False


_NUM_RE = re.compile(rf"[{_KNUM_CHARS}]+(?:点[〇零一二三四五六七八九]+)?")


def display_numbers(text: str) -> str:
    """字幕の表示用に、数量を表す漢数字を算用数字にする（例: 一点五→1.5、六十五本→65本、二〇二四年→2024年）。
    「一番」「一緒」「十分」などの言葉は変換しない。"""
    out, pos = [], 0
    for m in _NUM_RE.finditer(text):
        s, e = m.start(), m.end()
        token = m.group()
        before, after = text[max(0, s - 4):s], text[e:e + 5]
        if _overlaps_keep_word(text, s, e) or before.endswith(("何", "数", "幾")):
            continue
        int_part, _, dec_part = token.partition("点")
        numeric_like = len(int_part) >= 2 or dec_part or after.startswith(_COUNTERS) or before.endswith("第")
        if not numeric_like or (len(int_part) == 1 and int_part in _KBIG + "千百十"):
            continue
        if int_part and int_part[0] in _KBIG:  # 「万が一」などの先頭が単位の語は対象外
            continue
        try:
            conv = _kanji_to_arabic(int_part)
            if dec_part:
                conv += "." + "".join(str(_KDIGIT[c]) for c in dec_part)
        except Exception:
            continue
        out.append(text[pos:s] + conv)
        pos = e
    out.append(text[pos:])
    return "".join(out)


# ---------- 字幕の「エフビーアイ」→「FBI」（AI がカタカナで書いてしまった略語を、表示だけ英字に戻す） ----------

_LETTER_KANA = [  # 長いものから順に照合する
    ("ダブリュー", "W"), ("エックス", "X"), ("エイチ", "H"), ("エッチ", "H"), ("ジェイ", "J"), ("ジェー", "J"),
    ("ディー", "D"), ("ティー", "T"), ("キュー", "Q"), ("アール", "R"), ("ゼット", "Z"), ("ヴィー", "V"),
    ("エー", "A"), ("エイ", "A"), ("ビー", "B"), ("シー", "C"), ("イー", "E"), ("エフ", "F"), ("ジー", "G"),
    ("アイ", "I"), ("ケー", "K"), ("ケイ", "K"), ("エル", "L"), ("エム", "M"), ("エヌ", "N"), ("オー", "O"),
    ("ピー", "P"), ("エス", "S"), ("ユー", "U"), ("ブイ", "V"), ("ワイ", "Y"),
]
_KATA_RUN = re.compile(r"[ァ-ヴー]+")
_NOT_ACRONYM = {"オーケー", "アイアイ", "エスエス", "ユーユー"}


def _kana_to_letters(run: str) -> str | None:
    """カタカナの並びが、アルファベットの読み（エフ・ビー・アイ…）だけでできていれば英字にする。"""
    out, i = "", 0
    while i < len(run):
        for kana, letter in _LETTER_KANA:
            if run.startswith(kana, i):
                out += letter
                i += len(kana)
                break
        else:
            return None
    return out if len(out) >= 2 else None


def display_alphabet(text: str) -> str:
    def repl(m):
        run = m.group()
        if run in _NOT_ACRONYM:
            return run
        return _kana_to_letters(run) or run
    return _KATA_RUN.sub(repl, text)


def display_text(text: str) -> str:
    """字幕の表示用の整形（漢数字→算用数字、カタカナの略語→英字）。読み上げには影響しない。"""
    return display_alphabet(display_numbers(text))


def render_subtitle(text: str, max_width: int = 1640, center_x: int = W // 2) -> Image.Image:
    """縁取り付きの字幕を RGBA 画像として描画する（ImageMagick 不要）。"""
    lines = wrap_text(display_text(text), SUB_FONT, max_width)[:3]
    line_h = int(SUB_FONT.size * 1.35)
    img = Image.new("RGBA", (W, line_h * len(lines) + 40), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    for i, line in enumerate(lines):
        x = center_x - SUB_FONT.getlength(line) / 2
        y = 20 + i * line_h
        d.text((x + 4, y + 5), line, font=SUB_FONT, fill=(0, 0, 0, 140))  # 影
        d.text((x, y), line, font=SUB_FONT, fill=(255, 255, 255, 255),
               stroke_width=7, stroke_fill=(20, 20, 20, 255))
    return img


def render_label(text: str) -> Image.Image:
    """左上の章ラベル。"""
    pad = 22
    tw = int(LABEL_FONT.getlength(text))
    img = Image.new("RGBA", (tw + pad * 2, LABEL_FONT.size + pad * 2 - 4), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((0, 0, img.width - 1, img.height - 1), radius=16, fill=(15, 15, 25, 170))
    d.text((pad, pad - 6), text, font=LABEL_FONT, fill=(255, 255, 255, 255))
    return img


def split_sentences(text: str) -> list[str]:
    parts = [p for p in re.split(r"(?<=[。！？!?])", text) if p.strip()]
    merged = []
    for p in parts:  # 短すぎる文は前の文とまとめる
        if merged and len(p) < 8:
            merged[-1] += p
        else:
            merged.append(p)
    return merged or [text]


def subtitle_chunks(text: str, font, max_width: int, max_lines: int = 2) -> list[str]:
    """字幕1枚が max_lines 行に収まるよう、文を読点などの切れ目で分割する（文字が切れて消えないように）。"""
    def fits(t: str) -> bool:
        return len(wrap_text(t, font, max_width)) <= max_lines
    out = []
    for sent in split_sentences(text):
        if fits(sent):
            out.append(sent)
            continue
        clauses = [c for c in re.split(r"(?<=[、，,：:；;])", sent) if c]
        buf = ""
        for c in clauses:
            if buf and not fits(buf + c):
                out.append(buf)
                buf = ""
            buf += c
            while not fits(buf):  # 読点がなく1つの節が長すぎるときは、文節の切れ目で分ける
                head = ""
                for ph in phrases(buf):
                    if head and not fits(head + ph):
                        break
                    head += ph
                if not head or head == buf:  # 念のため（1文節が2行に収まらない場合）
                    head = "".join(wrap_text(buf, font, max_width)[:max_lines])
                out.append(head)
                buf = buf[len(head):]
        if buf:
            out.append(buf)
    # 極端に短い断片（「。」だけなど）は前の字幕にまとめる
    merged = []
    for c in out:
        if merged and len(c.strip()) <= 2 and fits(merged[-1] + c):
            merged[-1] += c
        else:
            merged.append(c)
    return merged or [text]


def subtitle_timing(timeline: list[dict], font, max_width: int, max_lines: int, gap: float) -> list:
    """各シーンの字幕を分割し、文字数に比例して表示時間を割り当てる。"""
    subs = []
    for sc in timeline:
        if sc.get("sub_parts"):
            # 字幕ごとに音声を作っているので、音声の区切りどおりに切り替える（ずれない）。
            # 次の字幕までは前の字幕を出したままにし、最後の字幕はシーンの終わりまで表示する
            sp = sc["sub_parts"]
            for k, (a, b, x) in enumerate(sp):
                end = sp[k + 1][0] if k + 1 < len(sp) else sc["duration"]
                subs.append((sc["start"] + a, sc["start"] + end, x))
            continue
        parts = subtitle_chunks(sc["narration"], font, max_width, max_lines)
        total_chars = sum(len(x) for x in parts) or 1
        cur = sc["start"]
        for k, x in enumerate(parts):
            d = sc["voice_duration"] * len(x) / total_chars
            subs.append((cur, cur + d + (gap if k == len(parts) - 1 else 0), x))
            cur += d
    return subs


def smoothstep(x: float) -> float:
    x = min(max(x, 0.0), 1.0)
    return x * x * (3 - 2 * x)


class Character:
    """解説キャラクター。表情ごとの透過PNGを読み込んで保持する（白フチは CHAR_OUTLINE=true のときだけ）。"""

    def __init__(self, height: int):
        self.sprites: dict[str, Image.Image] = {}
        if CHARACTER_DIR.exists():
            for e in EXPRESSIONS:
                p = CHARACTER_DIR / f"{e}.png"
                if p.exists():
                    self.sprites[e] = self._prepare(Image.open(p).convert("RGBA"), height)
        # 口パク用（「通常」の顔で、口の形だけが違う6枚）
        self.talk: dict[str, Image.Image] = {}
        talk_dir = CHARACTER_DIR / "talk"
        if talk_dir.exists() and all((talk_dir / f"{m}.png").exists() for m in MOUTHS):
            for m in MOUTHS:
                self.talk[m] = self._prepare(Image.open(talk_dir / f"{m}.png").convert("RGBA"),
                                             round(height * TALK_SCALE))
        if self.sprites and "normal" not in self.sprites:
            self.sprites["normal"] = next(iter(self.sprites.values()))
        if self.talk and "normal" not in self.sprites:
            self.sprites["normal"] = self.talk["n"]
        log.info(f"解説キャラクター: {'あり（' + '・'.join(self.sprites) + '）' if self.sprites else 'なし'}"
                 f"{' / 口パクあり' if self.talk else ''}")

    @property
    def enabled(self) -> bool:
        return bool(self.sprites)

    @property
    def lipsync(self) -> bool:
        return bool(self.talk)

    @property
    def width(self) -> int:
        return max([s.width for s in self.sprites.values()] + [s.width for s in self.talk.values()] + [0])

    def _prepare(self, img: Image.Image, height: int) -> Image.Image:
        img = img.crop(img.getbbox())
        src_h = img.height
        img = img.resize((round(img.width * height / img.height), height), Image.LANCZOS)
        # 輪郭の半透明の部分に残った背景の白い縁を1画素削り、輪郭をくっきりさせる
        a_raw = img.getchannel("A")
        a_trim = a_raw.filter(ImageFilter.MinFilter(3)).filter(ImageFilter.GaussianBlur(0.6))
        a_trim = ImageChops.multiply(a_raw, a_trim.point(lambda v: min(255, int(v * 1.15))))
        rgb = img.convert("RGB")
        # 元の素材より大きく引き伸ばしたときや縮めたときのぼやけを、軽いシャープで補う
        rgb = rgb.filter(ImageFilter.UnsharpMask(radius=1.4, percent=80 if height > src_h else 50, threshold=2))
        img = rgb.convert("RGBA")
        img.putalpha(a_trim)
        a0 = np.asarray(img.getchannel("A"))
        # 素材の上・左右が画像の端でまっすぐ切れているか（髪の毛が見切れている素材など）
        # 髪の先が端に少し触れているだけなら「切れている」とはみなさない（不透明な部分が辺の15%以上で判定）
        cut_top = (a0[0] > 128).mean() > 0.15
        cut_left = (a0[:, 0] > 128).mean() > 0.15
        cut_right = (a0[:, -1] > 128).mean() > 0.15

        pad = 12
        canvas = Image.new("RGBA", (img.width + pad * 2, img.height + pad), (0, 0, 0, 0))
        canvas.paste(img, (pad, pad), img)
        if not CHAR_OUTLINE:
            out = canvas
        else:
            out = self._white_outline(canvas)
        return self._fade_cut_edges(out, pad, height, cut_top, cut_left, cut_right)

    @staticmethod
    def _white_outline(canvas: Image.Image) -> Image.Image:
        # 背景から浮かせるための白フチ（CHAR_OUTLINE=true のときだけ）
        a = canvas.getchannel("A").point(lambda v: 255 if v > 90 else 0)
        # 太らせてからぼかし→しきい値で角を丸め、髪の毛先でフチがギザギザになるのを防ぐ
        a = a.filter(ImageFilter.MaxFilter(15)).filter(ImageFilter.GaussianBlur(8))
        a = a.point(lambda v: 255 if v > 100 else 0).filter(ImageFilter.GaussianBlur(1.5))
        a = Image.fromarray((np.asarray(a).astype(np.float32) * 0.95).astype(np.uint8))
        out = Image.new("RGBA", canvas.size, (255, 255, 255, 0))
        out.putalpha(a)
        out.alpha_composite(canvas)
        return out

    @staticmethod
    def _fade_cut_edges(out: Image.Image, pad: int, height: int, cut_top: bool, cut_left: bool,
                        cut_right: bool) -> Image.Image:
        # 切れている辺は、なめらかに消して「まっすぐな切れ目」を目立たなくする
        alpha = np.asarray(out.getchannel("A")).astype(np.float32)
        n = max(12, height // 9)
        ramp = np.linspace(0, 1, n, dtype=np.float32)
        ramp = ramp * ramp * (3 - 2 * ramp)
        if cut_top:
            alpha[:pad] = 0
            alpha[pad:pad + n] *= ramp[:, None]
        if cut_left:
            alpha[:, :pad] = 0
            alpha[:, pad:pad + n] *= ramp[None, :]
        if cut_right:
            alpha[:, -pad:] = 0
            alpha[:, -pad - n:-pad] *= ramp[::-1][None, :]
        out.putalpha(Image.fromarray(alpha.astype(np.uint8)))
        return out

    def get(self, expression: str, mouth: str = "n") -> Image.Image:
        """「通常」の表情（または表情素材がない場合）は口パク用の絵を使う。"""
        if expression not in CHAR_EXPRESSIONS:  # 使わない表情（笑顔・驚き顔など）は、口パクの通常の顔にする
            expression = "normal"
        if self.talk and (expression == "normal" or expression not in self.sprites):
            return self.talk.get(mouth, self.talk["n"])
        return self.sprites.get(expression) or self.sprites["normal"]


def mouth_track(timeline: list[dict], env: np.ndarray, n_frames: int) -> list[str]:
    """フレームごとの口の形。VOICEVOX のタイミングがあればそれを、なければ声の大きさを使う。"""
    track = ["n"] * n_frames
    lead = 1  # 口の動きを1フレームだけ先行させると、音とぴったり合って見える
    for sc in timeline:
        vis = sc.get("visemes")
        if vis is None:  # gTTS など：音量から口の開きを推定
            f0 = int(sc["start"] * FPS)
            f1 = min(n_frames, int((sc["start"] + sc["voice_duration"]) * FPS))
            for f in range(f0, f1):
                v = env[f]
                track[f] = "a" if v > 0.6 else "e" if v > 0.35 else "u" if v > 0.15 else "n"
            continue
        for a, b, shape in vis:
            f0 = max(0, int(round((sc["start"] + a) * FPS)) - lead)
            f1 = min(n_frames, int(round((sc["start"] + b) * FPS)) - lead)
            for f in range(f0, max(f1, f0 + 1)):
                if f < n_frames:
                    track[f] = shape
    # ちらつき防止：1フレームしか続かない口の形は、直前の形に置き換える
    for f in range(1, n_frames - 1):
        if track[f] != track[f - 1] and track[f] != track[f + 1]:
            track[f] = track[f - 1]
    return track


def voice_envelope(narration: np.ndarray, n_frames: int) -> np.ndarray:
    """フレームごとの声の大きさ（0〜1）。キャラを話しているように揺らすのに使う。"""
    hop = SR / FPS
    env = np.zeros(n_frames, dtype=np.float32)
    for i in range(n_frames):
        seg = narration[int(i * hop):int((i + 1) * hop)]
        if len(seg):
            env[i] = float(np.sqrt(np.mean(seg ** 2)))
    ref = np.percentile(env[env > 0], 95) if (env > 0).any() else 1.0
    env = np.clip(env / max(ref, 1e-6), 0, 1)
    for i in range(1, n_frames):  # なめらかにする
        env[i] = 0.55 * env[i - 1] + 0.45 * env[i]
    return env


class ClipReader:
    """整えた動画素材を、1コマずつ順番に読み出す（ffmpeg で展開）。"""

    def __init__(self, path: str, size: tuple[int, int] = (W, H)):
        self.path, self.size = path, size
        self.proc, self.pos, self.last = None, -1, None

    def _open(self):
        self.proc = subprocess.Popen(["ffmpeg", "-v", "error", "-i", self.path, "-f", "rawvideo",
                                      "-pix_fmt", "rgb24", "pipe:1"], stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL)
        self.pos = -1

    def frame(self, n: int) -> Image.Image | None:
        if self.proc is None or n < self.pos:
            self.close()
            self._open()
        nbytes = self.size[0] * self.size[1] * 3
        while self.pos < n:
            buf = self.proc.stdout.read(nbytes)
            if len(buf) < nbytes:  # 最後まで来たら、最後のコマのまま止める
                break
            self.last, self.pos = buf, self.pos + 1
        return Image.frombytes("RGB", self.size, self.last) if self.last else None

    def close(self):
        if self.proc:
            try:
                self.proc.stdout.close()
                self.proc.kill()
                self.proc.wait(timeout=5)
            except Exception:
                pass
            self.proc = None


class Renderer:
    def __init__(self, timeline: list[dict], narration: np.ndarray | None = None):
        global SUB_FONT, LABEL_FONT
        SUB_FONT, LABEL_FONT = load_font(SUB_FONT_SIZE), load_font(34)
        self.tl = timeline
        self.total = timeline[-1]["start"] + timeline[-1]["duration"]
        self.n_frames = int(self.total * FPS) + 1
        self._img_cache: dict[int, Image.Image] = {}
        self._labels: dict[int, Image.Image] = {}
        self._clips: dict[int, ClipReader] = {}

        self.char = Character(CHARACTER_HEIGHT)
        self.env = voice_envelope(narration, self.n_frames) if (self.char.enabled and narration is not None) \
            else np.zeros(self.n_frames, dtype=np.float32)
        self.mouth = mouth_track(timeline, self.env, self.n_frames) if self.char.lipsync else None
        # キャラがいる場合、字幕はキャラと重ならない左側の領域に置く
        if self.char.enabled:
            right = W - self.char.width - 30
            self.sub_width, self.sub_center = right - 80, right // 2 + 10
        else:
            self.sub_width, self.sub_center = 1640, W // 2

        # 字幕: 2行に収まる長さに分けて、文字数に比例して表示時間を割り当てる
        self.subs = subtitle_timing(timeline, SUB_FONT, self.sub_width, 2, SCENE_GAP)
        self._sub_cache: dict[int, Image.Image] = {}

    def _image(self, idx: int) -> Image.Image:
        if idx not in self._img_cache:
            if len(self._img_cache) > 4:
                self._img_cache.pop(min(self._img_cache))
            self._img_cache[idx] = Image.open(self.tl[idx]["image"]).convert("RGB")
        return self._img_cache[idx]

    def _scene_frame(self, idx: int, local_t: float) -> Image.Image:
        """Ken Burns: 中心基準のズーム・パンを浮動小数の切り抜き範囲で計算し、滑らかに動かす。"""
        sc = self.tl[idx]
        if sc.get("video"):  # 動画素材はそのまま流す
            if idx not in self._clips:
                for k in [k for k in self._clips if k < idx - 1]:
                    self._clips.pop(k).close()
                self._clips[idx] = ClipReader(sc["video"])
            fr = self._clips[idx].frame(int(max(local_t, 0) * FPS))
            if fr is not None:
                return fr
        img = self._image(idx)
        sw, sh = img.size
        p = smoothstep(local_t / (sc["duration"] + FADE))
        motion = sc["camera"]
        if motion == "zoom_in":
            f = 0.98 - 0.13 * p
        elif motion == "zoom_out":
            f = 0.85 + 0.13 * p
        else:
            f = 0.86
        cw, ch = sw * f, sh * f
        cx, cy = sw / 2, sh / 2
        span = (sw - cw) / 2 * 0.9
        if motion == "pan_left":
            cx = sw / 2 + span * (1 - 2 * p)
        elif motion == "pan_right":
            cx = sw / 2 - span * (1 - 2 * p)
        box = (cx - cw / 2, cy - ch / 2, cx + cw / 2, cy + ch / 2)
        return img.resize((W, H), Image.BILINEAR, box=box)

    def _scene_at(self, t: float) -> int:
        lo, hi = 0, len(self.tl) - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if self.tl[mid]["start"] <= t:
                lo = mid
            else:
                hi = mid - 1
        return lo

    def _subtitle_at(self, t: float):
        for i, (s, e, text) in enumerate(self.subs):
            if s <= t < e:
                if i not in self._sub_cache:
                    self._sub_cache = {i: render_subtitle(text, self.sub_width, self.sub_center)}
                return self._sub_cache[i]
        return None

    def _draw_character(self, frame: Image.Image, idx: int, t: float, fi: int) -> None:
        sc = self.tl[idx]
        fi = min(fi, self.n_frames - 1)
        mouth = self.mouth[fi] if self.mouth else "n"
        sprite = self.char.get(sc.get("expression", "normal"), mouth)
        local = t - sc["start"]
        bob = 4 if self.char.lipsync else 10                         # 口パクがあるときは揺れを控えめに
        y_off = -bob * float(self.env[fi])                           # 声に合わせて上下に揺れる
        y_off += 3 * np.sin(2 * np.pi * t / 3.2)                     # 呼吸
        prev = self.tl[idx - 1].get("expression") if idx > 0 else None
        if prev != sc.get("expression") and local < 0.3:            # 表情が変わったら小さく跳ねる
            y_off -= 16 * np.sin(np.pi * local / 0.3)
        center_x = W - 30 - self.char.width / 2                      # 素材の幅が違っても顔の位置を揃える
        x = int(round(center_x - sprite.width / 2))
        y = H - sprite.height + 14 + int(round(y_off))
        frame.paste(sprite, (x, y), sprite)

    def frame(self, t: float, fi: int = 0) -> Image.Image:
        idx = self._scene_at(t)
        sc = self.tl[idx]
        local = t - sc["start"]
        frame = self._scene_frame(idx, local)
        end = sc["start"] + sc["duration"]
        if idx + 1 < len(self.tl) and t > end - FADE:  # 次のシーンへクロスフェード
            alpha = smoothstep((t - (end - FADE)) / FADE)
            frame = Image.blend(frame, self._scene_frame(idx + 1, 0.0), alpha)

        # 左上に章ラベル
        ci = sc["chapter"]
        if ci not in self._labels:
            self._labels[ci] = render_label(f"第{ci + 1}章　{sc['chapter_title']}")
        label = self._labels[ci]
        frame.paste(label, (48, 44), label)

        if self.char.enabled:
            self._draw_character(frame, idx, t, fi)

        sub = self._subtitle_at(t)
        if sub is not None:
            frame.paste(sub, (0, H - sub.height - 50), sub)
        return frame


def read_wav(path: Path) -> np.ndarray:
    with wave.open(str(path)) as wf:
        return np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0


def encode_video(frame_fn, n_frames: int, size: tuple[int, int], total: float,
                 narration_path: Path, out: Path, label: str = "映像") -> Path:
    """フレームを ffmpeg に流し込み、ナレーション（＋BGM）と合わせて MP4 にする。"""
    w, h = size
    cmd = ["ffmpeg", "-y", "-v", "error",
           "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w}x{h}", "-r", str(FPS), "-i", "pipe:0",
           "-i", str(narration_path)]
    if BGM_PATH.exists():
        fade_st = max(total - 4, 0)
        cmd += ["-stream_loop", "-1", "-i", str(BGM_PATH),
                "-filter_complex",
                f"[2:a]volume={BGM_VOLUME},afade=t=in:d=2,afade=t=out:st={fade_st:.2f}:d=4[bgm];"
                f"[1:a][bgm]amix=inputs=2:duration=first:normalize=0,loudnorm=I=-14:TP=-1.5:LRA=11[a]",
                "-map", "0:v", "-map", "[a]"]
    else:
        cmd += ["-filter_complex", "[1:a]loudnorm=I=-14:TP=-1.5:LRA=11[a]", "-map", "0:v", "-map", "[a]"]
    cmd += ["-c:v", "libx264", "-preset", "medium", "-crf", "20", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-shortest", "-movflags", "+faststart", str(out)]

    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    started = time.time()
    try:
        for i in range(n_frames):
            proc.stdin.write(frame_fn(i / FPS, i).tobytes())
            if i % (FPS * 30) == 0:
                el = time.time() - started
                log.info(f"{label}のレンダリング {i / FPS / 60:.1f}/{total / 60:.1f}分（経過 {el / 60:.1f}分）")
    finally:
        proc.stdin.close()
        proc.wait()
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg のエンコードに失敗しました（{label}）。")
    log.info(f"{label}のレンダリング完了（{(time.time() - started) / 60:.1f}分）")
    return out


def render_video(timeline: list[dict], narration_path: Path) -> Path:
    log.info("映像のレンダリングを開始します…")
    if BGM_PATH.exists():
        log.info(f"BGM を使用: {BGM_PATH}")
    r = Renderer(timeline, read_wav(narration_path))
    return encode_video(r.frame, r.n_frames, (W, H), r.total, narration_path, WORK / "final.mp4", "本編")


# ============================== 5. サムネイル・メタデータ ==============================

def split_thumb_text(text: str) -> list[str]:
    """サムネの文言を2行に分ける。改行があればそれに従い、なければ助詞などの切れ目で中央付近を選ぶ。"""
    text = text.strip().replace("\\n", "\n")
    if "\n" in text:
        return [l.strip() for l in text.split("\n") if l.strip()][:2]
    if len(text) <= 7:
        return [text]
    mid = len(text) / 2
    cands = [i + 1 for i, ch in enumerate(text[:-1])
             if ch in "のもはがをにでとへや、！？!?" or (ch in "ーっ" and i + 1 < len(text))]
    # カタカナ語の途中で切らない
    kata = lambda c: "゠" <= c <= "ヿ"
    cands = [i for i in cands if not (kata(text[i - 1]) and kata(text[i]))]
    cut = min(cands, key=lambda i: abs(i - mid)) if cands else int(mid)
    if abs(cut - mid) > len(text) * 0.35:
        cut = int(mid)
    return [text[:cut], text[cut:]]


def _fit_font(line: str, max_w: int, max_size: int, min_size: int = 70):
    size = max_size
    font = load_font(size)
    while font.getlength(line) > max_w and size > min_size:
        size -= 6
        font = load_font(size)
    return font


def make_thumbnail(script: Script, timeline: list[dict], seed: int) -> Path:
    """主題が伝わる絵＋大きな2行の文字＋驚き顔のキャラ、のYouTubeらしいサムネを作る。"""
    TW, TH = 1280, 720
    path = WORK / "thumbnail.jpg"
    src = IMG_DIR / "thumbnail_src.jpg"
    if get_scene_image(script.thumbnail_prompt, timeline[0]["search_keyword"], src, seed) is None:
        src = Path(timeline[0]["image"])  # 見つからなければ1シーン目の写真
    img = Image.open(src).convert("RGB")
    # 中央から 16:9 に切り抜いて、明るく・鮮やかに
    img = img.resize((TW, TH), Image.LANCZOS)
    img = ImageEnhance.Contrast(img).enhance(1.2)
    img = ImageEnhance.Color(img).enhance(1.3)
    img = ImageEnhance.Brightness(img).enhance(1.05)

    # 文字の後ろ（左下）だけを暗くして、絵の主題は明るいまま残す
    shade = Image.new("L", (TW, TH), 0)
    ImageDraw.Draw(shade).rectangle((0, 400, 900, TH), fill=175)
    shade = shade.filter(ImageFilter.GaussianBlur(70))
    img.paste((0, 0, 0), (0, 0), shade)
    img = img.convert("RGBA")

    # 驚き顔のキャラを右下に大きく
    text_right = TW - 40
    char = Character(600)
    if char.enabled:
        sprite = char.get("surprised")
        x = TW - sprite.width + 70
        img.alpha_composite(sprite, (x, TH - sprite.height + 14))
        text_right = max(760, x + 90)

    # 2行の大きな文字（1行目=白、2行目=黄色）。行ごとに入る最大サイズにする
    lines = split_thumb_text(script.thumbnail_text)
    max_w = text_right - 45
    styles = [((255, 255, 255), (0, 0, 0)), ((255, 221, 0), (0, 0, 0))]
    fonts = [_fit_font(l, max_w, 175 if len(lines) > 1 else 190) for l in lines]
    if len(fonts) == 2:  # 2行の大きさが極端に違わないようにそろえる
        small = min(f.size for f in fonts)
        fonts = [load_font(min(f.size, int(small * 1.25))) for f in fonts]
    total_h = sum(int(f.size * 1.12) for f in fonts)
    y = TH - 38 - total_h
    layer = Image.new("RGBA", (TW, TH), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    for i, (line, font) in enumerate(zip(lines, fonts)):
        fill, stroke = styles[min(i, 1)] if len(lines) > 1 else styles[1]
        sw = max(8, font.size // 11)
        d.text((40 + 7, y + 9), line, font=font, fill=(0, 0, 0, 160), stroke_width=sw, stroke_fill=(0, 0, 0, 160))  # 影
        d.text((40, y), line, font=font, fill=fill, stroke_width=sw, stroke_fill=stroke)
        y += int(font.size * 1.12)
    img.alpha_composite(layer)
    img.convert("RGB").save(path, "JPEG", quality=92)
    return path


def fmt_ts(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}" if sec >= 3600 else f"{sec // 60}:{sec % 60:02d}"


def make_credits(tts: TTS) -> list[str]:
    credits = []
    if tts.credit:
        credits.append(f"音声: {tts.credit}")
    credits.append("※この動画は、台本の作成と音声に AI を使って制作しています。内容は公開情報をもとにしていますが、"
                   "最新の情報や詳しいことは公式の発表をご確認ください。")
    names = [n for n, k in (("Wikimedia Commons", "Wikimedia"), ("Pixabay", "Pixabay"), ("Pexels", "Pexels"))
             if k in USED_SOURCES]
    if names:
        credits.append("映像・写真: " + "、".join(names))
    if "AI" in USED_SOURCES:
        credits.append("イラスト: AI生成")
    if PHOTO_CREDITS:  # Wikimedia の写真は作者とライセンスの表示が必要
        credits.append("映像・写真の出典:\n" + "\n".join(f"・{c}" for c in list(dict.fromkeys(PHOTO_CREDITS.values()))[:30]))
    if BGM_PATH.exists():
        credits.append(f"BGM: {os.getenv('BGM_CREDIT', '（BGMのクレジットを BGM_CREDIT に設定してください）')}")
    return credits


def build_metadata(script: Script, timeline: list[dict], tts: TTS) -> dict:
    # 概要欄のタイムスタンプ（0:00 から始まり3つ以上あると YouTube のチャプターになる）
    chapters, seen = [], set()
    for t in timeline:
        if t["chapter"] not in seen:
            seen.add(t["chapter"])
            chapters.append(f"{fmt_ts(0 if not chapters else t['start'])} {t['chapter_title']}")
    credits = make_credits(tts)
    description = (f"{script.description.strip()}\n\n▼目次\n" + "\n".join(chapters)
                   + "\n\n" + "\n".join(credits))
    return {
        "title": script.video_title.strip()[:100],
        "description": description[:4900],
        "tags": script.tags,
        "duration_sec": round(timeline[-1]["start"] + timeline[-1]["duration"], 1),
    }


# ============================== 6. ショート動画 ==============================
# 本編の台本から一番「へえ」となる話題を選び、縦長・1分以内のショートを作る。
# 画像は本編のものを使い回すので、画像生成の追加はない。

SHORTS_COUNT = int(os.getenv("SHORTS_COUNT", "2"))       # 0 にするとショートを作らない
# 「スワイプされずに見られた割合」を上げるため、短く・速く・最初の1秒で引き込む
SHORT_MAX_SEC = float(os.getenv("SHORT_MAX_SEC", "35"))  # ショートの最大の長さ（秒）。短いほど最後まで見られやすい
SHORT_SPEED = float(os.getenv("SHORT_SPEED", "1.15"))    # ショートの読み上げ速度（本編よりテンポよく）
HOOK_POP_SEC = 0.35                                       # 冒頭で見出しが「ポン」と出る時間
SHOT_SEC = float(os.getenv("SHORT_SHOT_SEC", "2.2"))      # この秒数ごとに絵を切り替える（短いほどテンポが速い）
SHORT_SFX = os.getenv("SHORT_SFX", "true").lower() == "true"  # 切り替え・テロップに効果音を付けるか
IMPACT_HOLD = 2.2                                         # 「ドン！」テロップを出しておく秒数
SW, SH = 1080, 1920                                       # 縦長
SHORT_GAP = 0.15                                          # ショートは間を詰めてテンポよく
PANEL_Y, PANEL_W, PANEL_H = 300, 1080, 810                # 中央の絵の位置と大きさ（4:3）
SHORT_SUB_Y = 1130                                        # 字幕の上端
IMPACT_Y = PANEL_Y + int(PANEL_H * 0.66)                  # 「ドン！」テロップの中心の高さ（絵の下寄り）
SHORT_CHAR_H = int(os.getenv("SHORT_CHAR_HEIGHT", "500"))  # 素材（約500画素）より大きく引き伸ばすとぼやけるため


class ShortScene(BaseModel):
    narration: str = Field(description="日本語のナレーション。話し言葉で1〜2文、20〜60文字。")
    source_scene: int = Field(description="このシーンの絵として使う本編シーンの番号（台本一覧の [番号]）")
    expression: str = Field(description="解説キャラの表情。normal, smile, surprised, thinking のいずれか。")
    impact: str = Field(default="", description="このシーンで画面中央にドンと大きく出す2〜8文字（数字＋単位か、強い一言）。"
                                                "出さないシーンは空文字")


def topic_hashtags(tags: list[str], n: int) -> list[str]:
    """台本のタグから、内容を表すハッシュタグを作る（#shortvideo のような中身のないタグは使わない）。"""
    out = []
    for t in tags:
        t = re.sub(r"[\s#＃・、,.\-()（）「」]", "", t or "")
        if 1 < len(t) <= 10 and t.lower() not in {"shorts", "short", "shortvideo", "shortsfeed", "雑学", "解説"}:
            out.append("#" + t)
        if len(out) >= n:
            break
    return out


class Short(BaseModel):
    title: str = Field(description="ショートのタイトル（日本語、30文字以内、ハッシュタグは付けない）")
    hook_text: str = Field(description="画面上部にずっと表示する見出し。答えを言わずに続きが気になる問いかけか数字。"
                                       "2行（改行\\nで区切る）、各行2〜9文字。単語の途中で改行しない")
    scenes: list[ShortScene]


class ShortsPlan(BaseModel):
    shorts: list[Short]


def _sim(a: str, b: str) -> float:
    """2つの文の似ている度合い（0〜1）。文字の2文字ずつの重なりで測る。"""
    ga = {a[i:i + 2] for i in range(len(a) - 1)}
    gb = {b[i:i + 2] for i in range(len(b) - 1)}
    return len(ga & gb) / max(1, len(ga | gb))


def _sentences(text: str) -> list[str]:
    return [x for x in re.split(r"(?<=[。！？!?])", text) if x.strip()]


def dedupe_short_scenes(scenes: list) -> list:
    """ショートの中で同じ文・ほぼ同じ文の繰り返しを取り除く。"""
    seen: list[str] = []
    out = []
    for sc in scenes:
        keep = []
        for sent in _sentences(sc.narration):
            core = re.sub(r"[。！？!?、\s]", "", sent)
            if len(core) < 2 or any(core == o or _sim(core, o) >= 0.6 for o in seen):
                continue
            seen.append(core)
            keep.append(sent)
        if keep:
            sc.narration = "".join(keep).strip()
            out.append(sc)
    return out


def best_source_scene(narration: str, chosen: int, long_texts: list[str]) -> int:
    """AI が選んだ本編シーンの話と合っていなければ、話の内容が一番近い本編シーンに直す（映像のずれを防ぐ）。"""
    scores = [_sim(re.sub(r"[。、！？\s]", "", narration), re.sub(r"[。、！？\s]", "", t)) for t in long_texts]
    best = max(range(len(scores)), key=lambda i: scores[i])
    cur = scores[chosen - 1] if 1 <= chosen <= len(scores) else 0.0
    return best + 1 if scores[best] > cur + 0.08 else chosen


def plan_shorts(script: Script) -> list[Short]:
    numbered, no = [], 0
    long_texts = [sc.narration for ch in script.chapters for sc in ch.scenes]
    for ch in script.chapters:
        numbered.append(f"\n## {ch.title}")
        for sc in ch.scenes:
            no += 1
            numbered.append(f"[{no}] {sc.narration}")
    chars_min, chars_max = int(SHORT_MAX_SEC * 4.2), int(SHORT_MAX_SEC * 5.0)
    prompt = f"""あなたは YouTube ショート動画の構成作家です。次の本編動画の台本から、ショート動画（縦長・1分以内）を{SHORTS_COUNT}本作ってください。

# 本編のタイトル
{script.video_title}

# 本編の台本（[番号] はシーン番号）
{chr(10).join(numbered)}

# ショートの要件
- 1本のショートは、本編の中で最も意外で「へえ」となる話題1つに絞る。ショート同士で話題を重ねない。
- 視聴者の半分が最初の1〜2秒でスワイプしている。1シーン目がすべてを決める。
  - 1シーン目は25文字以内の1文。具体的な数字か、常識をくつがえす事実か、答えを知りたくなる問いかけ。
  - 「みなさん」「今日は」「〜を知っていますか」などの前置き・あいさつは禁止。いきなり核心から入る。
  - 答え（オチ）は1シーン目では言わず、最後の方まで引っぱる。
- ナレーション合計は{chars_min}〜{chars_max}文字（約{SHORT_MAX_SEC:.0f}秒）。1シーンは1〜2文、15〜45文字。4〜7シーン。
- 説明はテンポよく。1シーンに1つの情報だけ。「〜なんです」「実は」で話をつなぐ。
- 事実は本編の台本に書かれていることだけを使う。
- 最後のシーンは「続きは本編で」などの締めのあいさつをしない（終わりの合図になってスワイプされる）。
  オチを言ったら短い一言で終える。本編への案内は説明欄に自動で入るので、ナレーションには入れない。
- 同じ文・同じ言い回しを2回使わない。1シーン目の文を最後にもう一度言うのも禁止。どのシーンも新しい情報を言う。
- 記号・絵文字・括弧書きは使わない（音声合成で読み上げるため）。
- FBI・NATO・AI などの英字の略語は、カタカナにせず英字のまま書く。
- 数字は算用数字で書く（例: 1.5倍、65本、2024年）。
- source_scene には、そのシーンのナレーションと同じ内容を話している本編シーンの番号を入れる（映像はその本編シーンのものを使う）。
  話の内容が違うシーンの番号は入れない。
- expression は、意外な事実→surprised、問いかけ→thinking、締め→smile、それ以外→normal。1シーン目は surprised。
- impact は、そのシーンで画面にドンと大きく出す2〜8文字。数字が出るシーンは数字＋単位（例: 100隻、3兆円、2倍）、
  ないシーンは強い一言（例: 実は逆、まさかの理由）。1シーン目は必ず入れる。全体の半分くらいのシーンに入れ、残りは空文字。
- hook_text は、画面上部に大きく出す見出し。タイトルより短く、答えは書かずに「なぜ？」「何？」と思わせる。
- title も答えを書かずに、続きが気になる言い方にする。"""
    plan = llm_json(prompt, ShortsPlan, "ショートの構成", temperature=0.7)
    shorts = []
    for sh in plan.shorts[:SHORTS_COUNT]:
        scenes = []
        for sc in sh.scenes:
            sc.narration = re.sub(r"[\"“”「」『』（）()【】\[\]*#＊＃~〜]", "", sc.narration).strip()
            if len(sc.narration) < 2:
                continue
            sc.source_scene = best_source_scene(sc.narration, min(max(sc.source_scene, 1), no), long_texts)
            if sc.expression not in EXPRESSIONS:
                sc.expression = "normal"
            sc.impact = re.sub(r"[\"“”「」『』（）()【】\[\]*#＊＃~〜\s]", "", sc.impact or "")[:10]
            scenes.append(sc)
        scenes = dedupe_short_scenes(scenes)
        if scenes:
            scenes[0].expression = "surprised"  # 1シーン目は表情でも引きつける
            sh.scenes = scenes
            shorts.append(sh)
    return shorts


def build_short_timeline(short: Short, tts: TTS, long_tl: list[dict], idx: int) -> tuple[list[dict], Path]:
    tl, pieces, t = [], [], 0.0
    gap = np.zeros(int(SR * SHORT_GAP), dtype=np.float32)
    font = load_font(SHORT_SUB_FONT_SIZE)
    used_time: dict[str, float] = {}   # 素材ごとに、すでに使った秒数（同じ部分を2回見せない）
    for k, sc in enumerate(short.scenes):
        audio, visemes, sub_parts = synth_with_subtitles(tts, sc.narration, font, SW - 90, 3)
        voice = len(audio) / SR
        dur = voice + SHORT_GAP
        if t + dur > SHORT_MAX_SEC and tl:
            log.warning(f"ショート{idx}: {SHORT_MAX_SEC:.0f}秒を超えるため、残りのシーンを省きます。")
            break
        pieces += [audio, gap]
        # 映像は、ナレーションと同じ話をしている本編シーンのものだけを使う。
        # 1シーンを SHOT_SEC ごとのカットに分け、同じ素材の続きの部分を寄り・引きを変えて見せる（テンポを出す）。
        # その素材を使い切ったときだけ、同じ章（同じ話題）の近いシーンの素材を使う。
        src = sc.source_scene - 1
        chapter = long_tl[src].get("chapter")
        pool = sorted((i for i in range(len(long_tl)) if long_tl[i].get("chapter") == chapter),
                      key=lambda i: (abs(i - src), i < src))  # 同じシーン → すぐ後 → すぐ前 → 同じ章の近い順
        n = max(1, int(np.ceil(dur / SHOT_SEC - 0.15)))  # 2.5秒を超えたら切り替える
        cut = dur / n
        shots = []
        for j in range(n):
            pick = None
            in_scene = {sh_["image"] for sh_ in shots}
            # カットを切り替えるなら別の素材にする（同じ素材の続きでカットを割ると、同じ映像が繰り返して見える）
            for i in pool:
                c = long_tl[i]
                length = c["duration"] + FADE if c.get("video") else 1e9  # 写真は何秒でも見せられる
                if c["image"] not in in_scene and used_time.get(c["image"], 0.0) + cut <= length + 0.2:
                    pick = c
                    break
            if pick is None and shots:  # 別の素材がない：カットを割らず、前のカットをそのまま長く見せる
                shots[-1]["duration"] += cut
                used_time[shots[-1]["image"]] = used_time.get(shots[-1]["image"], 0.0) + cut
                continue
            if pick is None:  # 章の素材を使い切った：同じシーンの素材の続き（最後のコマで止まる。最初からは流さない）
                pick = long_tl[src]
            start = used_time.get(pick["image"], 0.0)
            used_time[pick["image"]] = start + cut
            shots.append({"offset": j * cut, "duration": cut, "image": pick["image"], "video": pick.get("video"),
                          "clip_start": start, "camera": ("zoom_in", "zoom_out")[(k + j) % 2]})
        tl.append({"index": k, "start": t, "duration": dur, "voice_duration": voice,
                   "narration": sc.narration, "expression": sc.expression, "visemes": visemes,
                   "sub_parts": sub_parts, "camera": shots[0]["camera"], "image": shots[0]["image"],
                   "shots": shots, "impact": display_text(sc.impact) if sc.impact else "",
                   "impact_at": t + (0.0 if k == 0 else 0.12)})
        t += dur
    narration = np.concatenate(pieces)
    if SHORT_SFX:
        narration = add_short_sfx(narration, tl)
    path = WORK / f"short_{idx}_narration.wav"
    write_wav(path, narration)
    return tl, path


def _sfx_whoosh(sec: float = 0.32) -> np.ndarray:
    """カットの切り替えの「シュッ」：中〜高音域だけ残したノイズを、ふくらませてしぼませる。"""
    n = int(SR * sec)
    spec = np.fft.rfft(np.random.default_rng(7).standard_normal(n))
    freqs = np.fft.rfftfreq(n, 1 / SR)
    spec[(freqs < 700) | (freqs > 5000)] = 0
    x = np.fft.irfft(spec, n)
    env = np.sin(np.linspace(0, np.pi, n)) ** 2
    return (x / (np.abs(x).max() + 1e-9) * env).astype(np.float32)


def _sfx_impact(sec: float = 0.55) -> np.ndarray:
    """テロップの「ドン！」：音程が下がる低い音＋短いアタック音。"""
    n = int(SR * sec)
    t = np.arange(n) / SR
    freq = 45 + 45 * np.exp(-t * 18)
    phase = 2 * np.pi * np.cumsum(freq) / SR
    body = (np.sin(phase) + 0.4 * np.sin(2 * phase)) * np.exp(-t * 7)
    click = np.random.default_rng(3).standard_normal(n) * np.exp(-t * 160) * 0.5
    x = body + click
    return (x / (np.abs(x).max() + 1e-9)).astype(np.float32)


def add_short_sfx(audio: np.ndarray, tl: list[dict]) -> np.ndarray:
    """カットの切り替えに「シュッ」、テロップに「ドン」を重ねる（声より小さめ）。"""
    out = audio.copy()
    whoosh, impact = _sfx_whoosh(), _sfx_impact()

    def put(sound: np.ndarray, at: float, vol: float):
        i = int(at * SR)
        if 0 <= i < len(out):
            seg = sound[: len(out) - i] * vol
            out[i:i + len(seg)] += seg

    for sc in tl:
        for j, shot in enumerate(sc["shots"]):
            if sc["index"] == 0 and j == 0:
                continue
            put(whoosh, sc["start"] + shot["offset"] - 0.12, 0.14 if j == 0 else 0.09)
        if sc["impact"]:
            put(impact, sc["impact_at"], 0.32)
    return np.clip(out, -1, 1)


class ShortRenderer:
    """縦長ショートの描画：上に見出し、中央に絵、その下に字幕、一番下に解説キャラ。"""

    def __init__(self, timeline: list[dict], narration: np.ndarray, hook_text: str):
        self.tl = timeline
        self.total = timeline[-1]["start"] + timeline[-1]["duration"]
        self.n_frames = int(self.total * FPS) + 1
        self.sub_font = load_font(SHORT_SUB_FONT_SIZE)
        self.char = Character(SHORT_CHAR_H)
        self.env = voice_envelope(narration, self.n_frames)
        self.mouth = mouth_track(timeline, self.env, self.n_frames) if self.char.lipsync else None
        self.hook = self._render_hook(hook_text)
        self._src: dict[str, Image.Image] = {}
        self._bg: dict[str, Image.Image] = {}
        self.subs = subtitle_timing(timeline, self.sub_font, SW - 90, 3, SHORT_GAP)
        self._sub_cache: dict[int, Image.Image] = {}
        self._impact_cache: dict[int, Image.Image] = {}
        self._clips: dict[tuple, ClipReader] = {}

    def _render_impact(self, idx: int) -> Image.Image:
        """「ドン！」テロップ：黄色の極太文字＋黒フチ＋赤い影。"""
        if idx not in self._impact_cache:
            text = self.tl[idx]["impact"]
            font = _fit_font(text, SW - 140, 220, 90)
            sw = max(10, font.size // 9)
            tw = int(font.getlength(text)) + sw * 2 + 30
            th = int(font.size * 1.35) + sw * 2 + 30
            img = Image.new("RGBA", (tw, th), (0, 0, 0, 0))
            d = ImageDraw.Draw(img)
            x, y = sw + 10, sw + 4
            d.text((x + 9, y + 11), text, font=font, fill=(200, 20, 30), stroke_width=sw, stroke_fill=(200, 20, 30))
            d.text((x, y), text, font=font, fill=(255, 232, 0), stroke_width=sw, stroke_fill=(0, 0, 0))
            self._impact_cache = {idx: img}
        return self._impact_cache[idx]

    def _impact_layer(self, idx: int, t: float):
        """出てから IMPACT_HOLD 秒だけ表示。最初の0.25秒で大きく→少し縮んで→ぴたっと止まる。"""
        sc = self.tl[idx]
        if not sc.get("impact"):
            return None, 0.0
        u = t - sc["impact_at"]
        end = min(IMPACT_HOLD, sc["start"] + sc["duration"] - sc["impact_at"] - 0.05)
        if u < 0 or u > end:
            return None, 0.0
        img = self._render_impact(idx)
        if u < 0.16:
            scale = 2.2 - 1.3 * smoothstep(u / 0.16)       # 2.2倍 → 0.9倍
        elif u < 0.26:
            scale = 0.9 + 0.1 * smoothstep((u - 0.16) / 0.1)  # 0.9倍 → 1.0倍
        else:
            scale = 1.0
        if scale != 1.0:
            img = img.resize((max(1, int(img.width * scale)), max(1, int(img.height * scale))), Image.BILINEAR)
        return img, u

    def _render_hook(self, text: str) -> Image.Image:
        lines = split_thumb_text(text)
        layer = Image.new("RGBA", (SW, PANEL_Y), (0, 0, 0, 0))
        d = ImageDraw.Draw(layer)
        max_size = 110
        while True:  # 見出しが上の帯（PANEL_Y）に収まるまで小さくする
            fonts = [_fit_font(l, SW - 80, max_size, 50) for l in lines]
            if len(fonts) == 2:
                small = min(f.size for f in fonts)
                fonts = [load_font(min(f.size, int(small * 1.2))) for f in fonts]
            total_h = sum(int(f.size * 1.15) for f in fonts)
            if total_h <= PANEL_Y - 50 or max_size <= 50:
                break
            max_size -= 6
        y = (PANEL_Y - total_h) // 2
        colors = [(255, 255, 255), (255, 221, 0)] if len(lines) > 1 else [(255, 221, 0)]
        for line, font, color in zip(lines, fonts, colors):
            sw = max(7, font.size // 11)
            x = (SW - font.getlength(line)) / 2
            d.text((x + 5, y + 7), line, font=font, fill=(0, 0, 0, 150), stroke_width=sw, stroke_fill=(0, 0, 0, 150))
            d.text((x, y), line, font=font, fill=color, stroke_width=sw, stroke_fill=(0, 0, 0))
            y += int(font.size * 1.15)
        return layer

    def _source(self, path: str) -> Image.Image:
        if path not in self._src:
            if len(self._src) > 4:
                self._src.pop(next(iter(self._src)))
                self._bg.pop(next(iter(self._bg)), None)
            img = Image.open(path).convert("RGB")
            self._src[path] = img
            # 背景：同じ絵を縦長に切り抜いて、ぼかして暗くしたもの
            w, h = img.size
            cw = int(h * SW / SH)
            bg = img.crop(((w - cw) // 2, 0, (w - cw) // 2 + cw, h)).resize((SW, SH), Image.BILINEAR)
            bg = bg.filter(ImageFilter.GaussianBlur(28))
            self._bg[path] = ImageEnhance.Brightness(bg).enhance(0.45)
        return self._src[path]

    def _scene_frame(self, idx: int, local_t: float) -> Image.Image:
        sc = self.tl[idx]
        shots = sc.get("shots") or [{"offset": 0.0, "duration": sc["duration"], "image": sc["image"],
                                     "camera": sc["camera"]}]
        shot = shots[0]
        for s_ in shots:
            if s_["offset"] <= local_t:
                shot = s_
        st = local_t - shot["offset"]
        img = self._source(shot["image"])
        frame = self._bg[shot["image"]].copy()
        if shot.get("video"):  # 動画素材：本編用の素材から4:3を切り出して流す（背景は最初のコマのぼかし）
            key = (idx, shot["offset"])
            if key not in self._clips:
                for k in [k for k in self._clips if k[0] < idx]:
                    self._clips.pop(k).close()
                self._clips[key] = ClipReader(shot["video"])
            fr = self._clips[key].frame(int((shot.get("clip_start", 0.0) + st) * FPS))
            if fr is not None:
                img = fr
        sw, sh = img.size
        p = smoothstep(st / shot["duration"])
        f = 0.96 - 0.12 * p if shot["camera"] == "zoom_in" else 0.84 + 0.12 * p
        f *= 1 - 0.08 * max(0.0, 1 - st / 0.18)  # カットの瞬間にぐっと寄る（パンチイン）
        ch = sh * f
        cw = ch * PANEL_W / PANEL_H
        cx, cy = sw / 2, sh / 2
        panel = img.resize((PANEL_W, PANEL_H), Image.BILINEAR, box=(cx - cw / 2, cy - ch / 2, cx + cw / 2, cy + ch / 2))
        frame.paste(panel, (0, PANEL_Y))
        return frame

    def _scene_at(self, t: float) -> int:
        idx = 0
        for i, sc in enumerate(self.tl):
            if sc["start"] <= t:
                idx = i
        return idx

    def _subtitle_at(self, t: float):
        for i, (s, e, text) in enumerate(self.subs):
            if s <= t < e:
                if i not in self._sub_cache:
                    lines = wrap_text(display_text(text), self.sub_font, SW - 90)[:3]
                    line_h = int(self.sub_font.size * 1.32)
                    img = Image.new("RGBA", (SW, line_h * len(lines) + 30), (0, 0, 0, 0))
                    d = ImageDraw.Draw(img)
                    for k, line in enumerate(lines):
                        x = (SW - self.sub_font.getlength(line)) / 2
                        d.text((x, 10 + k * line_h), line, font=self.sub_font, fill=(255, 255, 255),
                               stroke_width=7, stroke_fill=(20, 20, 20))
                    self._sub_cache = {i: img}
                return self._sub_cache[i]
        return None

    def frame(self, t: float, fi: int = 0) -> Image.Image:
        idx = self._scene_at(t)
        sc = self.tl[idx]
        frame = self._scene_frame(idx, t - sc["start"])  # ショートはクロスフェードせず、ぱっと切り替える
        impact, u = self._impact_layer(idx, t)
        if impact is not None and u < 0.28:  # テロップが出た瞬間、画面を揺らす
            amp = 14 * (1 - u / 0.28)
            frame = ImageChops.offset(frame, int(amp * np.sin(u * 90)), int(amp * 0.6 * np.cos(u * 70)))
        if impact is not None:
            frame.paste(impact, ((SW - impact.width) // 2, IMPACT_Y - impact.height // 2), impact)
            if u < 0.1:  # 一瞬だけ白く光らせる
                frame = Image.blend(frame, Image.new("RGB", frame.size, (255, 255, 255)), 0.45 * (1 - u / 0.1))
        if t < HOOK_POP_SEC:  # 冒頭0.35秒で見出しが大きめから「ポン」と収まる（最初のフレームから動きを出す）
            p = smoothstep(t / HOOK_POP_SEC)
            scale = 1.25 - 0.25 * p
            hw, hh = int(SW * scale), int(PANEL_Y * scale)
            hook = self.hook.resize((hw, hh), Image.BILINEAR)
            frame.paste(hook, ((SW - hw) // 2, (PANEL_Y - hh) // 2), hook)
        else:
            frame.paste(self.hook, (0, 0), self.hook)

        if self.char.enabled:
            fi = min(fi, self.n_frames - 1)
            sprite = self.char.get(sc.get("expression", "normal"), self.mouth[fi] if self.mouth else "n")
            y_off = -4 * float(self.env[fi]) + 3 * np.sin(2 * np.pi * t / 3.2)
            local = t - sc["start"]
            prev = self.tl[idx - 1].get("expression") if idx > 0 else None
            if prev != sc.get("expression") and local < 0.3:
                y_off -= 16 * np.sin(np.pi * local / 0.3)
            x = int(SW / 2 - sprite.width / 2)
            frame.paste(sprite, (x, SH - sprite.height + 14 + int(round(y_off))), sprite)

        sub = self._subtitle_at(t)
        if sub is not None:
            frame.paste(sub, (0, SHORT_SUB_Y), sub)
        # 一番上に進み具合のバー（短い動画だと分かると、最後まで見てもらいやすい）
        ImageDraw.Draw(frame).rectangle((0, 0, int(SW * min(t / self.total, 1.0)), 9), fill=(255, 221, 0))
        return frame


def make_shorts(script: Script, long_tl: list[dict], tts: TTS, credits: list[str]) -> list[dict]:
    """ショートを作って work/short_N.mp4 と work/shorts.json に保存する。失敗しても本編には影響させない。"""
    if SHORTS_COUNT <= 0:
        return []
    try:
        shorts = plan_shorts(script)
    except Exception as e:
        log.warning(f"ショートの構成を作れなかったため、ショートは作りません: {str(e)[:200]}")
        return []
    results = []
    tts.speed = SHORT_SPEED
    for i, sh in enumerate(shorts, 1):
        try:
            log.info(f"ショート{i}: {sh.title}（{len(sh.scenes)}シーン）")
            tl, wav = build_short_timeline(sh, tts, long_tl, i)
            r = ShortRenderer(tl, read_wav(wav), sh.hook_text)
            out = encode_video(r.frame, r.n_frames, (SW, SH), r.total, wav, WORK / f"short_{i}.mp4", f"ショート{i}")
            tags = topic_hashtags(script.tags, 3)
            title = (sh.title.strip() + " " + " ".join(tags))[:95].strip()
            description = (f"{sh.title.strip()}\n\n▼本編はこちら\n{{MAIN_URL}}\n\n" + "\n".join(credits)
                           + "\n\n" + " ".join(["#Shorts"] + topic_hashtags(script.tags, 6)))
            results.append({"file": out.name, "title": title, "description": description,
                            "duration_sec": round(r.total, 1)})
        except Exception as e:
            log.warning(f"ショート{i}の作成に失敗しました（本編はそのまま続行）: {str(e)[:200]}")
            log.warning(traceback.format_exc())
    tts.speed = VOICEVOX_SPEED
    (WORK / "shorts.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    return results


# ============================== メイン ==============================

def main():
    try:
        WORK.mkdir(parents=True, exist_ok=True)
        log.info("=== 動画生成パイプライン起動 ===")
        if not INPUT_PLAN and not INPUT_TITLE:
            log.warning("企画本文もタイトルも指定されていません。おまかせテーマで作成します。")

        script_path = WORK / "script.json"
        if script_path.exists():  # 再実行時に台本を作り直さない
            script = Script.model_validate_json(script_path.read_text(encoding="utf-8"))
            log.info("既存の台本を使用します。")
        else:
            script, review, _ = generate_script_checked()
            script_path.write_text(script.model_dump_json(indent=2), encoding="utf-8")
            (WORK / "review.json").write_text(review.model_dump_json(indent=2), encoding="utf-8")
            chapters = "\n".join(f"　{i + 1}. {c.title}（{len(c.scenes)}シーン）" for i, c in enumerate(script.chapters))
            issues = "\n".join(f"　・{x}" for x in review.issues[:3])
            notify_discord(f"📝 **台本ができました**「{script.video_title}」（{count_chars(script)}文字・"
                           f"約{count_chars(script) / CHARS_PER_MIN:.0f}分の見込み）\n{chapters}\n"
                           f"企画との一致 {review.relevance}/10・具体性 {review.specificity}/10"
                           + (f"\n残った指摘:\n{issues}" if issues else "")
                           + "\nこのまま音声・画像・映像の制作に進みます。")
        log.info(f"タイトル: {script.video_title}")

        tts = TTS()
        timeline, narration_path = build_timeline(script, tts)
        global TOPIC_KEYWORD
        TOPIC_KEYWORD = (script.topic_keyword or "").strip()
        seed = random.randint(1, 10_000_000)
        generate_images(timeline, seed)
        verify_footage(timeline, seed)
        render_video(timeline, narration_path)
        make_thumbnail(script, timeline, seed + 99_999)

        meta = build_metadata(script, timeline, tts)
        (WORK / "metadata.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        log.info(f"🎉 本編完成: {WORK / 'final.mp4'}（{meta['duration_sec'] / 60:.1f}分）")

        shorts = make_shorts(script, timeline, tts, make_credits(tts))
        log.info(f"ショート: {len(shorts)}本作成")
    except Exception as e:
        log.error(f"致命的なエラー: {e}")
        log.error(traceback.format_exc())
        notify_discord(f"⚠️ 動画生成に失敗しました: {str(e)[:500]}")
        sys.exit(1)


if __name__ == "__main__":
    main()
