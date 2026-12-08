"""Giữ cho cột Ngân sách/ngày không mất số lần nữa.

Bối cảnh 08/12/2026: cột này mất hết số của những chiến dịch đặt tiền ở cấp
chiến dịch (CBO), chỉ còn số của chiến dịch đặt tiền ở cấp nhóm (ABO). Nguyên
nhân: chương trình hỏi Facebook hai lượt liên tiếp, lượt sau hỏi riêng ngân
sách chiến dịch. Khi hạn mức gọi gần cạn, Facebook cho lượt đầu qua và chặn
lượt sau — mà chỗ nhận kết quả lại bỏ qua lỗi lặng lẽ nên không ai biết.

Các kiểm thử dưới đây không gọi Facebook thật.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@pytest.fixture
def mo_dun(tmp_path):
    """fetcher + fb_cache dùng sổ ghi nhớ riêng cho mỗi bài kiểm thử.

    Trả lại nguyên trạng khi xong, kẻo bài sau nhận phải hàm giả lập.
    """
    import fb_cache
    import fetcher
    duong_cu, goi_cu = fb_cache.DB_PATH, fetcher.graph_nhieu_id
    fb_cache.DB_PATH = str(tmp_path / "cache.db")
    fb_cache._da_tao = False
    fetcher.fb_cache = fb_cache
    yield fetcher, fb_cache
    fetcher.graph_nhieu_id = goi_cu
    fb_cache.DB_PATH = duong_cu
    fb_cache._da_tao = False


def _gia_lap(fetcher, mau, nhat_ky):
    def goi(token, danh_sach, fields, timeout=30):
        nhat_ky.append((fields, list(danh_sach)))
        if fields == "subtype":
            return {m: {"subtype": "ENGAGEMENT"} for m in danh_sach}
        ra = {}
        for m in danh_sach:
            goc = mau.get(m)
            if goc is None:
                continue
            ra[m] = {k: v for k, v in goc.items() if k == "campaign" or k in fields}
        return ra
    fetcher.graph_nhieu_id = goi


MAU_NHOM = {
    # Nhóm đặt tiền ở cấp NHÓM (ABO) — chiến dịch mẹ không có tiền
    "AS_ABO": {"daily_budget": "50000", "campaign": {"id": "C_ABO"},
               "targeting": {"geo_locations": {"cities": [{"key": "1", "name": "Hanoi"}]}}},
    # Nhóm thuộc chiến dịch đặt tiền ở cấp CHIẾN DỊCH (CBO)
    "AS_CBO": {"campaign": {"id": "C_CBO", "daily_budget": "366277"},
               "targeting": {"geo_locations": {"cities": [{"key": "2", "name": "Ho Chi Minh"}]}}},
}


def test_ngan_sach_chien_dich_ve_cung_mot_luot(mo_dun):
    """Tiền của chiến dịch phải về trong CÙNG lượt hỏi nhóm, không hỏi riêng."""
    fetcher, _ = mo_dun
    nhat_ky = []
    _gia_lap(fetcher, MAU_NHOM, nhat_ky)

    kq = fetcher._fetch_adset_targeting("tok", ["AS_ABO", "AS_CBO"])

    assert kq["AS_CBO"]["camp_daily_budget"] == 366277
    assert kq["AS_ABO"]["daily_budget"] == 50000
    # Chỉ được có MỘT lượt hỏi nhóm quảng cáo (lượt subtype là chuyện khác)
    luot_nhom = [f for f, _ in nhat_ky if "daily_budget" in f]
    assert len(luot_nhom) == 1, f"hỏi {len(luot_nhom)} lượt, đáng lẽ 1: {luot_nhom}"
    assert "campaign{" in luot_nhom[0]


def test_lan_sau_khong_hoi_lai_tep_nham(mo_dun):
    """Tệp nhắm đã ghi nhớ thì lần sau chỉ hỏi tiền — nhưng tiền vẫn phải tươi."""
    fetcher, _ = mo_dun
    nhat_ky = []
    mau = {k: dict(v) for k, v in MAU_NHOM.items()}
    _gia_lap(fetcher, mau, nhat_ky)

    lan1 = fetcher._fetch_adset_targeting("tok", ["AS_ABO", "AS_CBO"])
    assert "targeting" in nhat_ky[0][0]

    # Người chạy quảng cáo đổi tiền giữa hai lần
    mau["AS_ABO"]["daily_budget"] = "80000"
    nhat_ky.clear()
    lan2 = fetcher._fetch_adset_targeting("tok", ["AS_ABO", "AS_CBO"])

    assert "targeting" not in nhat_ky[0][0], "lần sau không được kéo lại tệp nhắm"
    assert lan2["AS_ABO"]["daily_budget"] == 80000, "tiền phải lấy mới, không lấy từ sổ"
    assert lan2["AS_CBO"]["camp_daily_budget"] == 366277
    # Phần không đổi thì giữ nguyên
    for ma in ("AS_ABO", "AS_CBO"):
        assert lan2[ma]["vung"] == lan1[ma]["vung"]
        assert lan2[ma]["is_advantage"] == lan1[ma]["is_advantage"]


MAU_QC = {
    "AD1": {"effective_status": "ACTIVE",
            "creative": {"thumbnail_url": "http://t/1.jpg", "image_url": "http://f/1.jpg"}},
    "AD2": {"effective_status": "PAUSED",
            "creative": {"object_story_spec": {"video_data": {"image_url": "http://f/2.jpg"}}}},
}


def test_anh_nho_lai_nhung_trang_thai_bat_tat_van_tuoi(mo_dun):
    fetcher, _ = mo_dun
    nhat_ky = []
    mau = {k: dict(v) for k, v in MAU_QC.items()}
    _gia_lap(fetcher, mau, nhat_ky)

    lan1 = fetcher._fetch_ad_meta("tok", ["AD1", "AD2"])
    assert "creative{" in nhat_ky[0][0]
    assert lan1["AD2"]["full"] == "http://f/2.jpg"
    assert lan1["AD2"]["effective_status"] == "PAUSED"

    mau["AD2"] = dict(mau["AD2"], effective_status="ACTIVE")
    nhat_ky.clear()
    lan2 = fetcher._fetch_ad_meta("tok", ["AD1", "AD2"])

    assert "creative{" not in nhat_ky[0][0], "ảnh đã nhớ rồi, không hỏi lại"
    assert lan2["AD2"]["effective_status"] == "ACTIVE", "bật/tắt phải lấy mới"
    assert lan2["AD2"]["full"] == "http://f/2.jpg", "ảnh lấy từ sổ"
    assert lan2["AD1"]["thumb"] == lan1["AD1"]["thumb"]


def test_facebook_chan_thi_phai_keu_len(caplog, monkeypatch):
    """Bị chặn cả lô thì phải ghi nhật ký, không được im lặng.

    Đây chính là chỗ hỏng đã giấu sự cố 08/12/2026 suốt một tháng.
    """
    import logging

    import fetcher
    import requests

    class _TraLoiLoi:
        @staticmethod
        def json():
            return {"error": {"code": 17, "message": "User request limit reached"}}

    monkeypatch.setattr(requests, "post", lambda *a, **k: _TraLoiLoi())

    with caplog.at_level(logging.WARNING, logger="fetcher"):
        ra = fetcher.graph_nhieu_id("tok", ["X"], "daily_budget")

    assert ra == {}
    assert any("chặn" in r.message.lower() for r in caplog.records), \
        "bị Facebook chặn mà không ghi nhật ký"


def test_tung_ma_bi_tu_choi_cung_phai_ghi_lai(caplog, monkeypatch):
    """Lô đi lọt nhưng vài mã bị từ chối — vẫn phải báo, kèm mã lỗi."""
    import json
    import logging

    import fetcher
    import requests

    class _TraLoi:
        @staticmethod
        def json():
            return [
                {"code": 200, "body": json.dumps({"daily_budget": "50000"})},
                {"code": 403, "body": "{}"},
            ]

    monkeypatch.setattr(requests, "post", lambda *a, **k: _TraLoi())

    with caplog.at_level(logging.WARNING, logger="fetcher"):
        ra = fetcher.graph_nhieu_id("tok", ["A", "B"], "daily_budget")

    assert ra == {"A": {"daily_budget": "50000"}}
    assert any("từ chối" in r.message for r in caplog.records)
    assert any("403" in r.message for r in caplog.records)
