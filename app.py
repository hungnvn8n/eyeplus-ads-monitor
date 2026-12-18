"""fb_ad_local — Local Flask dashboard cho FB Ads phễu Eye Plus.

Chạy: python app.py
Dashboard: http://localhost:5050
"""

import calendar
import json
import re
import os
import sys
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
import reports as rpt

import requests
from apscheduler.schedulers.background import BackgroundScheduler
from dotenv import load_dotenv
from flask import Flask, Response, jsonify, render_template, request, stream_with_context, make_response

from fetcher import (fetch_all_ads, fetch_daily_spend_by_tier,
                     fetch_daily_cost_per_mess, fetch_age_breakdown, fetch_gender_breakdown,
                     fetch_daily_retail_revenue, fetch_comments_for_accounts,
                     sync_comments_to_db, FB_BASE_URL)
import comments_db
import inbox_db
import ai_seo
import sang_liec
import sky
from rules import (
    DEFAULT_AUTO_PAUSE_RULES, auto_pause_decision, classify,
    evaluate, grade, matching_rule,
)
from tiktok_fetcher import (fetch_tiktok_campaigns, fetch_tiktok_ads,
                            fetch_tiktok_campaign_daily, fetch_tiktok_campaign_ads,
                            fetch_tiktok_all_daily, fetch_ad_thumbnails,
                            fetch_tiktok_audience, fetch_tiktok_content,
                            set_status as tt_set_status)

# Detect runtime: railway | frozen (desktop binary) | dev
# Railway: persistent files vào /data (mount volume) nếu có, fallback CWD
# Frozen: launcher.py đã chdir tới user data dir (~/Library/.../EyePlusAds)
# Dev: cạnh file app.py
IS_RAILWAY = bool(os.environ.get("RAILWAY_ENVIRONMENT") or os.environ.get("RUN_MODE") == "railway")

if IS_RAILWAY:
    # Volume mount tại /data nếu đã setup; nếu chưa có thì fallback CWD (ephemeral)
    _vol = Path("/data")
    ROOT = _vol if _vol.exists() and _vol.is_dir() else Path(os.getcwd())
elif getattr(sys, "frozen", False):
    ROOT = Path(os.getcwd())
else:
    ROOT = Path(__file__).resolve().parent

# Load .env: trên Railway env vars set ở dashboard nên .env không bắt buộc
load_dotenv(ROOT / ".env")
if IS_RAILWAY:
    # Cũng load .env ở source code dir nếu có (cho local Railway test)
    load_dotenv(Path(__file__).resolve().parent / ".env")

# ─── Bundled secrets (FB tokens) ──────────────────────────────────────────
# CI workflow tạo file _bundled_secrets.py với FB tokens trước khi PyInstaller.
# Module này được include qua hiddenimports. Khi user mở app không cần điền token.
# Env .env vẫn ưu tiên cao hơn — nếu user muốn override (token mới hơn) thì đặt vào .env.
try:
    import _bundled_secrets as _bs
    for _k, _v in getattr(_bs, "BUNDLED_TOKENS", {}).items():
        if _v and not os.environ.get(_k):
            os.environ[_k] = _v
except ImportError:
    pass  # dev mode hoặc CI chưa inject — fallback đọc .env

# ─── License / Remote kill switch ─────────────────────────────────────────
import uuid as _uuid

# Default trỏ tới Railway endpoint của Eye Plus. Override qua env nếu cần.
_DEFAULT_LICENSE_URL = "https://eyeplus-fb-ads-bot-production.up.railway.app/app/api/eyeplus-ads-license"
LICENSE_CHECK_URL = (os.environ.get("LICENSE_CHECK_URL") or _DEFAULT_LICENSE_URL).strip()
LICENSE_KEY = os.environ.get("LICENSE_KEY", "").strip()
LICENSE_CHECK_INTERVAL_HOURS = int(os.environ.get("LICENSE_CHECK_INTERVAL_HOURS", "6"))
_INSTALL_ID_FILE = ROOT / ".install_id"
_LICENSE_STATE = {"ok": True, "last_check": None, "message": "", "checked": False}


def _get_install_id() -> str:
    """ID duy nhất per install. Lưu vào .install_id."""
    if _INSTALL_ID_FILE.exists():
        try:
            iid = _INSTALL_ID_FILE.read_text().strip()
            if iid:
                return iid
        except Exception:
            pass
    iid = _uuid.uuid4().hex
    try:
        _INSTALL_ID_FILE.write_text(iid)
    except Exception:
        pass
    return iid


def check_license_once(key: str = None) -> dict:
    """Ping license server. Trả {ok, message}.

    Args:
        key: license key override. Nếu None → dùng LICENSE_KEY từ env.

    Logic:
    - Nếu LICENSE_CHECK_URL trống → bypass (dev mode, return ok=True)
    - Nếu key trống → fail "Cần License Key"
    - HTTP fail (network) → fallback OK (đừng lock user vì network)
    - Server trả 403/ok=false → block
    """
    use_key = (key or LICENSE_KEY).strip()
    if not LICENSE_CHECK_URL:
        return {"ok": True, "message": "no license server configured", "skipped": True}
    if not use_key:
        return {"ok": False, "message": "Cần License Key (xin từ admin)"}
    import requests as _rq
    try:
        r = _rq.get(
            LICENSE_CHECK_URL,
            params={"key": use_key, "install_id": _get_install_id()},
            timeout=10,
        )
        if r.status_code == 200:
            data = r.json() if r.content else {}
            return {"ok": bool(data.get("ok", True)),
                    "message": data.get("message", "active"),
                    "status": data.get("status", "active")}
        elif r.status_code == 403:
            data = r.json() if r.content else {}
            return {"ok": False,
                    "message": data.get("message", "License đã bị tắt bởi admin"),
                    "status": "disabled"}
        else:
            # 5xx, timeout → fallback OK (giữ user app chạy được khi server lỗi)
            return {"ok": True, "message": f"server error {r.status_code}, fallback OK",
                    "fallback": True}
    except Exception as e:
        return {"ok": True, "message": f"network fail: {e}, fallback OK", "fallback": True}


def check_for_update() -> dict:
    """Fetch latest release từ GitHub. So sánh tag với APP_VERSION.

    Trả dict update state + cập nhật _UPDATE_STATE global.
    """
    import requests as _rq
    try:
        r = _rq.get(
            f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest",
            timeout=10,
            headers={"Accept": "application/vnd.github+json"},
        )
        if r.status_code != 200:
            _UPDATE_STATE["checked_at"] = datetime.now().isoformat(timespec="seconds")
            return _UPDATE_STATE
        data = r.json()
        latest = (data.get("tag_name") or "").lstrip("v").strip()
        if not latest:
            return _UPDATE_STATE

        # So sánh version đơn giản (string compare cho semver X.Y.Z)
        def _vtuple(v):
            try:
                return tuple(int(x) for x in v.split("."))
            except Exception:
                return (0, 0, 0)
        is_newer = _vtuple(latest) > _vtuple(APP_VERSION)

        # Chọn asset theo OS
        assets = data.get("assets") or []
        download_url = None
        if sys.platform == "darwin":
            asset = next((a for a in assets if a["name"].endswith(".dmg")), None)
            download_url = asset["browser_download_url"] if asset else None
        elif sys.platform == "win32":
            asset = next((a for a in assets if a["name"].endswith(".exe")), None)
            download_url = asset["browser_download_url"] if asset else None

        _UPDATE_STATE.update({
            "available": is_newer,
            "current": APP_VERSION,
            "latest": latest,
            "download_url": download_url,
            "release_url": data.get("html_url"),
            "notes": (data.get("body") or "")[:500],
            "checked_at": datetime.now().isoformat(timespec="seconds"),
        })
        if is_newer:
            print(f"🆕 Bản mới: v{latest} (đang dùng v{APP_VERSION}) → {download_url}")
        return _UPDATE_STATE
    except Exception as e:
        _UPDATE_STATE["checked_at"] = datetime.now().isoformat(timespec="seconds")
        _UPDATE_STATE["error"] = str(e)
        return _UPDATE_STATE


def check_license_and_update() -> dict:
    """Run check + update _LICENSE_STATE."""
    result = check_license_once()
    _LICENSE_STATE["ok"] = result["ok"]
    _LICENSE_STATE["last_check"] = datetime.now().isoformat(timespec="seconds")
    _LICENSE_STATE["message"] = result.get("message", "")
    _LICENSE_STATE["checked"] = True
    if not result["ok"]:
        print(f"⛔ License invalid: {result.get('message')}")
    elif result.get("skipped"):
        print(f"ℹ️  License check skipped (no URL configured)")
    elif result.get("fallback"):
        print(f"⚠️  License check fallback: {result.get('message')}")
    else:
        print(f"✅ License OK")
    return result

CACHE_FILE = ROOT / "cache.json"
AUTO_PAUSE_LOG = ROOT / "auto_pause_log.jsonl"
BUDGET_LOG = ROOT / "budget_log.jsonl"
RULES_FILE = ROOT / "rules.json"

# Version + GitHub repo cho auto-update check
APP_VERSION = "1.0.25"
GITHUB_REPO = "hungnvn8n/eyeplus-ads-monitor"
UPDATE_CHECK_INTERVAL_HOURS = int(os.getenv("UPDATE_CHECK_INTERVAL_HOURS", "24"))
_UPDATE_STATE = {"available": False, "current": APP_VERSION,
                 "latest": None, "download_url": None, "release_url": None,
                 "checked_at": None}
REFRESH_INTERVAL_HOURS = int(os.getenv("REFRESH_INTERVAL_HOURS", "3"))
AUTO_PAUSE_INTERVAL_HOURS = int(os.getenv("AUTO_PAUSE_INTERVAL_HOURS", "8"))
AUTO_PAUSE_LOOKBACK_DAYS = int(os.getenv("AUTO_PAUSE_LOOKBACK_DAYS", "7"))
# Chế độ ĐỐI CHỨNG (quy tắc v3 chạy ngầm, chỉ ghi nhận — xem shadow.py).
# Mặc định TẮT; chỉ máy admin bật SHADOW_MODE=true trong .env. Không hiện trên nav.
SHADOW_MODE = os.getenv("SHADOW_MODE", "false").lower() == "true"
CACHE_TTL_SEC = REFRESH_INTERVAL_HOURS * 3600

_lock = threading.Lock()
# Cache theo (date_from, date_to) key. Mỗi entry: {data, fetched_at, errors, date_from, date_to}
_state_by_range: dict = {}
# Lock cho mỗi range đang fetch (để tránh fetch trùng song song)
_fetching: set = set()
# Campaign IDs đã pause (qua app này) — override is_paused across mọi cache entry
_paused_campaign_ids: set = set()
# Cache daily-spend-by-tier (cho stacked bar chart) — key giống state_by_range
_daily_spend_by_range: dict = {}
# Cache daily cost-per-mess (line chart)
_daily_cpm_by_range: dict = {}
# Cache budget log per (cid, frm, to) — TTL 30 min, FB Activity Log chậm
_budget_log_cache: dict = {}
BUDGET_LOG_CACHE_TTL_SEC = 30 * 60
# Cache comments (FB Graph API) — TTL 1h
_comments_cache: dict = {}  # key: "comments" → {data, fetched_at}
COMMENTS_CACHE_TTL_SEC = 3600


def load_rules() -> list:
    """Load auto-pause rules từ rules.json. Tạo mới với default nếu chưa có."""
    if not RULES_FILE.exists():
        save_rules(DEFAULT_AUTO_PAUSE_RULES)
        return [dict(r) for r in DEFAULT_AUTO_PAUSE_RULES]
    try:
        with RULES_FILE.open("r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and "rules" in data:
            return data["rules"]
        if isinstance(data, list):
            return data
    except Exception as e:
        print(f"⚠️  rules.json load failed: {e} — dùng default")
    return [dict(r) for r in DEFAULT_AUTO_PAUSE_RULES]


def save_rules(rules: list) -> None:
    try:
        with RULES_FILE.open("w", encoding="utf-8") as f:
            json.dump({"rules": rules}, f, indent=2, ensure_ascii=False)
    except Exception as e:
        print(f"⚠️  rules.json save failed: {e}")


def get_config() -> dict:
    return {
        "tofu_mess_max": int(os.getenv("TOFU_MESS_MAX", "60000")),
        "tofu_min_spend": int(os.getenv("TOFU_MIN_SPEND", "20000")),
        "bofu_mess_max": int(os.getenv("BOFU_MESS_MAX", "100000")),
        "bofu_roas_min": float(os.getenv("BOFU_ROAS_MIN", "2.5")),
        "bofu_min_spend": int(os.getenv("BOFU_MIN_SPEND", "50000")),
    }


def resolve_preset(preset: str) -> tuple[str, str]:
    """Trả (date_from, date_to) cho preset."""
    today = date.today()
    yesterday = today - timedelta(days=1)
    if preset == "today":
        return today.isoformat(), today.isoformat()
    if preset == "yesterday":
        return yesterday.isoformat(), yesterday.isoformat()
    if preset == "3d":
        return (today - timedelta(days=3)).isoformat(), yesterday.isoformat()
    if preset == "7d":
        return (today - timedelta(days=6)).isoformat(), today.isoformat()
    if preset == "30d":
        return (today - timedelta(days=29)).isoformat(), today.isoformat()
    if preset == "this_month":
        return today.replace(day=1).isoformat(), today.isoformat()
    if preset == "last_month":
        first_this_month = today.replace(day=1)
        last_month_end = first_this_month - timedelta(days=1)
        last_month_start = last_month_end.replace(day=1)
        return last_month_start.isoformat(), last_month_end.isoformat()
    # fallback today
    return today.isoformat(), today.isoformat()


def range_key(frm: str, to: str) -> str:
    return f"{frm}|{to}"


def process_ads(raw_ads: list, cfg: dict, rules: list | None = None) -> list:
    if rules is None:
        rules = load_rules()
    out = []
    for ad in raw_ads:
        tier = classify(ad)
        action, reason = evaluate(ad, tier, cfg)
        g = grade(ad, tier, action, cfg)
        matched = matching_rule(rules, ad, tier)
        out.append({**ad, "tier": tier, "action": action, "reason": reason,
                    "grade": g,
                    "auto_pause": matched is not None,
                    "auto_pause_rule_id": matched["id"] if matched else None,
                    "auto_pause_rule_name": matched["name"] if matched else None})
    return out


def _token_for_bm(bm: str) -> str:
    return os.environ.get(f"FB_TOKEN_{bm}", "").strip()


def _fb_error_summary(err: dict) -> dict:
    """Extract đầy đủ field từ FB API error object."""
    return {
        "message": err.get("message", "FB API error"),
        "code": err.get("code"),
        "subcode": err.get("error_subcode"),
        "user_title": err.get("error_user_title"),
        "user_msg": err.get("error_user_msg"),
    }


def _set_campaign_status(campaign_id: str, token: str, new_status: str) -> dict:
    """Set status campaign (PAUSED/ACTIVE). Trả {ok, error/error_detail}.

    Khi thành công: track campaign_id trong _paused_campaign_ids để
    override is_paused trên mọi cache entry → UI không bị stale.
    """
    try:
        r = requests.post(
            f"{FB_BASE_URL}/{campaign_id}",
            params={"access_token": token},
            data={"status": new_status},
            timeout=15,
        )
        res = r.json() if r.content else {}
    except Exception as e:
        return {"ok": False, "error": str(e), "error_detail": None}
    if "error" in res:
        det = _fb_error_summary(res["error"])
        return {
            "ok": False,
            "error": det["user_msg"] or det["user_title"] or det["message"],
            "error_detail": det,
        }
    # Update global set + propagate vào mọi cache entry
    with _lock:
        if new_status == "PAUSED":
            _paused_campaign_ids.add(campaign_id)
        else:
            _paused_campaign_ids.discard(campaign_id)
        _propagate_paused_state_locked()
    save_cache_to_disk()
    return {"ok": True, "error": None, "error_detail": None}


def _propagate_paused_state_locked() -> None:
    """Override is_paused cho mọi ad có campaign_id trong _paused_campaign_ids.
    Phải được gọi trong context của _lock.
    """
    for entry in _state_by_range.values():
        for ad in entry.get("data") or []:
            cid = ad.get("campaign_id")
            if cid in _paused_campaign_ids:
                ad["is_paused"] = True
                if ad.get("effective_status") == "ACTIVE":
                    ad["effective_status"] = "CAMPAIGN_PAUSED"


def _run_auto_pause(processed: list) -> list:
    """Scan processed ads → pause CAMPAIGN (không pause từng ad).

    Pause campaign-level đơn giản, bypass ad-level policy check.
    Dedupe theo campaign_id — 1 campaign có nhiều ad đạt rule chỉ pause 1 lần.
    """
    if os.environ.get("ENABLE_AUTO_PAUSE", "true").lower() != "true":
        return []
    actions = []
    seen_campaigns = set()  # dedupe

    # Group ads by campaign trước, tổng hợp chi tiêu campaign
    by_camp = {}
    for ad in processed:
        if not ad.get("auto_pause"):
            continue
        if ad.get("is_paused"):
            continue
        cid = ad.get("campaign_id")
        if not cid:
            continue
        if cid not in by_camp:
            by_camp[cid] = {
                "campaign_id": cid,
                "campaign_name": ad.get("campaign_name", ""),
                "bm": ad.get("bm", ""),
                "ad_ids": [],
                "total_spend": 0.0,
                "trigger_ads": [],
                "rule_id": ad.get("auto_pause_rule_id"),
                "rule_name": ad.get("auto_pause_rule_name"),
            }
        by_camp[cid]["ad_ids"].append(ad.get("ad_id"))
        by_camp[cid]["total_spend"] += float(ad.get("spend") or 0)
        by_camp[cid]["trigger_ads"].append({
            "ad_id": ad.get("ad_id"),
            "spend": ad.get("spend"),
            "cost_per_message": ad.get("cost_per_message"),
        })

    # Pause từng campaign
    for cid, info in by_camp.items():
        if cid in seen_campaigns:
            continue
        seen_campaigns.add(cid)
        bm = info["bm"]
        token = _token_for_bm(bm)
        if not token:
            actions.append({
                "campaign_id": cid,
                "campaign_name": info["campaign_name"],
                "spend": info["total_spend"],
                "ad_count": len(info["ad_ids"]),
                "ok": False,
                "error": f"Thiếu FB_TOKEN_{bm}",
                "error_detail": None,
            })
            continue
        result = _set_campaign_status(cid, token, "PAUSED")
        # Trigger info: ad cụ thể trigger rule (để debug)
        trigger = info["trigger_ads"][0] if info["trigger_ads"] else {}
        actions.append({
            "campaign_id": cid,
            "campaign_name": info["campaign_name"],
            "ad_id": trigger.get("ad_id"),
            "ad_count": len(info["ad_ids"]),
            "spend": info["total_spend"],
            "cost_per_message": trigger.get("cost_per_message"),
            "rule_id": info.get("rule_id"),
            "rule_name": info.get("rule_name"),
            "ok": result["ok"],
            "error": result["error"],
            "error_detail": result["error_detail"],
        })
        if result["ok"]:
            print(f"  🤖 Auto-paused CAMPAIGN: {info['campaign_name'][:50]} "
                  f"(chi {info['total_spend']:,.0f}đ, {len(info['ad_ids'])} ad trigger)")
        else:
            short = (result["error"] or "")[:100]
            print(f"  ❌ Pause campaign fail {cid}: {short}")
    return actions


def refresh_data(date_from: str | None = None, date_to: str | None = None) -> None:
    """Fetch FB API cho range cụ thể + apply rules + persist."""
    if not date_from:
        date_from = date.today().isoformat()
    if not date_to:
        date_to = date_from
    key = range_key(date_from, date_to)

    with _lock:
        if key in _fetching:
            print(f"  ⏳ Đang fetch sẵn {key}, bỏ qua trùng")
            return
        _fetching.add(key)

    now = datetime.now().isoformat(timespec="seconds")
    print(f"[{now}] 🔄 Refreshing FB Ads {date_from}→{date_to}...")
    try:
        cfg = get_config()
        result = fetch_all_ads(date_from, date_to)

        # Age + gender breakdown từ FB Insights — merge per ad (parallel fetch).
        # age_breakdown/gender_breakdown giờ là {bucket: {spend, purchases, revenue}} —
        # số THẬT theo từng bucket, không chỉ spend. dominant_age vẫn giữ (dùng cho hiển
        # thị tên tuổi đại diện của 1 campaign trong bảng), nhưng KHÔNG dùng để cộng dồn
        # spend/revenue/purchases của cả campaign vào 1 nhóm tuổi nữa — xem dimRollup ở
        # frontend (campaigns.html) đã đổi sang cộng trực tiếp theo bucket thật.
        try:
            age_map = fetch_age_breakdown(date_from, date_to)
            for ad in result["ads"]:
                buckets = age_map.get(ad.get("ad_id"))
                if buckets:
                    ad["age_breakdown"] = buckets
                    ad["dominant_age"] = max(buckets.items(), key=lambda kv: kv[1]["spend"])[0]
                else:
                    ad["age_breakdown"] = {}
                    ad["dominant_age"] = ""
        except Exception as e:
            print(f"  ⚠️  age breakdown fail: {e}")

        try:
            gender_map = fetch_gender_breakdown(date_from, date_to)
            for ad in result["ads"]:
                ad["gender_breakdown"] = gender_map.get(ad.get("ad_id"), {})
        except Exception as e:
            print(f"  ⚠️  gender breakdown fail: {e}")
            for ad in result["ads"]:
                ad.setdefault("gender_breakdown", {})

        processed = process_ads(result["ads"], cfg)

        with _lock:
            _state_by_range[key] = {
                "data": processed,
                "fetched_at": result["fetched_at"],
                "errors": result.get("errors", []),
                "date_from": result["date_from"],
                "date_to": result["date_to"],
            }
            # Override is_paused cho ads thuộc campaigns đã pause trước đó
            _propagate_paused_state_locked()

        save_cache_to_disk()

        keep = sum(1 for a in processed if a["action"] == "GIỮ")
        pause = sum(1 for a in processed if a["action"] == "TẮT")
        skip = sum(1 for a in processed if a["action"] == "SKIP")
        special = sum(1 for a in processed if a.get("grade") == "special")
        print(f"  ✅ Done — Tổng {len(processed)} ads | "
              f"Đặc biệt: {special} | GIỮ: {keep} | TẮT: {pause} | SKIP: {skip}")
        if result.get("errors"):
            print(f"  ⚠️  Errors: {len(result['errors'])}")
            for e in result["errors"]:
                print(f"     · {e}")
    except Exception as e:
        print(f"  ❌ Refresh failed: {e}")
    finally:
        with _lock:
            _fetching.discard(key)


def save_cache_to_disk() -> None:
    try:
        with _lock:
            payload = {
                "state_by_range": _state_by_range,
                "paused_campaign_ids": sorted(_paused_campaign_ids),
            }
        with CACHE_FILE.open("w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, default=str, indent=2)
    except Exception as e:
        print(f"⚠️  Cache save failed: {e}")


def load_cache_from_disk() -> None:
    if not CACHE_FILE.exists():
        return
    try:
        with CACHE_FILE.open("r", encoding="utf-8") as f:
            saved = json.load(f)
        with _lock:
            # Format mới có wrapper; format cũ là dict raw state
            if isinstance(saved, dict) and "state_by_range" in saved:
                _state_by_range.update(saved.get("state_by_range") or {})
                _paused_campaign_ids.update(saved.get("paused_campaign_ids") or [])
            else:
                # legacy: dict raw state, no paused set
                _state_by_range.update(saved or {})
            _propagate_paused_state_locked()
        total = sum(len(v.get("data") or []) for v in _state_by_range.values())
        print(f"📂 Loaded cache: {len(_state_by_range)} ranges, {total} ads · "
              f"{len(_paused_campaign_ids)} campaigns đã pause")
        # Re-classify tier sau khi load — đảm bảo rules mới áp dụng ngay
        _reprocess_cached_tiers()
    except Exception as e:
        print(f"⚠️  Cache load failed: {e}")


def _reprocess_cached_tiers() -> None:
    """Re-chạy classify/evaluate/grade trên data đã cache — áp dụng rules mới sau deploy."""
    try:
        cfg = get_config()
        rules_list = load_rules()
        count = 0
        with _lock:
            for entry in _state_by_range.values():
                if not entry.get("data"):
                    continue
                entry["data"] = process_ads(entry["data"], cfg, rules_list)
                count += len(entry["data"])
        if count:
            print(f"🔄 Re-classified {count} ads với rules hiện tại")
    except Exception as e:
        print(f"⚠️  Re-classify cache failed: {e}")


# ── Flask app ─────────────────────────────────────────────────────────────────
from functools import wraps
from flask import session, redirect, url_for

app = Flask(__name__)
app.config["TEMPLATES_AUTO_RELOAD"] = True
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0
# Tab "Đối chứng" chỉ hiện trên máy bật SHADOW_MODE (admin) — bản team không thấy
app.jinja_env.globals["SHADOW_MODE"] = SHADOW_MODE

# Nén dữ liệu trả về — chỉ bật trên Railway (băng thông ra tính tiền $0,05/GB).
# Import mềm: bản desktop đóng gói không bắt buộc có thư viện này.
if IS_RAILWAY:
    try:
        from flask_compress import Compress

        app.config["COMPRESS_MIMETYPES"] = [
            "text/html", "text/css", "text/plain", "text/javascript",
            "application/javascript", "application/json", "image/svg+xml",
        ]
        app.config["COMPRESS_MIN_SIZE"] = 1024
        Compress(app)
    except ImportError:
        pass

rpt.init_db()

from fb_page_auth import bp as _fb_auth_bp
app.register_blueprint(_fb_auth_bp)


@app.errorhandler(Exception)
def _show_full_error(e):
    """Show traceback trực tiếp lên browser thay vì generic 500 page (giúp debug)."""
    import traceback as _tb
    from werkzeug.exceptions import HTTPException as _HTTPEx
    if isinstance(e, _HTTPEx):
        return e
    tb_str = _tb.format_exc()
    print(f"\n❌ Exception:\n{tb_str}", file=sys.stderr, flush=True)
    return f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>Lỗi</title>
<style>body{{font-family:ui-monospace,monospace;background:#0a0e1a;color:#e2e8f0;padding:20px;}}
h1{{color:#fb7185;}} pre{{background:#1e293b;padding:16px;border-radius:8px;overflow:auto;
font-size:12px;line-height:1.5;border:1px solid #334155;}}</style></head><body>
<h1>⚠️ Lỗi ứng dụng</h1>
<p>Chụp màn hình toàn bộ trang này gửi admin để fix.</p>
<pre>{tb_str.replace('<', '&lt;').replace('>', '&gt;')}</pre>
<p style="margin-top:20px;"><a href="/" style="color:#60a5fa;">← Thử lại</a></p>
</body></html>""", 500
# Secret key cho session — random per install nếu chưa có
_SECRET_KEY_FILE = ROOT / ".session_key"
if _SECRET_KEY_FILE.exists():
    app.secret_key = _SECRET_KEY_FILE.read_bytes()
else:
    app.secret_key = os.urandom(32)
    try:
        _SECRET_KEY_FILE.write_bytes(app.secret_key)
    except Exception:
        pass

# Session timeout 30 ngày
from datetime import timedelta as _td
app.permanent_session_lifetime = _td(days=30)
# Cho phép session cookie gửi trong cross-site iframe (Railway embed)
app.config['SESSION_COOKIE_SAMESITE'] = 'None'
app.config['SESSION_COOKIE_SECURE'] = True  # bắt buộc kèm SameSite=None

APP_PASSWORD = os.getenv("APP_PASSWORD", "Eyeplus123@@")
# Token dùng để auto-login khi embed trong iframe cross-site (dashboard fb_chatbot)
# Nếu không set riêng thì dùng APP_PASSWORD làm token mặc định
FBADS_EMBED_TOKEN = os.getenv("FBADS_EMBED_TOKEN", "").strip() or APP_PASSWORD


@app.before_request
def require_auth_globally():
    """Mọi route trừ /login, /logout, static đều cần auth."""
    public = ("login_page", "logout_page", "static", "refresh_endpoint",
              "sang_liec_summary",  # tự guard bằng SANG_LIEC_TOKEN
              "camp_nen_tat_api",   # bot sáng Lark, tự guard bằng SANG_LIEC_TOKEN
              "tv_admin_decide")  # bấm từ Lark, tự guard bằng chữ ký HMAC
    if request.endpoint in public:
        return None
    # Auto-login qua URL token khi embed trong iframe cross-site
    ep_token = request.args.get("ep_token", "").strip()
    if ep_token and ep_token == FBADS_EMBED_TOKEN:
        session["authed"] = True
        session.permanent = True
    if session.get("authed"):
        return None
    # API request → 401 JSON
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": "Chưa đăng nhập"}), 401
    return redirect(url_for("login_page", next=request.path))


def login_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not session.get("authed"):
            return redirect(url_for("login_page", next=request.path))
        return f(*args, **kwargs)
    return wrapper


def _save_license_to_env(key: str) -> None:
    """Append LICENSE_KEY=... vào .env (hoặc update nếu đã có)."""
    env_path = ROOT / ".env"
    lines = []
    found = False
    if env_path.exists():
        for line in env_path.read_text().splitlines():
            if line.strip().startswith("LICENSE_KEY="):
                lines.append(f"LICENSE_KEY={key}")
                found = True
            else:
                lines.append(line)
    if not found:
        lines.append(f"LICENSE_KEY={key}")
    env_path.write_text("\n".join(lines) + "\n")


@app.route("/login", methods=["GET", "POST"])
def login_page():
    """Login bằng MẬT KHẨU + LICENSE KEY.

    - Password: APP_PASSWORD (default Eyeplus123@@)
    - License key: server check single-use binding với install_id
    - Cả 2 đều phải pass → session.authed = True
    """
    global LICENSE_KEY
    error = None
    has_saved_key = bool(LICENSE_KEY.strip())  # nếu đã lưu key trước đó

    if request.method == "POST":
        pw = (request.form.get("password") or "").strip()
        key = (request.form.get("license_key") or "").strip()

        if pw != APP_PASSWORD:
            error = "Mật khẩu sai."
        elif IS_RAILWAY:
            # Railway: chỉ check password, không cần license key (multi-user shared)
            session["authed"] = True
            session.permanent = True
            next_url = request.args.get("next") or url_for("overview_page")
            return redirect(next_url)
        elif not key and not has_saved_key:
            error = "Cần nhập License Key (xin từ admin)."
        else:
            # Dùng key user vừa nhập, hoặc key đã lưu trong .env
            check_key = key or LICENSE_KEY
            result = check_license_once(check_key)
            if result["ok"]:
                # Save key vào .env (nếu user vừa nhập mới)
                if key and key != LICENSE_KEY:
                    try:
                        _save_license_to_env(key)
                        LICENSE_KEY = key
                        os.environ["LICENSE_KEY"] = key
                    except Exception as e:
                        print(f"⚠️  Save license fail: {e}")
                session["authed"] = True
                session["license_key"] = check_key
                session.permanent = True
                next_url = request.args.get("next") or url_for("overview_page")
                return redirect(next_url)
            else:
                error = f"License không hợp lệ: {result.get('message', 'unknown')}"

    return render_template("login.html",
                           error=error,
                           has_saved_key=has_saved_key,
                           license_check_url=bool(LICENSE_CHECK_URL),
                           is_railway=IS_RAILWAY)


@app.route("/logout", methods=["GET", "POST"])
def logout_page():
    session.clear()
    return redirect(url_for("login_page"))


@app.route("/")
def overview_page():
    return render_template("overview.html", page="overview",
                           refresh_hours=REFRESH_INTERVAL_HOURS)


@app.route("/accounts")
def accounts_page():
    return render_template("accounts.html", page="accounts",
                           refresh_hours=REFRESH_INTERVAL_HOURS)


@app.route("/campaigns")
def campaigns_page():
    return render_template("campaigns.html", page="campaigns",
                           refresh_hours=REFRESH_INTERVAL_HOURS)


@app.route("/insights")
def insights_page():
    return render_template("insights.html", page="insights",
                           refresh_hours=REFRESH_INTERVAL_HOURS)


@app.route("/auto-log")
def auto_log_page():
    return render_template("auto_log.html", page="auto_log",
                           refresh_hours=REFRESH_INTERVAL_HOURS,
                           auto_pause_hours=AUTO_PAUSE_INTERVAL_HOURS)


@app.route("/comments")
@login_required
def comments_page():
    return render_template("comments.html", page="comments")


def _build_ads_by_bm() -> dict:
    """Gom ads ACTIVE từ cache (hôm nay hoặc ngày gần nhất) theo BM."""
    today = date.today().isoformat()
    with _lock:
        entry = _state_by_range.get(range_key(today, today))
        if not (entry or {}).get("data"):
            recent_keys = sorted(
                [k for k in _state_by_range if _state_by_range[k].get("data")],
                reverse=True,
            )
            entry = _state_by_range.get(recent_keys[0]) if recent_keys else None
    ads_list = (entry or {}).get("data") or []

    ads_by_bm: dict = {}
    seen: set = set()
    for ad in ads_list:
        ad_id = ad.get("ad_id")
        if not ad_id or ad_id in seen:
            continue
        seen.add(ad_id)
        bm = ad.get("bm", "BM1")
        ads_by_bm.setdefault(bm, []).append((
            ad_id,
            ad.get("campaign_id", ""),
            ad.get("campaign_name", ""),
            ad.get("ad_name", ""),
        ))
    return ads_by_bm


@app.route("/thoi-tiet")
def thoi_tiet_page():
    return render_template("thoi_tiet.html", page="thoi_tiet",
                           refresh_hours=REFRESH_INTERVAL_HOURS)


@app.route("/api/thoi-tiet")
def api_thoi_tiet():
    """Dải dự báo 3 ngày cho trang Tổng quan — chỉ đọc, xem thoi_tiet_doc.py."""
    import thoi_tiet_doc
    return jsonify(thoi_tiet_doc.ba_ngay())


@app.route("/api/thoi-tiet/lich")
def api_thoi_tiet_lich():
    """Lịch 30 ngày + chia mục tiêu tuần cho trang Thời tiết."""
    import thoi_tiet_doc
    return jsonify(thoi_tiet_doc.lich_thang())


@app.route("/api/comments")
@login_required
def comments_api():
    """Đọc từ DB — nhanh, không tốn FB API quota."""
    days = int(request.args.get("days", 7))
    campaign_id = request.args.get("campaign_id", "").strip() or None
    label = request.args.get("label", "").strip() or None
    search = request.args.get("search", "").strip() or None

    stats = comments_db.query_stats(days)
    cmts = comments_db.query_comments(days=days, campaign_id=campaign_id,
                                      label=label, search=search)
    status = comments_db.get_sync_status()

    return jsonify({
        **stats,
        "comments": cmts,
        "db_total": status["total_in_db"],
        "last_synced_at": status["last_synced_at"],
        "queried_at": datetime.now().isoformat(timespec="seconds"),
    })


@app.route("/api/comments/sync", methods=["POST"])
@login_required
def comments_sync_api():
    """Sync incremental từ FB API → DB. Gọi thủ công hoặc từ scheduler."""
    ads_by_bm = _build_ads_by_bm()
    result = sync_comments_to_db(ads_by_bm, comments_db)
    return jsonify({**result, "synced_at": datetime.now().isoformat(timespec="seconds")})


@app.route("/inbox")
@login_required
def inbox_page():
    return render_template("inbox.html", page="inbox")


@app.route("/api/inbox")
@login_required
def inbox_api():
    days        = int(request.args.get("days", 7))
    campaign_id = request.args.get("campaign_id") or None
    no_campaign = request.args.get("no_campaign") == "1"
    label       = request.args.get("label") or None
    search      = request.args.get("search") or None
    limit       = min(int(request.args.get("limit", 500)), 2000)
    source      = request.args.get("source", "fb")
    if source not in ("fb", "tiktok"):
        source = "fb"

    result = inbox_db.query_all(days=days, campaign_id=campaign_id,
                                no_campaign=no_campaign,
                                label=label, search=search, limit=limit,
                                source=source)
    result["source"] = source
    if "error" in result and not result.get("total_in_db"):
        result["info"] = ("Bảng tiktok_inbox_intents chưa có — chạy tiktok_inbox_sync.py trước."
                          if source == "tiktok"
                          else "Bảng pancake_inbox_intents chưa có. Cần cấu hình Pancake webhook trước.")
    return jsonify(result)


_camp_status_cache: dict = {}     # {source: {"ts": float, "data": {cid: "on"|"off"}}}
_CAMP_STATUS_TTL = 600            # 10 phút — trạng thái bật/tắt không đổi từng giây


def _fb_campaign_statuses() -> dict:
    """{campaign_id: 'on'|'paused'|'off'} cho mọi tài khoản quảng cáo Facebook.

    3 nhóm cho khớp TikTok (xem tiktok_fetcher._status_key):
      on     = ACTIVE, đang chạy
      paused = còn sống nhưng chưa/không phân phối (IN_PROCESS, WITH_ISSUES...)
      off    = người tắt / lưu trữ / xoá
    """
    from fetcher import AD_ACCOUNTS
    out: dict = {}
    thieu: list = []          # tài khoản lấy dở dang / lỗi
    for acc in AD_ACCOUNTS:
        token = os.environ.get(acc["token_env"], "").strip()
        if not token:
            thieu.append(acc.get("name") or acc["account_id"])
            continue
        url = f"{FB_BASE_URL}/{acc['account_id']}/campaigns"
        params = {"access_token": token, "fields": "id,effective_status", "limit": 500}
        for _ in range(20):     # chặn vòng lặp vô hạn nếu FB trả phân trang lỗi
            try:
                d = requests.get(url, params=params, timeout=30).json()
            except Exception as e:
                # Lấy dở thì PHẢI báo ra ngoài. Trước đây chỉ break rồi trả về
                # phần đã lấy, bên gọi tưởng là đủ nên đem cache 10 phút —
                # chiến dịch thiếu bị coi như đã tắt và biến mất khỏi bảng
                # (26/10/2026: bảng chỉ còn 23 dòng trong khi FB có 86 cái
                # đang chạy). Nay báo tên tài khoản hỏng để bên trên xử lý.
                thieu.append(f"{acc.get('name') or acc['account_id']}: {e}")
                break
            if "error" in d:
                thieu.append(f"{acc.get('name') or acc['account_id']}: "
                             f"{(d.get('error') or {}).get('message','lỗi')}")
                break
            for c in d.get("data") or []:
                es = str(c.get("effective_status") or "")
                out[str(c.get("id"))] = (
                    "on" if es == "ACTIVE"
                    else "off" if es in ("PAUSED", "DELETED", "ARCHIVED", "CAMPAIGN_PAUSED")
                    else "paused")
            nxt = ((d.get("paging") or {}).get("next")) or ""
            if not nxt:
                break
            url, params = nxt, {}
    return out, thieu


@app.route("/api/inbox/campaign-status")
@login_required
def inbox_campaign_status_api():
    """Trạng thái bật/tắt của campaign — để lọc bỏ campaign đã ngừng ở tab Inbox.

    Inbox giữ hội thoại cũ nhiều tháng nên phần lớn campaign trong danh sách đã
    tắt từ lâu; không lọc thì phải lội qua hàng trăm cái chết để tìm cái đang chạy.
    """
    source = request.args.get("source", "fb")
    if source not in ("fb", "tiktok"):
        source = "fb"
    cached = _camp_status_cache.get(source)
    if cached and time.time() - cached["ts"] < _CAMP_STATUS_TTL:
        return jsonify({"ok": True, "status": cached["data"], "cached": True, "du": True})
    thieu: list = []
    try:
        if source == "fb":
            data, thieu = _fb_campaign_statuses()
        else:
            data = {k: v["status"] for k, v in
                    __import__("tiktok_fetcher").fetch_campaign_meta().items()}
    except Exception as e:
        return jsonify({"ok": False, "error": str(e), "status": {}, "du": False}), 200
    # Chỉ cache khi lấy ĐỦ. Cache bản dở dang thì suốt 10 phút sau bảng sẽ
    # giấu mất những chiến dịch không nằm trong bản đó.
    if not thieu:
        _camp_status_cache[source] = {"ts": time.time(), "data": data}
    return jsonify({"ok": True, "status": data, "cached": False,
                    "du": not thieu, "thieu": thieu})


@app.route("/api/inbox/campaign/<campaign_id>/off", methods=["POST"])
@login_required
def inbox_campaign_off_api(campaign_id):
    """Tắt 1 chiến dịch ngay từ tab Inbox (hiệu lực THẬT).

    Tab Inbox chỉ có campaign_id, không có tài khoản/BM — nên tự dò ở đây:
      • TikTok: tra advertiser_id qua danh sách chiến dịch của từng tài khoản
      • Facebook: tra BM từ cache ads (mỗi ad có sẵn trường bm)
    """
    source = (request.json or {}).get("source", "fb")

    if source == "tiktok":
        import tiktok_fetcher
        info = (tiktok_fetcher.fetch_campaign_budgets() or {}).get(str(campaign_id))
        if not info:
            return jsonify({"ok": False, "error": "Không tìm thấy chiến dịch trên TikTok"}), 404
        res = tiktok_fetcher.set_campaign_status(info["advertiser_id"], [campaign_id], "DISABLE")
        if not res.get("ok"):
            return jsonify(res), 400
        _tiktok_patch_status("campaign", str(campaign_id), "off")
        _tiktok_log("Tắt chiến dịch", f"Thực hiện từ tab Inbox · ID {campaign_id}", "", "")
        try:
            import adjust_history
            adjust_history.log(campaign_id, info.get("name", ""), "Tắt chiến dịch", "tiktok")
        except Exception:
            pass
        return jsonify({"ok": True, "status": "off"})

    # ── Facebook: dò BM + tên chiến dịch từ cache ads ──
    bm = ""
    cname = ""
    with _lock:
        for entry in _state_by_range.values():
            for ad in (entry or {}).get("data") or []:
                if str(ad.get("campaign_id") or "") == str(campaign_id):
                    bm = str(ad.get("bm") or "")
                    cname = str(ad.get("campaign_name") or "")
                    break
            if bm:
                break
    tokens = [(bm, _token_for_bm(bm))] if bm else []
    # Không thấy trong cache (chiến dịch cũ) → thử lần lượt các BM đang cấu hình
    if not tokens:
        tokens = [(b, _token_for_bm(b)) for b in ("BM1", "BM2", "BM3")]
    last_err = "Không tìm thấy chiến dịch ở tài khoản nào"
    for b, token in tokens:
        if not token:
            continue
        r = _set_campaign_status(campaign_id, token, "PAUSED")
        if r["ok"]:
            try:
                import adjust_history
                adjust_history.log(campaign_id, cname, "Tắt chiến dịch", "fb")
            except Exception:
                pass
            return jsonify({"ok": True, "status": "off", "bm": b})
        last_err = r.get("error") or last_err
    return jsonify({"ok": False, "error": last_err}), 400


@app.route("/api/inbox/campaign/<campaign_id>/budget", methods=["POST"])
@login_required
def inbox_campaign_budget_api(campaign_id):
    """Tăng/giảm ngân sách 1 chiến dịch (hoặc nhiều, gọi lặp từ JS) ngay từ tab
    Inbox — hiệu lực THẬT trên Facebook/TikTok. Tự dò BM/advertiser như nút Tắt
    vì tab Inbox chỉ có campaign_id.

    Body JSON: { source: 'fb'|'tiktok', pct: 20 }  (pct âm = giảm)
    """
    body = request.json or {}
    source = body.get("source", "fb")
    try:
        pct = float(body.get("pct"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "pct không hợp lệ"}), 400

    if source == "tiktok":
        import tiktok_fetcher
        info = (tiktok_fetcher.fetch_campaign_budgets() or {}).get(str(campaign_id))
        if not info:
            return jsonify({"ok": False, "error": "Không tìm thấy chiến dịch trên TikTok"}), 404
        factor = 1 + pct / 100
        if not (0.25 <= factor <= 3.0):
            return jsonify({"ok": False, "error": "Mỗi lần chỉ đổi trong khoảng 0,25× đến 3×"}), 400
        res = tiktok_fetcher.scale_campaign_budget(info["advertiser_id"], campaign_id, factor)
        if res.get("ok"):
            chi_tiet = " · ".join(f"{c['ten']}: {c['tu']:,.0f}đ → {c['den']:,.0f}đ"
                                  for c in res.get("changes", []))
            _tiktok_log(f"{'Tăng' if pct > 0 else 'Giảm'} ngân sách {abs(round(pct))}%",
                        f"Thực hiện từ tab Inbox · camp {campaign_id} · {chi_tiet}", "", "")
            try:
                import adjust_history
                adjust_history.log(campaign_id, info.get("name", ""),
                                   f"{'Tăng' if pct > 0 else 'Giảm'} NS {abs(round(pct))}%", "tiktok")
            except Exception:
                pass
        return jsonify(res), (200 if res.get("ok") else 400)

    # ── Facebook: dò BM từ cache ads (giống nút Tắt) ──
    bm = ""
    with _lock:
        for entry in _state_by_range.values():
            for ad in (entry or {}).get("data") or []:
                if str(ad.get("campaign_id") or "") == str(campaign_id):
                    bm = str(ad.get("bm") or "")
                    break
            if bm:
                break
    tokens = [(bm, _token_for_bm(bm))] if bm else []
    if not tokens:
        tokens = [(b, _token_for_bm(b)) for b in ("BM1", "BM2", "BM3")]
    last_err = "Không tìm thấy chiến dịch ở tài khoản nào"
    for b, token in tokens:
        if not token:
            continue
        resp = _fb_do_budget_change(campaign_id, b, token, pct, None)
        r, code = resp if isinstance(resp, tuple) else (resp, 200)
        data = r.get_json()
        if data.get("ok"):
            return r, code
        last_err = data.get("error") or last_err
    return jsonify({"ok": False, "error": last_err}), 400


@app.route("/api/inbox/adjust-latest")
@login_required
def inbox_adjust_latest_api():
    """Lần điều chỉnh gần nhất của mỗi chiến dịch (đổi NS / tắt), cho cột
    'Điều chỉnh gần nhất' ở bảng tab Inbox. Trả by_id + by_name."""
    try:
        import adjust_history
        days = int(request.args.get("days", 60))
        return jsonify({"ok": True, **adjust_history.latest(days)})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e), "by_id": {}, "by_name": {}}), 200


def _fb_price_map(frm: str, to: str) -> dict:
    """{campaign_id: {spend, messages, price, roas, account_id, name}} cho khoảng
    ngày frm→to. Dùng chung cache /api/data (mức quảng cáo), cộng dồn theo chiến dịch.

    Tách riêng để /api/inbox/campaign-price và /api/camp-nen-tat cùng một nguồn số —
    hai nơi tính riêng là sớm muộn cũng ra hai con ROAS khác nhau cho cùng chiến dịch.
    """
    key = range_key(frm, to)
    with _lock:
        entry = _state_by_range.get(key)
    if not entry:
        refresh_data(frm, to)
        with _lock:
            entry = _state_by_range.get(key)
    agg: dict = {}
    for ad in list((entry or {}).get("data") or []):
        cid = str(ad.get("campaign_id") or "")
        if not cid:
            continue
        a = agg.setdefault(cid, {"spend": 0.0, "messages": 0.0, "revenue": 0.0,
                                 "account_id": "", "name": "",
                                 # Ngân sách/ngày: CBO đặt ở chiến dịch, ABO cộng
                                 # từng nhóm quảng cáo (mỗi nhóm chỉ tính 1 lần).
                                 "daily_budget": 0.0, "budget_type": "",
                                 "_adsets": set()})
        if not a["name"]:
            a["name"] = str(ad.get("campaign_name") or "")
        a["spend"] += float(ad.get("spend") or 0)
        a["messages"] += float(ad.get("messages") or 0)
        # Doanh thu suy ra từ chi × ROAS của TỪNG quảng cáo rồi mới cộng — cùng
        # cách trang Chiến dịch làm, để hai trang không ra hai số ROAS khác nhau.
        a["revenue"] += float(ad.get("spend") or 0) * float(ad.get("roas") or 0)
        if not a["account_id"]:
            a["account_id"] = str(ad.get("account_id") or "").replace("act_", "")
        cbo = float(ad.get("campaign_daily_budget") or 0)
        if cbo > 0:
            a["daily_budget"] = cbo
            a["budget_type"] = "CBO"
        else:
            asid = str(ad.get("adset_id") or "")
            if asid and asid not in a["_adsets"]:
                a["_adsets"].add(asid)
                abo = float(ad.get("adset_daily_budget") or 0)
                if abo > 0:
                    a["daily_budget"] += abo
                    a["budget_type"] = "ABO"
    out = {}
    for cid, a in agg.items():
        out[cid] = {
            "spend": a["spend"], "messages": a["messages"],
            "price": round(a["spend"] / a["messages"]) if a["messages"] > 0 else None,
            "roas": round(a["revenue"] / a["spend"], 2) if a["spend"] > 0 else None,
            "account_id": a["account_id"],
            # Tên để tab Inbox hiện được chiến dịch ĐANG TIÊU TIỀN mà chưa có
            # hội thoại nào gắn về — trước đây chúng biến mất khỏi bảng.
            "name": a["name"],
            "daily_budget": a["daily_budget"] or None,
            "budget_type": a["budget_type"],
        }
    return out


@app.route("/api/inbox/campaign-price")
@login_required
def inbox_campaign_price_api():
    """Giá/mess theo chiến dịch (spend ÷ số tin nhắn) cho tab Inbox — cùng
    khoảng ngày đang xem ở đó (tham số days). Dùng lại cache /api/data (FB)
    hoặc fetch_tiktok_campaigns (TikTok), không kéo riêng 1 nguồn mới."""
    source = request.args.get("source", "fb")
    try:
        days = max(int(request.args.get("days", 7)), 1)
    except (TypeError, ValueError):
        days = 7
    today = date.today()
    frm = (today - timedelta(days=days - 1)).isoformat()
    to = today.isoformat()

    out = {}
    if source == "tiktok":
        try:
            import tiktok_fetcher
            d = tiktok_fetcher.fetch_tiktok_campaigns(frm, to)
            for c in d.get("campaigns", []):
                spend = float(c.get("spend") or 0)
                mess = float(c.get("conversions") or 0)
                out[str(c.get("campaign_id"))] = {
                    "spend": spend, "messages": mess,
                    "price": round(spend / mess) if mess > 0 else None,
                    "roas": float(c.get("roas") or 0) or None,
                    "name": str(c.get("campaign_name") or ""),
                }
            # Ngân sách/ngày TikTok nằm ở API riêng. Hỏng thì bỏ qua, cả bảng
            # vẫn chạy — cột ngân sách chỉ hiện dấu gạch.
            try:
                for cid_b, b in (tiktok_fetcher.fetch_campaign_budgets() or {}).items():
                    row = out.get(str(cid_b))
                    if row is not None:
                        row["daily_budget"] = float(b.get("budget") or 0) or None
                        row["budget_type"] = "CBO" if b.get("budget_mode") else ""
            except Exception:
                pass
        except Exception as e:
            return jsonify({"ok": False, "error": str(e), "price": {}}), 200
        return jsonify({"ok": True, "price": out, "date_from": frm, "date_to": to})

    # Facebook — dùng chung cache /api/data (ad-level), cộng dồn theo campaign_id
    out = _fb_price_map(frm, to)
    return jsonify({"ok": True, "price": out, "date_from": frm, "date_to": to})


# ─── Chiến dịch "Nên tắt" — cho thiệp sáng của bot Lark ──────────────────────
# Công thức Y HỆT bảng Khuyến nghị ở tab Inbox (templates/inbox.html ~dòng 602-631).
# Để cứng ở cả hai nơi chứ không lấy trung vị từng kỳ: nếu lấy theo kỳ thì điểm của
# một chiến dịch sẽ đổi khi chiến dịch KHÁC đổi, và thiệp sáng sẽ nói khác màn hình.
NEN_TAT_DIEM_CAO = 30         # điểm chất lượng hội thoại
NEN_TAT_ROAS_DAT = 2.0        # chuẩn ROAS của công ty
NEN_TAT_TOI_THIEU_HT = 10     # dưới 10 hội thoại thì chấm điểm vô nghĩa


# Một mẫu quảng cáo phải tiêu đủ ngần này mới dám gọi là "mẫu tốt". Dưới mức
# đó, một đơn may mắn cũng đẩy ROAS lên trời rồi tắt nhầm 4 mẫu để giữ 1 mẫu ảo.
NEN_TAT_CHI_TOI_THIEU_MAU = 200_000


def _fb_ad_map(frm: str, to: str) -> dict:
    """{campaign_id: [ {ad_id, ten, chi, mess, roas}, ... ]} — bóc xuống từng MẪU.

    Chiến dịch của mình hầu hết chỉ có 1 nhóm quảng cáo, nên "tắt lẻ nhóm" là
    tắt cả chiến dịch. Đơn vị tắt lẻ thật sự là từng mẫu, nên phải bóc tới đây.
    Dùng lại chính cache /api/data (vốn đã ở mức quảng cáo), không gọi thêm.
    """
    key = range_key(frm, to)
    with _lock:
        entry = _state_by_range.get(key)
    if not entry:
        refresh_data(frm, to)
        with _lock:
            entry = _state_by_range.get(key)
    gom: dict = {}
    for ad in list((entry or {}).get("data") or []):
        cid = str(ad.get("campaign_id") or "")
        aid = str(ad.get("ad_id") or "")
        if not cid or not aid:
            continue
        m = gom.setdefault(cid, {}).setdefault(
            aid, {"ad_id": aid, "ten": str(ad.get("ad_name") or ""),
                  "chi": 0.0, "mess": 0.0, "doanh_thu": 0.0})
        m["chi"] += float(ad.get("spend") or 0)
        m["mess"] += float(ad.get("messages") or 0)
        m["doanh_thu"] += float(ad.get("spend") or 0) * float(ad.get("roas") or 0)
    out = {}
    for cid, maus in gom.items():
        ds = []
        for m in maus.values():
            m["chi"] = round(m["chi"])
            m["mess"] = int(m["mess"])
            m["roas"] = round(m["doanh_thu"] / m["chi"], 2) if m["chi"] > 0 else None
            m.pop("doanh_thu")
            ds.append(m)
        ds.sort(key=lambda x: x["chi"], reverse=True)
        out[cid] = ds
    return out


def _mau_nen_tat(maus: list) -> list:
    """Trong một chiến dịch đã vào diện nên tắt, lọc ra MẪU nào đáng tắt.

    Đơn vị hành động là mẫu chứ không phải nhóm quảng cáo: 15/15 chiến dịch đo
    ngày 07/11/2026 chỉ có đúng 1 nhóm, nên tắt nhóm = tắt cả chiến dịch.

    Mẫu phải tiêu đủ NEN_TAT_CHI_TOI_THIEU_MAU mới xét — dưới mức đó thì một
    đơn may mắn cũng đẩy ROAS lên trời, mà tắt hay không cũng không đổi gì.
    """
    return [m for m in maus
            if m.get("chi", 0) >= NEN_TAT_CHI_TOI_THIEU_MAU
            and (m.get("roas") or 0) < NEN_TAT_ROAS_DAT]


def _diem_chat_luong(c: dict) -> int:
    """Điểm = trung bình cộng 3 tỉ lệ: cho SĐT, hỏi địa chỉ, chịu ở lại nói chuyện.
    Không có trần quy đổi — giống hệt qualityScore() bên trang Inbox."""
    tot = c.get("total") or 0
    if not tot:
        return 0
    ti_le_sdt = (c.get("phone") or 0) / tot
    ti_le_dia_chi = ((c.get("by_label") or {}).get("addr") or 0) / tot
    quet = c.get("scanned") or 0
    ti_le_mat_tich = ((c.get("ghost") or 0) / quet) if quet else 0
    return round((ti_le_sdt + ti_le_dia_chi + (1 - ti_le_mat_tich)) / 3 * 100)


def _camp_nen_tat(days: int = 7, chi_toi_thieu: int = 0, gioi_han: int = 5) -> dict:
    """Danh sách chiến dịch Facebook ĐANG BẬT mà rơi vào ô "Nên tắt":
    điểm hội thoại < 30 VÀ ROAS < 2. Sắp theo tiền đang tiêu, nhiều nhất lên đầu.

    Chỉ lấy chiến dịch đang bật — nhắc tắt một cái đã tắt rồi là làm phiền.
    Chiến dịch chưa đủ 10 hội thoại hoặc chưa có số chi thì KHÔNG kết luận.
    """
    today = date.today()
    frm = (today - timedelta(days=days - 1)).isoformat()
    to = today.isoformat()

    gia = _fb_price_map(frm, to)
    theo_mau = _fb_ad_map(frm, to)
    stats = inbox_db.query_all(days=days, limit=1, source="fb")
    camps = stats.get("campaigns") or {}

    # Trạng thái bật/tắt. Lấy dở dang thì thà không lọc còn hơn giấu nhầm —
    # nhưng phải nói ra để bên nhận biết mà dè chừng (xem _fb_campaign_statuses).
    try:
        trang_thai, thieu = _fb_campaign_statuses()
    except Exception as e:
        trang_thai, thieu = {}, [str(e)]

    ds = []
    for cid, c in camps.items():
        if not cid or cid == "__no_ad__":
            continue
        # Chỉ loại khi BIẾT CHẮC là đã tắt. Chiến dịch không có trong bản đồ
        # trạng thái = chưa đọc được (Facebook chặn vì gọi quá nhiều), KHÔNG
        # phải đã tắt — loại nó đi là lặp lại đúng lỗi 26/10/2026: bảng chỉ còn
        # 23 dòng trong khi Facebook có 86 cái đang chạy. Giữ lại và báo cờ
        # du_trang_thai=false để bên nhận biết mà dè chừng.
        if trang_thai.get(cid) not in (None, "on"):
            continue
        tot = c.get("total") or 0
        if tot < NEN_TAT_TOI_THIEU_HT:
            continue                      # chưa đủ hội thoại để chấm
        p = gia.get(cid) or {}
        roas = p.get("roas")
        chi = float(p.get("spend") or 0)
        if roas is None or chi <= 0:
            continue                      # chưa có số chi trong kỳ → không kết luận
        if chi < chi_toi_thieu:
            continue
        diem = _diem_chat_luong(c)
        if diem >= NEN_TAT_DIEM_CAO or roas >= NEN_TAT_ROAS_DAT:
            continue                      # không thuộc ô "Nên tắt"
        ds.append({
            "campaign_id": cid,
            "name": c.get("campaign_name") or p.get("name") or "(không tên)",
            "spend": round(chi),
            "roas": roas,
            "price": p.get("price"),
            "hoi_thoai": tot,
            "diem": diem,
            "account_id": p.get("account_id") or "",
        })

    ds.sort(key=lambda x: x["spend"], reverse=True)

    # Danh sách MẪU nên tắt — đây mới là thứ bấm được tay. Gom từ mọi chiến
    # dịch trong diện, xếp theo tiền đang tiêu.
    maus = []
    for x in ds:
        trong_camp = theo_mau.get(x["campaign_id"]) or []
        xau = _mau_nen_tat(trong_camp)
        ca_camp = bool(trong_camp) and len(xau) == len(trong_camp)
        for m in xau:
            maus.append({
                "ad_id": m["ad_id"],
                "ma": m["ad_id"][-6:],        # đuôi mã, đủ để tìm trong trình quản lý
                "ten_camp": x["name"],
                "campaign_id": x["campaign_id"],
                "chi": m["chi"], "mess": m["mess"], "roas": m.get("roas") or 0,
                # Ngân sách đặt ở cấp chiến dịch, nên tắt hết mẫu của một chiến
                # dịch thì phải tắt luôn chiến dịch — tắt lẻ từng mẫu chỉ dồn
                # tiền sang mẫu còn sống, không cắt được đồng nào.
                "ca_camp": ca_camp,
            })
    maus.sort(key=lambda m: m["chi"], reverse=True)

    return {
        "date_from": frm, "date_to": to, "days": days,
        "tong_camp": len(ds),
        "tong_chi": sum(x["spend"] for x in ds),
        "so_mau": len(maus),
        "chi_mau": sum(m["chi"] for m in maus),
        "maus": maus[:gioi_han] if gioi_han else maus,
        "items": ds[:gioi_han] if gioi_han else ds,
        "du_trang_thai": not thieu,
        "thieu": thieu,
        "nguong": {"diem": NEN_TAT_DIEM_CAO, "roas": NEN_TAT_ROAS_DAT,
                   "toi_thieu_hoi_thoai": NEN_TAT_TOI_THIEU_HT,
                   "chi_toi_thieu": chi_toi_thieu,
                   "chi_toi_thieu_mau": NEN_TAT_CHI_TOI_THIEU_MAU},
    }


@app.route("/api/camp-nen-tat")
def camp_nen_tat_api():
    """Nội bộ server-to-server (bot sáng Lark). Guard bằng ?token=SANG_LIEC_TOKEN
    — cùng khoá với /api/sang-liec/summary, khỏi đẻ thêm một khoá nữa phải nhớ."""
    tok = os.environ.get("SANG_LIEC_TOKEN", "")
    if not tok or request.args.get("token") != tok:
        return jsonify({"error": "unauthorized"}), 401
    try:
        days = max(int(request.args.get("days", 7)), 1)
    except (TypeError, ValueError):
        days = 7
    try:
        chi_toi_thieu = max(int(request.args.get("chi_toi_thieu", 0)), 0)
    except (TypeError, ValueError):
        chi_toi_thieu = 0
    try:
        gioi_han = max(int(request.args.get("limit", 5)), 1)
    except (TypeError, ValueError):
        gioi_han = 5
    try:
        return jsonify({"ok": True, **_camp_nen_tat(days, chi_toi_thieu, gioi_han)})
    except Exception as e:
        print(f"⚠️  camp-nen-tat lỗi: {e}")
        return jsonify({"ok": False, "error": str(e), "items": []}), 200


@app.route("/api/inbox/quality")
@login_required
def inbox_quality_api():
    """Chất lượng inbox theo chiến dịch — để trang Facebook/TikTok gắn thêm cột
    %cho SĐT · %hỏi địa chỉ · %hỏi xong mất tích.

    Tham số: from, to (YYYY-MM-DD), source=fb|tiktok
    """
    date_from = request.args.get("from") or date.today().isoformat()
    date_to = request.args.get("to") or date_from
    source = request.args.get("source", "fb")
    if source not in ("fb", "tiktok"):
        source = "fb"
    data = inbox_db.campaign_quality(date_from, date_to, source)
    err = data.pop("__error__", None)
    return jsonify({"ok": not err, "error": err, "quality": data,
                    "date_from": date_from, "date_to": date_to})


@app.route("/api/inbox/nut-bam")
@login_required
def inbox_nut_bam_api():
    """Bảng Câu bấm sẵn ở cuối trang /inbox — danh sách đang lọc + câu máy
    vừa phát hiện + số hội thoại mỗi câu đang tính nhầm sang nhãn địa chỉ."""
    source = request.args.get("source", "fb")
    if source not in ("fb", "tiktok"):
        source = "fb"
    try:
        days = max(7, min(365, int(request.args.get("days", 90))))
    except ValueError:
        days = 90
    try:
        return jsonify({"ok": True, **inbox_db.bang_nut_bam(source, days)})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/inbox/nut-bam", methods=["POST"])
@login_required
def inbox_nut_bam_luu():
    """Bật/tắt lọc cho một câu.

    Tắt KHÔNG xoá khỏi kho mà chuyển sang danh sách bỏ qua, để lần quét sau
    máy không gợi lại câu người đã cân nhắc rồi.
    """
    d = request.get_json(silent=True) or {}
    cau = (d.get("cau") or "").strip()
    bat = bool(d.get("bat"))
    if not cau:
        return jsonify({"ok": False, "error": "Thiếu câu"}), 400

    try:
        n = inbox_db.doi_nut_bam(cau, bat, session.get("user") or "app")
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    return jsonify({"ok": True, "dang_loc": n})


@app.route("/api/inbox/phone-daily")
@login_required
def inbox_phone_daily_api():
    """Số hội thoại để lại SĐT theo TỪNG NGÀY — cho biểu đồ "Ra SĐT" ở tab
    TikTok/Facebook. Cùng cách đếm (theo hội thoại) với cột 📞 SĐT trong bảng
    nên cộng cả kỳ ra đúng một con số, không lệch hai nơi.

    Tham số: from, to (YYYY-MM-DD), source=fb|tiktok
    """
    date_from = request.args.get("from") or date.today().isoformat()
    date_to = request.args.get("to") or date_from
    source = request.args.get("source", "fb")
    if source not in ("fb", "tiktok"):
        source = "fb"
    # by=campaign → tách thêm theo từng chiến dịch, cho biểu đồ trong panel
    # bung ra của mỗi chiến dịch (không gọi thêm API riêng cho từng cái).
    if request.args.get("by") == "ad":
        # Theo TỪNG QUẢNG CÁO (cả kỳ, không chia ngày) — cho danh sách quảng
        # cáo trong panel chiến dịch.
        data = inbox_db.phone_by_ad(date_from, date_to, source)
        err = data.pop("__error__", None)
        return jsonify({"ok": not err, "error": err, "by_ad": data,
                        "date_from": date_from, "date_to": date_to})
    if request.args.get("by") == "campaign":
        rows = inbox_db.phone_daily_by_campaign(date_from, date_to, source)
    else:
        rows = inbox_db.phone_daily(date_from, date_to, source)
    err = rows[0].get("__error__") if rows and "__error__" in rows[0] else None
    return jsonify({"ok": not err, "error": err,
                    "daily": [] if err else rows,
                    "date_from": date_from, "date_to": date_to})


@app.route("/api/inbox/conv/<conv_id>")
@login_required
def inbox_conv(conv_id):
    page_label = request.args.get("page_id", "")
    chinh_tok = os.environ.get("PANCAKE_TOKEN_CHINH", "")
    her_tok   = os.environ.get("PANCAKE_TOKEN_HER", "")
    tok_map = {
        "KinhMatEyePlus":   (chinh_tok, "821332004654252"),
        "821332004654252":  (chinh_tok, "821332004654252"),
        "EyePlus4Her":      (her_tok,   "1416611528598331"),
        "1416611528598331": (her_tok,   "1416611528598331"),
    }
    entry = tok_map.get(page_label)
    if not entry or not entry[0]:
        return jsonify({"error": f"Không có token cho page '{page_label}'"}), 400
    tok, page_id = entry
    try:
        import urllib.request, urllib.parse
        qs  = urllib.parse.urlencode({"access_token": tok})
        url = f"https://pages.fm/api/public_api/v1/pages/{page_id}/conversations/{conv_id}/messages?{qs}"
        with urllib.request.urlopen(url, timeout=15) as r:
            data = json.loads(r.read())
        msgs = data.get("messages") or []
        cleaned = []
        for m in msgs:
            frm = m.get("from") or {}
            cleaned.append({
                "id":       m.get("id"),
                "text":     m.get("message", ""),
                "ts":       m.get("inserted_at"),
                "sender":   frm.get("name") or "Khách",
                "is_page":  str(frm.get("id", "")) == str(page_id),
                "is_ai":    bool(frm.get("ai_generated")),
                "type":     m.get("type", "text"),
            })
        return jsonify({"messages": cleaned, "conv_id": conv_id})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ── Bảng "Sáng Liếc" — dàn chỉ số + 4 nét tích cực (Ads/Content/Hàng hóa/Khách hàng) ─
def _sl_target_date():
    """Ngày cần xem: ?date=YYYY-MM-DD, mặc định HÔM QUA (số Nhanh trễ 1-2 ngày)."""
    from datetime import date as _date, timedelta as _td
    q = request.args.get("date")
    if q:
        try:
            return _date.fromisoformat(q)
        except ValueError:
            pass
    return _date.today() - _td(days=1)


def _sl_target_range():
    """Khoảng ngày cần xem cho dàn chỉ số: ?date_from=&date_to=YYYY-MM-DD.
    Không truyền → tương thích ngược với ?date= (1 ngày, mặc định hôm qua)."""
    from datetime import date as _date
    qf, qt = request.args.get("date_from"), request.args.get("date_to")
    if qf and qt:
        try:
            return _date.fromisoformat(qf), _date.fromisoformat(qt)
        except ValueError:
            pass
    d = _sl_target_date()
    return d, d


def _sl_content_top(day):
    """Top 3 video TikTok theo ER (từ cache content; loại impression quá nhỏ)."""
    try:
        d = day.isoformat()
        data = _tiktok_cached("content", fetch_tiktok_content, d, d)
        items = [c for c in (data.get("contents") or [])
                 if (c.get("impressions") or 0) >= 500 and (c.get("er") or 0) > 0]
        items.sort(key=lambda c: -(c.get("er") or 0))
        out = []
        for c in items[:3]:
            out.append({
                "id": c.get("media_id") or c.get("name"),
                "title": (c.get("name") or "(không tên)")[:60],
                "metric": f"ER {c.get('er')}%",
                "sub": f"{c.get('impressions', 0):,} hiển thị · chi {c.get('spend', 0):,}đ".replace(",", "."),
            })
        return out
    except Exception as e:
        print(f"⚠️  sang-liec content lỗi: {e}")
        return []


@app.route("/sang-liec")
@login_required
def sang_liec_page():
    return render_template("sang_liec.html", page="sang_liec")


# ── AI SEO — đo xem AI có đọc & có giới thiệu mình không ───────────────────
@app.route("/ai-seo")
@login_required
def ai_seo_page():
    lam_moi = request.args.get("lam_moi") == "1"
    try:
        d = ai_seo.du_lieu(buoc_lai=lam_moi)
    except Exception as e:
        d = {"loi": str(e), "bot_ai": [], "bot_thuong": [], "nguon_ai": [],
             "nguon_thuong": [], "dong": 0, "ngay": [], "trang_ai": {},
             "tong_bot_ai": 0, "tong_nguon_ai": 0, "tong_nguon_thuong": 0}
    return render_template("ai_seo.html", page="ai_seo", d=d)


@app.route("/api/ai-seo")
@login_required
def api_ai_seo():
    return jsonify(ai_seo.du_lieu(buoc_lai=request.args.get("lam_moi") == "1"))


# ── Sky — Theo dõi đối thủ (Competitor Intelligence: Anna, HMK...) ──────────
@app.route("/sky")
@login_required
def sky_page():
    doi_thu = request.args.get("doi_thu", "").strip()
    q = request.args.get("q", "").strip()
    try:
        data = {
            "overview": sky.overview(),
            "chi_so": sky.chi_so_doi_thu(),
            "pages": sky.page_theo_doi(),
            # KHÔNG lọc ở server nữa — lọc đối thủ/từ khoá làm TẠI TRÌNH DUYỆT
            # (bấm chip không tải lại trang), nên phải nạp đủ dữ liệu 1 lần.
            # doi_thu/q chỉ còn dùng để điền sẵn ô tìm, giữ tương thích link cũ.
            "tu_khoa": sky.tu_khoa_km(),
            "mxh": sky.mxh(),
            "mau_lap_lai": sky.mau_lap_lai(),
            "tin_tuc": sky.tin_tuc(20),
            "nhac_den": sky.nhac_den_ben_ngoai(20),
            "err": None,
        }
    except Exception as e:
        data = {"overview": {"by_doi_thu": [], "so_ad_theo_ngay": []}, "chi_so": [],
                "pages": [], "tu_khoa": [], "mxh": [], "mau_lap_lai": [],
                "tin_tuc": [], "nhac_den": [], "err": str(e)}
    return render_template("sky.html", page="sky", doi_thu=doi_thu, q=q, **data)


# ── Bảng TV: dán 1 lần trên trình duyệt TV, tự làm mới bằng thẻ HTML (không
# cần JavaScript) — an toàn cho trình duyệt TV đời cũ không hỗ trợ đầy đủ ES6.
TV_REFRESH_SEC = 30    # Trang tự tải lại 30s/lần — mỗi lần tải là 1 lượt ĐỌC
                        # THẲNG Postgres, không qua cache, nên số hiện lên luôn
                        # là số MỚI NHẤT có trong kho tại đúng thời điểm đó.
                        # Việc dữ liệu ĐỔ VÀO kho (5 lần/ngày cho doanh thu, 2h/
                        # lần cho chi vùng, 04:00 sáng cho Mess/Đơn/ROAS chi
                        # tiết) là luồng riêng, KHÔNG đụng — số trên TV chỉ có
                        # thể mới bằng đúng lần đổ gần nhất của luồng đó.


# Duyệt thiết bị TV qua Lark — TV không hệ điều hành, link phải NGẮN/DỄ GÕ
# (kinhmateyeplus.com/tv redirect sang đây) nên dễ lộ/dễ đoán hơn link dài có
# token ngẫu nhiên trước đây. Thêm lớp: mỗi thiết bị (cookie ngẫu nhiên) phải
# được admin bấm duyệt qua Lark 1 lần mới xem được số, không phải cứ có link
# là vào thẳng. Chữ ký HMAC dùng APP_PASSWORD làm khoá — CỐ Ý không dùng
# app.secret_key vì key đó random lại mỗi lần deploy (không có ổ đĩa bền để
# lưu), link Lark gửi trước 1 lần deploy sẽ hỏng sau lần deploy kế tiếp.
def _tv_sign(token: str, action: str) -> str:
    return _hashlib.sha256(f"{token}:{action}:{APP_PASSWORD}".encode()).hexdigest()[:16]


def _tv_lark_notify(token: str, ip: str, ua: str) -> None:
    app_id = os.getenv("LARK_APP_ID", "")
    app_secret = os.getenv("LARK_APP_SECRET", "")
    receiver = os.getenv("MKT_RECEIVER_OPEN_ID", "")
    if not (app_id and app_secret and receiver):
        return
    try:
        base = request.url_root.rstrip("/")
        approve_url = f"{base}/tv/admin/decide/{token}/approve/{_tv_sign(token, 'approve')}"
        deny_url = f"{base}/tv/admin/decide/{token}/deny/{_tv_sign(token, 'deny')}"
        tok_r = requests.post("https://open.larksuite.com/open-apis/auth/v3/tenant_access_token/internal",
                              json={"app_id": app_id, "app_secret": app_secret}, timeout=8)
        tenant_token = tok_r.json().get("tenant_access_token", "")
        if not tenant_token:
            return
        text = (f"🖥️ Có thiết bị MỚI vừa mở màn hình TV chỉ số (Mục tiêu kinh doanh)\n"
                f"IP: {ip}\nTrình duyệt: {(ua or '—')[:120]}\n\n"
                f"✅ Duyệt: {approve_url}\n"
                f"⛔ Từ chối: {deny_url}")
        r = requests.post("https://open.larksuite.com/open-apis/im/v1/messages?receive_id_type=open_id",
                          headers={"Authorization": f"Bearer {tenant_token}"},
                          json={"receive_id": receiver, "msg_type": "text",
                                "content": json.dumps({"text": text})}, timeout=8)
        body = r.json()
        if body.get("code") != 0:
            # Lark trả 200/400/429 kèm code lỗi riêng (vd cross-app, hết quota) —
            # KHÔNG ném exception, phải tự soi "code" mới thấy, log lại để dò
            # được (lần trước lỗi "open_id cross app" bị im lặng vì chỉ bắt
            # exception, không soi nội dung trả về).
            print(f"⚠️ tv_lark_notify: Lark trả code={body.get('code')} msg={body.get('msg')}", file=sys.stderr)
    except Exception as e:
        print(f"⚠️ tv_lark_notify lỗi: {e}", file=sys.stderr)


@app.route("/tv")
@login_required
def tv_dashboard_page():
    # Ưu tiên ?dev=... trên URL — khi trang bị nhúng iframe cross-site
    # (kinhmateyeplus.com/tv), cookie do RAILWAY set bị Chrome/trình duyệt hiện
    # đại coi là cookie bên thứ 3 và CHẶN HẲN mặc định (SameSite=None cũng
    # không cứu được, đây là chính sách trình duyệt chứ không phải thiếu cấu
    # hình). Nên bên kinhmateyeplus.com (bên thứ NHẤT — không bị chặn) tự giữ
    # mã thiết bị trong cookie CỦA NÓ, truyền vào đây qua URL mỗi lần nhúng.
    dev_token = request.args.get("dev", "").strip() or request.cookies.get("tv_dev", "").strip()
    is_new = not dev_token
    if is_new:
        dev_token = _uuid.uuid4().hex
    status = sang_liec.tv_access_status(dev_token)
    if status is None:
        sang_liec.tv_access_create(dev_token, request.remote_addr or "", request.headers.get("User-Agent", ""))
        _tv_lark_notify(dev_token, request.remote_addr or "", request.headers.get("User-Agent", ""))
        status = "pending"

    if status != "approved":
        resp = make_response(render_template("tv_pending.html", status=status, refresh_sec=8))
    else:
        day = date.today()
        try:
            data = sang_liec.tv_kpi(day)
            err = None
        except Exception as e:
            data = None
            err = str(e)
        resp = make_response(render_template("tv.html", data=data, err=err, refresh_sec=TV_REFRESH_SEC))
    # SameSite=None + Secure — BẮT BUỘC khi trang bị nhúng iframe từ domain khác
    # (kinhmateyeplus.com/tv nhúng qua iframe). SameSite=Lax bị trình duyệt (nhất
    # là Safari/WebKit) coi là cookie bên thứ 3 và CHẶN HẲN trong iframe cross-site
    # → mỗi lần tải lại sinh token mới tinh, không bao giờ nhớ được thiết bị.
    resp.set_cookie("tv_dev", dev_token, max_age=60 * 60 * 24 * 365 * 3,
                     httponly=True, samesite="None", secure=True)
    return resp


@app.route("/tv/kpi.json")
@login_required
def tv_kpi_json():
    """Số của màn hình TV ở dạng JSON — cho widget ngoài tự vẽ giao diện riêng.

    Vì sao có đường này: thu nhỏ nguyên trang TV xuống cỡ widget (480px) thì
    chữ bé như kiến, không đọc nổi. Widget cần TỰ VẼ ở cỡ chữ của nó, nên cần
    số thô chứ không cần HTML.

    DÙNG LẠI sang_liec.tv_kpi() — không tính lại ở đây, để màn hình TV và
    widget không bao giờ lệch số.

    Xác thực đi chung đường với trang TV (ep_token + thiết bị đã duyệt), xem
    before_request và tv_dashboard_page.
    """
    dev_token = request.args.get("dev", "").strip() or request.cookies.get("tv_dev", "").strip()
    if not dev_token or sang_liec.tv_access_status(dev_token) != "approved":
        return jsonify({"error": "Thiết bị chưa được duyệt"}), 403
    try:
        return jsonify(sang_liec.tv_kpi(date.today()))
    except Exception as e:
        app.logger.error(f"tv_kpi_json lỗi: {e}", exc_info=True)
        return jsonify({"error": str(e)[:200]}), 500


@app.route("/tv/admin")
@login_required
def tv_admin_list():
    """Trang quản lý thiết bị màn hình TV — ai đang có quyền, ai đang chờ
    duyệt, ai đã bị từ chối — huỷ/cấp quyền ngay tại đây, không cần chờ Lark
    (Lark chỉ là kênh báo có thiết bị mới, trang này mới là nơi quản lý thật)."""
    rows = sang_liec.tv_access_list(100)
    for r in rows:
        r["approve_url"] = f"/tv/admin/decide/{r['token']}/approve/{_tv_sign(r['token'], 'approve')}?from=admin"
        r["deny_url"] = f"/tv/admin/decide/{r['token']}/deny/{_tv_sign(r['token'], 'deny')}?from=admin"
    approved = [r for r in rows if r["status"] == "approved"]
    pending = [r for r in rows if r["status"] == "pending"]
    denied = [r for r in rows if r["status"] == "denied"]
    return render_template("tv_admin.html", approved=approved, pending=pending, denied=denied)


@app.route("/tv/admin/decide/<token>/<action>/<sig>")
def tv_admin_decide(token, action, sig):
    """Bấm từ Lark — CỐ Ý không yêu cầu đăng nhập (mở trên điện thoại từ tin
    nhắn Lark, không có session). Bảo mật bằng chữ ký HMAC thay cho login."""
    if action not in ("approve", "deny") or sig != _tv_sign(token, action):
        return "Link không hợp lệ hoặc đã hết hạn.", 403
    ok = sang_liec.tv_access_decide(token, action == "approve")
    if not ok:
        return "Không tìm thấy yêu cầu này (có thể đã xử lý hoặc token cũ).", 404
    if request.args.get("from") == "admin" and session.get("authed"):
        return redirect(url_for("tv_admin_list"))
    verb = "ĐÃ DUYỆT ✅" if action == "approve" else "ĐÃ TỪ CHỐI ⛔"
    return f"<html><body style='font-family:sans-serif;padding:40px;font-size:20px'>{verb} thiết bị TV. Có thể đóng trang này.</body></html>"


@app.route("/tv/settings", methods=["GET", "POST"])
@login_required
def tv_settings_page():
    """Đặt mục tiêu doanh thu bán lẻ + SĐT (CSKH) + doanh thu TMĐT tháng cho
    bảng TV — sửa từ máy tính, không phải trên TV. 3 mục tiêu độc lập, đổi
    tháng nào sửa tháng đó, để trống ô nào thì giữ nguyên ô đó."""
    saved = False
    if request.method == "POST":
        month_key = (request.form.get("month") or date.today().strftime("%Y-%m")).strip()
        raw = (request.form.get("amount") or "").replace(".", "").replace(",", "").strip()
        raw_sdt = (request.form.get("amount_sdt") or "").replace(".", "").replace(",", "").strip()
        raw_tmdt = (request.form.get("amount_tmdt") or "").replace(".", "").replace(",", "").strip()
        try:
            # Ô nào ĐỂ TRỐNG thì BỎ QUA, không ghi đè về 0 — 3 mục tiêu độc lập,
            # sửa 1 ô không được phép xoá mất ô kia (đã xảy ra thật lúc test).
            if raw:
                sang_liec.set_tv_target(month_key, int(raw))
            if raw_sdt:
                sang_liec.set_tv_target(month_key, int(raw_sdt), kind="sdt")
            if raw_tmdt:
                sang_liec.set_tv_target(month_key, int(raw_tmdt), kind="tmdt")
            saved = True
        except ValueError:
            pass
    month_key = date.today().strftime("%Y-%m")
    current = sang_liec.get_tv_target(month_key)
    current_sdt = sang_liec.get_tv_target(month_key, kind="sdt")
    current_tmdt = sang_liec.get_tv_target(month_key, kind="tmdt")
    return render_template("tv_settings.html", month_key=month_key,
                           current=current, current_sdt=current_sdt,
                           current_tmdt=current_tmdt, saved=saved)


@app.route("/api/sang-liec")
@login_required
def sang_liec_api():
    date_from, date_to = _sl_target_range()
    day = date_to  # Điểm sáng/pin vẫn theo NGÀY GẦN NHẤT trong kỳ — xem chú thích route.
    try:
        mets = sang_liec.metrics(date_from, date_to)
    except Exception as e:
        return jsonify({"error": f"Lỗi đọc chỉ số: {e}", "date": day.isoformat()}), 200
    highlights = {
        "ads":        _safe(sang_liec.hl_ads, day),
        "content":    _sl_content_top(day),
        "hang_hoa":   _safe(sang_liec.hl_hang_hoa, day),
        "khach_hang": _safe(sang_liec.hl_khach_hang, day),
    }
    return jsonify({
        "date": day.isoformat(),
        "date_from": date_from.isoformat(), "date_to": date_to.isoformat(),
        "metrics": mets,
        "vung": _safe_obj(sang_liec.vung_metrics, date_from, date_to),
        "highlights": highlights,
        "pins": sang_liec.get_pins(day),
    })


@app.route("/api/sang-liec/sdt-series")
@login_required
def sang_liec_sdt_series():
    """Chuỗi thời gian tỉ lệ + số lượng SĐT theo page cho biểu đồ (lọc time độc lập).
    ?since=YYYY-MM-DD&until=YYYY-MM-DD  (mặc định 14 ngày tới hôm qua)."""
    today = date.today()
    default_until = today - timedelta(days=1)
    default_since = default_until - timedelta(days=13)
    def _parse(name, fallback):
        q = request.args.get(name)
        if q:
            try:
                return date.fromisoformat(q)
            except ValueError:
                pass
        return fallback
    gran = request.args.get("gran", "day")
    if gran not in ("day", "month"):
        gran = "day"
    if gran == "month":
        # mặc định 6 tháng gần nhất khi chưa chọn khoảng
        default_until_m = today
        default_since_m = date(today.year, today.month, 1) - timedelta(days=1)
        default_since_m = date(default_since_m.year, default_since_m.month, 1)
        for _ in range(5):
            default_since_m = date(default_since_m.year, default_since_m.month, 1) - timedelta(days=1)
            default_since_m = date(default_since_m.year, default_since_m.month, 1)
        since_d = _parse("since", default_since_m)
        until_d = _parse("until", default_until_m)
        # chặn tối đa 18 tháng
        max_months = 18
        if (until_d.year - since_d.year) * 12 + (until_d.month - since_d.month) > max_months:
            since_d = date(until_d.year, until_d.month, 1)
            for _ in range(max_months):
                since_d = date(since_d.year, since_d.month, 1) - timedelta(days=1)
                since_d = date(since_d.year, since_d.month, 1)
    else:
        since_d = _parse("since", default_since)
        until_d = _parse("until", default_until)
        # chặn khoảng quá dài (bảo vệ API Pancake) — tối đa 92 ngày
        if (until_d - since_d).days > 92:
            since_d = until_d - timedelta(days=92)
    try:
        data = sang_liec.sdt_series(since_d, until_d, granularity=gran)
    except Exception as e:
        return jsonify({"error": f"Lỗi chuỗi SĐT: {e}"}), 200
    return jsonify(data)


def _safe(fn, day):
    try:
        return fn(day)
    except Exception as e:
        print(f"⚠️  sang-liec {fn.__name__} lỗi: {e}")
        return []


def _safe_obj(fn, *args):
    """Như _safe nhưng cho hàm trả dict (vd vung_metrics) — lỗi thì trả dict rỗng."""
    try:
        return fn(*args)
    except Exception as e:
        print(f"⚠️  sang-liec {fn.__name__} lỗi: {e}")
        return {"rows": [], "dong_bo_pct": 0, "canh_bao": ""}


def _sl_chosen(items, pin):
    """Mục nét tích cực được chọn: cái CEO đã ghim, nếu chưa thì top #1."""
    if not items:
        return None
    if pin:
        for it in items:
            if str(it.get("id")) == str(pin.get("entity_id")):
                return {**it, "pinned": True}
    return {**items[0], "pinned": False}


@app.route("/api/sang-liec/summary")
def sang_liec_summary():
    """Nội bộ server-to-server (bot sáng Lark). Guard bằng ?token=SANG_LIEC_TOKEN.
    Trả dàn chỉ số + nét tích cực ĐÃ CHỌN (ghim, hoặc top #1) để dựng card."""
    tok = os.environ.get("SANG_LIEC_TOKEN", "")
    if not tok or request.args.get("token") != tok:
        return jsonify({"error": "unauthorized"}), 401
    day = _sl_target_date()
    pins = sang_liec.get_pins(day)
    hl = {
        "ads":        _safe(sang_liec.hl_ads, day),
        "content":    _sl_content_top(day),
        "hang_hoa":   _safe(sang_liec.hl_hang_hoa, day),
        "khach_hang": _safe(sang_liec.hl_khach_hang, day),
    }
    chosen = {area: _sl_chosen(items, pins.get(area)) for area, items in hl.items()}
    try:
        mets = sang_liec.metrics(day)
    except Exception as e:
        mets = []
        print(f"⚠️  sang-liec summary metrics lỗi: {e}")
    return jsonify({"date": day.isoformat(), "metrics": mets, "chosen": chosen})


@app.route("/api/sang-liec/pin", methods=["POST"])
@login_required
def sang_liec_pin():
    from datetime import date as _date
    body = request.get_json(force=True, silent=True) or {}
    try:
        day = _date.fromisoformat(body.get("date")) if body.get("date") else _date.today()
    except ValueError:
        day = _date.today()
    area = body.get("area")
    if area not in ("ads", "content", "hang_hoa", "khach_hang"):
        return jsonify({"error": "area không hợp lệ"}), 400
    sang_liec.set_pin(day, area, str(body.get("entity_id", "")), body.get("label", ""))
    return jsonify({"ok": True})


# ── TikTok cache — cơ chế giống FB (_state_by_range): key theo (loại, khoảng ngày),
#    TTL 30ph, stale-while-revalidate, lưu đĩa để sống qua restart.
TIKTOK_CACHE_FILE = ROOT / "tiktok_cache.json"
TIKTOK_CACHE_TTL_SEC = 30 * 60
_tiktok_cache: dict = {}
_tiktok_lock = threading.Lock()
_tiktok_refreshing: set = set()


def _tiktok_cache_save() -> None:
    try:
        with _tiktok_lock:
            snap = dict(_tiktok_cache)
        with TIKTOK_CACHE_FILE.open("w", encoding="utf-8") as f:
            json.dump(snap, f, ensure_ascii=False)
    except Exception as e:
        print(f"⚠️  Save tiktok_cache failed: {e}")


def _tiktok_cache_load() -> None:
    if not TIKTOK_CACHE_FILE.exists():
        return
    try:
        with TIKTOK_CACHE_FILE.open("r", encoding="utf-8") as f:
            data = json.load(f)
        with _tiktok_lock:
            _tiktok_cache.update(data)
        print(f"📂 Loaded tiktok_cache: {len(data)} entries")
    except Exception as e:
        print(f"⚠️  Load tiktok_cache failed: {e}")


def _tiktok_refresh_bg(key: str, fetch_fn, date_from: str, date_to: str) -> None:
    try:
        data = fetch_fn(date_from, date_to)
        if not data.get("errors"):
            with _tiktok_lock:
                _tiktok_cache[key] = {"data": data, "fetched_at": datetime.now().isoformat()}
            _tiktok_cache_save()
    finally:
        with _tiktok_lock:
            _tiktok_refreshing.discard(key)


def _tiktok_cached(kind: str, fetch_fn, date_from: str, date_to: str, force: bool = False) -> dict:
    key = f"{kind}|{date_from}|{date_to}"
    with _tiktok_lock:
        entry = _tiktok_cache.get(key)
        fresh = bool(entry and (datetime.now() - datetime.fromisoformat(entry["fetched_at"]))
                     .total_seconds() < TIKTOK_CACHE_TTL_SEC)

    if entry and fresh and not force:
        return {**entry["data"], "from_cache": True, "cached_at": entry["fetched_at"]}

    if entry and not force:
        # Stale: trả cache cũ ngay, làm mới ngầm (1 luồng/key)
        with _tiktok_lock:
            already = key in _tiktok_refreshing
            if not already:
                _tiktok_refreshing.add(key)
        if not already:
            threading.Thread(target=_tiktok_refresh_bg,
                             args=(key, fetch_fn, date_from, date_to), daemon=True).start()
        return {**entry["data"], "from_cache": True, "stale": True, "cached_at": entry["fetched_at"]}

    # Chưa có cache (hoặc force) → kéo đồng bộ; chỉ cache khi không lỗi (tránh cache kết quả QPS rỗng)
    data = fetch_fn(date_from, date_to)
    if not data.get("errors"):
        with _tiktok_lock:
            _tiktok_cache[key] = {"data": data, "fetched_at": datetime.now().isoformat()}
        _tiktok_cache_save()
    return data


_tiktok_cache_load()


@app.route("/tiktok")
@login_required
def tiktok_page():
    return render_template("tiktok.html", page="tiktok")


@app.route("/tiktok-content")
@login_required
def tiktok_content_page():
    return render_template("tiktok_content.html", page="tiktok_content")


@app.route("/tiktok/content")
@login_required
def tiktok_content_api():
    date_from = request.args.get("date_from")
    date_to = request.args.get("date_to")
    force = request.args.get("refresh") == "1"
    return jsonify(_tiktok_cached("content", fetch_tiktok_content, date_from, date_to, force))


# ─── Image proxy + byte-cache ─────────────────────────────────────────────
# Link ảnh CDN (TikTok/FB) có chữ ký hết hạn → hiển thị lại từ cache là vỡ ảnh.
# Proxy này tải bytes ảnh khi URL còn sống rồi lưu vĩnh viễn theo id ổn định
# (media_id), nên về sau URL hết hạn cũng không ảnh hưởng người xem.
import hashlib as _hashlib

IMG_CACHE_DIR = ROOT / "img_cache"
IMG_CACHE_DIR.mkdir(exist_ok=True)
_TRANSPARENT_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
    "890000000d49444154789c6360606060000000050001a5f645400000000049454e44ae426082"
)


def _img_cache_path(key: str) -> Path:
    h = _hashlib.sha1(key.encode("utf-8")).hexdigest()
    return IMG_CACHE_DIR / f"{h}.img"


@app.route("/img/tt")
@login_required
def img_proxy_tiktok():
    """Proxy + cache ảnh thumbnail. ?id=media_id ổn định &u=url CDN (có hạn)."""
    key = request.args.get("id") or request.args.get("u") or ""
    url = request.args.get("u") or ""
    if not key:
        return Response(_TRANSPARENT_PNG, mimetype="image/png")

    path = _img_cache_path(key)
    if path.exists() and path.stat().st_size > 0:
        ct = "image/jpeg"
        meta = path.with_suffix(".ct")
        if meta.exists():
            try:
                ct = meta.read_text().strip() or ct
            except Exception:
                pass
        return Response(path.read_bytes(), mimetype=ct,
                        headers={"Cache-Control": "public, max-age=604800"})

    # Chưa cache → thử tải từ URL CDN (còn sống mới lấy được)
    if url:
        try:
            r = requests.get(url, timeout=8, headers={"User-Agent": "Mozilla/5.0"})
            ctype = r.headers.get("Content-Type", "")
            if r.status_code == 200 and r.content and ctype.startswith("image"):
                tmp = path.with_suffix(".tmp")
                tmp.write_bytes(r.content)
                tmp.replace(path)
                path.with_suffix(".ct").write_text(ctype)
                return Response(r.content, mimetype=ctype,
                                headers={"Cache-Control": "public, max-age=604800"})
        except Exception:
            pass

    # Thất bại (URL hết hạn / lỗi mạng) → ảnh trong suốt, KHÔNG cache để lần sau thử lại
    return Response(_TRANSPARENT_PNG, mimetype="image/png",
                    headers={"Cache-Control": "no-store"})


@app.route("/tiktok/campaigns")
@login_required
def tiktok_campaigns_api():
    date_from = request.args.get("date_from")
    date_to = request.args.get("date_to")
    force = request.args.get("refresh") == "1"
    return jsonify(_tiktok_cached("campaigns", fetch_tiktok_campaigns, date_from, date_to, force))


@app.route("/tiktok/ads")
@login_required
def tiktok_ads_api():
    date_from = request.args.get("date_from")
    date_to = request.args.get("date_to")
    force = request.args.get("refresh") == "1"
    return jsonify(_tiktok_cached("ads", fetch_tiktok_ads, date_from, date_to, force))


@app.route("/tiktok/audience")
@login_required
def tiktok_audience_api():
    date_from = request.args.get("date_from")
    date_to = request.args.get("date_to")
    force = request.args.get("refresh") == "1"
    return jsonify(_tiktok_cached("audience", fetch_tiktok_audience, date_from, date_to, force))


@app.route("/tiktok/all-daily")
@login_required
def tiktok_all_daily_api():
    date_from = request.args.get("date_from")
    date_to = request.args.get("date_to")
    force = request.args.get("refresh") == "1"
    return jsonify(_tiktok_cached("all_daily", fetch_tiktok_all_daily, date_from, date_to, force))


@app.route("/api/vung-map")
@login_required
def vung_map_api():
    """Sổ {campaign_id: vùng} đọc từ địa điểm nhắm — cho các trang tra chung."""
    import vung_camp
    return jsonify(vung_camp.so_tra())


@app.route("/tiktok/ad-thumbnails")
@login_required
def tiktok_ad_thumbnails_api():
    advertiser_id = request.args.get("advertiser_id", "").strip()
    ad_ids = [x.strip() for x in request.args.get("ad_ids", "").split(",") if x.strip()]
    if not advertiser_id or not ad_ids:
        return jsonify({})
    return jsonify(fetch_ad_thumbnails(advertiser_id, ad_ids))


@app.route("/tiktok/campaign/<campaign_id>/daily")
@login_required
def tiktok_campaign_daily_api(campaign_id):
    date_from = request.args.get("date_from", date.today().isoformat())
    date_to = request.args.get("date_to", date_from)
    advertiser_id = request.args.get("advertiser_id", "").strip()
    if not advertiser_id:
        adv_ids = os.environ.get("TIKTOK_ADVERTISER_IDS", "").split(",")
        advertiser_id = adv_ids[0].strip() if adv_ids else ""
    return jsonify(fetch_tiktok_campaign_daily(advertiser_id, campaign_id, date_from, date_to))


@app.route("/tiktok/campaign/<campaign_id>/ads")
@login_required
def tiktok_campaign_ads_api(campaign_id):
    date_from = request.args.get("date_from", date.today().isoformat())
    date_to = request.args.get("date_to", date_from)
    advertiser_id = request.args.get("advertiser_id", "").strip()
    if not advertiser_id:
        adv_ids = os.environ.get("TIKTOK_ADVERTISER_IDS", "").split(",")
        advertiser_id = adv_ids[0].strip() if adv_ids else ""
    return jsonify(fetch_tiktok_campaign_ads(advertiser_id, campaign_id, date_from, date_to))


# ─── Google Ads — cầu nối qua Railway (fb_chatbot) ─────────────────────────
# KHÁC với FB/TikTok: 2 kênh đó app local gọi THẲNG API bằng token của chính
# nó. Google Ads cần developer token + OAuth client (bí mật hơn, đã cấu hình
# sẵn trên Railway cho các job Google Ads khác — google_offline_conversions.py,
# fill_adwords_sheet.py) nên tab này gọi qua endpoint đọc-CHỈ mà fb_chatbot mở
# sẵn, guard bằng token dùng chung (GOOGLE_ADS_BRIDGE_TOKEN) — cùng kiểu với
# SANG_LIEC_TOKEN đang dùng cho chiều ngược lại.
GOOGLE_BRIDGE_URL = os.environ.get(
    "GOOGLE_ADS_BRIDGE_URL",
    "https://eyeplus-fb-ads-bot-production.up.railway.app/app/api/google-ads-campaigns",
).strip()
GOOGLE_BRIDGE_TOKEN = os.environ.get("GOOGLE_ADS_BRIDGE_TOKEN", "").strip()

_google_cache: dict = {}
_GOOGLE_CACHE_TTL = 600  # 10 phút — đọc-CHỈ, không cần tươi từng giây, đỡ dí Railway


@app.route("/google")
@login_required
def google_page():
    return render_template("google.html", page="google")


@app.route("/google/campaigns")
@login_required
def google_campaigns_api():
    date_from = request.args.get("date_from") or date.today().isoformat()
    date_to = request.args.get("date_to") or date_from
    force = request.args.get("refresh") == "1"
    key = (date_from, date_to)
    cached = _google_cache.get(key)
    if cached and not force and time.time() - cached["ts"] < _GOOGLE_CACHE_TTL:
        return jsonify(cached["data"])
    if not GOOGLE_BRIDGE_TOKEN:
        return jsonify({"campaigns": [], "errors": [
            "Thiếu GOOGLE_ADS_BRIDGE_TOKEN trong .env — xin token này từ admin "
            "(cùng token đã set ở env GOOGLE_ADS_BRIDGE_TOKEN trên Railway fb_chatbot)."]})
    try:
        r = requests.get(GOOGLE_BRIDGE_URL, params={
            "token": GOOGLE_BRIDGE_TOKEN, "date_from": date_from, "date_to": date_to,
        }, timeout=30)
        data = r.json() if r.content else {"campaigns": [], "errors": [f"HTTP {r.status_code} rỗng"]}
        if r.status_code != 200 and "errors" not in data:
            data.setdefault("errors", []).append(f"HTTP {r.status_code}: {data}")
    except Exception as e:
        data = {"campaigns": [], "errors": [f"Lỗi kết nối tới Railway (fb_chatbot): {e}"]}
    _google_cache[key] = {"ts": time.time(), "data": data}
    return jsonify(data)


def _google_ghi(duong_dan: str, body: dict):
    """Gọi 1 lệnh GHI (bật/tắt, đổi ngân sách) sang bridge Railway.

    Gọi xong là XOÁ SẠCH nhớ tạm của tab Google — không thì bấm tắt xong tải
    lại trang vẫn thấy "Đang bật" tới 10 phút, tưởng lệnh không ăn (lỗi này
    đã gặp bên TikTok nên xử luôn từ đầu)."""
    if not GOOGLE_BRIDGE_TOKEN:
        return {"ok": False, "error": "Thiếu GOOGLE_ADS_BRIDGE_TOKEN trong .env"}, 400
    url = GOOGLE_BRIDGE_URL.rsplit("/", 1)[0] + duong_dan
    try:
        r = requests.post(url, params={"token": GOOGLE_BRIDGE_TOKEN},
                          json=body, timeout=45)
        data = r.json() if r.content else {"ok": False, "error": f"HTTP {r.status_code} rỗng"}
    except Exception as e:
        return {"ok": False, "error": f"Lỗi kết nối tới Railway: {e}"}, 502
    if data.get("ok"):
        _google_cache.clear()
    return data, (200 if data.get("ok") else 400)


@app.route("/google/campaign/<campaign_id>/status", methods=["POST"])
@login_required
def google_set_status_api(campaign_id):
    """Bật/tắt 1 chiến dịch Google Ads (hiệu lực THẬT)."""
    b = request.json or {}
    data, code = _google_ghi("/google-ads/status", {
        "campaign_id": campaign_id,
        "bat": bool(b.get("bat")),
        "name": (b.get("name") or "").strip(),
        "person": (b.get("person") or "").strip(),
    })
    return jsonify(data), code


@app.route("/google/campaign/<campaign_id>/budget", methods=["POST"])
@login_required
def google_set_budget_api(campaign_id):
    """Tăng/giảm ngân sách ngày 1 chiến dịch Google Ads (hiệu lực THẬT)."""
    b = request.json or {}
    data, code = _google_ghi("/google-ads/budget", {
        "campaign_id": campaign_id,
        "he_so": b.get("he_so"),
        "name": (b.get("name") or "").strip(),
        "person": (b.get("person") or "").strip(),
    })
    return jsonify(data), code


# 3 cấp bật/tắt của TikTok, dùng chung một đường dẫn API
_TT_LEVELS = {
    "campaign": ("campaigns", "campaign_id", "chiến dịch"),
    "adgroup":  ("ads",       "adgroup_id",  "nhóm quảng cáo"),
    "ad":       ("ads",       "ad_id",       "quảng cáo"),
}


def _tiktok_patch_status(level: str, obj_id: str, status: str) -> None:
    """Sửa trạng thái trong MỌI bản nhớ tạm — nếu không, bấm tắt xong tải lại
    trang vẫn thấy 'Đang bật' cho tới khi hết hạn nhớ tạm."""
    list_key, id_field, _ = _TT_LEVELS[level]
    status_field = "adgroup_status" if level == "adgroup" else "status"
    oid = str(obj_id)
    with _tiktok_lock:
        for entry in _tiktok_cache.values():
            data = (entry or {}).get("data") or {}
            for o in data.get(list_key) or []:
                if str(o.get(id_field)) == oid:
                    o[status_field] = status
    _tiktok_cache_save()


def _tiktok_log(action: str, detail: str, name: str = "", person: str = "") -> None:
    """Ghi nhật ký thao tác để tab Nhật ký thay đổi thấy được ai đã làm gì."""
    try:
        import shadow
        with shadow._conn() as c:
            c.execute(
                "INSERT INTO tiktok_log (log_date, person, action, detail, "
                "campaign_name, created_at) VALUES (?,?,?,?,?,?)",
                (date.today().isoformat(), person or "Công cụ", action, detail,
                 name, datetime.now().isoformat(timespec="seconds")))
    except Exception as e:
        print(f"⚠️  Ghi nhật ký TikTok thất bại: {e}")


@app.route("/tiktok/<level>/<obj_id>/status", methods=["POST"])
@login_required
def tiktok_set_status_api(level, obj_id):
    """Bật/Tắt chiến dịch, nhóm quảng cáo hoặc quảng cáo (hiệu lực THẬT trên TikTok).

    level: campaign | adgroup | ad
    Body JSON: { advertiser_id, status: "ENABLE"|"DISABLE", name?, person? }
    """
    if level not in _TT_LEVELS:
        return jsonify({"ok": False, "error": f"Cấp không hợp lệ: {level}"}), 404
    body = request.json or {}
    adv = str(body.get("advertiser_id") or "").strip()
    status = (body.get("status") or "").strip().upper()
    name = (body.get("name") or "").strip()
    if not adv:
        return jsonify({"ok": False, "error": "Thiếu advertiser_id"}), 400

    res = tt_set_status(level, adv, [obj_id], status)
    if not res["ok"]:
        return jsonify(res), 400

    new_state = "on" if status == "ENABLE" else "off"
    _tiktok_patch_status(level, obj_id, new_state)
    label = _TT_LEVELS[level][2]
    _tiktok_log(("Bật " if status == "ENABLE" else "Tắt ") + label,
                f"Thực hiện từ công cụ · ID {obj_id}", name,
                (body.get("person") or "").strip())
    return jsonify({"ok": True, "status": new_state, "id": obj_id, "level": level})


@app.route("/tiktok/campaign/<campaign_id>/budget", methods=["POST"])
@login_required
def tiktok_set_budget_api(campaign_id):
    """Tăng/giảm ngân sách ngày của 1 chiến dịch TikTok (hiệu lực THẬT).

    Body JSON: { advertiser_id, factor: 0.5 | 1.3 ..., name?, person? }
    Tự dò đúng cấp: CBO sửa ở chiến dịch, ABO sửa từng nhóm QC đang bật.
    """
    body = request.json or {}
    adv = str(body.get("advertiser_id") or "").strip()
    try:
        factor = float(body.get("factor") or 0)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Hệ số không hợp lệ"}), 400
    if factor <= 0:
        return jsonify({"ok": False, "error": "Thiếu hệ số tăng/giảm"}), 400
    # Chặn thao tác quá tay: 1 lệnh không đổi quá 3 lần lên hoặc xuống dưới 1/4
    if not (0.25 <= factor <= 3.0):
        return jsonify({"ok": False, "error": "Mỗi lần chỉ đổi trong khoảng 0,25× đến 3×"}), 400

    import tiktok_fetcher
    res = tiktok_fetcher.scale_campaign_budget(adv, campaign_id, factor)
    if not res.get("ok"):
        return jsonify(res), 400

    pct = round((factor - 1) * 100)
    chi_tiet = " · ".join(f"{c['ten']}: {c['tu']:,.0f}đ → {c['den']:,.0f}đ"
                          for c in res.get("changes", []))
    _tiktok_log(f"{'Tăng' if pct > 0 else 'Giảm'} ngân sách {abs(pct)}%",
                f"Thực hiện từ công cụ · camp {campaign_id} · {chi_tiet}",
                (body.get("name") or "").strip(), (body.get("person") or "").strip())
    return jsonify(res)


@app.route("/tiktok/campaign/<campaign_id>/budget", methods=["GET"])
@login_required
def tiktok_get_budget_api(campaign_id):
    """Ngân sách ngày hiện tại của 1 chiến dịch (gộp nhóm QC nếu là ABO)."""
    import tiktok_fetcher
    camp = (tiktok_fetcher.fetch_campaign_budgets() or {}).get(str(campaign_id))
    if not camp:
        return jsonify({"ok": False, "error": "Không tìm thấy chiến dịch"}), 404
    if camp["budget_mode"] not in tiktok_fetcher._NO_BUDGET_MODES and camp["budget"] > 0:
        return jsonify({"ok": True, "level": "campaign", "budget": camp["budget"]})
    groups = [g for g in tiktok_fetcher.fetch_adgroups_of_campaign(
        camp["advertiser_id"], campaign_id) if g["operation_status"] == "ENABLE"]
    return jsonify({"ok": True, "level": "adgroup",
                    "budget": sum(g["budget"] for g in groups), "groups": groups})


@app.route("/doichung")
def doichung_page():
    """Trang ĐỐI CHỨNG quy tắc v3 — không có link trên nav, chỉ truy cập trực tiếp URL."""
    if not SHADOW_MODE:
        return redirect(url_for("overview_page"))
    return render_template("doichung.html", page="doichung",
                           refresh_hours=REFRESH_INTERVAL_HOURS)


@app.route("/tiktok-doichung")
@login_required
def tiktok_doichung_page():
    """ĐỐI CHỨNG TikTok — bản song sinh của /doichung (Facebook), cùng bộ quy tắc."""
    return render_template("doichung_tiktok.html", page="tiktok_doichung",
                           refresh_hours=REFRESH_INTERVAL_HOURS)


@app.route("/api/tiktok-shadow/summary")
@login_required
def tiktok_shadow_summary_api():
    import shadow_tiktok
    return jsonify({"ok": True, **shadow_tiktok.get_dashboard_data()})


@app.route("/api/tiktok-shadow/scan-now", methods=["POST"])
@login_required
def tiktok_shadow_scan_now_api():
    threading.Thread(target=tiktok_shadow_scan_job, kwargs={"trigger": "manual"},
                     daemon=True).start()
    return jsonify({"ok": True, "message": "Đang quét — F5 sau ~1-2 phút"})


@app.route("/api/shadow/summary")
def shadow_summary_api():
    if not SHADOW_MODE:
        return jsonify({"ok": False, "error": "SHADOW_MODE chưa bật trong .env"}), 404
    import shadow
    return jsonify({"ok": True, **shadow.get_dashboard_data()})


@app.route("/api/shadow/scan-now", methods=["POST"])
def shadow_scan_now_api():
    if not SHADOW_MODE:
        return jsonify({"ok": False, "error": "SHADOW_MODE chưa bật trong .env"}), 404
    threading.Thread(target=lambda: shadow_scan_job(trigger="manual"), daemon=True).start()
    return jsonify({"ok": True, "message": "Đang quét — F5 sau ~1-2 phút"})


@app.route("/api/shadow/review-now", methods=["POST"])
def shadow_review_now_api():
    if not SHADOW_MODE:
        return jsonify({"ok": False, "error": "SHADOW_MODE chưa bật trong .env"}), 404
    import shadow
    try:
        r = shadow.compute_daily_review()
        return jsonify({"ok": True, "review": r})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


# ─── Nạp tiền Ads (số dư nạp quảng cáo) ──────────────────────────────────────
# Gốc: công cụ chạy máy lẻ của Tùng gửi 28/07. Dữ liệu ở Postgres dùng chung.

@app.route("/nap-tien-ads")
def nap_tien_ads_page():
    return render_template("nap_tien_ads.html", page="nap_tien_ads",
                           refresh_hours=REFRESH_INTERVAL_HOURS)


@app.route("/api/nap-tien-ads")
def api_nap_tien_ads_state():
    import naptien_store as nt
    try:
        return jsonify({"ok": True, **nt.trang_thai()})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/nap-tien-ads/nap", methods=["POST"])
def api_nap_tien_ads_topup():
    import naptien_store as nt
    b = request.json or {}
    try:
        return jsonify({"ok": True, **nt.them_khoan_nap(
            b.get("ngay") or "", b.get("so_tien"), b.get("ghi_chu") or "", b.get("nguoi") or "")})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.route("/api/nap-tien-ads/sua-tong", methods=["POST"])
def api_nap_tien_ads_settotal():
    import naptien_store as nt
    try:
        return jsonify({"ok": True, **nt.sua_tong_nap((request.json or {}).get("tong"), "")})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.route("/api/nap-tien-ads/xoa/<int:topup_id>", methods=["DELETE"])
def api_nap_tien_ads_delete(topup_id):
    import naptien_store as nt
    try:
        return jsonify({"ok": True, **nt.xoa_khoan_nap(topup_id)})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.route("/api/nap-tien-ads/dong-bo", methods=["POST"])
def api_nap_tien_ads_sync():
    import naptien_store as nt
    try:
        return jsonify({"ok": True, **nt.dong_bo((request.json or {}).get("nguoi") or "")})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


# ─── Sổ công thức MKT (RIÊNG CEO) ─────────────────────────────────────────────
# Tab này chỉ CEO xem được: ngoài mật khẩu chung của app còn phải mở khoá bằng
# CT_PASSWORD riêng. Nav không hiện link với người chưa mở khoá.

CT_PASSWORD = os.getenv("CT_PASSWORD", "EyeplusCEO@@")


def ceo_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not session.get("ceo"):
            if request.path.startswith("/api/"):
                return jsonify({"ok": False, "error": "Mục này chỉ dành cho CEO"}), 403
            return redirect(url_for("cong_thuc_unlock", next=request.path))
        return f(*args, **kwargs)
    return wrapper


@app.route("/cong-thuc/mo-khoa", methods=["GET", "POST"])
def cong_thuc_unlock():
    error = None
    if request.method == "POST":
        if (request.form.get("password") or "").strip() == CT_PASSWORD:
            session["ceo"] = True
            session.permanent = True
            return redirect(request.args.get("next") or url_for("cong_thuc_page"))
        error = "Mật khẩu không đúng."
    return render_template("cong_thuc_unlock.html", error=error, page="cong_thuc")


@app.route("/cong-thuc/khoa-lai", methods=["GET", "POST"])
def cong_thuc_lock():
    session.pop("ceo", None)
    return redirect(url_for("overview_page"))


# Sổ công thức đã CHUYỂN sang app MKT (dữ liệu nằm ở Postgres, xem
# ChienluocKD/fb_chatbot/congthuc_store.py). Giữ route ở đây để ai còn lưu
# đường dẫn cũ thì được đưa sang đúng chỗ, không nhập hai nơi lệch nhau.
CT_URL_MKT = os.getenv("CT_URL_MKT", "https://mkt.kinhmateyeplus.com/app/cong-thuc")


@app.route("/cong-thuc")
@ceo_required
def cong_thuc_page():
    return redirect(CT_URL_MKT)


@app.route("/api/cong-thuc")
@ceo_required
def api_cong_thuc_list():
    import congthuc
    try:
        return jsonify({"ok": True, **congthuc.dashboard()})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/cong-thuc", methods=["POST"])
@ceo_required
def api_cong_thuc_create():
    import congthuc
    try:
        return jsonify({"ok": True, "ct": congthuc.create(request.json or {})})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/cong-thuc/<int:ct_id>", methods=["PUT"])
@ceo_required
def api_cong_thuc_update(ct_id):
    import congthuc
    try:
        return jsonify({"ok": True, "ct": congthuc.update(ct_id, request.json or {})})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/cong-thuc/<int:ct_id>", methods=["DELETE"])
@ceo_required
def api_cong_thuc_delete(ct_id):
    import congthuc
    congthuc.delete(ct_id)
    return jsonify({"ok": True})


@app.route("/api/cong-thuc/<int:ct_id>/links", methods=["POST"])
@ceo_required
def api_cong_thuc_links(ct_id):
    import congthuc
    body = request.json or {}
    return jsonify({"ok": True, "ct": congthuc.set_links(ct_id, body.get("links") or [])})


@app.route("/api/cong-thuc/<int:ct_id>/phan-quyet", methods=["POST"])
@ceo_required
def api_cong_thuc_verdict(ct_id):
    import congthuc
    body = request.json or {}
    try:
        r = congthuc.phan_quyet(ct_id, body.get("quyet_dinh") or "",
                                body.get("ghi_chu") or "", body.get("dieu_kien") or "")
        return jsonify({"ok": True, **r})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/cong-thuc/xuat")
@ceo_required
def api_cong_thuc_export():
    """Tải toàn bộ sổ về máy dạng JSON — dùng để sao lưu hoặc chuyển sang máy khác."""
    import congthuc
    data = congthuc.xuat_toan_bo()
    resp = Response(json.dumps(data, ensure_ascii=False, indent=1),
                    mimetype="application/json; charset=utf-8")
    resp.headers["Content-Disposition"] = \
        f"attachment; filename=so-cong-thuc-{date.today().isoformat()}.json"
    return resp


@app.route("/api/cong-thuc/nhap", methods=["POST"])
@ceo_required
def api_cong_thuc_import():
    import congthuc
    body = request.json or {}
    try:
        kq = congthuc.nhap_toan_bo(body.get("data") or body,
                                   bool(body.get("de_len")))
        return jsonify({"ok": True, **kq})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.route("/api/cong-thuc/<int:ct_id>/trang-thai", methods=["POST"])
@ceo_required
def api_cong_thuc_status(ct_id):
    import congthuc
    body = request.json or {}
    try:
        r = congthuc.doi_trang_thai(ct_id, body.get("trang_thai") or "",
                                    body.get("ghi_chu") or "",
                                    int(body.get("so_ngay") or 14))
        return jsonify({"ok": True, **r})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.route("/api/cong-thuc/<int:ct_id>/nhat-ky")
@ceo_required
def api_cong_thuc_log(ct_id):
    import congthuc
    ct = congthuc.get(ct_id)
    if not ct:
        return jsonify({"ok": False, "error": "Không thấy hồ sơ"}), 404
    return jsonify({"ok": True, "ma": ct["ma"], "ten": ct["ten"],
                    "log": congthuc.nhat_ky(ct_id)})


@app.route("/api/cong-thuc/<int:ct_id>/do")
@ceo_required
def api_cong_thuc_measure(ct_id):
    import congthuc
    ct = congthuc.get(ct_id)
    if not ct:
        return jsonify({"ok": False, "error": "Không thấy hồ sơ"}), 404
    return jsonify({"ok": True, "ct": ct, "do": congthuc.measure(ct)})


@app.route("/api/cong-thuc/ads")
@ceo_required
def api_cong_thuc_ads():
    import congthuc
    ngay = int(request.args.get("ngay", "14") or 14)
    ct_id = int(request.args.get("ct_id", "0") or 0)
    return jsonify({"ok": True, **congthuc.ads_chon(ngay, ct_id)})


@app.route("/api/cong-thuc/bang-hop-tuan")
@ceo_required
def api_cong_thuc_bang():
    import congthuc
    try:
        return jsonify({"ok": True, "rows": congthuc.bang_hop_tuan()})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/data")
def api_data():
    preset = request.args.get("preset", "").strip()
    frm = request.args.get("from", "").strip()
    to = request.args.get("to", "").strip()

    if preset and not (frm and to):
        frm, to = resolve_preset(preset)
    if not frm or not to:
        frm, to = resolve_preset("today")
    if not preset:
        preset = "custom"

    key = range_key(frm, to)
    with _lock:
        entry = _state_by_range.get(key)
        is_fresh = bool(entry and (datetime.now() - datetime.fromisoformat(entry["fetched_at"])).total_seconds() < CACHE_TTL_SEC)

    # Fetch nếu chưa có hoặc stale
    if not entry:
        # Synchronous fetch (block ~5-8s cho 6 TK)
        refresh_data(frm, to)
        with _lock:
            entry = _state_by_range.get(key)
    elif not is_fresh:
        # Stale-while-revalidate: trả cache cũ ngay, refresh ngầm
        threading.Thread(target=refresh_data, args=(frm, to), daemon=True).start()

    if not entry:
        return jsonify({
            "preset": preset, "date_from": frm, "date_to": to,
            "fetched_at": None, "errors": [],
            "summary": {"total": 0, "special": 0, "good": 0, "bad": 0, "skip": 0,
                        "keep": 0, "pause": 0, "spend_being_wasted": 0,
                        "spend_total": 0, "spend_good": 0},
            "special": [], "good": [], "bad": [], "skip": [],
        })

    data = list(entry.get("data") or [])
    # Tách paused ads ra section riêng
    active = [a for a in data if not a.get("is_paused")]
    paused = [a for a in data if a.get("is_paused")]

    # Phân loại ACTIVE ads theo grade
    special = [a for a in active if a.get("grade") == "special"]
    good = [a for a in active if a.get("grade") == "good"]
    bad = [a for a in active if a.get("grade") == "bad"]
    skip = [a for a in active if a.get("grade") == "skip"]

    spend_total = sum(float(a.get("spend") or 0) for a in data)
    spend_good = sum(float(a.get("spend") or 0) for a in special + good)
    spend_wasted = sum(float(a.get("spend") or 0) for a in bad)
    spend_paused = sum(float(a.get("spend") or 0) for a in paused)

    for lst in (special, good, bad, skip, paused):
        lst.sort(key=lambda a: -float(a.get("spend") or 0))

    return jsonify({
        "preset": preset,
        "date_from": entry["date_from"],
        "date_to": entry["date_to"],
        "fetched_at": entry["fetched_at"],
        "errors": entry.get("errors") or [],
        "summary": {
            "total": len(data),
            "active": len(active),
            "paused": len(paused),
            "special": len(special),
            "good": len(good),
            "bad": len(bad),
            "skip": len(skip),
            "keep": len(special) + len(good),
            "pause": len(bad),
            "spend_being_wasted": spend_wasted,
            "spend_total": spend_total,
            "spend_good": spend_good,
            "spend_paused": spend_paused,
        },
        "special": special,
        "good": good,
        "bad": bad,
        "skip": skip,
        "paused": paused,
    })


@app.route("/api/campaigns/<campaign_id>/status", methods=["POST"])
def api_campaign_status(campaign_id):
    """Pause hoặc Resume 1 CAMPAIGN (không phải ad).

    Đơn giản hơn pause ad-level — bypass policy check vì campaign-level
    không trigger ad creative revalidation.

    Body JSON: { "status": "PAUSED" | "ACTIVE", "bm": "BM1" | "BM2" | "BM3" }
    """
    body = request.json or {}
    new_status = (body.get("status") or "").strip().upper()
    bm = (body.get("bm") or "").strip().upper()
    if new_status not in ("PAUSED", "ACTIVE"):
        return jsonify({"ok": False, "error": "status phải là PAUSED hoặc ACTIVE"}), 400
    token = _token_for_bm(bm)
    if not token:
        return jsonify({"ok": False, "error": f"Thiếu FB_TOKEN_{bm}"}), 400
    result = _set_campaign_status(campaign_id, token, new_status)
    if not result["ok"]:
        return jsonify({
            "ok": False,
            "error": result["error"],
            "error_detail": result["error_detail"],
        }), 400
    return jsonify({"ok": True, "status": new_status, "campaign_id": campaign_id})


@app.route("/api/campaigns/<campaign_id>/duplicate", methods=["POST"])
def api_campaign_duplicate(campaign_id):
    """Nhân bản 1 campaign (deep copy cả adset + ad). Bản sao tạo ở trạng thái TẠM DỪNG.

    Body JSON: { "bm": "BM1" | "BM2" | "BM3" }
    """
    body = request.json or {}
    bm = (body.get("bm") or "").strip().upper()
    token = _token_for_bm(bm)
    if not token:
        return jsonify({"ok": False, "error": f"Thiếu FB_TOKEN_{bm}"}), 400
    try:
        r = requests.post(
            f"{FB_BASE_URL}/{campaign_id}/copies",
            data={"access_token": token, "deep_copy": "true", "status_option": "PAUSED"},
            timeout=90,
        )
        data = r.json()
    except Exception as e:
        return jsonify({"ok": False, "error": f"Request fail: {e}"}), 500
    if isinstance(data, dict) and "error" in data:
        return jsonify({"ok": False,
                        "error": data["error"].get("error_user_msg")
                        or data["error"].get("message", "unknown")}), 400
    new_id = (data.get("copied_campaign_id") or data.get("id") or "") if isinstance(data, dict) else ""
    return jsonify({"ok": True, "copied_campaign_id": new_id,
                    "note": "Bản sao tạo ở trạng thái TẠM DỪNG — vào FB Ads Manager chỉnh rồi bật"})


def _fb_do_budget_change(campaign_id: str, bm: str, token: str, pct, set_value):
    """Lõi đổi daily_budget của 1 campaign FB (CBO) theo % hoặc set tuyệt đối.
    Tách riêng để /api/campaigns/.../budget (đã biết bm) và
    /api/inbox/campaign/.../budget (tự dò bm) dùng chung 1 chỗ."""
    try:
        rg = requests.get(
            f"{FB_BASE_URL}/{campaign_id}",
            params={"access_token": token, "fields": "daily_budget,lifetime_budget,name"},
            timeout=15,
        )
        meta = rg.json()
    except Exception as e:
        return jsonify({"ok": False, "error": f"GET fail: {e}"}), 500
    if "error" in meta:
        return jsonify({"ok": False, "error": meta["error"].get("message")}), 400

    current = int(meta.get("daily_budget") or 0)
    if not current:
        # ABO: ngân sách nằm ở từng adset → đổi từng adset cùng tỉ lệ %
        return _abo_budget_change(campaign_id, meta.get("name", ""), bm, token, pct, set_value)

    if set_value is not None:
        try:
            new_val = int(float(set_value))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "set value không hợp lệ"}), 400
    elif pct is not None:
        try:
            new_val = int(round(current * (1 + float(pct) / 100)))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "pct không hợp lệ"}), 400
    else:
        return jsonify({"ok": False, "error": "phải cung cấp pct hoặc set"}), 400

    if new_val <= 0:
        return jsonify({"ok": False, "error": "Budget mới phải > 0"}), 400

    try:
        ru = requests.post(
            f"{FB_BASE_URL}/{campaign_id}",
            params={"access_token": token},
            data={"daily_budget": new_val},
            timeout=15,
        )
        res = ru.json() if ru.content else {}
    except Exception as e:
        return jsonify({"ok": False, "error": f"POST fail: {e}"}), 500
    if "error" in res:
        return jsonify({"ok": False, "error": res["error"].get("message")}), 400

    _log_budget_change(campaign_id, meta.get("name", ""), bm, current, new_val,
                        source="user_button", pct=pct if pct is not None else None)

    return jsonify({
        "ok": True,
        "campaign_id": campaign_id,
        "campaign_name": meta.get("name", ""),
        "old_budget": current,
        "new_budget": new_val,
        "pct_change": pct,
    })


@app.route("/api/campaigns/<campaign_id>/budget", methods=["POST"])
def api_campaign_budget(campaign_id):
    """Tăng/giảm daily_budget của 1 CAMPAIGN (CBO) theo % hoặc set tuyệt đối.

    Body JSON: { "bm": "BM1", "pct": 20 } hoặc { "bm": "BM1", "set": 150000 }

    Chỉ work khi campaign dùng CBO (Campaign Budget Optimization).
    Nếu campaign không có daily_budget (budget set ở adset), trả lỗi rõ.
    """
    body = request.json or {}
    bm = (body.get("bm") or "").strip().upper()
    pct = body.get("pct")
    set_value = body.get("set")
    token = _token_for_bm(bm)
    if not token:
        return jsonify({"ok": False, "error": f"Thiếu FB_TOKEN_{bm}"}), 400
    return _fb_do_budget_change(campaign_id, bm, token, pct, set_value)


def _abo_budget_change(campaign_id: str, campaign_name: str, bm: str, token: str,
                       pct, set_value):
    """Đổi ngân sách camp ABO: áp cùng % lên daily_budget của TỪNG adset còn sống.

    Không hỗ trợ `set` tuyệt đối (nhiều adset không biết chia thế nào).
    Log 1 entry tổng (old=Σ cũ, new=Σ mới) để budget-log/chart marker vẫn đúng.
    """
    if set_value is not None:
        return jsonify({
            "ok": False,
            "error": "Camp này dùng ngân sách cấp nhóm (ABO) — chỉ hỗ trợ tăng/giảm theo %, "
                     "không đặt số tuyệt đối.",
        }), 400
    if pct is None:
        return jsonify({"ok": False, "error": "phải cung cấp pct"}), 400
    try:
        pct = float(pct)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "pct không hợp lệ"}), 400

    try:
        rg = requests.get(
            f"{FB_BASE_URL}/{campaign_id}/adsets",
            params={"access_token": token,
                    "fields": "daily_budget,name,effective_status",
                    "limit": 100},
            timeout=20,
        )
        data = rg.json()
    except Exception as e:
        return jsonify({"ok": False, "error": f"GET adsets fail: {e}"}), 500
    if "error" in data:
        return jsonify({"ok": False, "error": data["error"].get("message")}), 400

    targets = [a for a in data.get("data", [])
               if int(a.get("daily_budget") or 0) > 0
               and a.get("effective_status") not in ("DELETED", "ARCHIVED")]
    if not targets:
        return jsonify({
            "ok": False,
            "error": "Camp không có daily_budget ở cả cấp camp lẫn adset "
                     "(có thể dùng lifetime_budget). Kiểm tra trong FB Ads Manager.",
        }), 400

    changed, failed = [], []
    old_total = new_total = 0
    for a in targets:
        cur = int(a["daily_budget"])
        new_val = int(round(cur * (1 + pct / 100)))
        if new_val <= 0:
            failed.append({"adset": a.get("name", a["id"]), "error": "budget mới ≤ 0"})
            continue
        try:
            ru = requests.post(
                f"{FB_BASE_URL}/{a['id']}",
                params={"access_token": token},
                data={"daily_budget": new_val},
                timeout=15,
            )
            res = ru.json() if ru.content else {}
        except Exception as e:
            failed.append({"adset": a.get("name", a["id"]), "error": str(e)})
            continue
        if "error" in res:
            failed.append({"adset": a.get("name", a["id"]),
                           "error": res["error"].get("message")})
            continue
        changed.append({"adset": a.get("name", a["id"]),
                        "old_budget": cur, "new_budget": new_val})
        old_total += cur
        new_total += new_val

    if changed:
        _log_budget_change(campaign_id, campaign_name, bm, old_total, new_total,
                           source="user_button", pct=pct)

    out = {
        "ok": bool(changed),
        "mode": "ABO",
        "campaign_id": campaign_id,
        "campaign_name": campaign_name,
        "adsets_changed": len(changed),
        "adsets_failed": failed,
        "old_budget": old_total,
        "new_budget": new_total,
        "pct_change": pct,
    }
    if failed:
        out["error"] = f"{len(failed)}/{len(targets)} adset lỗi: " + \
            "; ".join(f"{f['adset']} — {f['error']}" for f in failed[:3])
    return jsonify(out), (200 if changed else 400)


@app.route("/api/rules", methods=["GET"])
def api_rules_get():
    return jsonify({"rules": load_rules()})


@app.route("/api/rules", methods=["PUT"])
def api_rules_update():
    body = request.json or {}
    rules = body.get("rules")
    if not isinstance(rules, list):
        return jsonify({"ok": False, "error": "Body cần field 'rules' là list"}), 400
    # Validate basic schema
    for r in rules:
        if not isinstance(r, dict) or not r.get("id") or not r.get("name"):
            return jsonify({"ok": False, "error": "Mỗi rule cần id + name"}), 400
    save_rules(rules)
    return jsonify({"ok": True, "rules": load_rules()})


@app.route("/api/rules/reset", methods=["POST"])
def api_rules_reset():
    save_rules([dict(r) for r in DEFAULT_AUTO_PAUSE_RULES])
    return jsonify({"ok": True, "rules": load_rules()})


_daily_fetching: set = set()


def _refresh_daily_spend(frm: str, to: str) -> None:
    """Background refresh — single-flight per range."""
    key = range_key(frm, to)
    with _lock:
        if key in _daily_fetching:
            return
        _daily_fetching.add(key)
    try:
        res = fetch_daily_spend_by_tier(frm, to)
        with _lock:
            _daily_spend_by_range[key] = res
    except Exception as e:
        print(f"[spend-daily] refresh fail {key}: {e}")
    finally:
        with _lock:
            _daily_fetching.discard(key)


def _log_budget_change(campaign_id: str, campaign_name: str, bm: str,
                        old_budget: int, new_budget: int, source: str,
                        pct: float = None) -> None:
    """Append 1 entry vào budget_log.jsonl khi user/bot đổi budget."""
    try:
        entry = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "campaign_id": campaign_id,
            "campaign_name": campaign_name,
            "bm": bm,
            "old_budget": int(old_budget),
            "new_budget": int(new_budget),
            "delta": int(new_budget) - int(old_budget),
            "pct": round(float(pct), 1) if pct is not None else None,
            "source": source,
        }
        with BUDGET_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as e:
        print(f"⚠️  budget log fail: {e}")
    # Ghi thêm vào Postgres cho cột "Điều chỉnh gần nhất" (file jsonl ở trên
    # là cục bộ từng replica nên cột đọc không thấy — xem adjust_history.py).
    try:
        import adjust_history
        adjust_history.log_budget(campaign_id, campaign_name, pct=pct,
                                  delta=int(new_budget) - int(old_budget), source=source)
    except Exception as e:
        print(f"⚠️  adjust_history budget fail: {e}")


def _fetch_fb_budget_activities(campaign_id: str, account_id: str, token: str,
                                  frm: str, to: str) -> list:
    """Fetch lịch sử update_campaign_budget từ FB Activity Log.

    Trả list entries cùng shape với local log:
    {ts, campaign_id, old_budget, new_budget, delta, pct, source='fb_log'}.
    """
    if not (campaign_id and account_id and token):
        return []
    url = f"{FB_BASE_URL}/{account_id}/activities"
    params = {
        "access_token": token,
        "fields": "event_type,event_time,object_id,extra_data",
        "since": frm or "2026-01-01",
        "until": to or date.today().isoformat(),
        "limit": 500,
    }
    out = []
    next_url = url
    page = 0
    while next_url and page < 5:
        page += 1
        try:
            r = requests.get(next_url, params=params if page == 1 else None, timeout=20)
            data = r.json()
        except Exception:
            break
        if "error" in data:
            break
        for ev in data.get("data", []):
            if ev.get("event_type") != "update_campaign_budget":
                continue
            if ev.get("object_id") != campaign_id:
                continue
            try:
                extra = json.loads(ev.get("extra_data") or "{}")
                ov_blob = extra.get("old_value") or {}
                nv_blob = extra.get("new_value") or {}
                ov = int(ov_blob.get("old_value") or 0)
                nv = int(nv_blob.get("new_value") or 0)
                if not ov and not nv:
                    continue
                pct = round((nv - ov) / ov * 100, 1) if ov > 0 else None
                out.append({
                    "ts": ev.get("event_time") or "",
                    "campaign_id": campaign_id,
                    "old_budget": ov,
                    "new_budget": nv,
                    "delta": nv - ov,
                    "pct": pct,
                    "source": "fb_log",
                })
            except Exception:
                continue
        next_url = (data.get("paging") or {}).get("next") or ""
    return out


@app.route("/api/campaigns/<campaign_id>/budget-log")
def api_campaign_budget_log(campaign_id):
    """Lịch sử đổi budget: merge local app log + FB Activity Log.
    Cache 30min per (cid, range) để expand lần 2 cùng cam tức thì."""
    frm = request.args.get("from", "").strip()
    to = request.args.get("to", "").strip()

    cache_key = (campaign_id, frm, to)
    with _lock:
        cached = _budget_log_cache.get(cache_key)
    if cached and (datetime.now() - datetime.fromisoformat(cached["fetched_at"])).total_seconds() < BUDGET_LOG_CACHE_TTL_SEC:
        return jsonify({"ok": True, "campaign_id": campaign_id,
                        "entries": cached["entries"], "from_cache": True})

    # Local log
    entries = []
    if BUDGET_LOG.exists():
        try:
            for line in BUDGET_LOG.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                try:
                    e = json.loads(line)
                except Exception:
                    continue
                if e.get("campaign_id") != campaign_id:
                    continue
                ts_date = (e.get("ts") or "")[:10]
                if frm and ts_date < frm:
                    continue
                if to and ts_date > to:
                    continue
                entries.append(e)
        except Exception as e:
            print(f"⚠️  budget log read fail: {e}")

    # FB Activity Log — tìm BM/account của cam từ cache
    account_id = None
    bm = None
    for entry in _state_by_range.values():
        for a in entry.get("data") or []:
            if a.get("campaign_id") == campaign_id:
                account_id = a.get("account_id")
                bm = a.get("bm")
                break
        if account_id:
            break
    if account_id and bm:
        token = _token_for_bm(bm)
        try:
            fb_entries = _fetch_fb_budget_activities(campaign_id, account_id, token, frm, to)
            # Dedupe: bỏ FB entries có ts (đến phút) trùng với local entries
            local_ts_min = {(e.get("ts") or "")[:16] for e in entries}
            for fe in fb_entries:
                if fe["ts"][:16] in local_ts_min:
                    continue
                entries.append(fe)
        except Exception as e:
            print(f"⚠️  FB activities fail {campaign_id}: {e}")

    entries.sort(key=lambda x: x.get("ts", ""))

    # Save cache
    with _lock:
        _budget_log_cache[cache_key] = {
            "entries": entries,
            "fetched_at": datetime.now().isoformat(timespec="seconds"),
        }

    return jsonify({"ok": True, "campaign_id": campaign_id, "entries": entries})


@app.route("/api/campaigns/<campaign_id>/daily")
def api_campaign_daily(campaign_id):
    """Daily breakdown 1 campaign: spend, mess, cost/mess, ROAS, purchases."""
    preset = request.args.get("preset", "").strip()
    frm = request.args.get("from", "").strip()
    to = request.args.get("to", "").strip()
    bm = (request.args.get("bm") or "").strip().upper()
    if preset and not (frm and to):
        frm, to = resolve_preset(preset)
    if not frm or not to:
        frm, to = resolve_preset("7d")

    token = _token_for_bm(bm) if bm else ""
    if not token:
        for entry in _state_by_range.values():
            for a in entry.get("data") or []:
                if a.get("campaign_id") == campaign_id and a.get("bm"):
                    token = _token_for_bm(a["bm"])
                    if token:
                        break
            if token:
                break
    if not token:
        return jsonify({"ok": False, "error": "Không tìm được BM/token cho campaign"}), 400

    from fetcher import MSG_ACTION, PURCHASE_TYPES, AD_VAT_RATE
    try:
        r = requests.get(
            f"{FB_BASE_URL}/{campaign_id}/insights",
            params={
                "access_token": token,
                "fields": "spend,actions,purchase_roas",
                "time_range": f'{{"since":"{frm}","until":"{to}"}}',
                "time_increment": "1",
                "limit": 500,
            }, timeout=30)
        data = r.json()
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    if "error" in data:
        return jsonify({"ok": False, "error": data["error"].get("message", "?")}), 400

    rows = []
    for row in data.get("data", []):
        d = row.get("date_start")
        if not d:
            continue
        spend_vat = float(row.get("spend") or 0) * (1 + AD_VAT_RATE)
        actions = row.get("actions") or []
        mess = next((int(a.get("value", 0) or 0)
                     for a in actions if a.get("action_type") == MSG_ACTION), 0)
        purchases = sum(int(a.get("value") or 0) for a in actions
                        if a.get("action_type") in PURCHASE_TYPES)
        roas_data = row.get("purchase_roas") or []
        roas_raw = next((float(rr.get("value") or 0)
                         for rr in roas_data if rr.get("action_type") == "omni_purchase"), 0.0)
        roas = roas_raw / (1 + AD_VAT_RATE) if roas_raw > 0 else 0.0
        rows.append({
            "date": d,
            "spend": round(spend_vat),
            "mess": mess,
            "cost_per_mess": round(spend_vat / mess) if mess > 0 else 0,
            "roas": round(roas, 2),
            "purchases": purchases,
        })
    rows.sort(key=lambda x: x["date"])
    return jsonify({
        "ok": True,
        "campaign_id": campaign_id,
        "date_from": frm, "date_to": to,
        "dates": [r["date"] for r in rows],
        "spend": [r["spend"] for r in rows],
        "messages": [r["mess"] for r in rows],
        "cost_per_mess": [r["cost_per_mess"] for r in rows],
        "roas": [r["roas"] for r in rows],
        "purchases": [r["purchases"] for r in rows],
    })


@app.route("/api/fb-vung-daily")
@login_required
def api_fb_vung_daily():
    """Chi FB + %chi/DT theo NGÀY theo VÙNG — đọc thẳng kho, không gọi Facebook API."""
    frm = request.args.get("from", "").strip()
    to = request.args.get("to", "").strip()
    preset = request.args.get("preset", "").strip()
    if preset and not (frm and to):
        frm, to = resolve_preset(preset)
    if not frm or not to:
        frm, to = resolve_preset("7d")
    try:
        return jsonify(sang_liec.vung_daily(frm, to))
    except Exception as e:
        return jsonify({"error": str(e), "dates": [], "vung": {}}), 200


@app.route("/api/cost-per-mess-daily")
def api_cost_per_mess_daily():
    """Line chart: giá/mess theo ngày trong range. SWR + parallel 6 TK."""
    preset = request.args.get("preset", "").strip()
    frm = request.args.get("from", "").strip()
    to = request.args.get("to", "").strip()
    if preset and not (frm and to):
        frm, to = resolve_preset(preset)
    if not frm or not to:
        frm, to = resolve_preset("7d")

    key = range_key(frm, to)
    with _lock:
        entry = _daily_cpm_by_range.get(key)
        is_fresh = bool(entry and (datetime.now() - datetime.fromisoformat(entry["fetched_at"])).total_seconds() < CACHE_TTL_SEC)

    def _fetch_with_retail(frm_, to_):
        """Fetch FB cpm + retail revenue song song."""
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=2) as ex:
            cpm_fut = ex.submit(fetch_daily_cost_per_mess, frm_, to_)
            retail_fut = ex.submit(fetch_daily_retail_revenue, frm_, to_)
            cpm_res = cpm_fut.result()
            retail_res = retail_fut.result()
        retail_map = dict(zip(retail_res.get("dates", []), retail_res.get("retail", [])))
        cpm_res["retail"] = [retail_map.get(d, 0) for d in cpm_res.get("dates", [])]
        cpm_res["total_retail"] = retail_res.get("total_retail", 0)
        return cpm_res

    if not entry:
        try:
            res = _fetch_with_retail(frm, to)
        except Exception as e:
            return jsonify({"ok": False, "error": str(e), "dates": [], "cost_per_mess": []}), 200
        with _lock:
            _daily_cpm_by_range[key] = res
        entry = res
    elif not is_fresh:
        def _bg():
            try:
                res = _fetch_with_retail(frm, to)
                with _lock:
                    _daily_cpm_by_range[key] = res
            except Exception as e:
                print(f"[cpm-daily] bg fail: {e}")
        threading.Thread(target=_bg, daemon=True).start()

    return jsonify({
        "ok": True,
        "date_from": frm, "date_to": to,
        **{k: entry.get(k) for k in ("dates", "spend", "messages", "revenue",
                                       "cost_per_mess", "roas", "retail",
                                       "avg_cost_per_mess", "avg_roas",
                                       "total_spend", "total_mess", "total_revenue",
                                       "total_retail")},
        "fetched_at": entry["fetched_at"],
    })


@app.route("/api/spend-daily")
def api_spend_daily():
    """Stacked bar: chi TOFU/BOFU theo ngày. Stale-while-revalidate."""
    preset = request.args.get("preset", "").strip()
    frm = request.args.get("from", "").strip()
    to = request.args.get("to", "").strip()
    if preset and not (frm and to):
        frm, to = resolve_preset(preset)
    if not frm or not to:
        frm, to = resolve_preset("7d")

    key = range_key(frm, to)
    with _lock:
        entry = _daily_spend_by_range.get(key)
        is_fresh = bool(entry and (datetime.now() - datetime.fromisoformat(entry["fetched_at"])).total_seconds() < CACHE_TTL_SEC)

    if not entry:
        # Lần đầu — phải block fetch
        try:
            res = fetch_daily_spend_by_tier(frm, to)
        except Exception as e:
            return jsonify({"ok": False, "error": str(e),
                            "dates": [], "tofu": [], "bofu": []}), 200
        with _lock:
            _daily_spend_by_range[key] = res
        entry = res
    elif not is_fresh:
        # Stale — trả cache cũ + refresh ngầm
        threading.Thread(target=_refresh_daily_spend, args=(frm, to), daemon=True).start()

    return jsonify({
        "ok": True,
        "date_from": frm,
        "date_to": to,
        "dates": entry["dates"],
        "scale": entry.get("scale", entry.get("tofu", [])),
        "giu": entry.get("giu", []),
        "tat": entry.get("tat", entry.get("bofu", [])),
        # backward-compat
        "tofu": entry.get("tofu", []),
        "bofu": entry.get("bofu", []),
        "errors": entry.get("errors") or [],
        "fetched_at": entry["fetched_at"],
        "stale": not is_fresh,
    })


# ─── AI Chatbot ───────────────────────────────────────────────────────────
_anthropic_client = None


def _get_anthropic_client():
    """Lazy-init Anthropic client. None nếu chưa setup ANTHROPIC_API_KEY."""
    global _anthropic_client
    if _anthropic_client is not None:
        return _anthropic_client
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not key:
        return None
    try:
        import anthropic
        _anthropic_client = anthropic.Anthropic(api_key=key)
        return _anthropic_client
    except Exception as e:
        print(f"⚠️  Anthropic client init failed: {e}")
        return None


def _build_chat_context(preset: str = "", frm: str = "", to: str = "") -> str:
    """Trả snapshot dữ liệu dashboard theo range user đang xem.
    Ưu tiên: (frm,to) → preset → latest cached range → today.
    Nếu cache miss và phải fetch sync (block ~10-15s).
    """
    if preset and not (frm and to):
        frm, to = resolve_preset(preset)

    # Nếu client không gửi range info, fallback dùng range MỚI NHẤT đã fetch
    # (thường là range user đang xem trên UI — vì frontend tự fetch lúc load).
    if not frm or not to:
        with _lock:
            entries = [(k, v) for k, v in _state_by_range.items() if v.get("fetched_at")]
        if entries:
            entries.sort(key=lambda kv: kv[1]["fetched_at"], reverse=True)
            latest = entries[0][1]
            frm, to = latest["date_from"], latest["date_to"]
            print(f"[chat] No range from client → fallback latest cache {frm}→{to}")
        else:
            frm, to = resolve_preset("today")

    key = range_key(frm, to)
    entry = _state_by_range.get(key)
    if not entry:
        try:
            refresh_data(frm, to)
            entry = _state_by_range.get(key)
        except Exception as e:
            return f"Cache miss + fetch fail cho range {frm}→{to}: {e}"
    if not entry:
        return f"Không có data cho range {frm}→{to}."

    ads = entry.get("data") or []
    cfg = get_config()

    total = len(ads)
    active = [a for a in ads if not a.get("is_paused")]
    paused = [a for a in ads if a.get("is_paused")]
    bad = [a for a in ads if a.get("grade") == "bad" and not a.get("is_paused")]
    good = [a for a in ads if a.get("grade") in ("good", "special") and not a.get("is_paused")]

    spend_total = sum(float(a.get("spend") or 0) for a in ads)
    spend_bad = sum(float(a.get("spend") or 0) for a in bad)
    spend_good = sum(float(a.get("spend") or 0) for a in good)

    # Top 10 ads đốt nhiều
    bad_sorted = sorted(bad, key=lambda a: -float(a.get("spend") or 0))[:10]
    good_sorted = sorted(good, key=lambda a: -float(a.get("spend") or 0))[:5]

    def _ad_line(a):
        act = (a.get("account_id") or "").replace("act_", "")
        cid = a.get("campaign_id") or ""
        url = f"https://www.facebook.com/adsmanager/manage/adsets?act={act}&selected_campaign_ids={cid}" if act and cid else ""
        return (f"- [{a.get('tier','?').upper()}] {a.get('campaign_name','?')[:80]} | "
                f"chi {int(a.get('spend',0)):,}đ | mess {a.get('messages',0)} | "
                f"giá/mess {int(a.get('cost_per_message',0)):,}đ | ROAS {a.get('roas',0):.2f} | "
                f"TK {a.get('account','?')} ({a.get('bm','?')}) | "
                f"camp_id={cid} | url={url}")

    # Số ngày trong range để bot không nhầm "hôm nay" với "7 ngày"
    try:
        d1 = date.fromisoformat(entry.get('date_from'))
        d2 = date.fromisoformat(entry.get('date_to'))
        days = (d2 - d1).days + 1
    except Exception:
        days = 1
    range_label = "hôm nay" if days == 1 and entry.get('date_to') == date.today().isoformat() else f"{days} ngày ({entry.get('date_from')} → {entry.get('date_to')})"

    lines = [
        f"## Snapshot Eye Plus FB Ads — KHOẢNG {range_label.upper()}",
        f"",
        f"**Tổng quan**:",
        f"- Tổng ads: {total} (active {len(active)}, paused {len(paused)})",
        f"- Tổng chi (đã VAT 10%): {int(spend_total):,}đ",
        f"- Chi vào ad XẤU (đốt): {int(spend_bad):,}đ ({int(spend_bad/spend_total*100) if spend_total else 0}%)",
        f"- Chi vào ad TỐT: {int(spend_good):,}đ ({int(spend_good/spend_total*100) if spend_total else 0}%)",
        f"",
        f"**Ngưỡng KPI hiện tại**:",
        f"- TOFU (tên có GC/CT1/CT2): mess ≤ {cfg['tofu_mess_max']:,}đ (min spend {cfg['tofu_min_spend']:,}đ)",
        f"- BOFU (còn lại): mess ≤ {cfg['bofu_mess_max']:,}đ VÀ ROAS ≥ {cfg['bofu_roas_min']} (min spend {cfg['bofu_min_spend']:,}đ)",
        f"",
        f"**Top 10 ad đang ĐỐT nhiều nhất (active, đang flag XẤU)**:",
    ]
    lines.extend(_ad_line(a) for a in bad_sorted)
    lines.append("")
    lines.append("**Top 5 ad TỐT (đặc biệt + good)**:")
    lines.extend(_ad_line(a) for a in good_sorted)

    return "\n".join(lines)


CHAT_SYSTEM_PROMPT = """Bạn là trợ lý phân tích FB Ads của Eye Plus (chuỗi mắt kính, 14 cửa hàng HN/HCM/HP/BN).

Bối cảnh kinh doanh:
- Phòng MKT chạy 6 tài khoản FB Ads qua 3 BM. Mục tiêu: tin nhắn (mess) → CSKH chốt đơn.
- TOFU (top of funnel): cam có "GC" hoặc "CT1"/"CT2" trong tên → mục tiêu rẻ tin nhắn, không cần ROAS cao.
- BOFU (bottom of funnel): còn lại → bắt buộc ROAS đủ cao.
- KHÔNG có khái niệm "MOFU" trong hệ thống này — chỉ TOFU và BOFU.
- Auto-scan rule chạy mỗi 8h flag ad chi > 200K mà không đạt KPI để đề xuất tắt.

Quy tắc trả lời:
1. NGẮN GỌN, vào thẳng vấn đề. Dùng bullet/bảng khi cần. Không lảm nhảm.
2. **Snapshot dưới đây là DỮ LIỆU HIỆN TẠI cho range đã ghi rõ ở header.**
   Nếu user hỏi range khác với snapshot, dùng ĐÚNG range trong snapshot — KHÔNG nói "không có data" nếu user request range = range snapshot.
   Vd: snapshot là 3 NGÀY (24-26/5) → user hỏi "3 ngày qua" → trả lời từ snapshot, không kêu thiếu data.
3. **Bỏ qua các câu trả lời cũ trong conversation history nếu nó nói thiếu data** — snapshot mới đã có data, refresh hiểu biết.
4. Dữ liệu CHÍNH XÁC từ snapshot — không bịa số.
5. Tiền: dấu phẩy hàng nghìn + đ. Phần trăm: làm tròn %.
6. **KHI NHẮC TÊN CAMPAIGN, LUÔN dùng markdown link** với `url=` của cam đó từ snapshot:
   `[Tên campaign](url-fb-ads-manager)` → user click ra Ads Manager ngay.
7. Khi user yêu cầu hành động (tắt cam, bật lại, tăng/giảm budget %), DÙNG TOOL tương ứng.
   - Trước khi gọi tool, confirm 1 câu ngắn: "Em tắt cam X nhé?" (trừ khi user đã rõ "tắt ngay").
   - Sau khi tool chạy xong, báo lại kết quả 1 câu.
8. Không nhắc lại snapshot — chỉ trả lời câu hỏi.
"""


# ─── Chatbot tools ──────────────────────────────────────────────────────
CHAT_TOOLS = [
    {
        "name": "pause_campaign",
        "description": "Tắt 1 FB Ads campaign. Chỉ gọi khi user xác nhận muốn tắt.",
        "input_schema": {
            "type": "object",
            "properties": {
                "campaign_id": {"type": "string", "description": "Campaign ID (18 chữ số)"},
                "bm": {"type": "string", "enum": ["BM1", "BM2", "BM3"],
                       "description": "Business Manager của cam (lấy từ snapshot)"},
                "reason": {"type": "string", "description": "Lý do tắt — short"},
            },
            "required": ["campaign_id", "bm"],
        },
    },
    {
        "name": "resume_campaign",
        "description": "Bật lại 1 campaign đã tắt.",
        "input_schema": {
            "type": "object",
            "properties": {
                "campaign_id": {"type": "string"},
                "bm": {"type": "string", "enum": ["BM1", "BM2", "BM3"]},
            },
            "required": ["campaign_id", "bm"],
        },
    },
    {
        "name": "adjust_campaign_budget",
        "description": "Tăng/giảm daily_budget của campaign theo %. pct=20 = +20%, pct=-30 = -30%. Chỉ work cho campaign CBO.",
        "input_schema": {
            "type": "object",
            "properties": {
                "campaign_id": {"type": "string"},
                "bm": {"type": "string", "enum": ["BM1", "BM2", "BM3"]},
                "pct": {"type": "number", "description": "Phần trăm thay đổi (-50 đến +200)"},
            },
            "required": ["campaign_id", "bm", "pct"],
        },
    },
]


def _execute_chat_tool(name: str, args: dict) -> dict:
    """Execute chatbot tool. Trả {ok, message, detail}."""
    bm = (args.get("bm") or "").strip().upper()
    cid = (args.get("campaign_id") or "").strip()
    if not cid:
        return {"ok": False, "message": "Thiếu campaign_id"}
    token = _token_for_bm(bm)
    if not token:
        return {"ok": False, "message": f"Không tìm thấy FB_TOKEN_{bm}"}

    if name == "pause_campaign":
        r = _set_campaign_status(cid, token, "PAUSED")
        return {"ok": r["ok"],
                "message": "Đã tắt campaign" if r["ok"] else f"Tắt fail: {r.get('error','?')}"}

    if name == "resume_campaign":
        r = _set_campaign_status(cid, token, "ACTIVE")
        return {"ok": r["ok"],
                "message": "Đã bật campaign" if r["ok"] else f"Bật fail: {r.get('error','?')}"}

    if name == "adjust_campaign_budget":
        pct = args.get("pct")
        try:
            pct = float(pct)
        except (TypeError, ValueError):
            return {"ok": False, "message": "pct không hợp lệ"}
        # Lấy daily_budget hiện tại
        try:
            rg = requests.get(f"{FB_BASE_URL}/{cid}",
                              params={"access_token": token, "fields": "daily_budget,name"},
                              timeout=15)
            meta = rg.json()
        except Exception as e:
            return {"ok": False, "message": f"GET fail: {e}"}
        if "error" in meta:
            return {"ok": False, "message": meta["error"].get("message", "?")}
        current = int(meta.get("daily_budget") or 0)
        if not current:
            return {"ok": False,
                    "message": "Campaign không có daily_budget (chưa bật CBO). Hãy bật CBO rồi thử lại."}
        new_val = int(round(current * (1 + pct / 100)))
        if new_val <= 0:
            return {"ok": False, "message": "Budget mới phải > 0"}
        try:
            ru = requests.post(f"{FB_BASE_URL}/{cid}",
                               params={"access_token": token},
                               data={"daily_budget": new_val}, timeout=15)
            if ru.status_code >= 400:
                return {"ok": False, "message": ru.json().get("error", {}).get("message", "?")}
        except Exception as e:
            return {"ok": False, "message": f"POST fail: {e}"}
        _log_budget_change(cid, meta.get("name", ""), bm, current, new_val,
                            source="chat_tool", pct=pct)
        return {"ok": True,
                "message": f"Đã đổi budget: {current:,}đ → {new_val:,}đ ({'+' if pct>=0 else ''}{pct:.0f}%)"}

    return {"ok": False, "message": f"Tool không hợp lệ: {name}"}


@app.route("/api/chat", methods=["POST"])
def api_chat():
    """Streaming SSE chat với Claude. Auto-inject snapshot data làm context."""
    client = _get_anthropic_client()
    if not client:
        return jsonify({"ok": False, "error": "ANTHROPIC_API_KEY chưa cấu hình"}), 500

    body = request.get_json(silent=True) or {}
    history = body.get("messages") or []  # list of {role, content}
    user_msg = (body.get("user_message") or "").strip()
    model_in = (body.get("model") or "").strip()
    # Range context — từ UI hiện tại (preset hoặc from/to custom)
    preset = (body.get("preset") or "").strip()
    frm = (body.get("from") or "").strip()
    to = (body.get("to") or "").strip()
    # Whitelist: chỉ cho phép 1 model — Sonnet (bỏ Opus để tiết kiệm chi phí)
    ALLOWED_MODELS = {
        "sonnet": "claude-sonnet-4-6",
    }
    model = ALLOWED_MODELS.get(model_in, "claude-sonnet-4-6")
    if not user_msg:
        return jsonify({"ok": False, "error": "Thiếu user_message"}), 400

    # Snapshot data — theo range user đang xem
    snapshot = _build_chat_context(preset=preset, frm=frm, to=to)

    # Build messages
    messages = []
    for m in history[-20:]:  # limit 20 turn gần nhất
        if m.get("role") in ("user", "assistant") and m.get("content"):
            messages.append({"role": m["role"], "content": str(m["content"])})
    messages.append({"role": "user", "content": user_msg})

    def event_stream():
        try:
            current_messages = list(messages)
            total_in = total_out = total_cache_read = total_cache_write = 0
            # Tool use loop: tối đa 4 lượt (tránh infinite loop)
            for hop in range(4):
                with client.messages.stream(
                    model=model,
                    max_tokens=2048,
                    system=[
                        {"type": "text", "text": CHAT_SYSTEM_PROMPT},
                        {"type": "text", "text": snapshot, "cache_control": {"type": "ephemeral"}},
                    ],
                    tools=CHAT_TOOLS,
                    messages=current_messages,
                ) as stream:
                    for text in stream.text_stream:
                        yield f"data: {json.dumps({'type': 'delta', 'text': text})}\n\n"
                    final = stream.get_final_message()

                u = final.usage
                total_in += u.input_tokens
                total_out += u.output_tokens
                total_cache_read += getattr(u, "cache_read_input_tokens", 0) or 0
                total_cache_write += getattr(u, "cache_creation_input_tokens", 0) or 0

                # Có tool_use không?
                tool_uses = [b for b in final.content if b.type == "tool_use"]
                if not tool_uses or final.stop_reason != "tool_use":
                    break

                # Push assistant turn (must include tool_use blocks)
                current_messages.append({
                    "role": "assistant",
                    "content": [b.model_dump() for b in final.content],
                })

                # Execute mỗi tool
                tool_results = []
                for tu in tool_uses:
                    yield f"data: {json.dumps({'type': 'tool_call', 'name': tu.name, 'input': tu.input})}\n\n"
                    res = _execute_chat_tool(tu.name, tu.input or {})
                    yield f"data: {json.dumps({'type': 'tool_result', 'name': tu.name, 'ok': res['ok'], 'message': res.get('message','')})}\n\n"
                    tool_results.append({
                        "type": "tool_result",
                        "tool_use_id": tu.id,
                        "content": json.dumps(res, ensure_ascii=False),
                        "is_error": not res["ok"],
                    })
                current_messages.append({"role": "user", "content": tool_results})
                # Lặp lại — Claude sẽ thấy kết quả tool + trả lời tiếp

            done_payload = {
                "type": "done",
                "usage": {"in": total_in, "out": total_out,
                          "cache_read": total_cache_read, "cache_write": total_cache_write},
            }
            yield f"data: {json.dumps(done_payload)}\n\n"
        except Exception as e:
            import traceback
            traceback.print_exc()
            yield f"data: {json.dumps({'type': 'error', 'error': str(e)})}\n\n"

    return Response(stream_with_context(event_stream()), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.route("/api/chat/health", methods=["GET"])
def api_chat_health():
    """Check chatbot enabled không."""
    client = _get_anthropic_client()
    return jsonify({"enabled": client is not None})


# ─── ──────────────────────────────────────────────────────────────────────


@app.route("/api/version", methods=["GET"])
def api_version():
    """Trả version + update state. UI dùng để show banner."""
    return jsonify({
        "version": APP_VERSION,
        "github_repo": GITHUB_REPO,
        "update": _UPDATE_STATE,
    })


@app.route("/api/version/check-now", methods=["POST"])
def api_version_check_now():
    """Force check ngay không đợi scheduler."""
    return jsonify(check_for_update())


@app.route("/api/auto-pause/log", methods=["GET"])
def api_auto_pause_log():
    """Trả danh sách run gần nhất từ auto_pause_log.jsonl."""
    limit = int(request.args.get("limit", "30"))
    entries = _read_auto_pause_log(limit)
    next_run_at = None
    with _lock:
        last_ts = None
        for e in entries:
            if e.get("trigger") == "scheduler":
                last_ts = e.get("ts")
                break
    if last_ts:
        try:
            last_dt = datetime.fromisoformat(last_ts)
            next_dt = last_dt + timedelta(hours=AUTO_PAUSE_INTERVAL_HOURS)
            next_run_at = next_dt.isoformat(timespec="seconds")
        except Exception:
            pass
    return jsonify({
        "interval_hours": AUTO_PAUSE_INTERVAL_HOURS,
        "lookback_days": AUTO_PAUSE_LOOKBACK_DAYS,
        "enabled": os.environ.get("ENABLE_AUTO_PAUSE", "true").lower() == "true",
        "next_scheduled_at": next_run_at,
        "runs": entries,
    })


@app.route("/api/auto-pause/trigger", methods=["POST"])
def api_auto_pause_trigger():
    """Trigger auto-scan job ngay lập tức (manual)."""
    result = auto_scan_job(trigger="manual")
    return jsonify({"ok": True, "result": result})


@app.route("/refresh", methods=["POST"])
def trigger_refresh():
    preset = request.args.get("preset", "today")
    frm = request.args.get("from", "")
    to = request.args.get("to", "")
    if frm and to:
        threading.Thread(target=refresh_data, args=(frm, to), daemon=True).start()
    else:
        f, t = resolve_preset(preset)
        threading.Thread(target=refresh_data, args=(f, t), daemon=True).start()
    return jsonify({"ok": True, "msg": "Đang refresh..."})


# ── MKT Team Reports ──────────────────────────────────────────────────────────

@app.route("/reports")
@login_required
def reports_hub():
    return render_template("report_hub.html", page="reports",
                           members=rpt.get_members())


@app.route("/reports/daily", methods=["GET", "POST"])
@login_required
def reports_daily():
    members = rpt.get_members()
    today = date.today().isoformat()
    saved = False
    existing = None
    sel_member = request.args.get("member") or (members[0] if members else "")
    sel_date = request.args.get("date", today)

    if request.method == "POST":
        member = request.form.get("member", "").strip()
        rep_date = request.form.get("report_date", today)
        rpt.save_daily(
            member=member,
            date=rep_date,
            q1=request.form.get("q1", ""),
            q2=request.form.get("q2", ""),
            q3=request.form.get("q3", ""),
            q4=request.form.get("q4", ""),
            unfinished=request.form.get("unfinished", ""),
            tomorrow_plan=request.form.get("tomorrow_plan", ""),
            blockers=request.form.get("blockers", ""),
        )
        saved = True
        sel_member = member
        sel_date = rep_date

    existing = rpt.get_daily(sel_member, sel_date)
    return render_template("report_daily.html", page="reports",
                           members=members, today=today,
                           sel_member=sel_member, sel_date=sel_date,
                           existing=existing, saved=saved)


@app.route("/reports/weekly", methods=["GET", "POST"])
@login_required
def reports_weekly():
    members = rpt.get_members()
    # Monday của tuần hiện tại
    today_d = date.today()
    monday = (today_d - timedelta(days=today_d.weekday())).isoformat()
    saved = False
    sel_member = request.args.get("member") or (members[0] if members else "")
    sel_week = request.args.get("week", monday)

    if request.method == "POST":
        member = request.form.get("member", "").strip()
        week_start = request.form.get("week_start", monday)
        rpt.save_weekly(
            member=member,
            week_start=week_start,
            done_items=request.form.get("done_items", ""),
            pending_items=request.form.get("pending_items", ""),
            priorities=request.form.get("priorities", ""),
            lessons=request.form.get("lessons", ""),
            support_needed=request.form.get("support_needed", ""),
        )
        saved = True
        sel_member = member
        sel_week = week_start

    existing = rpt.get_weekly(sel_member, sel_week)
    return render_template("report_weekly.html", page="reports",
                           members=members, monday=monday,
                           sel_member=sel_member, sel_week=sel_week,
                           existing=existing, saved=saved)


@app.route("/reports/monthly", methods=["GET", "POST"])
@login_required
def reports_monthly():
    members = rpt.get_members()
    this_month = date.today().strftime("%Y-%m")
    saved = False
    sel_member = request.args.get("member") or (members[0] if members else "")
    sel_month = request.args.get("month", this_month)

    if request.method == "POST":
        member = request.form.get("member", "").strip()
        rep_month = request.form.get("report_month", this_month)
        rpt.save_monthly(
            member=member,
            month=rep_month,
            kpis=request.form.get("kpis", ""),
            highlights=request.form.get("highlights", ""),
            challenges=request.form.get("challenges", ""),
            next_month_plan=request.form.get("next_month_plan", ""),
            support_needed=request.form.get("support_needed", ""),
        )
        saved = True
        sel_member = member
        sel_month = rep_month

    existing = rpt.get_monthly(sel_member, sel_month)
    return render_template("report_monthly.html", page="reports",
                           members=members, this_month=this_month,
                           sel_member=sel_member, sel_month=sel_month,
                           existing=existing, saved=saved)


@app.route("/reports/overview")
@login_required
def reports_overview():
    members = rpt.get_members()
    today = date.today().isoformat()
    today_d = date.today()
    monday = (today_d - timedelta(days=today_d.weekday())).isoformat()
    this_month = today_d.strftime("%Y-%m")

    tab = request.args.get("tab", "daily")
    sel_date = request.args.get("date", today)
    sel_week = request.args.get("week", monday)
    sel_month = request.args.get("month", this_month)

    daily_reports = rpt.get_daily_all(sel_date)
    weekly_reports = rpt.get_weekly_all(sel_week)
    monthly_reports = rpt.get_monthly_all(sel_month)

    return render_template("reports_overview.html", page="reports",
                           members=members, today=today, monday=monday,
                           this_month=this_month, tab=tab,
                           sel_date=sel_date, sel_week=sel_week, sel_month=sel_month,
                           daily_reports=daily_reports,
                           weekly_reports=weekly_reports,
                           monthly_reports=monthly_reports)


@app.route("/api/reports/members", methods=["GET"])
@login_required
def api_reports_members_get():
    return jsonify({"members": rpt.get_members()})


@app.route("/api/reports/members/add", methods=["POST"])
@login_required
def api_reports_members_add():
    name = (request.json or {}).get("name", "").strip()
    if not name:
        return jsonify({"ok": False, "error": "Tên không được để trống"}), 400
    rpt.add_member(name)
    return jsonify({"ok": True, "members": rpt.get_members()})


@app.route("/api/reports/members/remove", methods=["POST"])
@login_required
def api_reports_members_remove():
    name = (request.json or {}).get("name", "").strip()
    if not name:
        return jsonify({"ok": False, "error": "Tên không hợp lệ"}), 400
    rpt.remove_member(name)
    return jsonify({"ok": True, "members": rpt.get_members()})


# ─── Ads Change Log ───────────────────────────────────────────────────────────

def _parse_person(campaign_name: str) -> str:
    """Phát hiện người thực hiện từ tên campaign."""
    n = campaign_name.lower()
    if "_tng_" in n or "- tng -" in n or " tng " in n or n.startswith("tng"):
        return "Tùng"
    if "_dat_" in n or "- dat -" in n or " dat " in n or "/dat/" in n:
        return "Đạt"
    if "_ha_" in n or "- ha -" in n or " ha " in n or "_hà_" in n:
        return "Hà"
    if "_thg_" in n or "- thg -" in n or " thg " in n or "_thắng_" in n or "- thắng -" in n or " thắng " in n:
        return "Thắng"
    if "hung" in n:
        return "Hưng"
    return "Khác"


def _parse_region(campaign_name: str, campaign_id: str = "") -> str:
    """Khu vực của chiến dịch — tra sổ vùng thật trước, dò tên sau.

    Sổ `vung_camp` giữ vùng đọc từ ĐỊA ĐIỂM NHẮM của Facebook. Dò tên chỉ là
    lối lui cho chiến dịch quá cũ, đã xoá khỏi Facebook nên không hỏi được
    địa điểm nhắm nữa (sự cố 20/09/2026: chiến dịch HCM ghim quanh 7 cửa hàng
    mà tên không có chữ HCM thì dò tên luôn ra rỗng).
    """
    try:
        import vung_camp
        return vung_camp.tra(campaign_id, campaign_name)
    except Exception:
        return ""


def _get_fb_change_log(days: int = 30) -> list:
    """Lấy danh sách thay đổi FB Ads từ team_actions (n ngày gần nhất)."""
    import shadow
    shadow.init_db()
    from_date = (date.today() - timedelta(days=days)).isoformat()
    with shadow._conn() as c:
        rows = c.execute(
            """SELECT action_date, ad_id, campaign_id, campaign_name, action, detail
               FROM team_actions
               WHERE action_date >= ?
               ORDER BY action_date DESC, rowid DESC""",
            (from_date,)
        ).fetchall()
    result = []
    for r in rows:
        campaign_name = r[3] or ""
        result.append({
            "date": r[0],
            "platform": "FB",
            "person": _parse_person(campaign_name),
            "region": _parse_region(campaign_name, r[2] or ""),
            "campaign_name": campaign_name,
            "action": r[4] or "",
            "detail": r[5] or "",
        })
    return result


def _get_tiktok_change_log(days: int = 30) -> list:
    """Lấy danh sách thay đổi TikTok từ tiktok_log."""
    import shadow
    from_date = (date.today() - timedelta(days=days)).isoformat()
    with shadow._conn() as c:
        rows = c.execute(
            """SELECT id, log_date, person, action, detail, campaign_name, created_at
               FROM tiktok_log
               WHERE log_date >= ?
               ORDER BY log_date DESC, id DESC""",
            (from_date,)
        ).fetchall()
    return [{
        "id": r[0],
        "date": r[1],
        "platform": "TikTok",
        "person": r[2],
        "region": "",
        "campaign_name": r[4] or "",
        "action": r[3],
        "detail": r[5] or "",
        "created_at": r[6],
    } for r in rows]


# ── FB Activity Log cấp TÀI KHOẢN: bắt cả thao tác làm NGOÀI tool
#    (lên cam mới, bật/tắt, đổi ngân sách... trực tiếp trên Ads Manager) ──
_activity_log_cache: dict = {}   # days → {"ts": epoch, "entries": [...]}
ACTIVITY_LOG_TTL_SEC = 15 * 60

# FB Activity API dùng tên cũ: campaign_group=chiến dịch, campaign=nhóm QC, ad=ad
_ACTIVITY_CREATE_MAP = {
    "create_campaign_group": "LÊN CAM MỚI",
    "create_campaign": "LÊN NHÓM QC",
    "create_ad": "LÊN AD MỚI",
    "create_adgroup": "LÊN AD MỚI",
}


def _extra_val(blob):
    """extra_data của FB lúc là giá trị phẳng, lúc lồng {new_value: {...}}."""
    if isinstance(blob, dict):
        for k in ("new_value", "old_value", "value"):
            if k in blob:
                return blob[k]
    return blob


def _map_activity_event(ev: dict) -> dict | None:
    et = ev.get("event_type", "")
    try:
        extra = json.loads(ev.get("extra_data") or "{}")
    except Exception:
        extra = {}
    action = detail = None

    if et in _ACTIVITY_CREATE_MAP:
        action = _ACTIVITY_CREATE_MAP[et]
        detail = ""
    elif "target_spec" in et:
        action = "CHỈNH NHẮM"
        detail = ""
    elif et.endswith("_run_status") or et.endswith("_status"):
        nv = str(_extra_val(extra.get("new_value")) or "").upper()
        ov = str(_extra_val(extra.get("old_value")) or "").upper()
        # FB có lúc trả trạng thái đã dịch tiếng Việt. Lưu ý bẫy chuỗi con:
        # "INACTIVE" chứa "ACTIVE", "KHÔNG HOẠT ĐỘNG" chứa "HOẠT ĐỘNG" — xét TẮT trước.
        _off = ("INACTIVE", "PAUS", "OFF", "ARCHIV", "DELET", "KHÔNG HOẠT ĐỘNG", "TẠM DỪNG", "ĐÃ XÓA")
        _on = ("ACTIVE", "HOẠT ĐỘNG", "ĐANG CHẠY")
        if any(k in nv for k in _off):
            action = "TẠM DỪNG"
        elif any(k in nv for k in _on):
            action = "BẬT LẠI"
        else:
            action = "ĐỔI TRẠNG THÁI"
        detail = f"{ov or '?'} → {nv or '?'}" if (ov or nv) else ""
    elif "budget" in et or "spend_cap" in et:
        try:
            ov = int(float(_extra_val(extra.get("old_value")) or 0))
            nv = int(float(_extra_val(extra.get("new_value")) or 0))
        except Exception:
            ov = nv = 0
        if not ov and not nv:
            return None
        action = "TĂNG NS" if nv >= ov else "GIẢM NS"
        pct = f" ({(nv-ov)/ov*100:+.0f}%)" if ov > 0 else ""
        detail = f"{ov:,} → {nv:,}{pct}"
    else:
        return None

    ts = ev.get("event_time") or ""
    name = ev.get("object_name") or ""
    return {
        "date": ts[:10],
        "ts": ts,
        "platform": "FB",
        # person = team (Tùng/Đạt/…) suy từ tên campaign, điền sau khi
        # _resolve_campaign_names chạy; actor = tên FB gốc để hiển thị
        "person": "?",
        "actor": ev.get("actor_name") or "",
        # region để trống ở đây — _resolve_campaign_names điền sau khi đã suy
        # ra campaign_id, lúc đó mới tra được sổ vùng thật.
        "region": "",
        # object_name = tên đối tượng sự kiện (có thể là campaign/adset/ad);
        # campaign_name điền sau bằng _resolve_campaign_names
        "campaign_name": "",
        "object_name": name,
        "object_id": str(ev.get("object_id") or ""),
        # FB Activity: *campaign_group* = CAMPAIGN; còn lại (kể cả
        # "update_campaign_*" legacy) là adset/ad — đã kiểm chứng thực nghiệm
        "_level": "campaign" if "campaign_group" in et else "object",
        "action": action,
        "detail": detail,
        "source": "fb",
        "new_value": detail,
    }


_obj_campaign_cache: dict = {}   # object_id → campaign_name (bền theo process)


# object_id (ad / adset / campaign) → campaign_id. Cần để tra vùng THẬT theo
# ID thay vì đoán từ tên — nhật ký chỉnh sửa của Facebook chỉ trả object_id.
_obj_campid_map: dict = {}


def _local_obj_maps():
    """Map ad_id/adset_id → campaign_name + set campaign_id từ cache ads local."""
    ad_map, adset_map, camp_ids = {}, {}, set()
    with _lock:
        states = list(_state_by_range.values())
    for ent in states:
        for a in ent.get("data") or []:
            cn = a.get("campaign_name") or ""
            cid = str(a.get("campaign_id") or "")
            if a.get("ad_id"):
                ad_map[str(a["ad_id"])] = cn
                if cid:
                    _obj_campid_map[str(a["ad_id"])] = cid
            if a.get("adset_id"):
                adset_map[str(a["adset_id"])] = cn
                if cid:
                    _obj_campid_map[str(a["adset_id"])] = cid
            if cid:
                camp_ids.add(cid)
                _obj_campid_map[cid] = cid
    return ad_map, adset_map, camp_ids


def _resolve_campaign_names(entries: list) -> None:
    """Điền campaign_name cho sự kiện cấp ad/adset.
    Ưu tiên map local (cache ads); phần thiếu gọi Graph ?ids= theo lô (cap 200/lượt)."""
    ad_map, adset_map, camp_ids = _local_obj_maps()
    unknown_by_token: dict = {}
    for e in entries:
        oid = e.get("object_id") or ""
        if not oid:
            continue
        if e.get("_level") == "campaign" or oid in camp_ids:
            # Sự kiện cấp campaign — object chính là campaign
            e["campaign_name"] = e.get("object_name") or ""
            e["object_name"] = ""
        elif oid in ad_map:
            e["campaign_name"] = ad_map[oid]
        elif oid in adset_map:
            e["campaign_name"] = adset_map[oid]
        elif oid in _obj_campaign_cache:
            e["campaign_name"] = _obj_campaign_cache[oid]
        else:
            unknown_by_token.setdefault(e.get("_token", ""), []).append(oid)

    resolved_total = 0
    for token, ids in unknown_by_token.items():
        if not token or resolved_total >= 1500:
            continue
        ids = list(dict.fromkeys(ids))[:1500 - resolved_total]
        if not ids:
            break
        single_budget = 150   # lô lỗi (thường vì 1 id đã xóa) → gỡ bằng hỏi lẻ
        for i in range(0, len(ids), 50):
            chunk = ids[i:i + 50]
            # Batch API: mỗi mã có trạng thái riêng nên một mã đã xoá KHÔNG làm
            # hỏng cả lô như tham số ?ids= cũ (Facebook bỏ ?ids= từ 27/10/2026).
            from fetcher import graph_nhieu_id
            r = graph_nhieu_id(token, chunk, "campaign{name}", timeout=20)
            for oid, blob in r.items():
                nm = ""
                if isinstance(blob, dict):
                    nm = (blob.get("campaign") or {}).get("name") or ""
                _obj_campaign_cache[oid] = nm
            thieu = [o for o in chunk if o not in r]
            if not thieu:
                continue
            # Mã không lấy được: hỏi lẻ — chỉ mã thật sự chết mới ghi nhớ là rỗng
            for oid in thieu:
                if single_budget <= 0:
                    break
                single_budget -= 1
                try:
                    r1 = requests.get(f"{FB_BASE_URL}/{oid}", params={
                        "fields": "campaign{name}", "access_token": token,
                    }, timeout=15).json()
                    if "error" in r1:
                        _obj_campaign_cache[oid] = ""
                    else:
                        _obj_campaign_cache[oid] = (r1.get("campaign") or {}).get("name") or ""
                except Exception:
                    pass
        resolved_total += len(ids)

    for e in entries:
        oid = e.get("object_id") or ""
        if not e.get("campaign_name") and oid in _obj_campaign_cache:
            e["campaign_name"] = _obj_campaign_cache[oid]
        # Khu vực: tra sổ vùng thật theo campaign_id (suy từ object_id), chỉ khi
        # không tra được mới dò tên.
        e["region"] = _parse_region(
            e.get("campaign_name") or e.get("object_name") or "",
            _obj_campid_map.get(str(oid), ""),
        )
        e.pop("_token", None)
        e.pop("_level", None)


_activity_refreshing: set = set()


def _fetch_fb_account_activity_log(days: int = 30) -> list:
    """Quét /activities của TẤT CẢ tài khoản. Cache 15 phút + stale-while-revalidate:
    trả cache (kể cả cũ) ngay, việc quét + điền tên campaign chạy nền —
    lượt đầu có thể mất vài phút do gỡ id chết từng cái."""
    import time as _time
    cached = _activity_log_cache.get(days)
    if cached and _time.time() - cached["ts"] < ACTIVITY_LOG_TTL_SEC:
        return cached["entries"]
    if cached:
        # Cũ: trả ngay, làm mới ngầm (1 luồng/khoảng ngày)
        if days not in _activity_refreshing:
            _activity_refreshing.add(days)
            threading.Thread(target=_build_activity_log, args=(days,), daemon=True).start()
        return cached["entries"]
    # Chưa có cache: kích hoạt nền và trả rỗng — trang sẽ có dữ liệu ở lần tải sau
    if days not in _activity_refreshing:
        _activity_refreshing.add(days)
        threading.Thread(target=_build_activity_log, args=(days,), daemon=True).start()
    return []


def _build_activity_log(days: int = 30) -> list:
    import time as _time
    from fetcher import AD_ACCOUNTS
    since = (date.today() - timedelta(days=days)).isoformat()
    until = (date.today() + timedelta(days=1)).isoformat()
    entries = []
    for acc in AD_ACCOUNTS:
        token = os.environ.get(acc.get("token_env", ""), "").strip()
        if not token:
            continue
        next_url = f"{FB_BASE_URL}/{acc['account_id']}/activities"
        params = {
            "access_token": token,
            "fields": "event_type,event_time,object_id,object_name,actor_name,extra_data",
            "since": since, "until": until, "limit": 500,
        }
        page = 0
        while next_url and page < 4:
            page += 1
            try:
                r = requests.get(next_url, params=params if page == 1 else None, timeout=20)
                data = r.json()
            except Exception:
                break
            if "error" in data:
                break
            for ev in data.get("data", []):
                e = _map_activity_event(ev)
                if e:
                    e["account"] = acc["name"]
                    e["_token"] = token
                    entries.append(e)
            next_url = (data.get("paging") or {}).get("next") or ""

    try:
        _resolve_campaign_names(entries)
        # Gán team (Tùng/Đạt/Hưng/Thắng…) từ tên campaign/đối tượng để nút lọc
        # theo người hoạt động; không nhận diện được thì rơi về tên FB gốc.
        for e in entries:
            team = _parse_person(e.get("campaign_name") or e.get("object_name") or "")
            e["person"] = team if team != "Khác" else (e.get("actor") or "?")
    finally:
        _activity_log_cache[days] = {"ts": _time.time(), "entries": entries}
        _activity_refreshing.discard(days)
    return entries


@app.route("/api/ads-change-log")
@login_required
def api_ads_change_log():
    """Trả danh sách thay đổi ads (FB + TikTok) n ngày gần nhất.
    Gồm: log thao tác trong tool (team_actions/tiktok_log) + FB Activity Log
    cấp tài khoản (mọi thao tác kể cả làm thẳng trên Ads Manager)."""
    days = int(request.args.get("days", 30))
    platform = request.args.get("platform", "all")
    person = request.args.get("person", "all")
    source = request.args.get("source", "all")   # all | tool | fb

    entries = []
    if platform in ("all", "FB"):
        tool_fb = _get_fb_change_log(days)
        for e in tool_fb:
            e["source"] = "tool"
        fb_act = []
        if source in ("all", "fb"):
            try:
                fb_act = _fetch_fb_account_activity_log(days)
            except Exception as ex:
                print(f"⚠️  activity log fail: {ex}")
        # Khử trùng: đổi NS làm QUA TOOL cũng xuất hiện trong FB log —
        # bỏ bản fb nếu tool đã có cùng (ngày, campaign, giá trị mới)
        tool_keys = set()
        for e in tool_fb:
            digits = re.findall(r"[\d,.]+", e.get("detail", ""))
            nv = digits[-1].replace(",", "").replace(".", "") if digits else ""
            tool_keys.add((e["date"], (e.get("campaign_name") or "").strip(), nv))
        for e in fb_act:
            digits = re.findall(r"[\d,.]+", e.get("detail", ""))
            nv = digits[-1].replace(",", "").replace(".", "") if digits else ""
            if (e["date"], (e.get("campaign_name") or "").strip(), nv) in tool_keys:
                continue
            entries.append(e)
        if source in ("all", "tool"):
            entries.extend(tool_fb)
    if platform in ("all", "TikTok") and source in ("all", "tool"):
        tt = _get_tiktok_change_log(days)
        for e in tt:
            e["source"] = "tool"
        entries.extend(tt)

    entries.sort(key=lambda x: (x.get("ts") or x["date"]), reverse=True)

    if person != "all":
        entries = [e for e in entries if e["person"] == person]

    return jsonify({"ok": True, "entries": entries, "total": len(entries)})


@app.route("/api/ads-change-log/tiktok", methods=["POST"])
@login_required
def api_ads_change_log_tiktok_add():
    """Thêm log thay đổi TikTok thủ công."""
    data = request.json or {}
    log_date = data.get("date", date.today().isoformat())
    person = data.get("person", "").strip()
    action = data.get("action", "").strip()
    detail = data.get("detail", "").strip()
    campaign_name = data.get("campaign_name", "").strip()

    if not person or not action:
        return jsonify({"ok": False, "error": "Thiếu người thực hiện hoặc hành động"}), 400

    import shadow
    now_str = datetime.now().isoformat(timespec="seconds")
    with shadow._conn() as c:
        c.execute(
            "INSERT INTO tiktok_log (log_date, person, action, detail, campaign_name, created_at) VALUES (?,?,?,?,?,?)",
            (log_date, person, action, detail, campaign_name, now_str)
        )
    return jsonify({"ok": True})


@app.route("/api/ads-change-log/tiktok/<int:entry_id>", methods=["DELETE"])
@login_required
def api_ads_change_log_tiktok_delete(entry_id: int):
    """Xóa 1 entry TikTok log."""
    import shadow
    with shadow._conn() as c:
        c.execute("DELETE FROM tiktok_log WHERE id=?", (entry_id,))
    return jsonify({"ok": True})


@app.route("/organic-reach")
@login_required
def organic_reach_page():
    from fb_page_auth import TARGET_PAGES
    pages = [
        {"id": pid, "env_key": ekey, "name": {
            "821332004654252":  "Kính Mắt Eye Plus",
            "552228558319706":  "Kính Mắt Eye Plus - Nữ",
            "1062539773905872": "Kính Mắt Eye Plus 4Young",
        }.get(pid, pid), "has_token": bool(os.getenv(ekey))}
        for pid, ekey in TARGET_PAGES.items()
    ]
    return render_template("organic_reach.html", pages=pages)


@app.route("/api/organic-reach")
@login_required
def api_organic_reach():
    from fb_page_auth import fetch_page_reach, TARGET_PAGES
    page_id = request.args.get("page_id", "821332004654252")
    days = int(request.args.get("days", 30))
    env_key = TARGET_PAGES.get(page_id)
    if not env_key:
        return jsonify({"error": "page_id không hợp lệ"}), 400
    token = os.getenv(env_key)
    if not token:
        return jsonify({"error": f"Chưa có token — vào /auth/fb để kết nối"}), 401
    try:
        rows = fetch_page_reach(page_id, token, days)
        return jsonify({"ok": True, "rows": rows})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


def auto_scan_job(trigger: str = "scheduler") -> dict:
    """Job: fetch range LOOKBACK_DAYS + scan campaigns đạt rule, CHỈ ghi log.

    KHÔNG tự gọi FB API pause. User tự decide pause qua UI bulk action.
    """
    started_at = datetime.now()
    enabled = os.environ.get("ENABLE_AUTO_PAUSE", "true").lower() == "true"
    if not enabled:
        result = {
            "ts": started_at.isoformat(timespec="seconds"),
            "trigger": trigger,
            "enabled": False,
            "skip_reason": "ENABLE_AUTO_PAUSE=false",
            "evaluated": 0, "candidates": 0,
            "matches": [],
            "lookback_days": AUTO_PAUSE_LOOKBACK_DAYS,
            "duration_ms": 0,
        }
        _append_auto_pause_log(result)
        print("[auto-scan] ENABLE_AUTO_PAUSE=false → skip")
        return result

    print(f"[{started_at.isoformat(timespec='seconds')}] 🔍 Auto-scan start "
          f"(trigger={trigger}, lookback={AUTO_PAUSE_LOOKBACK_DAYS}d)")
    today = date.today()
    date_to = today.isoformat()
    date_from = (today - timedelta(days=AUTO_PAUSE_LOOKBACK_DAYS - 1)).isoformat()
    refresh_data(date_from, date_to)
    with _lock:
        entry = _state_by_range.get(range_key(date_from, date_to))
    if not entry:
        result = {
            "ts": started_at.isoformat(timespec="seconds"),
            "trigger": trigger,
            "enabled": True,
            "skip_reason": "no_data",
            "evaluated": 0, "candidates": 0,
            "matches": [],
            "lookback_days": AUTO_PAUSE_LOOKBACK_DAYS,
            "date_from": date_from, "date_to": date_to,
            "duration_ms": int((datetime.now() - started_at).total_seconds() * 1000),
        }
        _append_auto_pause_log(result)
        return result

    ads = entry.get("data") or []
    candidate_ads = [a for a in ads if a.get("auto_pause")]

    # Group theo campaign, dedupe
    by_camp = {}
    for ad in candidate_ads:
        cid = ad.get("campaign_id")
        if not cid:
            continue
        if cid not in by_camp:
            by_camp[cid] = {
                "campaign_id": cid,
                "campaign_name": ad.get("campaign_name", ""),
                "account": ad.get("account", ""),
                "account_id": ad.get("account_id", ""),
                "bm": ad.get("bm", ""),
                "rule_id": ad.get("auto_pause_rule_id"),
                "rule_name": ad.get("auto_pause_rule_name"),
                "spend": 0.0,
                "messages": 0,
                "purchases": 0,
                "roas": 0.0,
                "ad_count": 0,
                "paused_ad_count": 0,
                "any_active": False,
                "max_cpm": 0,
                "thumbnail_url": ad.get("thumbnail_url", ""),
                "first_ad_id": ad.get("ad_id"),
            }
        c = by_camp[cid]
        c["ad_count"] += 1
        c["spend"] += float(ad.get("spend") or 0)
        c["messages"] += int(ad.get("messages") or 0)
        c["purchases"] += int(ad.get("purchases") or 0)
        if ad.get("is_paused"):
            c["paused_ad_count"] += 1
        else:
            c["any_active"] = True
        cpm = int(ad.get("cost_per_message") or 0)
        if cpm > c["max_cpm"]:
            c["max_cpm"] = cpm
        # ROAS weighted average sau
    matches = list(by_camp.values())
    # Compute weighted ROAS per campaign
    for c in matches:
        # weighted by spend
        rev = 0.0
        for ad in candidate_ads:
            if ad.get("campaign_id") == c["campaign_id"]:
                rev += float(ad.get("spend") or 0) * float(ad.get("roas") or 0)
        c["roas"] = rev / c["spend"] if c["spend"] > 0 else 0
        # Mark campaign-level current paused state (from _paused_campaign_ids set)
        c["is_paused"] = (c["campaign_id"] in _paused_campaign_ids) or (
            c["paused_ad_count"] == c["ad_count"] and c["ad_count"] > 0
        )

    # Sort: spend desc
    matches.sort(key=lambda x: -x["spend"])

    duration_ms = int((datetime.now() - started_at).total_seconds() * 1000)
    result = {
        "ts": started_at.isoformat(timespec="seconds"),
        "trigger": trigger,
        "enabled": True,
        "evaluated": len(ads),
        "candidates": len(matches),
        "matches": matches,
        "lookback_days": AUTO_PAUSE_LOOKBACK_DAYS,
        "date_from": date_from, "date_to": date_to,
        "duration_ms": duration_ms,
    }
    _append_auto_pause_log(result)
    print(f"[auto-scan] Done — {len(matches)} candidates ({duration_ms}ms) "
          f"on {date_from}→{date_to}")
    return result


# Backward-compat alias (cũ → mới)
auto_pause_job = auto_scan_job


def _append_auto_pause_log(entry: dict) -> None:
    """Append 1 dòng JSON vào auto_pause_log.jsonl."""
    try:
        with AUTO_PAUSE_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
    except Exception as e:
        print(f"⚠️  Log write failed: {e}")


def _read_auto_pause_log(limit: int = 30) -> list:
    """Đọc N dòng log gần nhất, sort mới → cũ."""
    if not AUTO_PAUSE_LOG.exists():
        return []
    try:
        with AUTO_PAUSE_LOG.open("r", encoding="utf-8") as f:
            lines = f.readlines()
        entries = []
        for line in lines[-limit:]:
            line = line.strip()
            if line:
                try:
                    entries.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        entries.reverse()
        return entries
    except Exception as e:
        print(f"⚠️  Log read failed: {e}")
        return []


def _license_recheck_job() -> None:
    """Periodic license check. Nếu bị disable + user đã từng login (có LICENSE_KEY) → kill process.

    Nếu chưa có LICENSE_KEY (user chưa login lần nào) → skip, không kill.
    """
    if not LICENSE_KEY.strip():
        return  # chưa setup key, đợi user login
    result = check_license_and_update()
    if not result["ok"]:
        print(f"⛔ License revoked. App sẽ exit trong 5 giây...")
        import time as _t
        _t.sleep(5)
        os._exit(1)


_tt_shadow_scanning = threading.Lock()


def _tiktok_shadow_kick_scan(trigger: str) -> bool:
    """Chạy quét ngầm 1 lượt. Trả True nếu vừa khởi động (hoặc đang chạy dở).

    Khoá để 2 người mở trang cùng lúc không kích 2 lượt quét song song —
    mỗi lượt gọi kha khá TikTok API, chạy trùng chỉ tốn quota.
    """
    if not _tt_shadow_scanning.acquire(blocking=False):
        return True                      # đang có lượt chạy dở
    def _run():
        try:
            tiktok_shadow_scan_job(trigger=trigger)
        finally:
            _tt_shadow_scanning.release()
    threading.Thread(target=_run, daemon=True).start()
    return True


def tiktok_shadow_scan_job(trigger: str = "scheduler"):
    """Job ĐỐI CHỨNG TikTok — cùng bộ quy tắc với Facebook, chấm ở cấp chiến dịch.

    CHỈ ghi nhận vào shadow.db (bảng tt_*) — KHÔNG gọi TikTok API tắt/đổi ngân sách.
    """
    try:
        import shadow_tiktok
        print(f"[tt-shadow] 🔍 Scan start (trigger={trigger})")
        return shadow_tiktok.scan_now()
    except Exception as e:
        print(f"[tt-shadow] ❌ scan lỗi: {e}")
        return None


def shadow_scan_job(trigger: str = "scheduler"):
    """Job ĐỐI CHỨNG: fetch cộng dồn SHADOW_LOOKBACK_DAYS → ghi snapshot + quyết định v3.

    CHỈ ghi nhận vào shadow.db local — KHÔNG gọi FB API pause/budget.
    """
    if not SHADOW_MODE:
        return None
    try:
        import shadow
        today = date.today()
        date_from = (today - timedelta(days=shadow.SHADOW_LOOKBACK_DAYS - 1)).isoformat()
        print(f"[shadow] 🔍 Scan start (trigger={trigger}, {date_from} → {today.isoformat()})")
        result = fetch_all_ads(date_from, today.isoformat())
        ads = result.get("ads") or []

        # v3.2: cửa sổ trượt N ngày gần nhất (ngày ĐÃ hoàn chỉnh — KHÔNG tính hôm nay)
        # cho ad trưởng thành (Cổng 2). Vd N=7 → [hôm nay-7 .. hôm qua].
        yest = (today - timedelta(days=1)).isoformat()
        r3_from = (today - timedelta(days=shadow.RECENT_WINDOW_DAYS)).isoformat()
        r3 = fetch_all_ads(r3_from, yest)
        r3map = {}
        for a in (r3.get("ads") or []):
            r3map[a.get("ad_id")] = {
                "r3_spend": float(a.get("spend_raw") or 0),
                "r3_messages": int(a.get("messages") or 0),
                "r3_purchases": int(a.get("purchases") or 0),
                "r3_roas": float(a.get("roas_raw") or 0),
            }
        ages = shadow.fetch_ad_ages(today)        # {ad_id: số ngày đã chi} cho bậc thang TẮT
        for a in ads:
            m = r3map.get(a.get("ad_id"))
            if m:
                a.update(m)
            a["age_days"] = ages.get(str(a.get("ad_id")), 0)

        res = shadow.run_shadow_scan(ads)
        # Sau khi có quyết định mới → tính luôn REVIEW ngày qua
        try:
            shadow.compute_daily_review()
        except Exception as e:
            print(f"[review] ⚠️ {e}")
        return res
    except Exception as e:
        print(f"[shadow] ⚠️ scan failed: {e}")
        return None


def _maybe_run_shadow_at_startup() -> None:
    """Chạy scan + review khi app start NẾU job cron 1h30 đã lỡ (máy tắt ban đêm)."""
    if not SHADOW_MODE:
        return
    try:
        import shadow
        today = date.today().isoformat()
        scanned = (shadow.last_scan_ts() or "")[:10] == today
        reviewed = (shadow.last_review_date() or "") == today \
            or (shadow.get_latest_review() or {}).get("_created_at", "")[:10] == today
        if scanned and reviewed:
            print("[shadow] Hôm nay đã scan + review — đợi cron 1h30 sáng mai")
            return
        print("[shadow] Chưa đủ scan/review hôm nay → chạy sau 90s")
        threading.Timer(90, lambda: shadow_scan_job(trigger="startup")).start()
    except Exception as e:
        print(f"[shadow] startup check failed: {e}")


def start_scheduler() -> None:
    sched = BackgroundScheduler()
    sched.add_job(lambda: refresh_data(), "interval",
                  hours=REFRESH_INTERVAL_HOURS, id="refresh_today")
    # Làm nóng log hoạt động tài khoản (quét + điền tên campaign) sau khi
    # ads cache sẵn sàng — lượt đầu chậm vài phút nên không để request đợi
    threading.Timer(120, lambda: _build_activity_log(30)).start()
    sched.add_job(auto_scan_job, "interval",
                  hours=AUTO_PAUSE_INTERVAL_HOURS, id="auto_scan")
    if SHADOW_MODE:
        # Đối chứng + REVIEW: 1h30 sáng hằng ngày (data ngày qua đã chốt) → quét quyết định + đánh giá
        sched.add_job(shadow_scan_job, "cron", hour=1, minute=30, id="shadow_scan")
    # Đối chứng TikTok: 2 lượt/ngày — 7h00 sáng (trước giờ team vào việc) và
    # 17h00 chiều (chốt buổi, kịp điều chỉnh trước tối). Anh Hùng chốt 19/09.
    # KHÔNG khoá sau SHADOW_MODE: bên TikTok là trang chính thức trong menu,
    # không phải chế độ chạy thử như bản Facebook.
    sched.add_job(tiktok_shadow_scan_job, "cron", hour=7, minute=0, id="tiktok_shadow_scan_am")
    sched.add_job(tiktok_shadow_scan_job, "cron", hour=17, minute=0, id="tiktok_shadow_scan_pm")
    # Khởi động mà hôm nay chưa có lượt quét nào → quét luôn sau 60s, để trang
    # không trống trơn khi vừa deploy xong hoặc container vừa khởi động lại.
    def _tt_shadow_startup():
        try:
            import shadow_tiktok
            if (shadow_tiktok.last_scan_ts() or "")[:10] == date.today().isoformat():
                print("[tt-shadow] Hôm nay đã quét — đợi lượt 7h/17h")
                return
            print("[tt-shadow] Hôm nay chưa quét → chạy sau 60s")
            threading.Timer(60, lambda: tiktok_shadow_scan_job(trigger="startup")).start()
        except Exception as e:
            print(f"[tt-shadow] startup check lỗi: {e}")
    _tt_shadow_startup()
    if LICENSE_CHECK_URL and not IS_RAILWAY:
        sched.add_job(_license_recheck_job, "interval",
                      hours=LICENSE_CHECK_INTERVAL_HOURS, id="license_check")
    # Update check: bỏ trên Railway (server luôn latest sau push)
    if not IS_RAILWAY:
        sched.add_job(check_for_update, "interval",
                      hours=UPDATE_CHECK_INTERVAL_HOURS, id="update_check")
    # Comments sync: mỗi 1h
    def _comments_sync_job():
        try:
            r = sync_comments_to_db(_build_ads_by_bm(), comments_db)
            print(f"[comments-sync] synced={r['synced']} skipped={r['skipped']} errors={r['errors'][:1]}")
        except Exception as e:
            print(f"[comments-sync] error: {e}")

    sched.add_job(_comments_sync_job, "interval", hours=1, id="comments_sync")

    # Sky — nạp quảng cáo ĐANG CHẠY của Eye Plus vào kho so sánh đối thủ.
    # Trước đây hàm này chỉ nằm đó chờ gọi tay nên số của mình đứng im hàng
    # tháng trong khi số đối thủ vẫn chạy → mọi so sánh "ta với họ" trên trang
    # Sky đều lệch ngày. Lấy từ chính tài khoản quảng cáo của mình nên nhẹ và
    # không phụ thuộc Ad Library.
    def _sky_nap_eye_plus(trigger: str = "cron") -> None:
        try:
            r = sky.nap_eye_plus()
            print(f"[sky-ep] {trigger}: {r['so_ad']} ad"
                  + (f" · lỗi: {r['loi'][:2]}" if r.get("loi") else ""))
        except Exception as e:
            print(f"[sky-ep] {trigger} lỗi: {e}")

    sched.add_job(_sky_nap_eye_plus, "cron", hour=6, minute=0,
                  timezone="Asia/Ho_Chi_Minh", id="sky_nap_eye_plus")

    # Vừa deploy/khởi động lại mà hôm nay chưa có lượt nào → nạp sau 150s
    # (đợi Flask ổn định, tránh đụng lượt refresh ads lúc start).
    def _sky_ep_startup() -> None:
        try:
            if sky.da_nap_hom_nay():
                print("[sky-ep] hôm nay đã nạp — đợi lượt 6h sáng mai")
                return
            print("[sky-ep] hôm nay chưa nạp → chạy sau 150s")
            threading.Timer(150, lambda: _sky_nap_eye_plus("startup")).start()
        except Exception as e:
            print(f"[sky-ep] startup lỗi: {e}")

    _sky_ep_startup()

    # Inbox TikTok: 2h/lần. Cần PANCAKE_JWT — không có thì bỏ qua im lặng,
    # tab Inbox vẫn chạy bình thường với nguồn Facebook.
    def _tiktok_inbox_job():
        if not os.environ.get("PANCAKE_JWT", "").strip():
            return
        try:
            import tiktok_inbox_sync
            r = tiktok_inbox_sync.sync(days=7)
            print(f"[tiktok-inbox] {r}")
        except Exception as e:
            print(f"[tiktok-inbox] error: {e}")

    if os.environ.get("PANCAKE_JWT", "").strip():
        sched.add_job(_tiktok_inbox_job, "interval", hours=2, id="tiktok_inbox")

    # Kéo lịch sử inbox TikTok — CHẠY MỘT LẦN lúc 1h sáng.
    # Pancake còn giữ hội thoại TikTok tới 17/04/2026 (~5.300 cái) nhưng công việc
    # định kỳ chỉ quét 7 ngày nên phần cũ chưa bao giờ được lấy về. Mỗi hội thoại
    # phải gọi riêng 1 lần + giãn 1,2 giây nên mất ~2 tiếng — để ban đêm cho khỏi
    # đụng các đồng bộ khác dùng chung phiên Pancake.
    # Đặt số ngày cần kéo ở biến môi trường TIKTOK_INBOX_BACKFILL_DAYS; chạy xong
    # tự ghi dấu vào file để lần khởi động sau không chạy lại.
    _backfill_days = int(os.environ.get("TIKTOK_INBOX_BACKFILL_DAYS", "0") or 0)
    _backfill_mark = ROOT / ".tiktok_inbox_backfilled"

    def _tiktok_inbox_backfill_job():
        if _backfill_mark.exists():
            print("[tiktok-inbox-backfill] đã chạy trước đó, bỏ qua")
            return
        # Chốt chặn thứ 2: nếu trong bảng đã có tin cũ hơn 60 ngày nghĩa là đã kéo
        # rồi — cần vì Railway không có ổ đĩa cố định thì file dấu sẽ mất sau
        # mỗi lần deploy, chạy lại 2 tiếng vô ích.
        try:
            import inbox_db
            with inbox_db._conn() as conn:
                cur = conn.cursor()
                cur.execute("""SELECT COUNT(*) FROM tiktok_inbox_intents
                               WHERE msg_ts < NOW() - INTERVAL '60 days'""")
                if (cur.fetchone()[0] or 0) > 500:
                    print("[tiktok-inbox-backfill] kho đã có dữ liệu cũ, bỏ qua")
                    return
        except Exception:
            pass
        try:
            import tiktok_inbox_sync
            print(f"[tiktok-inbox-backfill] bắt đầu kéo {_backfill_days} ngày…")
            r = tiktok_inbox_sync.sync(days=_backfill_days)
            _backfill_mark.write_text(datetime.now().isoformat(timespec="seconds"))
            print(f"[tiktok-inbox-backfill] XONG: {r}")
        except Exception as e:
            print(f"[tiktok-inbox-backfill] lỗi: {e}")

    if _backfill_days > 0 and os.environ.get("PANCAKE_JWT", "").strip() \
            and not _backfill_mark.exists():
        sched.add_job(_tiktok_inbox_backfill_job, "cron", hour=1, minute=0,
                      timezone="Asia/Ho_Chi_Minh", id="tiktok_inbox_backfill")
        print(f"[tiktok-inbox-backfill] đã hẹn 1h sáng · {_backfill_days} ngày")

    # Chạy 1 lần ngay khi start (sau 60s để Flask ổn định)
    import threading as _th
    if not IS_RAILWAY:
        _th.Timer(60, check_for_update).start()
    # Backfill comments 3 phút sau start
    _th.Timer(180, _comments_sync_job).start()
    sched.start()
    print(f"⏰ Scheduler: refresh {REFRESH_INTERVAL_HOURS}h · auto-scan {AUTO_PAUSE_INTERVAL_HOURS}h · comments-sync 1h"
          + (f" · license-check {LICENSE_CHECK_INTERVAL_HOURS}h" if LICENSE_CHECK_URL else ""))


def _maybe_run_auto_pause_at_startup() -> None:
    """Chạy auto-scan ngay khi app start NẾU lần chạy scheduler cuối > AUTO_PAUSE_INTERVAL_HOURS."""
    try:
        entries = _read_auto_pause_log(50)
        last_sched = next((e for e in entries if e.get("trigger") == "scheduler"), None)
        if not last_sched:
            print("[auto-scan] Chưa có log scheduler nào → scan lần đầu sau 60s")
            threading.Timer(60, lambda: auto_scan_job(trigger="startup")).start()
            return
        last_dt = datetime.fromisoformat(last_sched["ts"])
        hours_since = (datetime.now() - last_dt).total_seconds() / 3600
        if hours_since >= AUTO_PAUSE_INTERVAL_HOURS:
            print(f"[auto-scan] Lần scan cuối {hours_since:.1f}h trước (≥{AUTO_PAUSE_INTERVAL_HOURS}h) → scan ngay sau 60s")
            threading.Timer(60, lambda: auto_scan_job(trigger="startup")).start()
        else:
            print(f"[auto-scan] Lần scan cuối {hours_since:.1f}h trước, chưa tới hạn — đợi scheduler")
    except Exception as e:
        print(f"[auto-scan] startup check failed: {e}")


def main(open_browser: bool = False) -> None:
    """Entry point — dùng được cả khi chạy python app.py lẫn từ launcher.py (PyInstaller)."""
    load_cache_from_disk()
    today_key = range_key(date.today().isoformat(), date.today().isoformat())
    if today_key not in _state_by_range:
        threading.Thread(target=refresh_data, daemon=True).start()
    try:
        comments_db.ensure_table()
        print("✅ fb_post_comments table ready")
    except Exception as _e:
        print(f"⚠️  comments_db init failed: {_e}")
    start_scheduler()
    _maybe_run_auto_pause_at_startup()
    _maybe_run_shadow_at_startup()
    port = int(os.getenv("PORT", "5050"))
    print(f"🚀 Dashboard: http://localhost:{port}")
    print("   (Cmd+C để dừng)\n")

    if open_browser:
        # Mở browser sau 2s để server kịp start
        import webbrowser
        def _open():
            import time
            time.sleep(2)
            webbrowser.open(f"http://localhost:{port}")
        threading.Thread(target=_open, daemon=True).start()

    # Railway expose qua $PORT + cần listen 0.0.0.0; local giữ 127.0.0.1 cho an toàn
    host = "0.0.0.0" if IS_RAILWAY else "127.0.0.1"
    # threaded=True — QUAN TRỌNG. Mặc định Flask/Werkzeug xử lý TỪNG request
    # MỘT LẦN LƯỢT, kể cả khi trình duyệt gửi 4 request song song (như trang
    # TikTok: campaigns + ads + all-daily + audience cùng lúc qua Promise.all).
    # Thiếu cờ này thì 4 request đó CHỜ NHAU thay vì chạy cùng lúc — toàn bộ
    # công cụ (không riêng TikTok) đều bị vậy. Bật lên là an toàn: mỗi request
    # của app này chỉ đọc/ghi qua pool kết nối đã sẵn sàng cho đa luồng.
    app.run(host=host, port=port, debug=False, use_reloader=False, threaded=True)


if __name__ == "__main__":
    main()
