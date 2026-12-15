"""Khách ghé cơ sở — đọc API phiếu thị lực của bên Kinh doanh.

Vì sao có file này (CEO chốt 15/12/2026)
========================================
Màn hình TV đang để một ô "Doanh thu TMĐT — hôm nay" mà ngày nào cũng 0đ —
TMĐT là đơn vị kinh doanh riêng, bán trên sàn, không phát sinh theo nhịp
ngày của cửa hàng. Ô đó chiếm chỗ mà không nói lên điều gì. Thay bằng số
khách thật sự bước vào cửa hàng.

Nguồn: API phiếu thị lực (bên Kinh doanh), CÙNG nguồn mà trang
mkt.kinhmateyeplus.com/app/chandung đang vẽ phễu "Lượt vào → Có nhu cầu →
Chuyển sang đo". Dùng chung nguồn để hai màn hình không bao giờ lệch số —
đây là lý do KHÔNG tự đếm lại từ kho.

Đối chiếu khi dựng: tuần 07–13/12/2026 API trả 2.260 lượt vào, khớp đúng
con số trong file họp tuần của phòng Kinh doanh.

LƯU Ý: chỉ có số từ 28/08/2026 trở đi — trước đó cửa hàng dùng khảo sát
giấy, không có phễu. Hỏi ngày cũ hơn thì API trả rỗng, không phải lỗi.
"""
import logging
import os
import time
from datetime import date

import requests

logger = logging.getLogger(__name__)

API_URL = os.environ.get(
    "PHIEU_THI_LUC_URL",
    "https://focused-elegance-production-24a8.up.railway.app/phieu-thi-luc/api/nguon-khach")
API_KEY = os.environ.get("PHIEU_THI_LUC_KEY", "")

# Ngày đầu tiên có phiếu thị lực. Trùng với chandung_data.PHIEU_THI_LUC_TU
# bên fb_chatbot — hai nơi phải giống nhau, đổi thì đổi cả hai.
CO_SO_TU = "2026-08-28"

# TV tải lại 30 giây/lần. Không đệm thì mỗi ngày gọi API gần 3.000 lượt chỉ
# cho một màn hình. Số khách vào thay đổi theo phút, 5 phút là đủ tươi.
_CACHE = {"key": None, "data": None, "expires": 0.0}
_TTL = 300


def _goi_api(tu: str, den: str) -> list:
    """Trả danh sách dòng {ngay, co_so, nguon, luot, co_nhu_cau, chuyen_do}.

    Trả [] khi chưa cấu hình khoá hoặc API hỏng — màn hình TV phải sống sót
    được khi một nguồn phụ chết, không được kéo sập cả trang.
    """
    if not API_KEY:
        logger.warning("khach_ghe: chưa đặt PHIEU_THI_LUC_KEY")
        return []
    try:
        r = requests.get(API_URL, headers={"X-API-Key": API_KEY},
                         params={"tu": tu, "den": den}, timeout=15)
        r.raise_for_status()
        d = r.json()
        if not d.get("ok"):
            logger.warning(f"khach_ghe: API trả ok=false ({d.get('err')})")
            return []
        return d.get("du_lieu") or []
    except Exception as e:
        logger.warning(f"khach_ghe: gọi API lỗi ({e})")
        return []


def gop(dong: list, tu: str = None, den: str = None) -> dict:
    """Cộng các dòng thành {luot, nhu_cau, chuyen_do}. Lọc ngày nếu có.

    Tách riêng khỏi phần gọi mạng để kiểm thử được mà không cần API.
    """
    ra = {"luot": 0, "nhu_cau": 0, "chuyen_do": 0}
    for r in dong or []:
        ngay = str(r.get("ngay") or "")[:10]
        if (tu and ngay < tu) or (den and ngay > den):
            continue
        ra["luot"] += int(r.get("luot") or 0)
        ra["nhu_cau"] += int(r.get("co_nhu_cau") or 0)
        ra["chuyen_do"] += int(r.get("chuyen_do") or 0)
    return ra


def _pct(tu_so, mau_so):
    """Phần trăm, trả None khi mẫu số 0 — KHÔNG trả 0, vì 0% đọc thành 'tệ'
    trong khi sự thật là 'chưa có khách nào'."""
    return round(tu_so / mau_so * 100, 1) if mau_so else None


def so_lieu(day: date) -> dict:
    """Số khách ghé cho màn hình TV: hôm nay + luỹ kế tháng.

    Gọi API MỘT LẦN cho cả tháng rồi tự cắt ra ngày — rẻ hơn hai lượt gọi,
    và chắc chắn hai con số cùng một lần chụp, không lệch nhau.
    """
    hom_nay = day.isoformat()
    dau_thang = max(day.replace(day=1).isoformat(), CO_SO_TU)
    now = time.time()
    if _CACHE["key"] == hom_nay and _CACHE["expires"] > now:
        return _CACHE["data"]

    dong = _goi_api(dau_thang, hom_nay)
    thang = gop(dong)
    ngay = gop(dong, tu=hom_nay, den=hom_nay)

    data = {
        "hom_nay": ngay["luot"],
        "nhu_cau_hom_nay": ngay["nhu_cau"],
        "chuyen_do_hom_nay": ngay["chuyen_do"],
        "pct_nhu_cau_hom_nay": _pct(ngay["nhu_cau"], ngay["luot"]),
        "thang": thang["luot"],
        "nhu_cau_thang": thang["nhu_cau"],
        "pct_nhu_cau_thang": _pct(thang["nhu_cau"], thang["luot"]),
        # Có dữ liệu hay không — để giao diện biết nên hiện "—" hay số 0.
        # Chết API mà vẽ số 0 là nói dối: "hôm nay không ai vào cửa hàng".
        "co_so_lieu": bool(dong),
    }
    _CACHE.update({"key": hom_nay, "data": data, "expires": now + _TTL})
    return data
