import os
import json
import datetime as dt
from zoneinfo import ZoneInfo
from typing import Any, Dict, List, Optional
import requests

TZ = ZoneInfo("Asia/Taipei")
ETF_CODE = "00406A"
DATA_PATH = "docs/data.json"

# 通知設定（在 GitHub Actions Secrets 或本機環境變數中設定）
LINE_TOKEN = os.getenv("LINE_CHANNEL_ACCESS_TOKEN", "")
LINE_USER_ID = os.getenv("LINE_USER_ID", "")
DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "")

# 趨勢與減持門檻
HIGH_PREMIUM_SINGLE = 0.80       # 單日高溢價門檻 (%)
STREAK_PREMIUM_LEVEL = 0.60      # 連續溢價門檻 (%)
DEEP_DISCOUNT_LEVEL = -0.80      # 深度折價門檻 (%)
LAG_SPREAD_LEVEL = -1.00         # 單日相對大盤落後門檻 (pp)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://www.twse.com.tw/",
}


def parse_num(val: Any) -> Optional[float]:
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).replace(",", "").replace("%", "").replace("+", "").strip()
    if s in ("", "-", "--", "N/A", "None", "null"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def fetch_stock_day(stock_no: str, target_date: dt.date) -> Dict[str, Any]:
    yyyymmdd = f"{target_date.year}{target_date.month:02d}01"
    url = f"https://www.twse.com.tw/rwd/zh/afterTrading/STOCK_DAY?date={yyyymmdd}&stockNo={stock_no}&response=json"
    r = requests.get(url, headers=HEADERS, timeout=15)
    r.raise_for_status()
    rows = r.json().get("data", [])
    if not rows:
        return {"found": False}

    target_roc = f"{target_date.year - 1911}/{target_date.month:02d}/{target_date.day:02d}"
    matched, prev = None, None
    for i, row in enumerate(rows):
        if str(row[0]).strip() <= target_roc:
            matched = row
            prev = rows[i - 1] if i > 0 else None
    if not matched:
        matched = rows[-1]
        prev = rows[-2] if len(rows) > 1 else None

    close_p = parse_num(matched[6]) if len(matched) > 6 else None
    prev_p = parse_num(prev[6]) if (prev and len(prev) > 6) else None
    vol_shares = parse_num(matched[1]) if len(matched) > 1 else None
    pct = round(((close_p - prev_p) / prev_p) * 100.0, 2) if (close_p and prev_p) else None

    return {
        "found": True,
        "date_roc": matched[0],
        "close": close_p,
        "pct_change": pct,
        "volume_lots": int(vol_shares / 1000) if vol_shares is not None else None,
    }


def fetch_taiex(target_date: dt.date) -> Dict[str, Any]:
    ymd = target_date.strftime("%Y%m%d")
    url = f"https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date={ymd}&type=IND&response=json"
    r = requests.get(url, headers=HEADERS, timeout=15)
    r.raise_for_status()
    for tbl in r.json().get("tables", []):
        for row in tbl.get("data", []):
            if "發行量加權股價指數" in str(row[0]):
                idx_close = parse_num(row[1]) if len(row) > 1 else None
                sign = str(row[2]) if len(row) > 2 else ""
                pts = parse_num(row[3]) if len(row) > 3 else None
                pct = parse_num(row[4]) if len(row) > 4 else None
                if pct is not None and ("-" in sign or "跌" in sign or (pts or 0) < 0):
                    pct = -abs(pct)
                return {"found": True, "close": idx_close, "pct_change": pct}
    return {"found": False, "close": None, "pct_change": None}


def fetch_t86(stock_no: str, target_date: dt.date) -> Optional[int]:
    ymd = target_date.strftime("%Y%m%d")
    url = f"https://www.twse.com.tw/rwd/zh/fund/T86?date={ymd}&selectType=ALLBUT0999&response=json"
    r = requests.get(url, headers=HEADERS, timeout=15)
    r.raise_for_status()
    for row in r.json().get("data", []):
        if str(row[0]).strip() == stock_no:
            val = parse_num(row[-1])
            return int(round(val / 1000.0)) if val is not None else None
    return None


def fetch_mis_premium(stock_no: str) -> Dict[str, Optional[float]]:
    sess = requests.Session()
    sess.get("https://mis.twse.com.tw/stock/fibest.jsp?stock=00406A", headers=HEADERS, timeout=15)
    url = f"https://mis.twse.com.tw/stock/api/getStockInfo.jsp?ex_ch=tse_{stock_no}.tw&json=1&delay=0"
    r = sess.get(url, headers=HEADERS, timeout=15)
    r.raise_for_status()
    arr = r.json().get("msgArray", [])
    if not arr:
        return {"nav": None, "premium_pct": None}
    item = arr[0]
    price = parse_num(item.get("z"))
    nav = parse_num(item.get("a"))
    prem = round(((price - nav) / nav) * 100.0, 2) if (price and nav and nav > 0) else None
    return {"nav": nav, "premium_pct": prem}


def count_tail_streak(values: List[Optional[float]], predicate) -> int:
    """從最新一筆往回計算連續符合條件的天數。"""
    streak = 0
    for v in reversed(values):
        if v is not None and predicate(v):
            streak += 1
        else:
            break
    return streak


def compute_trends(current: Dict[str, Any], history: List[Dict[str, Any]]) -> Dict[str, Any]:
    seq = history + [current]

    etf_pcts = [r.get("etf_pct") for r in seq]
    idx_pcts = [r.get("idx_pct") for r in seq]
    prems = [r.get("premium_pct") for r in seq]
    insts = [r.get("inst_lots") for r in seq]

    spreads: List[Optional[float]] = []
    for e_p, i_p in zip(etf_pcts, idx_pcts):
        spreads.append(round(e_p - i_p, 2) if (e_p is not None and i_p is not None) else None)

    up_days = count_tail_streak(etf_pcts, lambda x: x > 0)
    down_days = count_tail_streak(etf_pcts, lambda x: x < 0)
    high_prem_days = count_tail_streak(prems, lambda x: x >= STREAK_PREMIUM_LEVEL)
    deep_disc_days = count_tail_streak(prems, lambda x: x <= DEEP_DISCOUNT_LEVEL)
    lag_days = count_tail_streak(spreads, lambda x: x < 0)
    inst_sell_days = count_tail_streak(insts, lambda x: x < 0)

    valid_prems = [x for x in prems if x is not None]
    prem_rising_days = 0
    if len(valid_prems) >= 2:
        for i in range(len(valid_prems) - 1, 0, -1):
            if valid_prems[i] > valid_prems[i - 1]:
                prem_rising_days += 1
            else:
                break

    idx_up_and_lag_2d = False
    if len(seq) >= 2:
        last_two = seq[-2:]
        idx_up_and_lag_2d = all(
            (r.get("idx_pct") is not None and r.get("idx_pct") > 0)
            and (r.get("etf_pct") is not None and r.get("etf_pct") < r.get("idx_pct"))
            for r in last_two
        )

    trend_summary: List[str] = []
    if up_days >= 2:
        trend_summary.append(f"連漲 {up_days} 日")
    if down_days >= 2:
        trend_summary.append(f"連跌 {down_days} 日")
    if high_prem_days >= 2:
        trend_summary.append(f"折溢價連 {high_prem_days} 日 >= +{STREAK_PREMIUM_LEVEL:.2f}%")
    if prem_rising_days >= 2:
        trend_summary.append(f"折溢價連 {prem_rising_days} 日走高")
    if deep_disc_days >= 2:
        trend_summary.append(f"深折價連 {deep_disc_days} 日 <= {DEEP_DISCOUNT_LEVEL:.2f}%")
    if lag_days >= 2:
        trend_summary.append(f"相對大盤連 {lag_days} 日落後")
    if inst_sell_days >= 2:
        trend_summary.append(f"法人連 {inst_sell_days} 日賣超")
    if not trend_summary:
        trend_summary.append("無明顯多日極端連續趨勢")

    return {
        "spread_vs_idx": spreads[-1] if spreads else None,
        "up_days": up_days,
        "down_days": down_days,
        "high_prem_days": high_prem_days,
        "prem_rising_days": prem_rising_days,
        "deep_disc_days": deep_disc_days,
        "lag_days": lag_days,
        "inst_sell_days": inst_sell_days,
        "idx_up_and_lag_2d": idx_up_and_lag_2d,
        "trend_summary": trend_summary,
    }


def evaluate_signal(rec: Dict[str, Any]) -> Dict[str, Any]:
    etf_pct = rec.get("etf_pct")
    prem = rec.get("premium_pct")
    spread = rec.get("spread_vs_idx")
    high_prem_days = rec.get("high_prem_days", 0)
    prem_rising_days = rec.get("prem_rising_days", 0)
    idx_up_and_lag_2d = rec.get("idx_up_and_lag_2d", False)
    inst_sell_days = rec.get("inst_sell_days", 0)
    deep_disc_days = rec.get("deep_disc_days", 0)

    signal = "HOLD"
    badge = "🟢 續抱觀察"
    advice = "目前價量、折溢價與多日趨勢尚在合理區間，維持原有配置與追蹤即可。"
    reasons: List[str] = []

    trim_high_prem_surge = (prem is not None and prem >= HIGH_PREMIUM_SINGLE and (etf_pct or 0) > 1.0)
    trim_prem_streak = (high_prem_days >= 2 and prem_rising_days >= 2)
    trim_lag_on_rally = idx_up_and_lag_2d

    if trim_high_prem_surge or trim_prem_streak or trim_lag_on_rally:
        signal = "TRIM"
        badge = "🔴 建議分批減持"
        if trim_high_prem_surge:
            reasons.append(f"單日漲 {(etf_pct or 0):+.2f}% 且溢價達 +{prem:.2f}%（>= +{HIGH_PREMIUM_SINGLE:.2f}%）")
        if trim_prem_streak:
            reasons.append(f"折溢價連 {high_prem_days} 日 >= +{STREAK_PREMIUM_LEVEL:.2f}% 且連 {prem_rising_days} 日走高")
        if trim_lag_on_rally:
            reasons.append("連續 2 日大盤上漲但 00406A 漲幅皆落後（上檔疑似受限）")
        advice = "溢價偏高或連續跟漲受限，建議分批減持 10%～25% 鎖定利潤，避免溢價收斂或上檔壓抑。"
    else:
        if inst_sell_days >= 3:
            signal = "CAUTION"
            badge = "🟡 留意籌碼轉弱"
            reasons.append(f"三大法人連續 {inst_sell_days} 日賣超")
            advice = "法人籌碼連續偏空，建議暫緩追高並留意短線支撐。"
        if spread is not None and spread <= LAG_SPREAD_LEVEL and signal != "CAUTION":
            signal = "CAUTION"
            badge = "🟡 留意相對落後"
            reasons.append(f"當日相對大盤 {spread:+.2f}pp")
            advice = "當日表現明顯落後大盤，觀察是否為族群輪動或賣方部位影響。"
        if deep_disc_days >= 2 and signal == "HOLD":
            signal = "CAUTION"
            badge = "🟡 留意折價擴大"
            reasons.append(f"折價連 {deep_disc_days} 日 <= {DEEP_DISCOUNT_LEVEL:.2f}%")
            advice = "折價持續加深，短線賣壓較重，建議先觀察承接力道再決定加減碼。"

    if not reasons:
        reasons.append("未觸發減持或轉弱門檻")

    return {
        "signal": signal,
        "badge": badge,
        "advice": advice,
        "reasons": reasons,
    }


def send_trim_alert(rec: Dict[str, Any]) -> None:
    if rec.get("signal") != "TRIM":
        return

    text = "\n".join([
        f"🚨【00406A 減持警示】{rec['date']}",
        f"訊號：{rec['badge']}",
        f"市價：{rec.get('etf_close')}（{rec.get('etf_pct'):+.2f}%）" if rec.get("etf_pct") is not None else f"市價：{rec.get('etf_close')}",
        f"折溢價：{rec.get('premium_pct'):+.2f}%" if rec.get("premium_pct") is not None else "折溢價：-",
        f"趨勢：{'、'.join(rec.get('trend_summary', []))}",
        f"原因：{'；'.join(rec.get('reasons', []))}",
        f"建議：{rec.get('advice')}",
    ])

    if LINE_TOKEN and LINE_USER_ID:
        resp = requests.post(
            "https://api.line.me/v2/bot/message/push",
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {LINE_TOKEN}"},
            json={"to": LINE_USER_ID, "messages": [{"type": "text", "text": text[:4900]}]},
            timeout=15,
        )
        resp.raise_for_status()
        print("已發送 LINE 減持警示")

    if DISCORD_WEBHOOK_URL:
        resp = requests.post(
            DISCORD_WEBHOOK_URL,
            json={"content": text[:1950]},
            timeout=15,
        )
        resp.raise_for_status()
        print("已發送 Discord 減持警示")

    if not ((LINE_TOKEN and LINE_USER_ID) or DISCORD_WEBHOOK_URL):
        print("[提醒] 觸發建議分批減持，但尚未設定 LINE 或 Discord 通知金鑰。")
        print(text)


def main() -> None:
    now_tw = dt.datetime.now(TZ)
    today = now_tw.date()

    os.makedirs(os.path.dirname(DATA_PATH), exist_ok=True)
    history: List[Dict[str, Any]] = []
    if os.path.exists(DATA_PATH):
        with open(DATA_PATH, "r", encoding="utf-8") as f:
            history = json.load(f)

    base_history = [h for h in history if h.get("date") != today.isoformat()]
    base_history.sort(key=lambda x: x["date"])

    etf = fetch_stock_day(ETF_CODE, today)
    taiex = fetch_taiex(today)
    inst = fetch_t86(ETF_CODE, today)
    mis = fetch_mis_premium(ETF_CODE)

    rec: Dict[str, Any] = {
        "date": today.isoformat(),
        "updated_at": now_tw.strftime("%Y-%m-%d %H:%M:%S"),
        "etf_close": etf.get("close"),
        "etf_pct": etf.get("pct_change"),
        "volume_lots": etf.get("volume_lots"),
        "idx_close": taiex.get("close"),
        "idx_pct": taiex.get("pct_change"),
        "inst_lots": inst,
        "mis_nav": mis.get("nav"),
        "premium_pct": mis.get("premium_pct"),
    }

    rec.update(compute_trends(rec, base_history))
    rec.update(evaluate_signal(rec))

    updated_history = base_history + [rec]
    with open(DATA_PATH, "w", encoding="utf-8") as f:
        json.dump(updated_history, f, ensure_ascii=False, indent=2)

    print(f"[{rec['date']}] {rec['badge']} | 趨勢：{'、'.join(rec['trend_summary'])}")
    send_trim_alert(rec)


if __name__ == "__main__":
    main()
