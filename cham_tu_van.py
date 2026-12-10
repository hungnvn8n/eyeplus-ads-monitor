"""Chấm chất lượng tư vấn inbox — đọc hội thoại thật, cho AI đọc hiểu rồi chấm.

Khác với tab /inbox hiện có: tab đó chỉ ĐẾM nhãn ý định (hỏi giá / địa chỉ / mua).
Cái này ĐỌC HIỂU nội dung, chỉ ra chỗ nào tư vấn hỏng và lẽ ra nên nói gì.

Chạy:
    ./venv/bin/python cham_tu_van.py --so-luong 300
    ./venv/bin/python cham_tu_van.py --so-luong 50 --ngay 7      # lô nhỏ 7 ngày gần nhất

Kết quả: exports/cham_tu_van_<ngày>.json  +  bản tóm tắt in ra màn hình.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime
from pathlib import Path

import anthropic
import psycopg2
import psycopg2.extras
from dotenv import load_dotenv

load_dotenv(Path(__file__).with_name(".env"))

MODEL = "claude-opus-5"
SO_LUONG_SONG_SONG = 8

# Tên tư vấn viên chỉ nhận ra được khi họ tự giới thiệu trong hội thoại
# ("em là Thu", "Em là Ngọc"). Pancake không trả người phụ trách về kho, nên
# phần còn lại gom vào "(không nêu tên)" — xem ghi chú cuối file.
RE_TEN_NV = re.compile(
    r"[Ee]m (?:là|la|tên là) "
    r"([A-ZĐÂĂÊÔƠƯÁÀẢÃẠ][a-zđâăêôơưáàảãạéèẻẽẹíìỉĩịóòỏõọúùủũụýỳỷỹỵ]+)"
)

SYSTEM = """Bạn là quản lý đào tạo chăm sóc khách hàng của Eye Plus — chuỗi cửa hàng kính mắt Việt Nam.

Bạn đọc một hội thoại thật giữa khách và tư vấn viên trên Facebook Messenger, rồi chấm chất lượng tư vấn.

BỐI CẢNH NGHIỆP VỤ
- Mục tiêu của mỗi hội thoại: lấy được số điện thoại khách HOẶC hẹn được khách tới cửa hàng. Bán hàng xảy ra tại cửa hàng, không phải trên chat.
- Eye Plus đo mắt miễn phí tại mọi cơ sở. Giá tròng phụ thuộc số độ, nên khách chưa biết độ thì không báo giá chính xác được.
- Tư vấn viên là người có kinh nghiệm, nắm chắc sản phẩm. Lỗi hay gặp KHÔNG phải thiếu kiến thức mà là: trả lời xong rồi dừng, không dẫn khách sang bước tiếp theo.

CÁCH CHẤM — 6 trục, mỗi trục 0-10
1. nghe_dung_y: có trả lời đúng cái khách hỏi không, hay trả lạc sang thứ khác / bỏ qua điều khách vừa nói
2. the_dan_dat: có chủ động đặt bước tiếp theo cho khách không, hay chỉ thụ động chờ khách hỏi tiếp
3. xu_ly_tu_choi: khi khách chần chừ / chê đắt / nói "để xem thêm" thì có giữ được không
4. chot_buoc_tiep: có xin số điện thoại hoặc hẹn lịch tới cửa hàng không, và có xin đúng lúc không (sau lượt trao đổi thứ 2-3 là tốt nhất; xin ngay câu đầu là quá sớm)
5. ngon_tu: xưng hô, chính tả, độ dễ đọc, có gửi khối chữ dài khó nuốt không
6. loi_ky_thuat: dán nhầm câu mẫu, gửi trùng một câu hai lần, bot trả lời sai ngôn ngữ, sai thông tin sản phẩm

QUY TẮC
- Mọi nhận xét phải dẫn lại ĐÚNG NGUYÊN VĂN câu trong hội thoại. Không bịa, không diễn giải thành câu khác.
- Câu "nen_noi" phải là câu tư vấn viên dùng được ngay, viết bằng giọng Eye Plus (xưng "em", gọi khách "mình"/"anh"/"chị", lịch sự, không dùng từ thô).
- Nếu hội thoại quá ngắn hoặc khách không nói gì thực chất, cho điểm theo đúng những gì quan sát được và ghi rõ trong "ghi_chu".
- Viết toàn bộ bằng tiếng Việt."""

SCHEMA = {
    "type": "object",
    "properties": {
        "diem": {
            "type": "object",
            "properties": {
                "nghe_dung_y": {"type": "integer"},
                "the_dan_dat": {"type": "integer"},
                "xu_ly_tu_choi": {"type": "integer"},
                "chot_buoc_tiep": {"type": "integer"},
                "ngon_tu": {"type": "integer"},
                "loi_ky_thuat": {"type": "integer"},
            },
            "required": [
                "nghe_dung_y", "the_dan_dat", "xu_ly_tu_choi",
                "chot_buoc_tiep", "ngon_tu", "loi_ky_thuat",
            ],
            "additionalProperties": False,
        },
        "diem_tong": {"type": "integer"},
        "ket_qua": {
            "type": "string",
            "enum": ["lay_duoc_sdt", "hen_duoc_lich", "khach_con_quan_tam", "khach_bo_di"],
        },
        "diem_sang": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "trich_dan": {"type": "string"},
                    "vi_sao_hay": {"type": "string"},
                },
                "required": ["trich_dan", "vi_sao_hay"],
                "additionalProperties": False,
            },
        },
        "cho_hong": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "loai": {
                        "type": "string",
                        "enum": [
                            "khong_nghe_khach", "khong_dan_dat", "mat_khach_khi_chan_chu",
                            "khong_chot", "ngon_tu", "loi_ky_thuat",
                        ],
                    },
                    "trich_dan": {"type": "string"},
                    "vi_sao_hong": {"type": "string"},
                    "nen_noi": {"type": "string"},
                    "muc_do": {"type": "string", "enum": ["nang", "vua", "nhe"]},
                },
                "required": ["loai", "trich_dan", "vi_sao_hong", "nen_noi", "muc_do"],
                "additionalProperties": False,
            },
        },
        "buoc_ngoat": {
            "type": "string",
            "description": "Câu nào trong hội thoại là chỗ quyết định thắng/thua. Trích nguyên văn kèm một câu giải thích.",
        },
        "ghi_chu": {"type": "string"},
    },
    "required": ["diem", "diem_tong", "ket_qua", "diem_sang", "cho_hong", "buoc_ngoat", "ghi_chu"],
    "additionalProperties": False,
}

SQL_LAY_HOI_THOAI = """
with c as (
  select conv_id,
    max(case when customer_phone is not null and customer_phone <> '' then 1 else 0 end) co_sdt,
    count(*) filter (where direction = 'in') tin_khach,
    count(*) tong_tin,
    min(msg_ts) t0
  from pancake_messages
  where msg_ts > now() - interval '%(ngay)s days'
    and page_name = any(%(pages)s)
  group by 1
),
pick as (
  select conv_id, co_sdt, tin_khach, t0
  from c
  where tin_khach >= 3 and tong_tin between 6 and 40
  order by md5(conv_id)
  limit %(so_luong)s
)
select p.conv_id, p.co_sdt, p.tin_khach, p.t0,
  string_agg(
    case when m.direction = 'in' then 'KHÁCH: '
         when m.actor = 'nhan_vien' then 'TƯ VẤN VIÊN: '
         when m.actor = 'ai_fb' then 'BOT: '
         else 'TỰ ĐỘNG: ' end
    || left(coalesce(m.content, '[trống]'), 400),
    E'\n' order by m.msg_ts
  ) as noi_dung
from pick p
join pancake_messages m using (conv_id)
where m.msg_ts > now() - interval '%(ngay)s days'
group by p.conv_id, p.co_sdt, p.tin_khach, p.t0
"""


def lay_hoi_thoai(so_luong: int, ngay: int, pages: list[str]) -> list[dict]:
    url = os.environ.get("ROLLUP_DATABASE_URL", "")
    if not url:
        sys.exit("Thiếu ROLLUP_DATABASE_URL trong .env")
    with psycopg2.connect(url, connect_timeout=20) as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(SQL_LAY_HOI_THOAI,
                        {"so_luong": so_luong, "ngay": ngay, "pages": pages})
            return [dict(r) for r in cur.fetchall()]


def doan_ten_nv(noi_dung: str) -> str:
    for dong in noi_dung.split("\n"):
        if dong.startswith("TƯ VẤN VIÊN:"):
            m = RE_TEN_NV.search(dong)
            if m:
                return m.group(1)
    return "(không nêu tên)"


def ca_truc(t0: datetime) -> str:
    gio = t0.astimezone().hour
    if 8 <= gio <= 17:
        return "Ca ngày 08-18h"
    if 18 <= gio <= 22:
        return "Ca tối 18-23h"
    return "Ca đêm 23-08h"


def cham_mot(client: anthropic.Anthropic, ht: dict) -> dict | None:
    loi_nhan = (
        f"Hội thoại cần chấm (khách nhắn {ht['tin_khach']} tin):\n\n"
        f"{ht['noi_dung']}\n\n"
        "Chấm theo 6 trục đã nêu."
    )
    for lan in range(3):
        try:
            resp = client.messages.create(
                model=MODEL,
                max_tokens=8000,
                system=[{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}],
                messages=[{"role": "user", "content": loi_nhan}],
                output_config={"effort": "medium",
                               "format": {"type": "json_schema", "schema": SCHEMA}},
            )
            if resp.stop_reason == "refusal":
                return None
            text = next(b.text for b in resp.content if b.type == "text")
            kq = json.loads(text)
            kq["conv_id"] = ht["conv_id"]
            kq["co_sdt_that"] = ht["co_sdt"]
            kq["tin_khach"] = ht["tin_khach"]
            kq["nhan_vien"] = doan_ten_nv(ht["noi_dung"])
            kq["ca"] = ca_truc(ht["t0"])
            kq["bat_dau"] = ht["t0"].isoformat()
            kq["_tokens"] = {
                "vao": resp.usage.input_tokens,
                "doc_cache": resp.usage.cache_read_input_tokens or 0,
                "ra": resp.usage.output_tokens,
            }
            return kq
        except anthropic.RateLimitError as e:
            cho = int(e.response.headers.get("retry-after", "20"))
            print(f"  · chạm giới hạn, chờ {cho}s", flush=True)
            time.sleep(cho)
        except anthropic.APIStatusError as e:
            if e.status_code >= 500 and lan < 2:
                time.sleep(3 * (lan + 1))
                continue
            print(f"  · lỗi {e.status_code}: {e.message}", flush=True)
            return None
        except anthropic.APIConnectionError:
            if lan < 2:
                time.sleep(3 * (lan + 1))
                continue
            return None
    return None


def tom_tat(kq: list[dict]) -> None:
    if not kq:
        print("Không chấm được hội thoại nào.")
        return

    truc = ["nghe_dung_y", "the_dan_dat", "xu_ly_tu_choi", "chot_buoc_tiep", "ngon_tu", "loi_ky_thuat"]
    ten_truc = {
        "nghe_dung_y": "Nghe đúng ý khách",
        "the_dan_dat": "Thế dẫn dắt",
        "xu_ly_tu_choi": "Xử lý khi khách chần chừ",
        "chot_buoc_tiep": "Chốt bước tiếp theo",
        "ngon_tu": "Ngôn từ",
        "loi_ky_thuat": "Lỗi kỹ thuật",
    }

    print(f"\n{'='*64}\nĐÃ CHẤM {len(kq)} HỘI THOẠI\n{'='*64}")

    print("\n── Điểm trung bình theo trục (thấp nhất lên đầu) ──")
    diem_truc = {t: sum(k["diem"][t] for k in kq) / len(kq) for t in truc}
    for t, d in sorted(diem_truc.items(), key=lambda x: x[1]):
        print(f"  {ten_truc[t]:<30} {d:4.1f}/10")

    print("\n── Lỗi hay gặp nhất ──")
    dem_loi = Counter()
    nang = Counter()
    for k in kq:
        for h in k["cho_hong"]:
            dem_loi[h["loai"]] += 1
            if h["muc_do"] == "nang":
                nang[h["loai"]] += 1
    ten_loi = {
        "khong_nghe_khach": "Không nghe khách nói gì",
        "khong_dan_dat": "Trả lời xong rồi dừng",
        "mat_khach_khi_chan_chu": "Buông khi khách chần chừ",
        "khong_chot": "Không xin số / không hẹn lịch",
        "ngon_tu": "Ngôn từ",
        "loi_ky_thuat": "Lỗi kỹ thuật",
    }
    for loai, n in dem_loi.most_common():
        print(f"  {ten_loi.get(loai, loai):<30} {n:4d} lần  (nặng: {nang[loai]})")

    print("\n── Theo tư vấn viên ──")
    theo_nv = defaultdict(list)
    for k in kq:
        theo_nv[k["nhan_vien"]].append(k)
    for nv, ds in sorted(theo_nv.items(), key=lambda x: -len(x[1])):
        tb = sum(k["diem_tong"] for k in ds) / len(ds)
        chot = sum(1 for k in ds if k["ket_qua"] in ("lay_duoc_sdt", "hen_duoc_lich"))
        print(f"  {nv:<20} {len(ds):3d} hội thoại · điểm TB {tb:4.1f}/60 · chốt được {chot}")

    print("\n── Theo ca ──")
    theo_ca = defaultdict(list)
    for k in kq:
        theo_ca[k["ca"]].append(k)
    for ca, ds in sorted(theo_ca.items()):
        tb = sum(k["diem_tong"] for k in ds) / len(ds)
        print(f"  {ca:<20} {len(ds):3d} hội thoại · điểm TB {tb:4.1f}/60")

    print("\n── 5 hội thoại điểm thấp nhất (quản lý nên đọc lại) ──")
    for k in sorted(kq, key=lambda x: x["diem_tong"])[:5]:
        print(f"\n  [{k['diem_tong']}/60] {k['nhan_vien']} · {k['ca']} · {k['conv_id'][-16:]}")
        print(f"      Bước ngoặt: {k['buoc_ngoat'][:170]}")
        for h in k["cho_hong"][:2]:
            print(f"      ✗ {h['trich_dan'][:110]}")
            print(f"        → nên nói: {h['nen_noi'][:150]}")

    vao = sum(k["_tokens"]["vao"] for k in kq)
    cache = sum(k["_tokens"]["doc_cache"] for k in kq)
    ra = sum(k["_tokens"]["ra"] for k in kq)
    chi = (vao / 1e6) * 5 + (cache / 1e6) * 0.5 + (ra / 1e6) * 25
    print(f"\n── Chi phí lô này ──\n  {vao:,} chữ vào · {cache:,} đọc lại bộ nhớ · {ra:,} chữ ra")
    print(f"  Ước tính: {chi:,.2f} USD  (~{chi*26000:,.0f}đ)  ·  {chi/len(kq)*26000:,.0f}đ/hội thoại")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--so-luong", type=int, default=300)
    ap.add_argument("--ngay", type=int, default=30)
    ap.add_argument("--page", default="KinhMatEyePlus,EyePlus4Her")
    args = ap.parse_args()

    pages = [p.strip() for p in args.page.split(",") if p.strip()]
    print(f"Lấy {args.so_luong} hội thoại ({args.ngay} ngày gần nhất, page: {', '.join(pages)})…")
    ds = lay_hoi_thoai(args.so_luong, args.ngay, pages)
    print(f"Lấy được {len(ds)} hội thoại. Bắt đầu chấm bằng {MODEL}…\n")

    client = anthropic.Anthropic()
    kq: list[dict] = []
    with ThreadPoolExecutor(max_workers=SO_LUONG_SONG_SONG) as pool:
        futs = {pool.submit(cham_mot, client, ht): ht for ht in ds}
        for i, fut in enumerate(as_completed(futs), 1):
            r = fut.result()
            if r:
                kq.append(r)
            if i % 10 == 0 or i == len(ds):
                print(f"  …{i}/{len(ds)} (chấm được {len(kq)})", flush=True)

    out = Path(__file__).with_name("exports")
    out.mkdir(exist_ok=True)
    f = out / f"cham_tu_van_{date.today().isoformat()}.json"
    f.write_text(json.dumps(kq, ensure_ascii=False, indent=2), encoding="utf-8")
    tom_tat(kq)
    print(f"\nChi tiết từng hội thoại: {f}")


if __name__ == "__main__":
    main()
