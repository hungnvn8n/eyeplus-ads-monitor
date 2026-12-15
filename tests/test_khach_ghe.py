"""Thẻ "Khách ghé cơ sở" trên màn hình TV — cộng số và xử lý lúc hỏng nguồn.

CEO chốt 15/12/2026: ô "Doanh thu TMĐT — hôm nay" trên TV ngày nào cũng 0đ
(TMĐT bán trên sàn, không phát sinh theo nhịp ngày của cửa hàng), thay bằng
số khách thật sự bước vào cửa hàng.

Nguồn là API phiếu thị lực của phòng Kinh doanh — CÙNG nguồn trang
/app/chandung vẽ phễu "Lượt vào → Có nhu cầu → Chuyển sang đo". Mấy bài dưới
kiểm phần CỘNG SỐ, chạy trên dữ liệu giả nên không cần mạng.

Mốc đối chiếu khi dựng: tuần 07–13/12/2026 API trả 2.260 lượt vào, khớp đúng
con số phòng Kinh doanh ghi trong file họp tuần.
"""
import khach_ghe


MAU = [
    {"ngay": "2026-12-14", "co_so": "82 Trần Phú", "nguon": "Khách quen",
     "luot": 10, "co_nhu_cau": 7, "chuyen_do": 4, "moi_them": 1},
    {"ngay": "2026-12-15", "co_so": "82 Trần Phú", "nguon": "Facebook",
     "luot": 6, "co_nhu_cau": 4, "chuyen_do": 2, "moi_them": 0},
    {"ngay": "2026-12-15", "co_so": "213 Trần Đại Nghĩa", "nguon": "Đi ngang qua",
     "luot": 4, "co_nhu_cau": 1, "chuyen_do": 0, "moi_them": 0},
]


def test_cong_het_moi_co_so_va_moi_nguon():
    """Một ngày có nhiều dòng (cơ sở × nguồn) — phải cộng hết, không lấy 1 dòng."""
    assert khach_ghe.gop(MAU) == {"luot": 20, "nhu_cau": 12, "chuyen_do": 6}


def test_cat_dung_mot_ngay():
    assert khach_ghe.gop(MAU, tu="2026-12-15", den="2026-12-15") == {
        "luot": 10, "nhu_cau": 5, "chuyen_do": 2}


def test_bo_qua_dong_khong_co_luot():
    """API có thể trả dòng rỗng; cộng vào thì mẫu số %có nhu cầu bị sai."""
    assert khach_ghe.gop([{"ngay": "2026-12-15"}])["luot"] == 0


def test_khong_co_khach_thi_phan_tram_la_None_chu_khong_phai_0():
    """0% đọc trên TV thành 'tệ quá', trong khi sự thật là 'chưa ai vào'."""
    assert khach_ghe._pct(0, 0) is None
    assert khach_ghe._pct(7, 10) == 70.0


def test_api_hong_thi_bao_khong_co_so_chu_khong_bao_0(monkeypatch):
    """Vẽ số 0 lúc API chết là NÓI DỐI: 'hôm nay không ai ghé cửa hàng'.

    Cả cửa hàng nhìn lên TV, nên thà hiện gạch ngang còn hơn hiện số sai.
    """
    monkeypatch.setattr(khach_ghe, "_goi_api", lambda *a, **k: [])
    khach_ghe._CACHE.update({"key": None, "expires": 0.0})
    from datetime import date
    d = khach_ghe.so_lieu(date(2026, 12, 15))
    assert d["co_so_lieu"] is False
    assert d["pct_nhu_cau_hom_nay"] is None


def test_thieu_khoa_api_khong_lam_chet_trang(monkeypatch):
    """Quên đặt PHIEU_THI_LUC_KEY trên Railway thì thẻ trống, KHÔNG sập TV."""
    monkeypatch.setattr(khach_ghe, "API_KEY", "")
    assert khach_ghe._goi_api("2026-12-01", "2026-12-15") == []


def test_khong_hoi_truoc_ngay_co_phieu_thi_luc(monkeypatch):
    """Trước 28/08/2026 cửa hàng dùng khảo sát giấy — hỏi cũng không có."""
    da_goi = {}
    monkeypatch.setattr(khach_ghe, "_goi_api",
                        lambda tu, den: da_goi.update(tu=tu, den=den) or MAU)
    khach_ghe._CACHE.update({"key": None, "expires": 0.0})
    from datetime import date
    khach_ghe.so_lieu(date(2026, 8, 5))
    assert da_goi["tu"] >= khach_ghe.CO_SO_TU


def test_dem_lai_nguon_khong_goi_api_lan_nua(monkeypatch):
    """TV tải lại 30 giây/lần — không đệm là mỗi ngày gọi API gần 3.000 lượt."""
    dem = {"n": 0}

    def _gia(tu, den):
        dem["n"] += 1
        return MAU

    monkeypatch.setattr(khach_ghe, "_goi_api", _gia)
    khach_ghe._CACHE.update({"key": None, "expires": 0.0})
    from datetime import date
    for _ in range(5):
        khach_ghe.so_lieu(date(2026, 12, 15))
    assert dem["n"] == 1, "gọi API lại mỗi lần tải trang"
