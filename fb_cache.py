"""fb_cache — sổ ghi nhớ những thứ Facebook trả về mà gần như không đổi.

Vì sao cần: mỗi lần làm mới bảng Chiến dịch, chương trình phải hỏi Facebook
rất nhiều lượt — ảnh của từng quảng cáo, tệp nhắm của từng nhóm. Hỏi đi hỏi
lại những thứ đứng yên làm cạn hạn mức gọi của tài khoản (đo 08/12/2026: sức
máy đã dùng 81–93%, chạm 100% là Facebook khoá tạm và các lượt hỏi sau bị
trả về rỗng — đó là lúc cột Ngân sách/ngày mất số).

Hai thứ được ghi nhớ:
  • ẢNH quảng cáo — không bao giờ đổi, nhớ vĩnh viễn
  • TỆP NHẮM của nhóm quảng cáo — hiếm đổi, nhớ 24 giờ (chỉnh bằng
    FB_CACHE_NHAM_GIO)

KHÔNG ghi nhớ ngân sách: tiền thay đổi liên tục, lần nào cũng hỏi mới.

Lưu ở tệp riêng `fb_cache.db`, không đụng `shadow.db` để khỏi vướng các phiên
khác đang dùng sổ bóng.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import time

log = logging.getLogger("fb_cache")

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fb_cache.db")
NHAM_TTL = int(os.getenv("FB_CACHE_NHAM_GIO", "24")) * 3600


def _conn():
    c = sqlite3.connect(DB_PATH, timeout=10)
    c.row_factory = sqlite3.Row
    return c


def _tao_bang(c):
    c.executescript("""
        CREATE TABLE IF NOT EXISTS anh_quang_cao (
            ad_id TEXT PRIMARY KEY,
            thumb TEXT,
            full  TEXT,
            ts    REAL
        );
        CREATE TABLE IF NOT EXISTS nham_nhom (
            adset_id TEXT PRIMARY KEY,
            du_lieu  TEXT,
            ts       REAL
        );
    """)


_da_tao = False


def _san_sang():
    global _da_tao
    if _da_tao:
        return
    try:
        with _conn() as c:
            _tao_bang(c)
        _da_tao = True
    except Exception as e:
        log.warning("không mở được sổ ghi nhớ: %s", e)


# ─── Ảnh quảng cáo ────────────────────────────────────────────────────────────

def anh_lay(ad_ids: list) -> dict:
    """Trả {ad_id: {thumb, full}} cho những mã đã có sẵn trong sổ."""
    _san_sang()
    if not ad_ids:
        return {}
    ra = {}
    try:
        with _conn() as c:
            for i in range(0, len(ad_ids), 400):
                lo = [str(x) for x in ad_ids[i:i + 400] if x]
                if not lo:
                    continue
                q = ",".join("?" * len(lo))
                for r in c.execute(
                    f"SELECT ad_id, thumb, full FROM anh_quang_cao WHERE ad_id IN ({q})", lo
                ):
                    if r["thumb"] or r["full"]:
                        ra[r["ad_id"]] = {"thumb": r["thumb"] or "", "full": r["full"] or ""}
    except Exception as e:
        log.warning("đọc ảnh trong sổ hỏng: %s", e)
    return ra


def anh_ghi(du_lieu: dict) -> None:
    """du_lieu = {ad_id: {thumb, full}} — chỉ ghi những mã thật sự có ảnh."""
    _san_sang()
    rows = [
        (str(k), v.get("thumb") or "", v.get("full") or "", time.time())
        for k, v in (du_lieu or {}).items()
        if v and (v.get("thumb") or v.get("full"))
    ]
    if not rows:
        return
    try:
        with _conn() as c:
            c.executemany(
                "INSERT OR REPLACE INTO anh_quang_cao (ad_id, thumb, full, ts) VALUES (?,?,?,?)",
                rows,
            )
    except Exception as e:
        log.warning("ghi ảnh vào sổ hỏng: %s", e)


# ─── Tệp nhắm của nhóm quảng cáo ──────────────────────────────────────────────

def nham_lay(adset_ids: list) -> dict:
    """Trả {adset_id: {...}} cho những nhóm đã có trong sổ và còn hạn."""
    _san_sang()
    if not adset_ids:
        return {}
    moc = time.time() - NHAM_TTL
    ra = {}
    try:
        with _conn() as c:
            for i in range(0, len(adset_ids), 400):
                lo = [str(x) for x in adset_ids[i:i + 400] if x]
                if not lo:
                    continue
                q = ",".join("?" * len(lo))
                for r in c.execute(
                    f"SELECT adset_id, du_lieu FROM nham_nhom "
                    f"WHERE adset_id IN ({q}) AND ts >= ?", lo + [moc]
                ):
                    try:
                        ra[r["adset_id"]] = json.loads(r["du_lieu"])
                    except Exception:
                        pass
    except Exception as e:
        log.warning("đọc tệp nhắm trong sổ hỏng: %s", e)
    return ra


def nham_ghi(du_lieu: dict) -> None:
    """du_lieu = {adset_id: {is_advantage, reason, vung, loai_tru_*}}."""
    _san_sang()
    rows = [
        (str(k), json.dumps(v, ensure_ascii=False), time.time())
        for k, v in (du_lieu or {}).items()
        if isinstance(v, dict)
    ]
    if not rows:
        return
    try:
        with _conn() as c:
            c.executemany(
                "INSERT OR REPLACE INTO nham_nhom (adset_id, du_lieu, ts) VALUES (?,?,?)",
                rows,
            )
    except Exception as e:
        log.warning("ghi tệp nhắm vào sổ hỏng: %s", e)


def thong_ke() -> dict:
    """Số dòng đang giữ — dùng cho trang Cài đặt / kiểm tra nhanh."""
    _san_sang()
    try:
        with _conn() as c:
            anh = c.execute("SELECT COUNT(*) n FROM anh_quang_cao").fetchone()["n"]
            nham = c.execute("SELECT COUNT(*) n FROM nham_nhom").fetchone()["n"]
        return {"anh": anh, "nham": nham, "ttl_gio": NHAM_TTL // 3600}
    except Exception:
        return {"anh": 0, "nham": 0, "ttl_gio": NHAM_TTL // 3600}
