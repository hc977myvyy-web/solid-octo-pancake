import os
import time
import threading
import concurrent.futures
from pathlib import Path
from datetime import date, datetime, timedelta, timezone

import numpy as np
import pandas as pd
import requests
import streamlit as st
import yfinance as yf

# --- セッションステートの初期化 ---
_defaults = {
    "market_filter": "すべて",
    "sector_filter": "すべて",
    "data_source": "J-Quants",
    "use_ytd_low": True,
    "use_decline": True,
    "use_ore_teki": False,
}
for _k, _v in _defaults.items():
    if _k not in st.session_state:
        st.session_state[_k] = _v

# --- スクリーニング条件（固定値） ---
LOOKBACK_DAYS = 20             # 出来高の集計日数（営業日）
MIN_AVG_VOLUME = 10000         # 平均出来高の下限（株）
DECLINE_THRESHOLD_PCT = 20.0   # 直近3ヶ月の高値からの下落率（約20%以上）
DECLINE_LOOKBACK_DAYS = 92     # 「直近3ヶ月」の目安（暦日ベース）
ORE_TEKI_PRICE_MIN = 1000.0    # 「俺的株」の株価下限（円）
ORE_TEKI_PRICE_MAX = 2000.0    # 「俺的株」の株価上限（円）

# --- J-Quants 設定 ---
JQUANTS_BASE_URL = "https://api.jquants.com/v2"
JQUANTS_MIN_INTERVAL = 1.1     # Lightプラン(60req/分)を踏まえた最小リクエスト間隔（秒）
JQUANTS_WORKERS = 3
CACHE_DIR = Path(".jq_cache")

# --- ページ設定 ---
st.set_page_config(page_title="株式スクリーニングツール", page_icon="📈", layout="wide")

# --- 設定 (Secrets) ---
try:
    DISCORD_WEBHOOK_URL = st.secrets["DISCORD_WEBHOOK_URL"]
except Exception:
    DISCORD_WEBHOOK_URL = ""
try:
    JQUANTS_API_KEY_SECRET = st.secrets["JQUANTS_API_KEY"]
except Exception:
    JQUANTS_API_KEY_SECRET = ""


def today_jst():
    return (datetime.now(timezone.utc) + timedelta(hours=9)).date()


# ============================================================
# 銘柄一覧（data_j.xls）
# ============================================================
def classify_size(scale_label):
    """TOPIX規模区分 → 大型株(Core30+Large70)/中型株(Mid400)/小型株(その他)"""
    if not isinstance(scale_label, str):
        return "小型株"
    if scale_label in ("TOPIX Core30", "TOPIX Large70"):
        return "大型株"
    if scale_label == "TOPIX Mid400":
        return "中型株"
    return "小型株"


@st.cache_data(ttl=86400)
def load_jpx_data():
    try:
        df = pd.read_excel("data_j.xls")
        df = df[df['市場・商品区分'].notna()]
        # ETF・ETN・REIT等を除外し、普通株式（内国株式）のみ対象にする
        df = df[df['市場・商品区分'].str.contains('内国株式', na=False)]
        if '規模区分' in df.columns:
            df['規模カテゴリ'] = df['規模区分'].apply(classify_size)
        return df
    except Exception as e:
        st.error(f"銘柄データの取得に失敗しました: data_j.xls ファイルを確認してください: {e}")
        return pd.DataFrame()


# ============================================================
# J-Quants クライアント（全銘柄を日付ごとにまとめて取得）
# ============================================================
class JQuantsError(Exception):
    pass


class JQuantsAuthError(JQuantsError):
    pass


class RateLimiter:
    """スレッド間で共有するシンプルなレートリミッタ（リクエスト開始間隔を一定以上空ける）"""

    def __init__(self, min_interval):
        self.min_interval = min_interval
        self._lock = threading.Lock()
        self._next = 0.0

    def wait(self):
        with self._lock:
            now = time.monotonic()
            start = max(now, self._next)
            self._next = start + self.min_interval
        delay = start - now
        if delay > 0:
            time.sleep(delay)


RATE_LIMITER = RateLimiter(JQUANTS_MIN_INTERVAL)


@st.cache_resource
def get_mem_cache():
    """日付ごとの株価データをプロセス内に保持する（再実行しても消えない）"""
    return {}


def _jq_get(path, params, api_key):
    url = f"{JQUANTS_BASE_URL}{path}"
    headers = {"x-api-key": api_key}
    last_err = None
    for attempt in range(5):
        RATE_LIMITER.wait()
        try:
            res = requests.get(url, headers=headers, params=params, timeout=30)
        except requests.RequestException as e:
            last_err = e
            time.sleep(2 * (attempt + 1))
            continue
        if res.status_code == 200:
            return res.json()
        if res.status_code in (401, 403):
            raise JQuantsAuthError(
                f"認証エラー({res.status_code})：APIキーまたは契約プランを確認してください ({res.text[:120]})"
            )
        if res.status_code == 429 or res.status_code >= 500:
            last_err = f"HTTP {res.status_code}"
            time.sleep(5 * (attempt + 1))
            continue
        raise JQuantsError(f"HTTP {res.status_code}: {res.text[:200]}")
    raise JQuantsError(f"取得に失敗しました: {last_err}")


def jq_fetch_all(path, params, api_key):
    """pagination_key を辿って全件取得する"""
    rows = []
    pagination_key = None
    while True:
        p = dict(params)
        if pagination_key:
            p["pagination_key"] = pagination_key
        payload = _jq_get(path, p, api_key)
        rows.extend(payload.get("data", []))
        pagination_key = payload.get("pagination_key")
        if not pagination_key:
            break
    return rows


def _normalize_bars(rows, ds):
    """日足(全銘柄)の生データ → [Date, Code(4桁), High, Low, Close, Volume]"""
    cols = ["Date", "Code", "High", "Low", "Close", "Volume"]
    if not rows:
        return pd.DataFrame(columns=cols)
    df = pd.DataFrame(rows)
    need = ["Code", "AdjH", "AdjL", "AdjC", "AdjVo"]
    if any(c not in df.columns for c in need):
        return pd.DataFrame(columns=cols)
    df = df[need].rename(columns={"AdjH": "High", "AdjL": "Low", "AdjC": "Close", "AdjVo": "Volume"})
    # 普通株式（5桁コードの末尾が0）のみ。優先株や投信等は除外し、4桁コードに変換
    df = df[df["Code"].astype(str).str.len().eq(5) & df["Code"].astype(str).str.endswith("0")]
    df["Code"] = df["Code"].astype(str).str[:4]
    for c in ["High", "Low", "Close", "Volume"]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df.dropna(subset=["Close"])  # 売買が成立していない銘柄は除外
    df.insert(0, "Date", pd.Timestamp(datetime.strptime(ds, "%Y%m%d")))
    return df.reset_index(drop=True)


def _disk_path(ds):
    return CACHE_DIR / f"bars_v1_{ds}.pkl"


def _read_disk(ds):
    p = _disk_path(ds)
    if p.exists():
        try:
            return pd.read_pickle(p)
        except Exception:
            return None
    return None


def _write_disk(ds, df):
    try:
        CACHE_DIR.mkdir(exist_ok=True)
        tmp = CACHE_DIR / f"bars_v1_{ds}.{threading.get_ident()}.tmp"
        df.to_pickle(tmp)
        os.replace(tmp, _disk_path(ds))
    except Exception:
        pass


def is_bars_cached(d, today, mem):
    ds = d.strftime("%Y%m%d")
    if d >= today:
        entry = mem.get(ds)
        return bool(entry and time.time() - entry[1] < 600)
    return ds in mem or _disk_path(ds).exists()


def get_bars_for_date(d, today, api_key, mem):
    """1営業日分の全銘柄日足。過去日はディスク/メモリにキャッシュし、当日は10分だけ保持する"""
    ds = d.strftime("%Y%m%d")
    is_today = d >= today
    entry = mem.get(ds)
    if entry and (not is_today or time.time() - entry[1] < 600):
        return entry[0]
    if not is_today:
        cached = _read_disk(ds)
        if cached is not None:
            mem[ds] = (cached, time.time())
            return cached
    rows = jq_fetch_all("/equities/bars/daily", {"date": ds}, api_key)
    df = _normalize_bars(rows, ds)
    mem[ds] = (df, time.time())
    if not is_today:
        _write_disk(ds, df)
    return df


def business_dates(start, end):
    return [start + timedelta(days=i) for i in range((end - start).days + 1)
            if (start + timedelta(days=i)).weekday() < 5]


def compute_start(today, lookback_days, decline_lookback_days, use_ytd, need_decline):
    """判定に必要な最も古い日付（出来高・年初来・直近3ヶ月のうち必要なもの）"""
    starts = [today - timedelta(days=int(lookback_days * 2.2) + 5)]
    if use_ytd:
        starts.append(date(today.year, 1, 1))
    if need_decline:
        starts.append(today - timedelta(days=decline_lookback_days))
    return min(starts)


def load_bars_jquants(dates, today, api_key, mem, progress_cb=None):
    frames, failed = [], []
    done = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=JQUANTS_WORKERS) as ex:
        futs = {ex.submit(get_bars_for_date, d, today, api_key, mem): d for d in dates}
        for f in concurrent.futures.as_completed(futs):
            try:
                frames.append(f.result())
            except JQuantsAuthError:
                for ff in futs:
                    ff.cancel()
                raise
            except Exception:
                failed.append(futs[f])
            done += 1
            if progress_cb:
                progress_cb(done, len(dates))
    frames = [f for f in frames if f is not None and not f.empty]
    if not frames:
        return pd.DataFrame(columns=["Date", "Code", "High", "Low", "Close", "Volume"]), failed
    return pd.concat(frames, ignore_index=True), failed


@st.cache_data(ttl=3600, show_spinner=False)
def fetch_jquants_history(code, from_str, to_str, api_key):
    """1銘柄の日足（個別検索用）。Index=Date, columns=High/Low/Close/Volume"""
    rows = jq_fetch_all("/equities/bars/daily", {"code": code, "from": from_str, "to": to_str}, api_key)
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows)
    if "Date" not in df.columns:
        return pd.DataFrame()
    df["Date"] = pd.to_datetime(df["Date"])
    df = df.sort_values("Date").set_index("Date")
    df = df.rename(columns={"AdjH": "High", "AdjL": "Low", "AdjC": "Close", "AdjVo": "Volume"})
    keep = [c for c in ["High", "Low", "Close", "Volume"] if c in df.columns]
    return df[keep].dropna(how="all")


@st.cache_data(ttl=3600, show_spinner=False)
def fetch_valuation_map(api_key, ref_date_str):
    """
    バリュエーション指標（PER/PBR/ROE等）を、直近の営業日分まとめて1回で取得する。
    ref_date から遡って、データが存在する最初の日を使う。
    """
    ref = date.fromisoformat(ref_date_str)
    for back in range(0, 8):
        d = ref - timedelta(days=back)
        if d.weekday() >= 5:
            continue
        rows = jq_fetch_all("/equities/valuation", {"date": d.strftime("%Y%m%d")}, api_key)
        if rows:
            result = {}
            for r in rows:
                code5 = str(r.get("Code", ""))
                if len(code5) != 5 or not code5.endswith("0"):
                    continue

                def _f(key, scale=1.0):
                    v = r.get(key)
                    try:
                        return float(v) * scale if v is not None and v != "" else None
                    except (TypeError, ValueError):
                        return None

                result[code5[:4]] = {
                    "PER": _f("PER"),
                    "FwdPER": _f("FwdPER"),
                    "PBR": _f("PBR"),
                    "ROE": _f("ROE", 100.0),
                    "MktCap": _f("MktCap"),
                }
            return {"date": d.isoformat(), "map": result}
    return {"date": None, "map": {}}


# ============================================================
# yfinance（従来方式・予備）
# ============================================================
@st.cache_data(ttl=1800, show_spinner=False)
def fetch_yfinance_history(code, from_date_str, to_date_str):
    try:
        ticker = yf.Ticker(f"{code}.T")
        hist = ticker.history(start=from_date_str, end=to_date_str)
        if hist.empty:
            return pd.DataFrame()
        return hist[["High", "Low", "Close", "Volume"]]
    except Exception:
        return pd.DataFrame()


@st.cache_data(ttl=1800, show_spinner=False)
def fetch_per_yfinance(code):
    try:
        info = yf.Ticker(f"{code}.T").info
        per = info.get('trailingPE') or info.get('forwardPE')
        if not per:
            price = info.get('currentPrice') or info.get('regularMarketPrice') or info.get('previousClose')
            eps = info.get('trailingEps') or info.get('forwardEps')
            if price and eps and eps > 0:
                per = price / eps
        return per
    except Exception:
        return None


def build_history_yfinance(codes, start, today, progress_cb=None):
    from_str = start.strftime("%Y-%m-%d")
    to_str = (today + timedelta(days=1)).strftime("%Y-%m-%d")  # endは含まれないので翌日を指定
    parts = []
    done = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        futs = {ex.submit(fetch_yfinance_history, c, from_str, to_str): c for c in codes}
        for f in concurrent.futures.as_completed(futs):
            h = f.result()
            if h is not None and not h.empty:
                h = h.copy()
                h["Date"] = pd.to_datetime(h.index).tz_localize(None).normalize()
                h["Code"] = futs[f]
                parts.append(h.reset_index(drop=True))
            done += 1
            if progress_cb:
                progress_cb(done, len(codes))
    if not parts:
        return pd.DataFrame(columns=["Date", "Code", "High", "Low", "Close", "Volume"])
    return pd.concat(parts, ignore_index=True)


# ============================================================
# スクリーニング本体（全銘柄をまとめてベクトル演算）
# ============================================================
def screen_dataframe(hist, codes, min_vol, lookback, decline_thr, decline_days,
                     use_ytd, use_decline, use_ore, price_min, price_max, today):
    """
    hist: [Date, Code, High, Low, Close, Volume]（全銘柄・複数日）
    条件：①直近N日平均出来高≧下限（常時） ②年初来安値更新 ③直近3ヶ月高値からの下落率 ④俺的株の株価レンジ
    最新営業日に売買が成立している銘柄のみ対象にする。
    戻り値: (結果DataFrame, 最新営業日Timestamp)
    """
    df = hist[hist["Code"].isin(codes)]
    if df.empty:
        return pd.DataFrame(), None
    df = df.sort_values(["Code", "Date"])
    latest = df["Date"].max()
    last = df[df["Date"] == latest].set_index("Code")

    tail = df.groupby("Code").tail(lookback)
    vol = tail.groupby("Code")["Volume"].agg(["mean", "count"])
    res = pd.DataFrame({"avg_volume": vol["mean"], "vol_cnt": vol["count"]})
    res = res.join(
        last[["Close", "Low"]].rename(columns={"Close": "latest_close", "Low": "latest_low"}),
        how="inner",
    )

    jan1 = pd.Timestamp(date(today.year, 1, 1))
    ytd = df[df["Date"] >= jan1].groupby("Code")["Low"].agg(["min", "count"])
    res["ytd_low"] = ytd["min"]
    res["ytd_cnt"] = ytd["count"]
    res["ytd_hit"] = (res["ytd_cnt"] >= 2) & (res["latest_low"] <= res["ytd_low"])

    dfrom = pd.Timestamp(today - timedelta(days=decline_days))
    rec = df[df["Date"] >= dfrom].groupby("Code")["High"].agg(["max", "count"])
    res["recent_high"] = rec["max"]
    res["rec_cnt"] = rec["count"]
    res["decline_pct"] = (res["recent_high"] - res["latest_close"]) / res["recent_high"] * 100
    res.loc[(res["rec_cnt"] < 2) | (res["recent_high"] <= 0), "decline_pct"] = np.nan

    mask = (res["vol_cnt"] >= lookback) & (res["avg_volume"] >= min_vol)
    if use_ytd:
        mask &= res["ytd_hit"]
    if use_decline or use_ore:
        mask &= res["decline_pct"] >= decline_thr
    if use_ore:
        mask &= res["latest_close"].between(price_min, price_max)

    out = res[mask].reset_index().rename(columns={"index": "Code"})
    return out, latest


# ============================================================
# 共通ヘルパー
# ============================================================
def send_discord_notify(msg):
    if DISCORD_WEBHOOK_URL:
        try:
            requests.post(DISCORD_WEBHOOK_URL, json={"content": msg}, timeout=10)
        except Exception:
            pass


def tradingview_symbol_url(code):
    """TradingView（日本語）のシンボルページ。アプリ起動はユニバーサルリンク頼み（WebView内では不可）"""
    return f"https://jp.tradingview.com/symbols/TSE-{code}/"


GEMINI_URL = "https://gemini.google.com/app"


def build_fundamental_prompt(company_name, code):
    return (
        f"{company_name}（証券コード: {code}、東京証券取引所上場）について、"
        f"直近の業績・財務状況をふまえたファンダメンタル分析をお願いします。\n"
        f"・強み、割安感、注目ポイントを3行程度で\n"
        f"・年初来安値を更新し、出来高が増えている背景として考えられる要因も教えてください"
    )


def valuation_parts(v):
    parts = []
    if not v:
        return parts
    if v.get("PER") is not None:
        parts.append(f"PER: {v['PER']:.1f}倍")
    if v.get("PBR") is not None:
        parts.append(f"PBR: {v['PBR']:.2f}倍")
    if v.get("ROE") is not None:
        parts.append(f"ROE: {v['ROE']:.1f}%")
    return parts


def get_valuation_info(codes, api_key, ref_date_str):
    """code → {PER, PBR, ROE...}。J-Quantsキーがあればまとめて1回で取得、無ければyfinanceでPERのみ"""
    if api_key:
        try:
            return fetch_valuation_map(api_key, ref_date_str)["map"]
        except JQuantsError as e:
            st.warning(f"J-QuantsからPER等を取得できませんでした: {e}")
    info = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        futs = {ex.submit(fetch_per_yfinance, c): c for c in codes}
        for f in concurrent.futures.as_completed(futs):
            per = f.result()
            info[futs[f]] = {"PER": float(per) if per else None}
    return info


def render_company_card(company_name, code, key_prefix, caption_parts=None):
    tv_url = tradingview_symbol_url(code)
    with st.container(border=True):
        st.markdown(
            f"#### [{company_name}]({tv_url}) "
            f"<span style='font-size:0.8em; color:gray;'>({code})</span>",
            unsafe_allow_html=True,
        )
        if caption_parts:
            st.caption(" ｜ ".join(caption_parts))
        st.caption(
            "👆 企業名をタップするとTradingView（日本語）のページを開きます"
            "（アプリがあれば自動的にアプリが開きます）。開いたら「財務」タブで財務情報を確認できます。"
        )
        gc1, gc2 = st.columns([1, 2])
        with gc1:
            st.link_button("🤖 Geminiで調べる", GEMINI_URL, use_container_width=True,
                           key=f"{key_prefix}_gemini_btn_{code}")
        with gc2:
            with st.expander(f"📋 Geminiに貼り付ける質問文をコピー（{company_name}）"):
                st.code(build_fundamental_prompt(company_name, code), language="markdown")


def run_screening(target_df, source, api_key, flags):
    """スクリーニングを実行して (final_results, 対象銘柄数, 条件クリア数) を返す。失敗時はNone"""
    use_ytd, use_decline, use_ore = flags
    codes = target_df['コード'].astype(str).tolist()
    today = today_jst()
    need_decline = use_decline or use_ore
    start = compute_start(today, LOOKBACK_DAYS, DECLINE_LOOKBACK_DAYS, use_ytd, need_decline)

    bar = st.progress(0, text="株価データを準備中...")

    def cb(done, total):
        bar.progress(done / max(total, 1), text=f"株価データを取得中... ({done}/{total})")

    if source == "J-Quants":
        mem = get_mem_cache()
        dates = business_dates(start, today)
        missing = [d for d in dates if not is_bars_cached(d, today, mem)]
        if missing:
            est = len(missing) * JQUANTS_MIN_INTERVAL / 60
            st.info(
                f"未取得の {len(missing)} 日分をJ-Quantsから取得します（約{max(est, 0.1):.1f}分）。"
                "取得済みの日はキャッシュされるので、次回以降は新しい日の分だけになります。"
            )
        try:
            hist, failed = load_bars_jquants(dates, today, api_key, mem, cb)
        except JQuantsError as e:
            bar.empty()
            st.error(f"J-Quantsからの取得に失敗しました: {e}")
            return None
        if failed:
            bar.empty()
            st.error(
                f"{len(failed)}日分の取得に失敗しました（通信エラー/レート制限）。"
                "もう一度実行すると、取得済みの分は再利用して続きから取得します。"
            )
            return None
    else:
        st.caption("yfinanceは銘柄ごとの取得のため時間がかかります（J-Quants推奨）。")
        hist = build_history_yfinance(codes, start, today, cb)
    bar.empty()

    if hist.empty:
        st.warning("⚠️ 株価データを取得できませんでした。")
        return None

    res, latest = screen_dataframe(
        hist, set(codes), MIN_AVG_VOLUME, LOOKBACK_DAYS, DECLINE_THRESHOLD_PCT, DECLINE_LOOKBACK_DAYS,
        use_ytd, use_decline, use_ore, ORE_TEKI_PRICE_MIN, ORE_TEKI_PRICE_MAX, today,
    )
    latest_str = latest.date().isoformat() if latest is not None else today.isoformat()
    st.caption(f"📅 判定基準日: {latest_str}（最新の取引日）")

    hit_codes = res["Code"].astype(str).tolist() if not res.empty else []
    val_info = get_valuation_info(hit_codes, api_key, latest_str) if hit_codes else {}

    final_results = []
    for _, r in res.iterrows():
        code = str(r["Code"])
        row = target_df[target_df['コード'].astype(str) == code].iloc[0]
        final_results.append({
            "コード": code,
            "会社名": row['銘柄名'],
            "市場": row['市場・商品区分'],
            "業種": row['33業種区分'],
            "規模カテゴリ": row['規模カテゴリ'] if '規模カテゴリ' in row.index else None,
            "平均出来高 (株)": int(round(r["avg_volume"])),
            "年初来安値更新": bool(r["ytd_hit"]) if use_ytd else None,
            "下落率 (%)": round(float(r["decline_pct"]), 1) if pd.notna(r["decline_pct"]) else "-",
            "現在値 (円)": round(float(r["latest_close"]), 1),
            "valuation": val_info.get(code, {}),
        })
    final_results.sort(key=lambda x: (x["業種"], x["コード"]))
    return final_results, len(codes), len(final_results)


# ============================================================
# 画面
# ============================================================
df_jpx = load_jpx_data()
if not df_jpx.empty:
    market_options = ["すべて"] + sorted(df_jpx['市場・商品区分'].unique().tolist())
    sector_options = ["すべて"] + sorted(df_jpx['33業種区分'].unique().tolist())

# --- サイドバー ---
st.sidebar.header("⚙️ データソース設定")
st.session_state.data_source = st.sidebar.radio(
    "株価データの取得元",
    ["J-Quants", "yfinance"],
    index=0 if st.session_state.data_source == "J-Quants" else 1,
    help="J-Quants（東証公式・Lightプラン想定）は全銘柄を日付ごとにまとめて取得するため高速です。",
)
jquants_api_key = JQUANTS_API_KEY_SECRET
if JQUANTS_API_KEY_SECRET:
    st.sidebar.success("secretsのJ-Quants APIキーを使用します。")
else:
    jquants_api_key = st.sidebar.text_input(
        "J-Quants APIキー（株価・PER取得用）", type="password",
        help="J-Quantsダッシュボードで発行したAPIキー。.streamlit/secrets.toml の JQUANTS_API_KEY に設定すると入力不要です。",
    )
if st.session_state.data_source == "J-Quants" and not jquants_api_key:
    st.sidebar.warning("APIキーが未入力のため、J-Quantsでの取得はできません。")
st.sidebar.caption("※ Lightプラン（60リクエスト/分）想定。取得済みの日は .jq_cache に保存され再利用されます。")
if st.sidebar.button("🗑️ 取得済みデータのキャッシュを削除"):
    get_mem_cache().clear()
    if CACHE_DIR.exists():
        for _p in CACHE_DIR.glob("bars_v1_*"):
            try:
                _p.unlink()
            except Exception:
                pass
    st.sidebar.success("キャッシュを削除しました。")

# --- メイン：フィルターバー ---
st.title("📈 株式スクリーニングダッシュボード")
st.markdown("条件を設定してスクリーニングを実行するか、全銘柄一覧タブをご確認ください。")

with st.container(border=True):
    st.markdown("##### 🎛️ フィルターバー")
    f1, f2 = st.columns(2)
    with f1:
        st.session_state.market_filter = st.selectbox(
            "市場区分", market_options,
            index=market_options.index(st.session_state.market_filter)
            if st.session_state.market_filter in market_options else 0,
        )
    with f2:
        st.session_state.sector_filter = st.selectbox(
            "業種", sector_options,
            index=sector_options.index(st.session_state.sector_filter)
            if st.session_state.sector_filter in sector_options else 0,
        )

    st.markdown("---")
    st.markdown("###### 📉 スクリーニング条件")
    c1, c2 = st.columns(2)
    with c1:
        st.session_state.use_ytd_low = st.checkbox(
            "年初来安値更新（当日の安値が年初来安値を更新）", value=st.session_state.use_ytd_low)
    with c2:
        st.session_state.use_decline = st.checkbox(
            f"直近3ヶ月の高値からの下落率が約{DECLINE_THRESHOLD_PCT:.0f}%以上", value=st.session_state.use_decline)
    st.session_state.use_ore_teki = st.checkbox(
        f"🎯 俺的株（下落率約{DECLINE_THRESHOLD_PCT:.0f}%以上 かつ 株価"
        f"{ORE_TEKI_PRICE_MIN:,.0f}〜{ORE_TEKI_PRICE_MAX:,.0f}円で買いやすいもの）",
        value=st.session_state.use_ore_teki)
    st.markdown("")
    search_btn = st.button("🚀 スクリーニングを実行する", type="primary", use_container_width=True)

st.markdown("---")
tab_screen, tab_list = st.tabs(["🔍 スクリーニング結果", "📋 全銘柄一覧"])

# ============================================================
# タブ1: スクリーニング結果
# ============================================================
with tab_screen:
    if search_btn and not df_jpx.empty:
        source = st.session_state.data_source
        if source == "J-Quants" and not jquants_api_key:
            st.error("J-Quantsを選択している場合はAPIキーが必要です。サイドバーから入力してください。")
        elif not (st.session_state.use_ytd_low or st.session_state.use_decline or st.session_state.use_ore_teki):
            st.warning("⚠️ 「年初来安値更新」「下落率」「俺的株」のいずれか1つ以上にチェックを入れてください。")
        else:
            target_df = df_jpx.copy()
            if st.session_state.market_filter != "すべて":
                target_df = target_df[target_df['市場・商品区分'] == st.session_state.market_filter]
            if st.session_state.sector_filter != "すべて":
                target_df = target_df[target_df['33業種区分'] == st.session_state.sector_filter]

            if target_df.empty:
                st.warning("⚠️ 条件に合致する銘柄がありませんでした。")
            else:
                out = run_screening(
                    target_df, source, jquants_api_key,
                    (st.session_state.use_ytd_low, st.session_state.use_decline, st.session_state.use_ore_teki),
                )
                if out is not None:
                    final_results, total_count, hit_count = out
                    # Discord通知は実行時だけ送る
                    for r in final_results:
                        parts = [f"平均出来高: {r['平均出来高 (株)']:,}株"]
                        if r["年初来安値更新"]:
                            parts.append("年初来安値更新: 該当")
                        if r["下落率 (%)"] != "-":
                            parts.append(f"直近3ヶ月高値からの下落率: {r['下落率 (%)']}%")
                        parts.append(f"現在値: {r['現在値 (円)']}円")
                        parts += valuation_parts(r["valuation"])
                        send_discord_notify(f"【スクリーニングヒット】\n{r['会社名']} ({r['コード']})\n" + " ｜ ".join(parts))
                    st.session_state.last_screen_results = final_results
                    st.session_state.last_screen_counts = (total_count, hit_count)
                    st.session_state.last_screen_conditions = (
                        st.session_state.use_ytd_low, st.session_state.use_decline, st.session_state.use_ore_teki)

    if "last_screen_results" in st.session_state:
        final_results = st.session_state.last_screen_results
        total_count, hit_count = st.session_state.last_screen_counts
        m1, m2 = st.columns(2)
        m1.metric("① 対象銘柄数", f"{total_count} 件")
        m2.metric("② 条件クリア", f"{hit_count} 件")
        st.markdown("---")

        if final_results:
            st.success(f"🎉 条件をクリアした銘柄が **{len(final_results)}件** 見つかりました！")
            display_results = final_results
            if any(r.get("規模カテゴリ") for r in final_results):
                size_label_map = {
                    "すべて": None, "大型株（TOPIX100）": "大型株",
                    "中型株（TOPIX Mid400）": "中型株", "小型株（TOPIX Small）": "小型株",
                }
                size_option = st.radio("規模区分で絞り込み", list(size_label_map.keys()),
                                       horizontal=True, key="screen_size_filter")
                if size_label_map[size_option]:
                    display_results = [r for r in final_results if r.get("規模カテゴリ") == size_label_map[size_option]]
                st.caption(f"表示件数: {len(display_results)}件")

            used_ytd_low, used_decline, used_ore_teki = st.session_state.get(
                "last_screen_conditions", (True, True, False))
            group_by_sector = st.checkbox("🏭 業種ごとにグループ表示する", value=True, key="screen_group_by_sector")

            def render_result_card(res):
                caption_parts = [f"市場: {res['市場']}", f"業種: {res['業種']}"]
                if res.get("規模カテゴリ"):
                    caption_parts.append(f"規模: {res['規模カテゴリ']}")
                caption_parts.append(f"直近{LOOKBACK_DAYS}日平均出来高: {res['平均出来高 (株)']:,}株")
                caption_parts.append(f"現在値: {res['現在値 (円)']}円")
                if used_ytd_low:
                    caption_parts.append("年初来安値更新: 該当")
                if (used_decline or used_ore_teki) and res.get('下落率 (%)', "-") != "-":
                    caption_parts.append(f"直近3ヶ月高値からの下落率: {res['下落率 (%)']}%")
                caption_parts += valuation_parts(res.get("valuation"))
                render_company_card(res["会社名"], res["コード"], key_prefix="screen", caption_parts=caption_parts)

            sectors = sorted({r["業種"] for r in display_results if r.get("業種")})
            if group_by_sector and sectors:
                for sector in sectors:
                    sector_results = [r for r in display_results if r.get("業種") == sector]
                    with st.expander(f"🏭 {sector}（{len(sector_results)}件）", expanded=True):
                        for res in sector_results:
                            render_result_card(res)
            else:
                for res in display_results:
                    render_result_card(res)
        else:
            st.warning("⚠️ 指定した条件をクリアした銘柄はありませんでした。")
    elif not search_btn:
        st.info("👆 上部のフィルターバーで条件を設定して「スクリーニングを実行する」ボタンを押してください。")

# ============================================================
# タブ2: 全銘柄一覧
# ============================================================
with tab_list:
    st.markdown("全銘柄の一覧です。銘柄コードを入力して検索するか、下のリストから確認してください。")
    st.markdown("---")

    if not df_jpx.empty:
        today = today_jst()
        search_code_input = st.text_input("銘柄コードで検索（例: 4792, 7203）", value="")
        if search_code_input:
            code = search_code_input.strip()
            target_row = df_jpx[df_jpx['コード'].astype(str) == code]
            if not target_row.empty:
                c_name = target_row.iloc[0]['銘柄名']
                render_company_card(
                    c_name, code, key_prefix="search",
                    caption_parts=[f"市場: {target_row.iloc[0]['市場・商品区分']}",
                                   f"業種: {target_row.iloc[0]['33業種区分']}"],
                )
                with st.container(border=True):
                    use_jq = st.session_state.data_source == "J-Quants"
                    if use_jq and not jquants_api_key:
                        st.info("J-Quantsを選択中の場合はサイドバーでAPIキーを入力すると株価情報を確認できます。")
                    else:
                        with st.spinner("株価情報を取得中..."):
                            try:
                                from_s = date(today.year, 1, 1).strftime("%Y%m%d" if use_jq else "%Y-%m-%d")
                                to_s = today.strftime("%Y%m%d" if use_jq else "%Y-%m-%d")
                                if use_jq:
                                    hist = fetch_jquants_history(code + "0", from_s, to_s, jquants_api_key)
                                else:
                                    hist = fetch_yfinance_history(code, from_s, (today + timedelta(days=1)).strftime("%Y-%m-%d"))
                            except JQuantsError as e:
                                hist = pd.DataFrame()
                                st.error(f"取得に失敗しました: {e}")
                        if hist is not None and not hist.empty:
                            ytd_low = hist['Low'].min()
                            is_ytd_low = hist['Low'].iloc[-1] <= ytd_low
                            avg_vol = hist['Volume'].tail(LOOKBACK_DAYS).mean()
                            st.markdown(
                                f"📉 **年初来安値:** {ytd_low:,.1f} 円 ｜ "
                                f"**年初来安値更新:** {'✅ 更新中' if is_ytd_low else '－'}")
                            if pd.notna(avg_vol):
                                st.markdown(f"📊 **直近{LOOKBACK_DAYS}日間の平均出来高:** {int(round(avg_vol)):,}株")
                            vinfo = get_valuation_info([code], jquants_api_key, today.isoformat())
                            vp = valuation_parts(vinfo.get(code))
                            if vp:
                                st.markdown("💰 " + " ｜ ".join(vp))
                        elif not (use_jq and not jquants_api_key):
                            st.markdown("📊 データを取得できませんでした。")
            else:
                st.error("指定されたコードが見つかりませんでした。")

        st.markdown("---")
        st.markdown("###### 🏷️ 規模別一覧（TOPIXの規模区分に基づく）")
        st.caption("大型株：TOPIX100（Core30+Large70） ｜ 中型株：TOPIX Mid400 ｜ 小型株：それ以外のTOPIX Small対象銘柄")

        if '規模カテゴリ' in df_jpx.columns:
            size_label_map2 = {"大型株（TOPIX100）": "大型株", "中型株（TOPIX Mid400）": "中型株", "小型株（TOPIX Small）": "小型株"}
            size_option2 = st.radio("規模区分を選択", list(size_label_map2.keys()), horizontal=True)
            size_df = df_jpx[df_jpx['規模カテゴリ'] == size_label_map2[size_option2]]
            list_search = st.text_input("銘柄名で絞り込み（任意）", value="", key="size_list_search")
            if list_search:
                size_df = size_df[size_df['銘柄名'].str.contains(list_search, na=False)]
            st.caption(f"該当銘柄数: {len(size_df)}件")
            display_df = size_df.head(50)
            if len(size_df) > 50:
                st.caption("※ 先頭50件を表示しています。銘柄名で絞り込むと目的の銘柄を見つけやすくなります。")

            show_val = st.checkbox("💰 PER・PBR・ROEも表示する", value=False,
                                   key=f"sizelist_show_val_{size_label_map2[size_option2]}")
            vmap = {}
            if show_val and not display_df.empty:
                with st.spinner("バリュエーション指標を取得中..."):
                    vmap = get_valuation_info(display_df['コード'].astype(str).tolist(), jquants_api_key, today.isoformat())

            for _, row in display_df.iterrows():
                code_str = str(row['コード'])
                caption_parts = [f"市場: {row['市場・商品区分']}", f"業種: {row['33業種区分']}"]
                if show_val:
                    caption_parts += valuation_parts(vmap.get(code_str))
                render_company_card(row['銘柄名'], code_str,
                                    key_prefix=f"sizelist_{size_label_map2[size_option2]}",
                                    caption_parts=caption_parts)
        else:
            st.warning("銘柄データに「規模区分」列が見つからなかったため、規模別一覧は表示できません。")
    else:
        st.info("銘柄データが読み込まれていません。")
