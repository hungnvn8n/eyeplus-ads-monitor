"""Sky — Competitor Intelligence (theo dõi đối thủ chuỗi kính mắt).

Đọc 6 bảng ci_* trong kho Postgres dùng chung (nạp từ file SQL export
"competitor-intel-postgres.sql", 12/09/2026). Đây là bảng READ-ONLY —
dữ liệu được nạp/cập nhật bằng cách chạy lại file SQL export đó (chỉ
CREATE IF NOT EXISTS + INSERT ON CONFLICT, an toàn không mất dữ liệu cũ).

Đối thủ theo dõi: Anna, HMK (khớp bộ theo dõi đã chốt — xem
project_eyeplus_competitors_chains).
"""
import os
from datetime import date, datetime

import requests

import inbox_db
from fetcher import AD_ACCOUNTS, FB_BASE_URL


def _rows(sql: str, params: tuple = ()) -> list[dict]:
    with inbox_db._conn() as conn:
        cur = conn.cursor()
        cur.execute(sql, params)
        cols = [c.name for c in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


def overview(tu: str = "", den: str = "") -> dict:
    """Tổng quan: số ad ĐANG CHẠY của từng đối thủ, kèm thay đổi trong kỳ.

    Con số lấy từ `ci_so_ad_theo_ngay` — tổng số quảng cáo đang chạy đọc thẳng
    từ Ads Library mỗi ngày, lên xuống được theo thời gian.

    KHÔNG đếm `ci_quang_cao_fb` như trước: bảng đó là kho tích luỹ, chỉ tăng
    (quảng cáo đối thủ đã tắt vẫn nằm nguyên) nên đếm ra con số vừa lớn hơn
    thực tế, vừa không đổi theo kỳ ngày người dùng chọn.

    tu/den: khoảng ngày đang chọn ở thanh trên. `so_ad` là số của ngày có dữ
    liệu gần `den` nhất; `thay_doi` là chênh lệch so với mốc đầu kỳ. Không có
    mốc đầu kỳ (đối thủ mới thêm) thì `thay_doi` = None, giao diện để trống.
    """
    so_ad_theo_ngay = _rows("""
        SELECT ngay, thuong_hieu, so_ad FROM ci_so_ad_theo_ngay
        ORDER BY ngay ASC
    """)
    # Ngày phát hiện gần nhất của từng đối thủ vẫn lấy từ kho quảng cáo — đó
    # là mốc "lần cuối bắt gặp quảng cáo mới", không phải số lượng.
    lan_gan_nhat = {
        r["doi_thu"]: r["lan_phat_hien_gan_nhat"]
        for r in _rows("""
            SELECT doi_thu, MAX(ngay_phat_hien) AS lan_phat_hien_gan_nhat
            FROM ci_quang_cao_fb GROUP BY doi_thu
        """)
    }

    def _iso(v):
        return v.isoformat() if hasattr(v, "isoformat") else str(v or "")

    theo_th: dict[str, list[tuple[str, int]]] = {}
    for r in so_ad_theo_ngay:
        if r["so_ad"] is None:
            continue  # ngày đọc lỗi - bỏ qua, không coi là 0
        theo_th.setdefault(r["thuong_hieu"], []).append((_iso(r["ngay"]), r["so_ad"]))

    by_doi_thu = []
    for ten, chuoi in theo_th.items():
        trong_ky = [x for x in chuoi if (not den or x[0] <= den)]
        if not trong_ky:
            continue
        ngay_chot, so_ad = trong_ky[-1]
        truoc_ky = [x for x in chuoi if tu and x[0] < tu]
        goc = truoc_ky[-1][1] if truoc_ky else (trong_ky[0][1] if len(trong_ky) > 1 else None)
        by_doi_thu.append({
            "doi_thu": ten,
            "so_ad": so_ad,
            "ngay_chot": ngay_chot,
            "thay_doi": (so_ad - goc) if goc is not None else None,
            "lan_phat_hien_gan_nhat": lan_gan_nhat.get(ten),
        })
    by_doi_thu.sort(key=lambda r: r["so_ad"], reverse=True)

    return {"by_doi_thu": by_doi_thu, "so_ad_theo_ngay": so_ad_theo_ngay}


def page_theo_doi() -> list[dict]:
    """Danh sách page Facebook đang theo dõi — khai báo tại /app/settings →
    tab "Page Facebook theo dõi" (mkt.kinhmateyeplus.com), dùng chung 1 bảng
    Postgres nên không phải gọi chéo dịch vụ."""
    try:
        return _rows("""
            SELECT page_id, ten, la_doi_thu, bat, COALESCE(ghi_chu,'') AS ghi_chu
            FROM ci_page_theo_doi ORDER BY la_doi_thu DESC, ten
        """)
    except Exception:
        return []


def nap_eye_plus() -> dict:
    """Nạp quảng cáo ĐANG CHẠY của Eye Plus vào cùng bảng ci_quang_cao_fb
    (doi_thu='Eye Plus') để mọi bảng/tag cloud so sánh được ta với đối thủ
    trên CÙNG một thước đo.

    Lấy từ FB Marketing API bằng token BM của chính mình (không cần quét Ad
    Library như với đối thủ) — nên nội dung đầy đủ và chính xác hơn.
    """
    rows: list[tuple] = []
    loi: list[str] = []
    hom_nay = date.today()
    for acc in AD_ACCOUNTS:
        token = os.environ.get(acc["token_env"], "").strip()
        if not token:
            continue
        url = f"{FB_BASE_URL}/{acc['account_id']}/ads"
        params = {
            "access_token": token,
            "fields": ("id,created_time,effective_status,"
                       "creative{body,thumbnail_url,effective_object_story_id,object_story_id}"),
            "effective_status": '["ACTIVE"]',
            "limit": 200,
        }
        trang = 0
        while url and trang < 5:
            trang += 1
            try:
                data = requests.get(url, params=params, timeout=60).json()
            except Exception as e:
                loi.append(f"{acc['name']}: {e}")
                break
            if "error" in data:
                loi.append(f"{acc['name']}: {data['error'].get('message','')[:80]}")
                break
            for ad in data.get("data", []):
                cr = ad.get("creative") or {}
                body = (cr.get("body") or "").strip()
                if not body:
                    continue   # không có nội dung thì không dùng được cho phân tích từ khoá
                ct = ad.get("created_time") or ""
                # post_id = BÀI THẬT đang chạy → mở được bài viết trực tiếp,
                # không phải vào Ad Library. Ưu tiên "effective" (bài sau khi
                # đổi creative), fallback bài gốc lúc tạo ad.
                post_id = (cr.get("effective_object_story_id")
                           or cr.get("object_story_id") or "")
                rows.append((
                    ad["id"], "Eye Plus", body,
                    ct[:10] or None,            # ngay_bat_dau_chay
                    hom_nay.isoformat(),        # ngay_phat_hien = hôm nay nạp
                    None,                       # lan_cuoi_con_thay: đang chạy
                    f"https://www.facebook.com/ads/library/?id={ad['id']}",
                    cr.get("thumbnail_url") or "",
                    post_id,
                ))
            url = (data.get("paging") or {}).get("next") or ""
            params = {}

    if rows:
        with inbox_db._conn() as conn:
            cur = conn.cursor()
            # Xoá bản Eye Plus cũ rồi ghi lại — ads của mình tắt/bật liên tục,
            # giữ bản cũ sẽ đếm cả ad đã tắt thành "đang chạy".
            cur.execute("DELETE FROM ci_quang_cao_fb WHERE doi_thu = 'Eye Plus'")
            cur.executemany("""
                INSERT INTO ci_quang_cao_fb
                  (ad_id, doi_thu, noi_dung, ngay_bat_dau_chay, ngay_phat_hien,
                   lan_cuoi_con_thay, link_ad_library, anh_video, post_id)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (ad_id) DO UPDATE SET
                  doi_thu = EXCLUDED.doi_thu, noi_dung = EXCLUDED.noi_dung,
                  ngay_phat_hien = EXCLUDED.ngay_phat_hien,
                  lan_cuoi_con_thay = EXCLUDED.lan_cuoi_con_thay,
                  anh_video = EXCLUDED.anh_video, post_id = EXCLUDED.post_id
            """, rows)
            # Ghi luôn mốc số ad hôm nay để đồ thị xu hướng có điểm mới
            cur.execute("""
                INSERT INTO ci_so_ad_theo_ngay (ngay, thuong_hieu, so_ad)
                VALUES (%s, 'Eye Plus', %s)
                ON CONFLICT (ngay, thuong_hieu) DO UPDATE SET so_ad = EXCLUDED.so_ad
            """, (hom_nay, len(rows)))
            conn.commit()
    return {"so_ad": len(rows), "loi": loi}


def chi_so_doi_thu() -> list[dict]:
    """Bảng so sánh chỉ số theo đối thủ — suy ra từ chính dữ liệu quét, không
    cần thêm nguồn nào:

    - so_ad        : tổng quảng cáo bắt gặp
    - so_mau       : số MẪU nội dung khác nhau (ad/mẫu cao = nhân bản nhiều)
    - nhan_ban_tb  : trung bình mỗi mẫu được nhân thành bao nhiêu quảng cáo
    - moi_7ngay    : quảng cáo mới phát hiện trong 7 ngày (nhịp ra mẫu)
    - ty_le_video  : % mẫu dạng video (nội dung có mốc thời lượng "0:00")
    - tuoi_tb      : số ngày trung bình 1 quảng cáo được chạy (càng lâu càng
                     có thể là mẫu hiệu quả — họ không tắt)
    """
    return _rows("""
        SELECT doi_thu,
               COUNT(*)                                        AS so_ad,
               COUNT(DISTINCT noi_dung)                        AS so_mau,
               ROUND(COUNT(*)::numeric / NULLIF(COUNT(DISTINCT noi_dung),0), 1) AS nhan_ban_tb,
               COUNT(*) FILTER (WHERE ngay_phat_hien >= now() - interval '7 days') AS moi_7ngay,
               ROUND(100.0 * COUNT(*) FILTER (WHERE noi_dung LIKE '%%0:00%%')
                     / NULLIF(COUNT(*),0))                     AS ty_le_video,
               ROUND(AVG(COALESCE(lan_cuoi_con_thay, CURRENT_DATE) - ngay_bat_dau_chay::date)) AS tuoi_tb
        FROM ci_quang_cao_fb
        GROUP BY doi_thu
        ORDER BY so_ad DESC
    """)


# Bộ từ khoá CHƯƠNG TRÌNH KHUYẾN MÃI của ngành kính mắt — gom các cách viết
# khác nhau về cùng 1 nhãn (đối thủ viết rất nhiều biến thể cho cùng 1 chiêu).
# Mỗi nhãn: (tên hiển thị, danh sách mẫu tìm — so khớp không phân biệt hoa/thường)
_TU_KHOA_KM: list[tuple[str, list[str]]] = [
    ("Tặng gọng 0Đ",        ["gọng 0đ", "gọng 0 đ", "tặng gọng", "free gọng", "free toàn bộ gọng", "gọng miễn phí"]),
    ("Thu cũ đổi mới",      ["thu cũ đổi mới", "đổi cũ lấy mới", "kính cũ", "lên đời", "trợ giá"]),
    # KHÔNG dùng mẫu trơ "%" — nó khớp cả "100% tia UV", "99% ánh sáng xanh"
    # (đặc tính sản phẩm, không phải khuyến mãi) → thổi phồng nhãn này.
    ("Giảm giá",             ["giảm giá", "sale ", "giảm đến", "giảm tới", "giảm ngay",
                              "ưu đãi đến", "ưu đãi tới", "deal ", "khuyến mãi"]),
    ("Combo / Mua kèm",     ["combo", "mua kèm", "3in1", "2in1", "trọn bộ"]),
    ("Back to school",      ["back to school", "năm học", "tựu trường", "campus", "học sinh", "sinh viên"]),
    ("Tròng đổi màu",       ["đổi màu", "photochromic", "kochi", "chuyển màu"]),
    ("Chống ánh sáng xanh", ["ánh sáng xanh", "asx", "blue light", "lọc ánh sáng"]),
    ("Kính râm / phân cực", ["kính râm", "kính mát", "sunglasses", "phân cực", "polarized"]),
    ("Gọng Titan",          ["titan", "titanium"]),
    ("Đo mắt miễn phí",     ["đo mắt miễn phí", "đo mắt free", "khám mắt miễn phí", "kiểm tra mắt miễn phí"]),
    # "0%" trơ cũng khớp "100%"/"90%" → chỉ nhận cụm nói rõ lãi suất
    ("Trả góp",             ["trả góp", "0% lãi", "lãi suất 0", "không lãi"]),
    ("Miễn phí vận chuyển", ["freeship", "miễn phí vận chuyển", "free ship"]),
    ("Bảo hành",            ["bảo hành", "1 đổi 1"]),
    ("KOL / Người nổi tiếng", ["meichan", "kol", "đại sứ", "x anna", "collab"]),
    ("Cắt kính cận",        ["cắt kính", "cắt tròng", "đo độ", "chuẩn độ"]),
]


def tu_khoa_km(doi_thu: str = "") -> list[dict]:
    """Đếm số MẪU quảng cáo có nhắc tới từng chương trình khuyến mãi/chủ đề.

    Đếm theo MẪU (nội dung khác nhau) chứ không theo ad_id — nếu đếm ad_id thì
    1 mẫu nhân bản 20 lần sẽ thổi phồng chủ đề đó lên 20 điểm, méo hoàn toàn
    bức tranh "đối thủ đang đánh chiêu gì".

    Trả list {nhan, so_mau, so_ad, doi_thu_chinh} — sắp nhiều nhất lên đầu,
    dùng dựng tag cloud (cỡ chữ theo so_mau).
    """
    where = "WHERE noi_dung IS NOT NULL AND noi_dung <> ''"
    params: list = []
    if doi_thu:
        where += " AND doi_thu = %s"
        params.append(doi_thu)
    rows = _rows(f"SELECT doi_thu, noi_dung, COUNT(*) AS so_ad FROM ci_quang_cao_fb "
                 f"{where} GROUP BY doi_thu, noi_dung", tuple(params))

    out = []
    for nhan, mau_list in _TU_KHOA_KM:
        so_mau = 0
        so_ad = 0
        theo_doi_thu: dict = {}
        for r in rows:
            low = (r["noi_dung"] or "").lower()
            if any(m in low for m in mau_list):
                so_mau += 1
                so_ad += int(r["so_ad"])
                theo_doi_thu[r["doi_thu"]] = theo_doi_thu.get(r["doi_thu"], 0) + 1
        if so_mau:
            chinh = max(theo_doi_thu.items(), key=lambda x: x[1])
            out.append({
                # mau_list đẩy ra front-end để bấm tag lọc được tại chỗ —
                # nhãn hiển thị ("Tặng gọng 0Đ") KHÔNG có trong nội dung quảng
                # cáo, phải khớp bằng chính các mẫu đã dùng để đếm.
                "mau_list": mau_list,
                "nhan": nhan, "so_mau": so_mau, "so_ad": so_ad,
                "doi_thu_chinh": chinh[0], "doi_thu_chinh_so": chinh[1],
                "theo_doi_thu": sorted(theo_doi_thu.items(), key=lambda x: -x[1]),
            })
    out.sort(key=lambda x: -x["so_mau"])
    return out


def mxh() -> list[dict]:
    """Chỉ số mạng xã hội (TikTok) — tách follower/lượt thích từ mô tả kênh."""
    import re
    def _so(s: str) -> float | None:
        """'61.4k' → 61400 · '10.5m' → 10500000"""
        if not s:
            return None
        s = s.strip().lower().replace(",", "")
        mul = 1
        if s.endswith("k"):
            mul, s = 1_000, s[:-1]
        elif s.endswith("m"):
            mul, s = 1_000_000, s[:-1]
        try:
            return float(s) * mul
        except ValueError:
            return None

    out = []
    for r in _rows("SELECT * FROM ci_bai_dang_mxh ORDER BY doi_thu"):
        txt = r.get("noi_dung") or ""
        m_fol = re.search(r"([\d.,]+[km]?)\s*Follower", txt, re.I)
        m_like = re.search(r"([\d.,]+[km]?)\s*L[ưu]ợt th[íi]ch", txt, re.I)
        r["follower"] = _so(m_fol.group(1)) if m_fol else None
        r["luot_thich"] = _so(m_like.group(1)) if m_like else None
        out.append(r)
    return out


def mau_lap_lai(doi_thu: str = "", limit: int = 500) -> list[dict]:
    """Gom quảng cáo theo MẪU NỘI DUNG giống hệt nhau (đối thủ nhân bản 1 mẫu
    thành nhiều ad_id khác nhau — thường để test target/placement khác nhau
    mà FB Ad Library liệt kê thành từng dòng riêng). Trả về số lượng quảng
    cáo đang trỏ vào cùng 1 mẫu, sắp xếp nhiều nhất lên đầu.
    """
    sql = """
        SELECT doi_thu, noi_dung, COUNT(*) AS so_luong,
               MIN(ngay_bat_dau_chay) AS chay_som_nhat,
               MAX(lan_cuoi_con_thay) AS con_thay_gan_nhat,
               (array_agg(anh_video ORDER BY ngay_bat_dau_chay ASC NULLS LAST))[1] AS anh,
               (array_agg(link_ad_library ORDER BY ngay_bat_dau_chay ASC NULLS LAST))[1] AS link_dau_tien,
               (array_agg(post_id ORDER BY ngay_bat_dau_chay ASC NULLS LAST))[1] AS post_id
        FROM ci_quang_cao_fb
        WHERE noi_dung IS NOT NULL AND noi_dung <> ''
    """
    params: list = []
    if doi_thu:
        sql += " AND doi_thu = %s"
        params.append(doi_thu)
    sql += """
        GROUP BY doi_thu, noi_dung
        HAVING COUNT(*) >= 2
        ORDER BY so_luong DESC
        LIMIT %s
    """
    params.append(limit)
    return _rows(sql, tuple(params))


def quang_cao_fb(doi_thu: str = "", q: str = "", limit: int = 3000) -> list[dict]:
    """Danh sách quảng cáo FB đối thủ — lọc theo đối thủ + từ khoá nội dung."""
    sql = "SELECT * FROM ci_quang_cao_fb WHERE 1=1"
    params: list = []
    if doi_thu:
        sql += " AND doi_thu = %s"
        params.append(doi_thu)
    if q:
        sql += " AND noi_dung ILIKE %s"
        params.append(f"%{q}%")
    sql += " ORDER BY ngay_bat_dau_chay DESC NULLS LAST LIMIT %s"
    params.append(limit)
    return _rows(sql, tuple(params))


def tin_tuc(limit: int = 100) -> list[dict]:
    return _rows("SELECT * FROM ci_tin_tuc ORDER BY ngay_dang DESC NULLS LAST LIMIT %s", (limit,))


def nhac_den_ben_ngoai(limit: int = 100) -> list[dict]:
    return _rows("SELECT * FROM ci_nhac_den_ben_ngoai ORDER BY ngay_phat_hien DESC NULLS LAST LIMIT %s", (limit,))


def bai_dang_mxh(limit: int = 100) -> list[dict]:
    return _rows("SELECT * FROM ci_bai_dang_mxh ORDER BY ngay_dang DESC NULLS LAST LIMIT %s", (limit,))


def thay_doi_website(limit: int = 100) -> list[dict]:
    return _rows("SELECT * FROM ci_thay_doi_website ORDER BY ngay DESC NULLS LAST LIMIT %s", (limit,))


def da_nap_hom_nay(doi_thu: str = "Eye Plus") -> bool:
    """Hôm nay đã nạp quảng cáo của thương hiệu này chưa — để lượt chạy lúc
    khởi động không nạp lại chồng lên lượt cron đã chạy trong ngày."""
    try:
        return bool(_rows("""
            SELECT 1 FROM ci_quang_cao_fb
            WHERE doi_thu = %s AND ngay_phat_hien::date = CURRENT_DATE
            LIMIT 1
        """, (doi_thu,)))
    except Exception:
        return False
