import datetime
import json
import os
import re
from zoneinfo import ZoneInfo
import requests

TZ = ZoneInfo("Asia/Taipei")
DATA_PATH = "docs/data.json"
DEFAULT_PREV_DIVIDEND = 0.138
# 當外部網頁在雲端抓不到淨值時使用的基準淨值（可依最新公告自行修改）
MANUAL_NAV = 7.22

DEFAULT_DIVIDEND_HISTORY = [
    {"ex_date": "2026-12-02", "pay_date": "2026-12-29", "amount": 0.138, "source": "權利金 100%"},
    {"ex_date": "2026-11-03", "pay_date": "2026-11-27", "amount": 0.138, "source": "權利金 100%"},
    {"ex_date": "2026-10-05", "pay_date": "2026-11-02", "amount": 0.138, "source": "權利金 100%"},
    {"ex_date": "2026-09-02", "pay_date": "2026-09-30", "amount": 0.138, "source": "權利金 100%"},
    {"ex_date": "2026-07-31", "pay_date": "2026-08-26", "amount": 0.128, "source": "權利金 100%"},
]


def load_store():
    if not os.path.exists(DATA_PATH):
        return {"records": [], "dividends": DEFAULT_DIVIDEND_HISTORY}
    with open(DATA_PATH, "r", encoding="utf-8") as f:
        raw = json.load(f)
    if isinstance(raw, list):
        return {"records": raw, "dividends": DEFAULT_DIVIDEND_HISTORY}
    records = raw.get("records", [])
    dividends = raw.get("dividends") or DEFAULT_DIVIDEND_HISTORY
    return {"records": records, "dividends": dividends}


def fetch_twse_day(date_str: str):
    """date_str: YYYYMMDD"""
    url = f"https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date={date_str}&type=ALLBUT0999&response=json"
    headers = {"User-Agent": "Mozilla/5.0"}
    resp = requests.get(url, headers=headers, timeout=15)
    resp.raise_for_status()
    data = resp.json()

    etf_close = None
    etf_pct = None
    volume_lots = None
    idx_pct = None

    for table in data.get("tables", []):
        fields = table.get("fields", [])
        rows = table.get("data", [])
        if "指數" in str(fields) and ("漲跌(%)" in str(fields) or "漲跌百分比" in str(fields)):
            for r in rows:
                if any("發行量加權股價指數" in str(cell) for cell in r):
                    for cell in reversed(r):
                        m = re.search(r"([+-]?\d+(?:\.\d+)?)\s*%?", str(cell).replace(",", ""))
                        if m:
                            idx_pct = float(m.group(1))
                            break
        if "證券代號" in fields and "收盤價" in fields:
            idx_code = fields.index("證券代號")
            idx_close = fields.index("收盤價")
            idx_dir = fields.index("漲跌(+/-)") if "漲跌(+/-)" in fields else -1
            idx_diff = fields.index("漲跌價差") if "漲跌價差" in fields else -1
            idx_vol = fields.index("成交股數") if "成交股數" in fields else -1
            for r in rows:
                if str(r[idx_code]).strip() == "00406A":
                    close_str = str(r[idx_close]).replace(",", "").strip()
                    etf_close = float(close_str)
                    if idx_vol >= 0:
                        vol_shares = float(str(r[idx_vol]).replace(",", "").strip() or 0)
                        volume_lots = round(vol_shares / 1000)
                    if idx_diff >= 0:
                        diff_val = float(str(r[idx_diff]).replace(",", "").strip() or 0)
                        sign = -1.0 if (idx_dir >= 0 and "-" in str(r[idx_dir])) else 1.0
                        signed_diff = sign * abs(diff_val)
                        prev_close = etf_close - signed_diff
                        if prev_close > 0:
                            etf_pct = round((signed_diff / prev_close) * 100, 2)
                    break

    inst_lots = None
    t86_url = f"https://www.twse.com.tw/rwd/zh/fund/T86?date={date_str}&selectType=ALLBUT0999&response=json"
    t86 = requests.get(t86_url, headers=headers, timeout=15).json()
    t_fields = t86.get("fields", [])
    t_rows = t86.get("data", [])
    if t_fields and t_rows:
        code_i = t_fields.index("證券代號") if "證券代號" in t_fields else 0
        net_i = -1
        for candidate in ["三大法人買賣超股數", "三大法人買賣超股數(不含外資自營商)"]:
            if candidate in t_fields:
                net_i = t_fields.index(candidate)
                break
        if net_i == -1:
            net_i = len(t_fields) - 1
        for r in t_rows:
            if str(r[code_i]).strip() == "00406A":
                net_shares = float(str(r[net_i]).replace(",", "").strip() or 0)
                inst_lots = round(net_shares / 1000)
                break

    return {
        "etf_close": etf_close,
        "etf_pct": etf_pct,
        "idx_pct": idx_pct,
        "volume_lots": volume_lots,
        "inst_lots": inst_lots,
    }


def fetch_latest_nav(fallback_nav=None):
    """抓取 00406A 最新每單位淨值，失敗時依序使用前一筆淨值或 MANUAL_NAV"""
    session = requests.Session()
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
        "Referer": "https://www.twse.com.tw/",
    }
    urls = [
        "https://www.wantgoo.com/stock/etf/00406a",
        "https://www.wantgoo.com/stock/etf/00406a/discount-premium",
        "https://trustrt.fbs.com.tw/w/wr/wr02_ACDS171-E00900406A.djhtm",
        "https://www.ctbcinvestments.com.tw/Etf/00682450/Combination",
    ]
    for url in urls:
        try:
            resp = session.get(url, headers=headers, timeout=12)
            resp.raise_for_status()
            text = re.sub(r"<[^>]+>", " ", resp.text)
            text = re.sub(r"\s+", " ", text)

            patterns = [
                r"基金每單位淨值(?:\(台幣\))?[^0-9]{0,35}(\d+\.\d{2})",
                r"每單位淨值(?:\(台幣\))?[^0-9]{0,35}(\d+\.\d{2})",
                r"預估淨值[^0-9]{0,35}(\d+\.\d{2})",
                r"最新淨值[^0-9]{0,35}(\d+\.\d{2})",
                r"折溢價[^0-9]{0,40}淨值[^0-9]{0,20}(\d+\.\d{2})",
            ]
            for pat in patterns:
                m = re.search(pat, text)
                if m:
                    val = float(m.group(1))
                    if 2.0 <= val <= 30.0:
                        return val
        except Exception:
            continue

    if fallback_nav is not None:
        return fallback_nav
    return MANUAL_NAV


def evaluate_row(row, history, dividends):
    prev_dividend = dividends[0]["amount"] if dividends else DEFAULT_PREV_DIVIDEND
    etf_pct = row.get("etf_pct")
    idx_pct = row.get("idx_pct")
    spread = round(etf_pct - idx_pct, 2) if (etf_pct is not None and idx_pct is not None) else None
    row["spread_vs_idx"] = spread

    nav = row.get("nav")
    etf_close = row.get("etf_close")
    if nav and etf_close:
        row["true_premium_pct"] = round(((etf_close - nav) / nav) * 100, 2)
    else:
        row["true_premium_pct"] = None

    all_rows = history + [row]
    nav_vals = [r["nav"] for r in all_rows if r.get("nav") is not None]
    prev_navs = [r["nav"] for r in history if r.get("nav") is not None]

    if nav is not None and prev_navs:
        last_nav = prev_navs[-1]
        row["nav_pct"] = round(((nav - last_nav) / last_nav) * 100, 2) if last_nav > 0 else None
    else:
        row["nav_pct"] = None

    if nav is not None and nav_vals:
        peak_nav = max(nav_vals)
        row["nav_dd_from_peak"] = round(((nav - peak_nav) / peak_nav) * 100, 2) if peak_nav > 0 else 0.0
        ma20_slice = nav_vals[-20:]
        ma20 = sum(ma20_slice) / len(ma20_slice)
        row["nav_vs_ma20_pct"] = round(((nav - ma20) / ma20) * 100, 2) if ma20 > 0 else 0.0
    else:
        row["nav_dd_from_peak"] = None
        row["nav_vs_ma20_pct"] = None

    recent_pcts = [abs(r["etf_pct"]) for r in all_rows[-10:] if r.get("etf_pct") is not None]
    avg_abs_move = (sum(recent_pcts) / len(recent_pcts)) if recent_pcts else 1.5
    vol_factor = min(1.15, max(0.75, 0.85 + avg_abs_move * 0.08))
    nav_factor = 1.0
    if nav is not None:
        if nav < 6.0:
            nav_factor = 0.78
        elif nav < 6.8:
            nav_factor = 0.90
        elif nav >= 7.5:
            nav_factor = 1.05

    est_payout = round(prev_dividend * vol_factor * nav_factor, 3)
    achievement_pct = round((est_payout / prev_dividend) * 100, 1) if prev_dividend > 0 else 100.0
    gap_amt = round(est_payout - prev_dividend, 3)

    if achievement_pct >= 95:
        payout_status = "達標可延續"
    elif achievement_pct >= 80:
        payout_status = "小幅承壓・留意降息"
    else:
        payout_status = "配息縮水警戒"

    row["prev_dividend"] = prev_dividend
    row["est_payout"] = est_payout
    row["payout_gap"] = gap_amt
    row["payout_achievement_pct"] = achievement_pct
    row["payout_status"] = payout_status

    reasons = []
    trends = []
    signal = "HOLD"

    if row.get("nav_dd_from_peak") is not None and row["nav_dd_from_peak"] <= -25:
        reasons.append(f"淨值較高點回撤 {row['nav_dd_from_peak']}%，須防配息侵蝕淨值")
        signal = "CAUTION"

    if row.get("nav_vs_ma20_pct") is not None and row["nav_vs_ma20_pct"] < -8:
        reasons.append(f"淨值低於20日均線 {row['nav_vs_ma20_pct']}%，中短線淨值偏弱")
        signal = "CAUTION"

    if achievement_pct < 80:
        reasons.append(f"預估可配 {est_payout:.3f} 元（達成 {achievement_pct}%），低於前次 {prev_dividend:.3f} 元")
        signal = "TRIM"
    elif achievement_pct < 95:
        reasons.append(f"預估可配 {est_payout:.3f} 元（達成 {achievement_pct}%），略低於前次水準")
        if signal == "HOLD":
            signal = "CAUTION"
    else:
        reasons.append(f"預估可配 {est_payout:.3f} 元（達成 {achievement_pct}%），貼近前次 {prev_dividend:.3f} 元水準")

    last3_spreads = [r.get("spread_vs_idx") for r in (history[-2:] + [row]) if r.get("spread_vs_idx") is not None]
    if len(last3_spreads) == 3 and all(s < -1.5 for s in last3_spreads):
        trends.append("連續3日明顯落後大盤")
        if signal == "HOLD":
            signal = "CAUTION"

    if spread is not None and spread <= -4.0:
        reasons.append(f"單日落後大盤 {spread:.2f}pp，波動放大")
        if signal == "HOLD":
            signal = "CAUTION"

    badge_map = {
        "HOLD": "🟢 續抱觀察",
        "CAUTION": "🟡 留意淨值與配息",
        "TRIM": "🔴 建議分批減持",
    }
    advice_map = {
        "HOLD": "淨值與配息達成度尚在可接受區間，持續追蹤權利金波動與折溢價即可。",
        "CAUTION": "淨值或配息達成率出現偏弱訊號，建議檢視部位水位與是否出現『領息縮水、淨值走低』。",
        "TRIM": "預估可配息水準與淨值動能同步轉弱，建議評估分批降低曝險並控制回撤。",
    }

    row["signal"] = signal
    row["badge"] = badge_map[signal]
    row["advice"] = advice_map[signal]
    row["trend_summary"] = trends
    row["reasons"] = reasons
    return row


def main():
    now = datetime.datetime.now(TZ)
    today_str = now.strftime("%Y%m%d")
    iso_date = now.strftime("%Y-%m-%d")

    store = load_store()
    records = store["records"]
    dividends = store["dividends"]

    market = fetch_twse_day(today_str)
    prev_navs = [r["nav"] for r in records if r.get("nav") is not None]
    last_known_nav = prev_navs[-1] if prev_navs else None
    nav = fetch_latest_nav(fallback_nav=last_known_nav)
    print(f"Resolved NAV for {iso_date}: {nav}")

    existing_by_date = {r["date"]: r for r in records}
    base_row = existing_by_date.get(iso_date, {"date": iso_date})

    for k, v in market.items():
        if v is not None:
            base_row[k] = v
    if nav is not None:
        base_row["nav"] = nav
    base_row["updated_at"] = now.strftime("%Y-%m-%d %H:%M:%S")

    merged_map = {r["date"]: r for r in records}
    merged_map[iso_date] = base_row
    sorted_dates = sorted(merged_map.keys())

    evaluated_list = []
    for d in sorted_dates:
        cur = evaluate_row(merged_map[d], evaluated_list, dividends)
        evaluated_list.append(cur)

    os.makedirs(os.path.dirname(DATA_PATH), exist_ok=True)
    with open(DATA_PATH, "w", encoding="utf-8") as f:
        json.dump(
            {
                "records": evaluated_list,
                "dividends": dividends,
            },
            f,
            ensure_ascii=False,
            indent=2,
        )


if __name__ == "__main__":
    main()
