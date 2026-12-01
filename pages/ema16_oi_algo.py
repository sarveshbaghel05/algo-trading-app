import json
import math
import os
import time
from datetime import datetime, timedelta
from io import StringIO

import numpy as np
import pandas as pd
import plotly.graph_objects as go
import pytz
import requests
import streamlit as st

from oi_base import (
    build_backtest_dte_map,
    compute_accurate_chg_oi,
    ensure_angel_session,
    get_index_meta,
    get_live_expiry_info,
    get_scrip_master_df,
    gh_list_oc_logs,
    gh_read_text,
    gh_write_text,
    is_strategy_traded_today,
    load_algo_settings,
    load_recorded_oc_dataframe,
    mark_strategy_traded_today,
    update_algo_settings_batch,
)

try:
    st.set_page_config(page_title="16 EMA + OI 40-Delta Algo", layout="wide")
except Exception:
    pass

EMA_HISTORY_FILE = "ema16_oi_trades_history.csv"
EMA_MULTI_ACTIVE_FILE = "ema16_oi_multi_active.json"
OC_RECORD_FILE = "recorded_oc_history.csv"
_LAST_VALID_CANDLES = {}
_LAST_VALID_OC = {}


# ==========================================
# GitHub Storage Helpers (Multi-Index Nifty + Sensex)
# ==========================================
def ema_load_history():
    raw_csv, _, status = gh_read_text(EMA_HISTORY_FILE)
    if status == "OK" and raw_csv is not None:
        try:
            df = pd.read_csv(StringIO(raw_csv))
            df.to_csv(EMA_HISTORY_FILE, index=False)
            return df.to_dict("records")
        except Exception:
            return []
    if os.path.exists(EMA_HISTORY_FILE):
        try:
            return pd.read_csv(EMA_HISTORY_FILE).to_dict("records")
        except Exception:
            return []
    return []


def ema_save_history(hist_list):
    df = pd.DataFrame(hist_list)
    df.to_csv(EMA_HISTORY_FILE, index=False)
    csv_text = (
        df.to_csv(index=False)
        if not df.empty
        else "तारीख,मोड,इंडेक्स,टाइमफ्रेम,दिशा,स्प्रेड,लॉट,एंट्री समय,एग्जिट समय,कारण,लाभ / हानि (₹)\n"
    )
    gh_write_text(EMA_HISTORY_FILE, csv_text, "Update 16EMA OI trade history")


def ema_load_multi_active():
    raw_json, _, status = gh_read_text(EMA_MULTI_ACTIVE_FILE)
    if status == "OK" and raw_json:
        try:
            data = json.loads(raw_json)
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def ema_save_multi_active(tr_map):
    gh_write_text(
        EMA_MULTI_ACTIVE_FILE,
        json.dumps(tr_map or {}, ensure_ascii=False, indent=2),
        "Update 16EMA multi active trades",
    )


# ==========================================
# Telegram Alert
# ==========================================
def ema_send_tg(msg_text):
    try:
        token = st.secrets.get("TELEGRAM_BOT_TOKEN", "").strip()
        chat_id = str(st.secrets.get("TELEGRAM_CHAT_ID", "")).strip()
        if not token or not chat_id:
            return False
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        res = requests.post(
            url, json={"chat_id": chat_id, "text": msg_text, "parse_mode": "HTML"}, timeout=5
        ).json()
        return bool(res.get("ok"))
    except Exception:
        return False


# ==========================================
# Angel One SmartAPI Order & Market Data
# ==========================================
def ema_place_order(jwt, api_key, exch, symbol, token, side_act, qty):
    url = "https://apiconnect.angelone.in/rest/secure/angelbroking/order/v1/placeOrder"
    headers = {
        "Authorization": f"Bearer {jwt}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-UserType": "USER",
        "X-SourceID": "WEB",
        "X-ClientLocalIP": "127.0.0.1",
        "X-ClientPublicIP": "127.0.0.1",
        "X-MACAddress": "00:00:00:00:00:00",
        "X-PrivateKey": api_key.strip(),
    }
    payload = {
        "variety": "NORMAL",
        "tradingsymbol": symbol,
        "symboltoken": str(token),
        "transactiontype": side_act,
        "exchange": exch,
        "ordertype": "MARKET",
        "producttype": "INTRADAY",
        "duration": "DAY",
        "price": "0",
        "squareoff": "0",
        "stoploss": "0",
        "quantity": str(qty),
    }
    last_err = "Rejected"
    for _ in range(3):
        try:
            res = requests.post(url, json=payload, headers=headers, timeout=10).json()
            if res.get("status"):
                return True, res.get("data", {}).get("orderid", "Placed")
            last_err = res.get("message", "Rejected")
        except Exception as e:
            last_err = str(e)
        time.sleep(0.4)
    return False, last_err


@st.cache_data(ttl=8)
def ema_get_live_ltp(jwt, api_key, exch, tokens_tup):
    url = "https://apiconnect.angelone.in/rest/secure/angelbroking/market/v1/quote/"
    headers = {
        "Authorization": f"Bearer {jwt}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-UserType": "USER",
        "X-SourceID": "WEB",
        "X-ClientLocalIP": "127.0.0.1",
        "X-ClientPublicIP": "127.0.0.1",
        "X-MACAddress": "00:00:00:00:00:00",
        "X-PrivateKey": api_key.strip(),
    }
    valid = [str(t) for t in tokens_tup if str(t) and str(t) != "0"]
    if not valid:
        return {}
    try:
        res = requests.post(
            url, json={"mode": "LTP", "exchangeTokens": {exch: valid}}, headers=headers, timeout=5
        ).json()
        if res.get("status"):
            return {str(x["symbolToken"]): float(x["ltp"]) for x in res["data"]["fetched"]}
    except Exception:
        pass
    return {}


@st.cache_data(ttl=25)
def _ema_fetch_candles_cached(jwt, api_key, selected_idx, tf_mins, days_back):
    if not jwt or not api_key:
        return pd.DataFrame()
    meta = get_index_meta(selected_idx)
    ist = pytz.timezone("Asia/Kolkata")
    now_ist = datetime.now(ist)

    headers = {
        "Authorization": f"Bearer {jwt}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-UserType": "USER",
        "X-SourceID": "WEB",
        "X-ClientLocalIP": "127.0.0.1",
        "X-ClientPublicIP": "127.0.0.1",
        "X-MACAddress": "00:00:00:00:00:00",
        "X-PrivateKey": api_key.strip(),
    }
    hist_url = "https://apiconnect.angelone.in/rest/secure/angelbroking/historical/v1/getCandleData"

    if days_back <= 60:
        api_interval = "ONE_MINUTE"
        chunk_limit = 30
    else:
        api_interval = "THREE_MINUTE" if tf_mins == 3 else "FIVE_MINUTE"
        chunk_limit = 60 if tf_mins == 3 else 90

    all_candles = []
    remaining = max(5, days_back)
    end_dt = now_ist

    while remaining > 0:
        step_days = min(chunk_limit, remaining)
        start_dt = end_dt - timedelta(days=step_days)
        payload = {
            "exchange": meta["exch"],
            "symboltoken": meta["token"],
            "interval": api_interval,
            "fromdate": start_dt.strftime("%Y-%m-%d 09:15"),
            "todate": end_dt.strftime("%Y-%m-%d 15:30"),
        }
        try:
            res = requests.post(hist_url, json=payload, headers=headers, timeout=15).json()
            if res.get("status") and res.get("data"):
                all_candles.extend(res["data"])
            time.sleep(0.15)
        except Exception:
            pass
        end_dt = start_dt - timedelta(minutes=1)
        remaining -= step_days

    if not all_candles:
        return pd.DataFrame()

    df_raw = pd.DataFrame(all_candles, columns=["Timestamp", "Open", "High", "Low", "Close", "Volume"])
    df_raw["Timestamp"] = pd.to_datetime(df_raw["Timestamp"])
    if df_raw["Timestamp"].dt.tz is None:
        df_raw["Timestamp"] = df_raw["Timestamp"].dt.tz_localize("Asia/Kolkata")
    else:
        df_raw["Timestamp"] = df_raw["Timestamp"].dt.tz_convert("Asia/Kolkata")
    df_raw = df_raw.drop_duplicates(subset=["Timestamp"]).sort_values("Timestamp").set_index("Timestamp")

    if api_interval == "ONE_MINUTE":
        rule_str = f"{tf_mins}min"
        resampled = (
            df_raw.resample(rule_str, offset="15min")
            .agg({"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"})
            .dropna(subset=["Open", "Close"])
        )
    else:
        resampled = df_raw.copy()

    resampled["EMA16"] = resampled["Close"].ewm(span=16, adjust=False).mean()
    return resampled


def ema_fetch_intraday_candles(jwt, api_key, selected_idx, tf_mins, days_back=5):
    cache_k = f"{selected_idx}_{tf_mins}_{days_back}"
    fresh_df = _ema_fetch_candles_cached(jwt, api_key, selected_idx, tf_mins, days_back)
    if fresh_df is not None and not fresh_df.empty:
        _LAST_VALID_CANDLES[cache_k] = fresh_df.copy()
        return fresh_df
    if cache_k in _LAST_VALID_CANDLES and not _LAST_VALID_CANDLES[cache_k].empty:
        return _LAST_VALID_CANDLES[cache_k].copy()
    return pd.DataFrame()


@st.cache_data(ttl=10)
def _ema_fetch_live_oc_cached(jwt, api_key, selected_idx):
    meta = get_index_meta(selected_idx)
    headers = {
        "Authorization": f"Bearer {jwt}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-UserType": "USER",
        "X-SourceID": "WEB",
        "X-ClientLocalIP": "127.0.0.1",
        "X-ClientPublicIP": "127.0.0.1",
        "X-MACAddress": "00:00:00:00:00:00",
        "X-PrivateKey": api_key.strip(),
    }
    quote_url = "https://apiconnect.angelone.in/rest/secure/angelbroking/market/v1/quote/"

    try:
        sp_res = requests.post(
            quote_url,
            json={"mode": "LTP", "exchangeTokens": {meta["exch"]: [meta["token"]]}},
            headers=headers,
            timeout=5,
        ).json()
        if not sp_res.get("status"):
            return None, None, "Unknown", 1, {}, False, "N/A", "Spot Error"
        spot_price = float(sp_res["data"]["fetched"][0]["ltp"])
    except Exception as e:
        return None, None, "Unknown", 1, {}, False, "N/A", str(e)

    step = meta["step"]
    atm = round(spot_price / step) * step
    exp_str, trading_dte, _ = get_live_expiry_info(selected_idx)
    if exp_str == "Unknown":
        return None, spot_price, "Unknown", 1, {}, False, "N/A", "Expiry Not Found"

    master_df = get_scrip_master_df()
    opt_df = master_df[
        (master_df["name"] == meta["name"])
        & (master_df["exch_seg"] == meta["opt_exch"])
        & (master_df["instrumenttype"] == "OPTIDX")
    ].copy()
    opt_df["expiry_dt"] = pd.to_datetime(opt_df["expiry"], format="%d%b%Y", errors="coerce")
    opt_df = opt_df.dropna(subset=["expiry_dt"])
    exp_df = opt_df[opt_df["expiry_dt"] == pd.to_datetime(exp_str, format="%d-%b-%Y")].copy()
    exp_df["clean_strike"] = (exp_df["strike"].astype(float) / 100.0).astype(int)
    exp_df["opt_type"] = exp_df["symbol"].str[-2:]

    span = meta["hedge"] + (6 * step)
    target_df = exp_df[(exp_df["clean_strike"] >= atm - span) & (exp_df["clean_strike"] <= atm + span)].copy()
    tokens = target_df["token"].astype(str).tolist()
    if not tokens:
        return None, spot_price, exp_str, trading_dte, {}, False, "N/A", "Tokens Empty"

    contract_map = {
        (int(r["clean_strike"]), r["opt_type"]): {
            "symbol": r["symbol"],
            "token": str(r["token"]),
            "exch": meta["opt_exch"],
        }
        for _, r in target_df.iterrows()
    }

    fetched_map = {}
    for i in range(0, len(tokens), 50):
        batch = tokens[i : i + 50]
        try:
            q_res = requests.post(
                quote_url,
                json={"mode": "FULL", "exchangeTokens": {meta["opt_exch"]: batch}},
                headers=headers,
                timeout=5,
            ).json()
            if q_res.get("status") and q_res.get("data", {}).get("fetched"):
                for item in q_res["data"]["fetched"]:
                    fetched_map[str(item["symbolToken"])] = item
        except Exception:
            pass

    if not fetched_map:
        return None, spot_price, exp_str, trading_dte, {}, False, "N/A", "Quotes Error"

    raw_rows = []
    for k in sorted(target_df["clean_strike"].unique()):
        ce_tok = contract_map.get((k, "CE"), {}).get("token", "")
        pe_tok = contract_map.get((k, "PE"), {}).get("token", "")
        ce_q = fetched_map.get(ce_tok, {})
        pe_q = fetched_map.get(pe_tok, {})
        raw_rows.append(
            {
                "CE_TOKEN": ce_tok,
                "PE_TOKEN": pe_tok,
                "STRIKE": k,
                "CALL LTP": float(ce_q.get("ltp", 0.0) or 0.0),
                "PUT LTP": float(pe_q.get("ltp", 0.0) or 0.0),
                "CALL OI": int(float(ce_q.get("opnInterest", 0) or 0)),
                "PUT OI": int(float(pe_q.get("opnInterest", 0) or 0)),
                "API_CALL_CHG": int(float(ce_q.get("netChangeOpenInterest", 0) or 0)),
                "API_PUT_CHG": int(float(pe_q.get("netChangeOpenInterest", 0) or 0)),
                "DTE": max(0.2, float(trading_dte)),
            }
        )

    df_acc, oi_valid, oi_source = compute_accurate_chg_oi(selected_idx, pd.DataFrame(raw_rows))
    return df_acc, spot_price, exp_str, trading_dte, contract_map, oi_valid, oi_source, None


def ema_fetch_live_oc(jwt, api_key, selected_idx):
    res = _ema_fetch_live_oc_cached(jwt, api_key, selected_idx)
    df_acc, spot_price, exp_str, trading_dte, contract_map, oi_valid, oi_source, oc_err = res
    if df_acc is not None and not df_acc.empty and spot_price:
        _LAST_VALID_OC[selected_idx] = res
        return res
    if selected_idx in _LAST_VALID_OC:
        return _LAST_VALID_OC[selected_idx]
    return res


# ==========================================
# Black-Scholes Delta, Pricing, Charges & Two-Step TSL
# ==========================================
def calc_bs_delta(spot, strike, t_years, iv, opt_type="CE"):
    if t_years <= 1e-6:
        if opt_type == "CE":
            return 1.0 if spot > strike else 0.0
        return -1.0 if spot < strike else 0.0
    r = 0.065
    d1 = (math.log(spot / strike) + (r + 0.5 * iv * iv) * t_years) / (iv * math.sqrt(t_years))
    nd1 = 0.5 * (1.0 + math.erf(d1 / math.sqrt(2.0)))
    return nd1 if opt_type == "CE" else (nd1 - 1.0)


def calc_bs_price(spot, strike, t_years, iv, opt_type="CE"):
    if t_years <= 1e-6:
        return max(0.05, spot - strike) if opt_type == "CE" else max(0.05, strike - spot)
    r = 0.065
    d1 = (math.log(spot / strike) + (r + 0.5 * iv * iv) * t_years) / (iv * math.sqrt(t_years))
    d2 = d1 - iv * math.sqrt(t_years)
    nd1 = 0.5 * (1.0 + math.erf(d1 / math.sqrt(2.0)))
    nd2 = 0.5 * (1.0 + math.erf(d2 / math.sqrt(2.0)))
    if opt_type == "CE":
        px = spot * nd1 - strike * math.exp(-r * t_years) * nd2
    else:
        px = strike * math.exp(-r * t_years) * (1.0 - nd2) - spot * (1.0 - nd1)
    return max(0.5, px)


def calc_spread_charges(sell_turnover, buy_turnover):
    total_to = sell_turnover + buy_turnover
    brokerage = 20.0 * 4
    stt = sell_turnover * 0.0015
    exch = total_to * 0.0003553
    sebi = total_to * 0.000001
    stamp = buy_turnover * 0.00003
    gst = (brokerage + exch + sebi) * 0.18
    return round(brokerage + stt + exch + sebi + stamp + gst, 2)


def update_two_step_tsl(tr, mtm_rs):
    """₹1,200/Lot पर +₹200/Lot और ₹2,000+/Lot पर +₹800/Lot SL लॉक करता है।"""
    lots_tr = max(1, int(tr.get("lots", 1)))
    cur_sl = float(tr.get("sl_rs", -1700.0 * lots_tr))
    step_lvl = int(tr.get("tsl_step", 0))
    changed = False

    if mtm_rs > (2000.0 * lots_tr) and step_lvl < 2:
        new_sl = 800.0 * lots_tr
        if new_sl > cur_sl:
            tr["sl_rs"] = new_sl
            tr["tsl_active"] = True
            tr["tsl_step"] = 2
            changed = True
    elif mtm_rs >= (1200.0 * lots_tr) and step_lvl < 1:
        new_sl = 200.0 * lots_tr
        if new_sl > cur_sl:
            tr["sl_rs"] = new_sl
            tr["tsl_active"] = True
            tr["tsl_step"] = 1
            changed = True

    return changed, float(tr.get("sl_rs", cur_sl))


def _render_ema_legs_pnl_ltp(legs, curr_px_map, qty):
    """Selling और Buying लेग दोनों का PNL और ठीक बगल में मौजूदा LTP दिखाता है।"""
    for i, lg in enumerate(legs):
        px = float(curr_px_map.get(i, lg.get("last_valid_ltp", lg["entry_ltp"])))
        ent = float(lg["entry_ltp"])
        pts = (ent - px) if lg["action"] == "SELL" else (px - ent)
        leg_pnl = round(pts * float(qty), 2)
        is_sell = lg["action"] == "SELL"
        bg_style = (
            "background:rgba(239,68,68,0.12); border:1px solid rgba(248,113,113,0.45);"
            if is_sell
            else "background:rgba(16,185,129,0.12); border:1px solid rgba(52,211,153,0.45);"
        )
        decay_info = f" &nbsp;|&nbsp; गलने को बचा: <b>₹{max(0.0, px):.1f}</b>" if is_sell else ""
        st.markdown(
            f"""
            <div style="{bg_style} border-radius:8px; padding:6px 10px; margin:3px 0; font-size:13px;">
                <b>{lg['action']}</b> {lg['strike']} {lg['side']}
                &nbsp;|&nbsp; Entry: <b>₹{ent:.1f}</b>
                &nbsp;|&nbsp; <b>LTP: ₹{px:.2f}</b>
                &nbsp;|&nbsp; <b>PNL: ₹{leg_pnl:+,.0f}</b>{decay_info}
            </div>
            """,
            unsafe_allow_html=True,
        )


def pick_40_delta_spread(direction, selected_idx, spot_price, full_df):
    meta = get_index_meta(selected_idx)
    step, hedge_pts = meta["step"], meta["hedge"]
    dte_days = float(full_df["DTE"].iloc[0]) if ("DTE" in full_df.columns and not full_df.empty) else 1.0
    t_years = max(0.05, dte_days) / 365.0
    iv = 0.14 if selected_idx == "Nifty 50" else 0.15

    side = "PE" if direction == "BULLISH" else "CE"
    col_ltp = "PUT LTP" if side == "PE" else "CALL LTP"

    best_strike = round(spot_price / step) * step
    min_diff = 999.0
    best_delta = 0.40

    for k in full_df["STRIKE"].unique():
        if side == "PE" and k > spot_price + step:
            continue
        if side == "CE" and k < spot_price - step:
            continue
        d_val = abs(calc_bs_delta(spot_price, k, t_years, iv, side))
        diff = abs(d_val - 0.40)
        if diff < min_diff:
            min_diff = diff
            best_strike = int(k)
            best_delta = round(d_val, 2)

    hedge_strike = (best_strike - hedge_pts) if side == "PE" else (best_strike + hedge_pts)

    def _px(k_val):
        m = full_df[full_df["STRIKE"] == k_val]
        if not m.empty and float(m[col_ltp].iloc[0]) > 0:
            return float(m[col_ltp].iloc[0])
        return round(calc_bs_price(spot_price, k_val, t_years, iv, side), 1)

    sell_ltp = _px(best_strike)
    buy_ltp = _px(hedge_strike)

    legs = [
        {"action": "BUY", "strike": hedge_strike, "side": side, "entry_ltp": buy_ltp},
        {"action": "SELL", "strike": best_strike, "side": side, "entry_ltp": sell_ltp},
    ]
    strat_name = f"{'Bull Put' if side == 'PE' else 'Bear Call'} (~{int(best_delta*100)}Δ)"
    summary = f"Sell {best_strike} {side} (Δ~{best_delta}) / Buy {hedge_strike} {side}"
    return strat_name, summary, legs, round(sell_ltp - buy_ltp, 2)


# ==========================================
# 16 EMA Pullback + ATM±3 Change in OI सिग्नल इंजन (लॉजिक बिल्कुल अपरिवर्तित)
# ==========================================
def evaluate_ema16_oi_setup(candle_df, spot_price, full_oc_df, selected_idx, tf_mins, oi_valid=True):
    meta = get_index_meta(selected_idx)
    step = meta["step"]
    atm = round(spot_price / step) * step

    if full_oc_df is None or full_oc_df.empty or not oi_valid:
        return {
            "signal": "WAIT",
            "oi_bias": "N/A",
            "call_chg_3": 0,
            "put_chg_3": 0,
            "reason": "कल का क्लोज़िंग OI उपलब्ध नहीं — सिग्नल होल्ड पर है।",
            "touch_info": None,
        }

    up_3 = full_oc_df[(full_oc_df["STRIKE"] > atm) & (full_oc_df["STRIKE"] <= atm + 3 * step)]
    dn_3 = full_oc_df[(full_oc_df["STRIKE"] < atm) & (full_oc_df["STRIKE"] >= atm - 3 * step)]
    call_chg_3 = int(up_3["CALL CHG OI"].sum()) if not up_3.empty else 0
    put_chg_3 = int(dn_3["PUT CHG OI"].sum()) if not dn_3.empty else 0

    if put_chg_3 > 0 and put_chg_3 >= call_chg_3 * 1.15:
        oi_bias = "BULLISH"
    elif call_chg_3 > 0 and call_chg_3 >= put_chg_3 * 1.15:
        oi_bias = "BEARISH"
    else:
        oi_bias = "NEUTRAL"

    if candle_df is None or candle_df.empty:
        return {
            "signal": "WAIT",
            "oi_bias": oi_bias,
            "call_chg_3": call_chg_3,
            "put_chg_3": put_chg_3,
            "reason": "स्पॉट कैंडल डेटा लोड हो रहा है...",
            "touch_info": None,
        }

    ist = pytz.timezone("Asia/Kolkata")
    now_ist = datetime.now(ist)
    closed_df = candle_df.copy()
    if len(closed_df) > 1:
        last_ts = closed_df.index[-1]
        if (now_ist - last_ts).total_seconds() < (tf_mins * 60 - 5):
            closed_df = closed_df.iloc[:-1]

    today_df = closed_df[closed_df.index.date == now_ist.date()]
    work_df = today_df if len(today_df) >= 4 else closed_df.tail(20)
    if len(work_df) < 4:
        return {
            "signal": "WAIT",
            "oi_bias": oi_bias,
            "call_chg_3": call_chg_3,
            "put_chg_3": put_chg_3,
            "reason": "पर्याप्त बंद कैंडल्स का इंतज़ार हो रहा है...",
            "touch_info": None,
        }

    latest_bar = work_df.iloc[-1]
    latest_time = work_df.index[-1].strftime("%H:%M")
    lookback = work_df.iloc[-6:-1]

    if oi_bias == "BULLISH":
        for idx_t in range(len(lookback) - 1, -1, -1):
            t_bar = lookback.iloc[idx_t]
            t_time = lookback.index[idx_t].strftime("%H:%M")
            touched_ema = (t_bar["Low"] <= t_bar["EMA16"]) and (t_bar["High"] > t_bar["EMA16"])
            if touched_ema and latest_bar["Close"] > t_bar["High"]:
                return {
                    "signal": "BULLISH",
                    "oi_bias": oi_bias,
                    "call_chg_3": call_chg_3,
                    "put_chg_3": put_chg_3,
                    "reason": f"✅ BULLISH ENTRY! {t_time} कैंडल ने 16 EMA ({t_bar['EMA16']:.1f}) टच किया और {latest_time} कैंडल ऊपर Close ({latest_bar['Close']:.1f}) हुई!",
                    "touch_info": {
                        "touch_time": t_time,
                        "touch_high": t_bar["High"],
                        "close_px": latest_bar["Close"],
                    },
                }

    if oi_bias == "BEARISH":
        for idx_t in range(len(lookback) - 1, -1, -1):
            t_bar = lookback.iloc[idx_t]
            t_time = lookback.index[idx_t].strftime("%H:%M")
            touched_ema = (t_bar["High"] >= t_bar["EMA16"]) and (t_bar["Low"] < t_bar["EMA16"])
            if touched_ema and latest_bar["Close"] < t_bar["Low"]:
                return {
                    "signal": "BEARISH",
                    "oi_bias": oi_bias,
                    "call_chg_3": call_chg_3,
                    "put_chg_3": put_chg_3,
                    "reason": f"🔴 BEARISH ENTRY! {t_time} कैंडल ने 16 EMA ({t_bar['EMA16']:.1f}) टच किया और {latest_time} कैंडल नीचे Close ({latest_bar['Close']:.1f}) हुई!",
                    "touch_info": {
                        "touch_time": t_time,
                        "touch_low": t_bar["Low"],
                        "close_px": latest_bar["Close"],
                    },
                }

    return {
        "signal": "WAIT",
        "oi_bias": oi_bias,
        "call_chg_3": call_chg_3,
        "put_chg_3": put_chg_3,
        "reason": f"इंतज़ार: OI दिशा = {oi_bias} | 16 EMA टच और कैंडल क्लोज़ कन्फर्मेशन की प्रतीक्षा है।",
        "touch_info": None,
    }


# ==========================================
# Multi-Index Trade Entry & Exit
# ==========================================
def ema_execute_entry(
    mode, selected_idx, tf_mins, direction, strat_name, summary, legs, lots, lot_qty, contract_map, trigger_src
):
    ist = pytz.timezone("Asia/Kolkata")
    now_str = datetime.now(ist).strftime("%I:%M:%S %p")
    total_qty = lots * lot_qty
    exch = "BFO" if selected_idx == "Sensex" else "NFO"

    if any(float(lg.get("entry_ltp", 0)) <= 0 for lg in legs):
        return False, f"{selected_idx}: किसी स्ट्राइक का लाइव भाव 0 आ रहा है — एंट्री रोकी गई।"

    enriched = []
    for lg in legs:
        c_info = contract_map.get((lg["strike"], lg["side"]), {"symbol": "", "token": "0", "exch": exch})
        enriched.append(
            {
                "action": lg["action"],
                "strike": lg["strike"],
                "side": lg["side"],
                "entry_ltp": lg["entry_ltp"],
                "last_valid_ltp": lg["entry_ltp"],
                "symbol": c_info["symbol"],
                "token": c_info["token"],
                "exch": c_info["exch"],
            }
        )
    ordered = [x for x in enriched if x["action"] == "BUY"] + [x for x in enriched if x["action"] == "SELL"]

    if "LIVE ALGO" in mode:
        jwt, akey = ensure_angel_session()
        if not jwt:
            return False, "Angel One लॉगिन नहीं है!"
        done = []
        for lg in ordered:
            if not lg["token"] or lg["token"] == "0":
                return False, f"असली कॉन्ट्रैक्ट टोकन नहीं मिला ({lg['strike']} {lg['side']})"
            ok, msg = ema_place_order(jwt, akey, lg["exch"], lg["symbol"], lg["token"], lg["action"], total_qty)
            if not ok:
                for prev in reversed(done):
                    ema_place_order(
                        jwt,
                        akey,
                        prev["exch"],
                        prev["symbol"],
                        prev["token"],
                        "SELL" if prev["action"] == "BUY" else "BUY",
                        total_qty,
                    )
                return False, f"ऑर्डर विफल ({lg['symbol']}): {msg}"
            done.append(lg)
            time.sleep(0.35)

    new_tr = {
        "mode": mode,
        "index": selected_idx,
        "tf": f"{tf_mins}m",
        "direction": direction,
        "strategy": strat_name,
        "summary": summary,
        "lots": lots,
        "qty": total_qty,
        "exch": exch,
        "legs": ordered,
        "entry_time": now_str,
        "sl_rs": -1700.0 * lots,
        "tsl_active": False,
        "tsl_step": 0,
    }
    ema_map = st.session_state.get("ema_multi_active", ema_load_multi_active())
    ema_map[selected_idx] = new_tr
    st.session_state["ema_multi_active"] = ema_map
    ema_save_multi_active(ema_map)

    legs_txt = "\n".join([f"• <b>{l['action']}</b> {l['strike']} {l['side']} @ ₹{l['entry_ltp']}" for l in ordered])
    ema_send_tg(
        f"🚀 <b>16 EMA + OI ALGO ENTRY ({trigger_src})</b>\n"
        f"📊 <b>Index:</b> {selected_idx} ({tf_mins}-Min)\n"
        f"🧭 <b>Direction:</b> {direction} ({strat_name})\n{legs_txt}\n"
        f"📦 <b>Qty:</b> {lots} Lot ({total_qty}) | ⏰ {now_str}"
    )
    return True, f"{selected_idx}: {strat_name} एंट्री सफल!"


def ema_close_index_trade(idx_name, curr_ltp_map, reason):
    ema_map = st.session_state.get("ema_multi_active", ema_load_multi_active())
    tr = ema_map.get(idx_name)
    if not tr:
        return False
    ist = pytz.timezone("Asia/Kolkata")
    today_str = datetime.now(ist).strftime("%Y-%m-%d")
    exit_time = datetime.now(ist).strftime("%I:%M:%S %p")
    legs = tr["legs"]

    if "LIVE ALGO" in tr["mode"]:
        jwt, akey = ensure_angel_session()
        if not jwt:
            ema_send_tg(f"🚨 <b>16 EMA EXIT FAILED ({idx_name}):</b> Angel One लॉगिन बंद है!")
            return False
        for lg in legs:
            if lg["action"] == "SELL":
                ok_x, err_x = ema_place_order(jwt, akey, lg["exch"], lg["symbol"], lg["token"], "BUY", tr["qty"])
                if not ok_x:
                    ema_send_tg(f"🚨 <b>16 EMA EXIT FAILED ({lg['symbol']}):</b> {err_x}")
                    return False
                time.sleep(0.35)
        for lg in legs:
            if lg["action"] == "BUY":
                ema_place_order(jwt, akey, lg["exch"], lg["symbol"], lg["token"], "SELL", tr["qty"])
                time.sleep(0.35)

    pnl_pts = 0.0
    for i, lg in enumerate(legs):
        px = curr_ltp_map.get(i, lg.get("last_valid_ltp", lg["entry_ltp"]))
        pnl_pts += (lg["entry_ltp"] - px) if lg["action"] == "SELL" else (px - lg["entry_ltp"])
    pnl_rs = round(pnl_pts * tr["qty"], 2)

    if "PAPER" in tr["mode"] and "ema_paper_capital" in st.session_state:
        st.session_state["ema_paper_capital"] += pnl_rs

    mode_short = "Paper" if "PAPER" in tr["mode"] else "LIVE"
    hist = st.session_state.get("ema_trade_history", ema_load_history())
    hist.insert(
        0,
        {
            "तारीख": today_str,
            "मोड": mode_short,
            "इंडेक्स": idx_name,
            "टाइमफ्रेम": tr.get("tf", "5m"),
            "दिशा": tr.get("direction", "-"),
            "स्प्रेड": tr["summary"],
            "लॉट": tr["lots"],
            "एंट्री समय": tr["entry_time"],
            "एग्जिट समय": exit_time,
            "कारण": reason,
            "लाभ / हानि (₹)": pnl_rs,
        },
    )
    st.session_state["ema_trade_history"] = hist
    ema_save_history(hist)
    del ema_map[idx_name]
    st.session_state["ema_multi_active"] = ema_map
    ema_save_multi_active(ema_map)

    ema_send_tg(
        f"🏁 <b>16 EMA + OI TRADE CLOSED ({mode_short} - {idx_name})</b>\n"
        f"📌 {tr['summary']} | 📝 {reason}\n💵 <b>Final P&L:</b> <b>₹{pnl_rs:+,.0f}</b>"
    )
    return True


# ==========================================
# Session State & UI (आपकी पसंदीदा 16 EMA थीम)
# ==========================================
if "ema_trade_history" not in st.session_state:
    st.session_state["ema_trade_history"] = ema_load_history()
if "ema_paper_capital" not in st.session_state:
    pnl_sum = sum(
        float(x.get("लाभ / हानि (₹)", 0))
        for x in st.session_state["ema_trade_history"]
        if x.get("मोड") == "Paper"
    )
    st.session_state["ema_paper_capital"] = 200000.0 + pnl_sum
if "ema_multi_active" not in st.session_state:
    st.session_state["ema_multi_active"] = ema_load_multi_active()

st.title("📈 16 EMA Pullback + ATM±3 OI एल्गो (Nifty + Sensex एक साथ)")
st.caption(
    "सुबह 9:45 से 12:00 PM | Nifty 50 और Sensex दोनों में अलग-अलग 40Δ स्प्रेड, SL ₹1,700, TSL (1200→+200, 2000+→+800) और 2:59 PM Square-Off"
)

tab_live, tab_bt = st.tabs(
    ["🤖 Live / Paper ऑटो एल्गो + 16 EMA चार्ट", "📊 16 EMA + OI बैकटेस्ट (सही DTE व Lot Size)"]
)

with tab_live:
    cfg_ema = load_algo_settings()
    c1, c2, c3, c4 = st.columns([2, 1.2, 1.2, 1])
    with c1:
        ema_mode = st.radio(
            "ट्रेडिंग मोड:",
            ["🟡 PAPER TRADING (वर्चुअल प्रैक्टिस)", "🔴 LIVE ALGO (असली पैसा)"],
            horizontal=True,
            key="ema_mode_sel",
        )
    with c2:
        ema_idx = st.selectbox("चार्ट पर देखें:", ["Nifty 50", "Sensex"], key="ema_idx_sel")
    with c3:
        ema_tf_label = st.selectbox(
            "कैंडल टाइमफ्रेम",
            ["5 Minute", "3 Minute"],
            index=(0 if int(cfg_ema.get("ema_tf", 5)) == 5 else 1),
            key="ema_tf_sel",
        )
    with c4:
        ema_lots = st.number_input(
            "लॉट (Lots)", min_value=1, max_value=25, value=int(cfg_ema.get("ema_lots", 1)), key="ema_lots_sel"
        )

    tf_mins = 5 if "5" in ema_tf_label else 3

    ema_live_ok = True
    if "LIVE ALGO" in ema_mode:
        st.warning("⚠️ LIVE ALGO मोड चालू है! असली पैसे से ऑर्डर लगेंगे।")
        ema_live_ok = st.checkbox("✅ मैं पुष्टि करता हूँ कि असली पैसे से ऑर्डर लगें", key="ema_live_confirm")

    t_auto1, t_auto2 = st.columns([1.5, 2.5])
    with t_auto1:
        auto_arm = st.toggle(
            "🤖 ऑटो-एंट्री चालू रखें (9:45 AM – 12:00 PM)",
            value=bool(cfg_ema.get("ema_auto_arm")),
            key="ema_auto_arm_widget",
        )
    with t_auto2:
        ema_target_idxs = st.multiselect(
            "किन इंडेक्स में एक साथ ऑटो-ट्रेड चले:",
            ["Nifty 50", "Sensex"],
            default=cfg_ema.get("ema_indices", ["Nifty 50", "Sensex"]),
            key="ema_target_idxs_w",
        )

    update_algo_settings_batch(
        {
            "ema_auto_arm": auto_arm,
            "ema_indices": ema_target_idxs or ["Nifty 50"],
            "ema_tf": tf_mins,
            "ema_lots": int(ema_lots),
        }
    )

    st.info(
        f"💰 **पेपर बैलेंस:** `₹{st.session_state['ema_paper_capital']:,.0f}` | 🛑 **SL:** `-₹{1700*ema_lots:,}/Index` | 🎯 **TSL:** `1200→+₹{200*ema_lots:,}, 2000+→+₹{800*ema_lots:,}`"
    )

    @st.fragment(run_every=10)
    def render_ema16_live(mode_sel, selected_idx, tf_m, lots_cnt, is_unlocked, is_armed, target_indices):
        ist = pytz.timezone("Asia/Kolkata")
        now_ist = datetime.now(ist)
        now_str = now_ist.strftime("%I:%M:%S %p")
        today_str = now_ist.strftime("%Y-%m-%d")
        curr_mins = now_ist.hour * 60 + now_ist.minute

        jwt, akey = ensure_angel_session()
        if not jwt or not akey:
            st.error("🚨 Angel One SmartAPI कनेक्ट नहीं है — बिना असली डेटा के यह पेज ट्रेड नहीं लेगा।")
            return

        ema_map = st.session_state.get("ema_multi_active", {})
        if ema_map:
            st.markdown(f"### 🔥 चालू 16 EMA पोजीशनें ({len(ema_map)} इंडेक्स सक्रिय)")
            for idx_k in list(ema_map.keys()):
                tr = ema_map[idx_k]
                legs = tr["legs"]
                tokens_tup = tuple(l["token"] for l in legs if l.get("token") and l["token"] != "0")
                ltp_map = ema_get_live_ltp(jwt, akey, tr["exch"], tokens_tup) if tokens_tup else {}

                curr_px_map = {}
                live_pnl_pts = 0.0
                for i, lg in enumerate(legs):
                    if lg["token"] in ltp_map and ltp_map[lg["token"]] > 0:
                        px = ltp_map[lg["token"]]
                        lg["last_valid_ltp"] = px
                    else:
                        px = float(lg.get("last_valid_ltp", lg["entry_ltp"]))
                    curr_px_map[i] = px
                    live_pnl_pts += (lg["entry_ltp"] - px) if lg["action"] == "SELL" else (px - lg["entry_ltp"])

                live_pnl_rs = round(live_pnl_pts * tr["qty"], 2)
                tsl_changed, cur_sl_rs = update_two_step_tsl(tr, live_pnl_rs)
                if tsl_changed:
                    ema_save_multi_active(ema_map)
                    ema_send_tg(
                        f"🔒 <b>16 EMA TSL LOCKED ({idx_k})!</b> SL अब ₹{int(cur_sl_rs):+,} पर सुरक्षित है।"
                    )

                if live_pnl_rs <= cur_sl_rs:
                    if ema_close_index_trade(
                        idx_k, curr_px_map, "TSL Hit 🔒" if tr.get("tsl_active") else "Initial SL Hit 🛑"
                    ):
                        st.rerun()
                elif curr_mins >= (14 * 60 + 59):
                    if ema_close_index_trade(idx_k, curr_px_map, "2:59 PM Auto Square-Off ⏰"):
                        st.rerun()

                with st.container(border=True):
                    c_a, c_b, c_c, c_d = st.columns([2, 1, 1, 1])
                    c_a.markdown(f"**📌 {idx_k} ({tr.get('direction')})** — {tr['summary']}")
                    c_b.metric("लाइव MTM", f"₹{live_pnl_rs:+,.0f}", f"Qty: {tr['qty']}")
                    c_c.metric(
                        "सक्रिय SL",
                        f"₹{cur_sl_rs:+,.0f}",
                        f"TSL Step {tr.get('tsl_step', 0)}" if tr.get("tsl_active") else "Initial SL",
                    )
                    if c_d.button(f"🚨 {idx_k} बंद करें", key=f"ema_sq_{idx_k}", type="primary", use_container_width=True):
                        if ema_close_index_trade(idx_k, curr_px_map, "Manual Square-Off"):
                            st.rerun()
                    _render_ema_legs_pnl_ltp(legs, curr_px_map, tr["qty"])

        in_entry_window = (9 * 60 + 45) <= curr_mins <= (12 * 60)
        if is_armed and in_entry_window:
            for t_idx in target_indices:
                if t_idx in ema_map or is_strategy_traded_today("ema", today_str, t_idx):
                    continue
                t_meta = get_index_meta(t_idx)
                t_oc, t_sp, _, t_dte, t_cmap, t_oi_ok, _, _ = ema_fetch_live_oc(jwt, akey, t_idx)
                t_cd = ema_fetch_intraday_candles(jwt, akey, t_idx, tf_m, days_back=5)
                if t_oc is not None and t_oi_ok and t_sp and not t_cd.empty:
                    t_setup = evaluate_ema16_oi_setup(t_cd, t_sp, t_oc, t_idx, tf_m, oi_valid=True)
                    if t_setup["signal"] in ["BULLISH", "BEARISH"]:
                        if "PAPER" in mode_sel or is_unlocked:
                            sn, ss, pl, _ = pick_40_delta_spread(t_setup["signal"], t_idx, t_sp, t_oc)
                            ok_e, _ = ema_execute_entry(
                                mode_sel,
                                t_idx,
                                tf_m,
                                t_setup["signal"],
                                sn,
                                ss,
                                pl,
                                lots_cnt,
                                t_meta["lot"],
                                t_cmap,
                                f"Auto 16-EMA ({tf_m}m)",
                            )
                            if ok_e:
                                mark_strategy_traded_today("ema", today_str, t_idx)
                                st.rerun()

        meta = get_index_meta(selected_idx)
        lot_qty, hedge_pts = meta["lot"], meta["hedge"]
        candle_df = ema_fetch_intraday_candles(jwt, akey, selected_idx, tf_m, days_back=5)
        full_oc_df, spot_price, exp_str, trading_dte, contract_map, oi_valid, oi_source, oc_err = ema_fetch_live_oc(
            jwt, akey, selected_idx
        )
        if full_oc_df is None or full_oc_df.empty or not spot_price:
            st.warning(f"⏳ लाइव ऑप्शन चेन डेटा अपडेट हो रहा है ({oc_err or 'प्रतीक्षा'}) — कृपया अगले 10 सेकंड देखें।")
            return

        setup = evaluate_ema16_oi_setup(candle_df, spot_price, full_oc_df, selected_idx, tf_m, oi_valid=oi_valid)
        oi_bias = setup["oi_bias"]
        call_chg_3 = setup["call_chg_3"]
        put_chg_3 = setup["put_chg_3"]
        preview_dir = (
            setup["signal"]
            if setup["signal"] in ["BULLISH", "BEARISH"]
            else (oi_bias if oi_bias in ["BULLISH", "BEARISH"] else "BULLISH")
        )
        s_name, s_sum, p_legs, net_cr = pick_40_delta_spread(preview_dir, selected_idx, spot_price, full_oc_df)

        bg_c = (
            "linear-gradient(90deg, #064e3b, #022c22)"
            if setup["signal"] == "BULLISH"
            else (
                "linear-gradient(90deg, #7f1d1d, #450a0a)"
                if setup["signal"] == "BEARISH"
                else "linear-gradient(90deg, #1e293b, #0f172a)"
            )
        )
        bd_c = "#10b981" if setup["signal"] == "BULLISH" else ("#ef4444" if setup["signal"] == "BEARISH" else "#f59e0b")
        oi_line = (
            f"नीचे 3 Put Chg OI = <b>{put_chg_3:+,}</b> vs ऊपर 3 Call Chg OI = <b>{call_chg_3:+,}</b> ➔ <b>{oi_bias}</b>"
            if oi_valid
            else "<b>N/A (कल का क्लोज़िंग OI उपलब्ध नहीं)</b>"
        )

        st.markdown(
            f"""
        <div style="background:{bg_c}; padding:16px 20px; border-radius:12px; border-left:6px solid {bd_c}; color:white; margin-bottom:12px;">
            <div style="font-size:13px; color:#e2e8f0;">⏱️ {now_str} | 📍 {selected_idx} Spot: <b>{spot_price:,.2f}</b> | 📅 Expiry: <b>{exp_str} ({trading_dte} DTE)</b> | 📦 Lot: <b>{lot_qty}</b></div>
            <div style="font-size:14px; margin-top:6px;">📊 <b>ATM±3 Change in OI ({oi_source}):</b> {oi_line}</div>
            <div style="font-size:17px; font-weight:bold; color:#fde047; margin:6px 0;">{setup['reason']}</div>
            <div style="font-size:14px;">🎯 <b>40-Delta सेटअप ({preview_dir}):</b> {s_sum} | 🛡️ हेज: <b>{hedge_pts} pts</b> | नेट क्रेडिट: <b>₹{round(net_cr*lot_qty*lots_cnt):,}</b></div>
        </div>
        """,
            unsafe_allow_html=True,
        )

        if selected_idx not in ema_map:
            b1, b2 = st.columns(2)
            with b1:
                bul_name, bul_sum, bul_legs, _ = pick_40_delta_spread("BULLISH", selected_idx, spot_price, full_oc_df)
                if st.button(
                    f"🟢 मैनुअल {selected_idx} BULLISH ({bul_sum})",
                    disabled=("LIVE ALGO" in mode_sel and not is_unlocked),
                    use_container_width=True,
                ):
                    ok, msg = ema_execute_entry(
                        mode_sel,
                        selected_idx,
                        tf_m,
                        "BULLISH",
                        bul_name,
                        bul_sum,
                        bul_legs,
                        lots_cnt,
                        lot_qty,
                        contract_map,
                        "Manual",
                    )
                    if ok:
                        mark_strategy_traded_today("ema", today_str, selected_idx)
                        st.rerun()
            with b2:
                ber_name, ber_sum, ber_legs, _ = pick_40_delta_spread("BEARISH", selected_idx, spot_price, full_oc_df)
                if st.button(
                    f"🔴 मैनुअल {selected_idx} BEARISH ({ber_sum})",
                    disabled=("LIVE ALGO" in mode_sel and not is_unlocked),
                    use_container_width=True,
                ):
                    ok, msg = ema_execute_entry(
                        mode_sel,
                        selected_idx,
                        tf_m,
                        "BEARISH",
                        ber_name,
                        ber_sum,
                        ber_legs,
                        lots_cnt,
                        lot_qty,
                        contract_map,
                        "Manual",
                    )
                    if ok:
                        mark_strategy_traded_today("ema", today_str, selected_idx)
                        st.rerun()

        if candle_df is not None and not candle_df.empty:
            chart_df = candle_df[candle_df.index.date == now_ist.date()]
            if len(chart_df) < 3:
                chart_df = candle_df.tail(60)
            fig = go.Figure()
            fig.add_trace(
                go.Candlestick(
                    x=chart_df.index,
                    open=chart_df["Open"],
                    high=chart_df["High"],
                    low=chart_df["Low"],
                    close=chart_df["Close"],
                    name=f"{selected_idx} ({tf_m}m)",
                )
            )
            fig.add_trace(
                go.Scatter(
                    x=chart_df.index,
                    y=chart_df["EMA16"],
                    mode="lines",
                    line=dict(color="#facc15", width=2.5),
                    name="16 EMA",
                )
            )
            fig.update_layout(
                height=350,
                margin=dict(l=10, r=10, t=30, b=10),
                xaxis_rangeslider_visible=False,
                template="plotly_dark",
                title=f"{selected_idx} — {tf_m} Minute Chart & 16 EMA",
            )
            st.plotly_chart(fig, use_container_width=True)
        else:
            st.info("⏳ स्पॉट कैंडल डेटा तैयार हो रहा है — पिछला सुरक्षित डेटा उपलब्ध होते ही चार्ट दिख जाएगा।")

        if st.session_state["ema_trade_history"]:
            st.markdown("### 📜 16 EMA + OI ट्रेड हिस्ट्री")
            st.dataframe(pd.DataFrame(st.session_state["ema_trade_history"]), use_container_width=True, hide_index=True)

    render_ema16_live(ema_mode, ema_idx, tf_mins, ema_lots, ema_live_ok, auto_arm, ema_target_idxs)

with tab_bt:
    st.subheader("📊 16 EMA Pullback + 40 Delta Spread बैकटेस्ट")

    bt_data_mode = st.radio(
        "बैकटेस्ट डेटा स्रोत चुनें:",
        [
            "🕯️ Angel One Historical डेटा (Candle + Black-Scholes)",
            "📁 ओरिजिनल सेव्ड डेटा (GitHub oc_logs / recorded_oc_history.csv)",
        ],
        horizontal=True,
        key="ema_bt_src_radio",
    )

    bc1, bc2, bc3, bc4 = st.columns([1.3, 1.2, 1.5, 1])
    with bc1:
        bt_idx = st.selectbox("इंडेक्स", ["Nifty 50", "Sensex"], key="ema_bt_idx")
    with bc2:
        bt_tf = st.selectbox("टाइमफ्रेम", ["5 Minute", "3 Minute"], key="ema_bt_tf")
    with bc3:
        PERIOD_OPTIONS = {
            "1 महीना (30 दिन)": 30,
            "2 महीना (60 दिन)": 60,
            "3 महीना (90 दिन)": 90,
            "6 महीना (180 दिन)": 180,
            "1 साल (365 दिन)": 365,
        }
        bt_period_lbl = st.selectbox("बैकटेस्ट अवधि चुनें", list(PERIOD_OPTIONS.keys()), index=1, key="ema_bt_days")
    with bc4:
        bt_lots = st.number_input("लॉट", min_value=1, max_value=25, value=1, key="ema_bt_lots")

    apply_costs = st.checkbox("✅ Brokerage + Slippage + Tax घटाकर दिखाएं", value=True, key="ema_bt_cost_chk")

    if "ओरिजिनल सेव्ड डेटा" in bt_data_mode:
        saved_log_files = gh_list_oc_logs()
        st.caption(
            f"📂 सेव्ड लॉग्स: `{', '.join(saved_log_files) if saved_log_files else 'कोई दैनिक फ़ाइल नहीं'}` | मुख्य लॉग: `{OC_RECORD_FILE}`"
        )
        if st.button("🚀 ओरिजिनल सेव्ड डेटा पर 16 EMA + OI बैकटेस्ट चलाएं", use_container_width=True):
            with st.spinner("GitHub से सेव्ड ओरिजिनल डेटा लोड हो रहा है..."):
                rec_df = load_recorded_oc_dataframe(selected_idx=bt_idx)

            if rec_df.empty:
                st.warning(f"{bt_idx} के लिए सेव्ड ओरिजिनल डेटा नहीं मिला।")
            else:
                req_cols = {"STRIKE", "CALL CHG OI", "PUT CHG OI", "CALL LTP", "PUT LTP"}
                if not req_cols.issubset(set(rec_df.columns)):
                    st.error("सेव्ड डेटा में STRIKE, CALL CHG OI, PUT CHG OI, CALL LTP, PUT LTP कॉलम उपलब्ध नहीं हैं।")
                else:
                    meta = get_index_meta(bt_idx)
                    lot_qty, step, hedge_pts = meta["lot"], meta["step"], meta["hedge"]
                    total_qty = lot_qty * bt_lots
                    slip_mult = 1.0 if apply_costs else 0.0

                    rec_df = rec_df.copy()
                    for col_n in ["STRIKE", "CALL CHG OI", "PUT CHG OI", "CALL LTP", "PUT LTP"]:
                        rec_df[col_n] = pd.to_numeric(rec_df[col_n], errors="coerce")
                    rec_df["CALL CHG OI"] = rec_df["CALL CHG OI"].fillna(0)
                    rec_df["PUT CHG OI"] = rec_df["PUT CHG OI"].fillna(0)
                    rec_df["CALL LTP"] = rec_df["CALL LTP"].fillna(0.0)
                    rec_df["PUT LTP"] = rec_df["PUT LTP"].fillna(0.0)
                    rec_df = rec_df.dropna(subset=["STRIKE"])
                    rec_df["STRIKE"] = rec_df["STRIKE"].astype(int)
                    if "Date" not in rec_df.columns:
                        rec_df["Date"] = datetime.now(pytz.timezone("Asia/Kolkata")).strftime("%Y-%m-%d")
                    if "Time" not in rec_df.columns:
                        rec_df["Time"] = "10:00"
                    rec_df["Time_str"] = rec_df["Time"].astype(str).str.slice(0, 5)

                    dt_objs = []
                    for d_val in sorted(rec_df["Date"].astype(str).unique()):
                        try:
                            dt_objs.append(datetime.strptime(d_val[:10], "%Y-%m-%d").date())
                        except Exception:
                            pass
                    dte_map = build_backtest_dte_map(dt_objs, bt_idx)
                    logs_saved = []

                    for d_val, g_day in rec_df.groupby("Date"):
                        g_day = g_day.sort_values("Time_str")
                        t_list = sorted(g_day["Time_str"].unique())
                        if not t_list:
                            continue

                        ent_t = next((t for t in t_list if "09:45" <= t <= "12:00"), t_list[0])
                        snap_ent = g_day[g_day["Time_str"] == ent_t]
                        if snap_ent.empty:
                            continue

                        if "Spot" in snap_ent.columns:
                            sp_s = pd.to_numeric(snap_ent["Spot"], errors="coerce").dropna()
                            spot_ent = float(sp_s.iloc[0]) if not sp_s.empty and float(sp_s.iloc[0]) > 0 else float(snap_ent["STRIKE"].median())
                        else:
                            spot_ent = float(snap_ent["STRIKE"].median())

                        atm_e = round(spot_ent / step) * step
                        up3 = int(snap_ent[(snap_ent["STRIKE"] > atm_e) & (snap_ent["STRIKE"] <= atm_e + 3 * step)]["CALL CHG OI"].sum())
                        dn3 = int(snap_ent[(snap_ent["STRIKE"] < atm_e) & (snap_ent["STRIKE"] >= atm_e - 3 * step)]["PUT CHG OI"].sum())

                        if dn3 > 0 and dn3 >= up3 * 1.15:
                            m_dir = "BULLISH"
                        elif up3 > 0 and up3 >= dn3 * 1.15:
                            m_dir = "BEARISH"
                        else:
                            continue

                        _, _, legs_e, _ = pick_40_delta_spread(m_dir, bt_idx, spot_ent, snap_ent)
                        buy_lg = next((x for x in legs_e if x["action"] == "BUY"), None)
                        sell_lg = next((x for x in legs_e if x["action"] == "SELL"), None)
                        if not buy_lg or not sell_lg:
                            continue
                        if float(sell_lg["entry_ltp"]) <= 0 or float(buy_lg["entry_ltp"]) <= 0:
                            continue

                        raw_sell_e = float(sell_lg["entry_ltp"])
                        raw_buy_e = float(buy_lg["entry_ltp"])
                        sell_ent = max(0.5, raw_sell_e - (max(0.35, raw_sell_e * 0.004) * slip_mult))
                        buy_ent = raw_buy_e + (max(0.35, raw_buy_e * 0.01) * slip_mult)

                        col_p = "PUT LTP" if m_dir == "BULLISH" else "CALL LTP"
                        sl_limit = -1700.0 * bt_lots
                        tsl_locked = False
                        exit_reason = "Session End ⏰"
                        s_exit, b_exit = sell_ent, buy_ent

                        later_ts = [t for t in t_list if t > ent_t]
                        for t_step in later_ts:
                            snap_t = g_day[g_day["Time_str"] == t_step]
                            r_s = snap_t[snap_t["STRIKE"] == int(sell_lg["strike"])]
                            r_b = snap_t[snap_t["STRIKE"] == int(buy_lg["strike"])]
                            s_now = float(r_s[col_p].iloc[0]) if (not r_s.empty and float(r_s[col_p].iloc[0]) > 0) else s_exit
                            b_now = float(r_b[col_p].iloc[0]) if (not r_b.empty and float(r_b[col_p].iloc[0]) > 0) else b_exit

                            cur_mtm = ((sell_ent - s_now) + (b_now - buy_ent)) * total_qty
                            if cur_mtm > (2000.0 * bt_lots) and sl_limit < (800.0 * bt_lots):
                                tsl_locked = True
                                sl_limit = 800.0 * bt_lots
                            elif cur_mtm >= (1200.0 * bt_lots) and sl_limit < (200.0 * bt_lots):
                                tsl_locked = True
                                sl_limit = 200.0 * bt_lots

                            s_exit, b_exit = s_now, b_now
                            if cur_mtm <= sl_limit:
                                exit_reason = (
                                    f"TSL Hit (+₹{int(sl_limit):,}) 🔒"
                                    if tsl_locked
                                    else f"SL Hit (-₹{int(abs(sl_limit)):,}) 🛑"
                                )
                                break

                        s_ext_f = s_exit + (max(0.35, s_exit * 0.004) * slip_mult)
                        b_ext_f = max(0.05, b_exit - (max(0.35, b_exit * 0.01) * slip_mult))
                        after_slip = ((sell_ent - s_ext_f) + (b_ext_f - buy_ent)) * total_qty
                        brok = (
                            calc_spread_charges(
                                (sell_ent + b_ext_f) * total_qty, (s_ext_f + buy_ent) * total_qty
                            )
                            if apply_costs
                            else 0.0
                        )

                        try:
                            dte_val = dte_map.get(datetime.strptime(str(d_val)[:10], "%Y-%m-%d").date(), 1)
                        except Exception:
                            dte_val = 1

                        logs_saved.append(
                            {
                                "तारीख": str(d_val)[:10],
                                "DTE": f"{dte_val} DTE",
                                "समय": ent_t,
                                "दिशा": m_dir,
                                "स्प्रेड": f"Sell {sell_lg['strike']} {sell_lg['side']} / Buy {buy_lg['strike']} {buy_lg['side']}",
                                "नतीजा": exit_reason,
                                "Final P&L (₹)": round(after_slip - brok, 0),
                            }
                        )

                    st.caption(f"📌 **सेव्ड डेटा दिन:** `{len(rec_df['Date'].unique())}` | **Lot Size:** `{lot_qty} Qty`")
                    if logs_saved:
                        res_s = pd.DataFrame(logs_saved)
                        res_s["कुल पूंजी (₹)"] = res_s["Final P&L (₹)"].cumsum()
                        m1, m2, m3 = st.columns(3)
                        m1.metric("Final P&L (Original OC)", f"₹{res_s['Final P&L (₹)'].sum():+,.0f}", f"{len(res_s)} ट्रेड")
                        m2.metric(
                            "Win Rate",
                            f"{round((len(res_s[res_s['Final P&L (₹)'] > 0]) / len(res_s)) * 100, 1)}%",
                        )
                        m3.metric(
                            "Max Drawdown",
                            f"-₹{int((res_s['कुल पूंजी (₹)'].cummax() - res_s['कुल पूंजी (₹)']).max()):,}",
                        )
                        st.line_chart(res_s.set_index("तारीख")["कुल पूंजी (₹)"])
                        st.dataframe(res_s, use_container_width=True, hide_index=True)
                    else:
                        st.info("सेव्ड ओरिजिनल डेटा में मान्य 16 EMA/OI ट्रेड सेटअप नहीं मिला।")
    else:
        if st.button("🚀 16 EMA बैकटेस्ट चलाएं", use_container_width=True):
            tf_m_bt = 5 if "5" in bt_tf else 3
            days_n = PERIOD_OPTIONS[bt_period_lbl]
            jwt, akey = ensure_angel_session()
            if not jwt:
                st.error("Angel One लॉगिन आवश्यक है।")
            else:
                with st.spinner("ऐतिहासिक कैंडल्स लोड हो रही हैं..."):
                    df_c = ema_fetch_intraday_candles(jwt, akey, bt_idx, tf_m_bt, days_back=days_n)
                    if df_c.empty:
                        st.error("डेटा लोड नहीं हो पाया।")
                    else:
                        meta = get_index_meta(bt_idx)
                        lot_qty, step, hedge_pts = meta["lot"], meta["step"], meta["hedge"]
                        total_qty = lot_qty * bt_lots
                        iv_base = 0.14 if bt_idx == "Nifty 50" else 0.15
                        slip_mult = 1.0 if apply_costs else 0.0

                        df_c["Date"] = df_c.index.date
                        dte_map = build_backtest_dte_map(sorted(df_c["Date"].unique()), bt_idx)
                        actual_days = df_c["Date"].nunique()
                        logs = []

                        for dt, day_bars in df_c.groupby("Date"):
                            day_bars = day_bars.between_time("09:15", "14:59")
                            if len(day_bars) < 8:
                                continue
                            open_915 = float(day_bars["Open"].iloc[0])
                            days_to_exp = dte_map.get(dt, 1)
                            t_base = (days_to_exp + 0.5) / 365.0

                            for i in range(3, len(day_bars)):
                                bar_ts = day_bars.index[i]
                                mins_now = bar_ts.hour * 60 + bar_ts.minute
                                if mins_now < (9 * 60 + 45) or mins_now > (12 * 60):
                                    continue
                                cur_bar = day_bars.iloc[i]
                                prev_bars = day_bars.iloc[max(0, i - 4) : i]

                                day_chg_pct = ((cur_bar["Close"] - open_915) / open_915) * 100.0
                                trend_dir = (
                                    "BULLISH"
                                    if day_chg_pct >= 0.15
                                    else ("BEARISH" if day_chg_pct <= -0.15 else "NEUTRAL")
                                )

                                matched_dir = None
                                if trend_dir == "BULLISH":
                                    for j in range(len(prev_bars) - 1, -1, -1):
                                        tb = prev_bars.iloc[j]
                                        if tb["Low"] <= tb["EMA16"] and tb["High"] > tb["EMA16"] and cur_bar["Close"] > tb["High"]:
                                            matched_dir = "BULLISH"
                                            break
                                elif trend_dir == "BEARISH":
                                    for j in range(len(prev_bars) - 1, -1, -1):
                                        tb = prev_bars.iloc[j]
                                        if tb["High"] >= tb["EMA16"] and tb["Low"] < tb["EMA16"] and cur_bar["Close"] < tb["Low"]:
                                            matched_dir = "BEARISH"
                                            break

                                if matched_dir:
                                    spot_ent = float(cur_bar["Close"])
                                    side = "PE" if matched_dir == "BULLISH" else "CE"
                                    best_k = round(spot_ent / step) * step
                                    best_d = 999.0
                                    for off in range(-6, 7):
                                        cand_k = best_k + off * step
                                        if side == "PE" and cand_k > spot_ent + step:
                                            continue
                                        if side == "CE" and cand_k < spot_ent - step:
                                            continue
                                        dv = abs(calc_bs_delta(spot_ent, cand_k, t_base, iv_base, side))
                                        if abs(dv - 0.40) < best_d:
                                            best_d = abs(dv - 0.40)
                                            best_k = cand_k

                                    hedge_k = (best_k - hedge_pts) if side == "PE" else (best_k + hedge_pts)
                                    raw_sell = calc_bs_price(spot_ent, best_k, t_base, iv_base, side)
                                    raw_buy = calc_bs_price(spot_ent, hedge_k, t_base, iv_base, side)
                                    sell_ent = max(0.5, raw_sell - (max(0.35, raw_sell * 0.004) * slip_mult))
                                    buy_ent = raw_buy + (max(0.35, raw_buy * 0.01) * slip_mult)

                                    sl_limit = -1700.0 * bt_lots
                                    tsl_locked = False
                                    exit_reason = "2:59 PM Exit ⏰"
                                    s_exit, b_exit = sell_ent, buy_ent

                                    rem_bars = day_bars.iloc[i + 1 :]
                                    total_rem = max(1, len(rem_bars))
                                    for step_idx, (_, ex_bar) in enumerate(rem_bars.iterrows()):
                                        t_now = t_base * max(0.05, 1.0 - (0.35 * (step_idx / total_rem)))
                                        worst_sp = float(ex_bar["Low"]) if matched_dir == "BULLISH" else float(ex_bar["High"])
                                        best_sp = float(ex_bar["High"]) if matched_dir == "BULLISH" else float(ex_bar["Low"])

                                        best_mtm = (
                                            (sell_ent - calc_bs_price(best_sp, best_k, t_now, iv_base, side))
                                            + (calc_bs_price(best_sp, hedge_k, t_now, iv_base, side) - buy_ent)
                                        ) * total_qty
                                        if best_mtm > (2000.0 * bt_lots) and sl_limit < (800.0 * bt_lots):
                                            tsl_locked = True
                                            sl_limit = 800.0 * bt_lots
                                        elif best_mtm >= (1200.0 * bt_lots) and sl_limit < (200.0 * bt_lots):
                                            tsl_locked = True
                                            sl_limit = 200.0 * bt_lots

                                        s_w = calc_bs_price(worst_sp, best_k, t_now, iv_base, side)
                                        b_w = calc_bs_price(worst_sp, hedge_k, t_now, iv_base, side)
                                        worst_mtm = ((sell_ent - s_w) + (b_w - buy_ent)) * total_qty

                                        s_exit = calc_bs_price(float(ex_bar["Close"]), best_k, t_now, iv_base, side)
                                        b_exit = calc_bs_price(float(ex_bar["Close"]), hedge_k, t_now, iv_base, side)

                                        if worst_mtm <= sl_limit:
                                            s_exit, b_exit = s_w, b_w
                                            exit_reason = (
                                                f"TSL Hit (+₹{int(sl_limit):,}) 🔒"
                                                if tsl_locked
                                                else f"SL Hit (-₹{int(abs(sl_limit)):,}) 🛑"
                                            )
                                            break

                                    s_ext_f = s_exit + (max(0.35, s_exit * 0.004) * slip_mult)
                                    b_ext_f = max(0.05, b_exit - (max(0.35, b_exit * 0.01) * slip_mult))
                                    after_slip = ((sell_ent - s_ext_f) + (b_ext_f - buy_ent)) * total_qty
                                    brok = (
                                        calc_spread_charges(
                                            (sell_ent + b_ext_f) * total_qty, (s_ext_f + buy_ent) * total_qty
                                        )
                                        if apply_costs
                                        else 0.0
                                    )

                                    logs.append(
                                        {
                                            "तारीख": str(dt),
                                            "DTE": f"{days_to_exp} DTE",
                                            "समय": bar_ts.strftime("%H:%M"),
                                            "दिशा": matched_dir,
                                            "स्प्रेड": f"Sell {best_k} {side} / Buy {hedge_k} {side}",
                                            "नतीजा": exit_reason,
                                            "Final P&L (₹)": round(after_slip - brok, 0),
                                        }
                                    )
                                    break

                        st.caption(f"📌 **वास्तविक उपलब्ध डेटा:** `{actual_days} ट्रेडिंग दिन` | **Lot Size:** `{lot_qty} Qty`")
                        if logs:
                            res_df = pd.DataFrame(logs)
                            res_df["कुल पूंजी (₹)"] = res_df["Final P&L (₹)"].cumsum()
                            m1, m2, m3 = st.columns(3)
                            m1.metric("Final P&L", f"₹{res_df['Final P&L (₹)'].sum():+,.0f}", f"{len(res_df)} ट्रेड")
                            m2.metric(
                                "Win Rate",
                                f"{round((len(res_df[res_df['Final P&L (₹)'] > 0]) / len(res_df)) * 100, 1)}%",
                            )
                            m3.metric(
                                "Max Drawdown",
                                f"-₹{int((res_df['कुल पूंजी (₹)'].cummax() - res_df['कुल पूंजी (₹)']).max()):,}",
                            )
                            st.line_chart(res_df.set_index("तारीख")["कुल पूंजी (₹)"])
                            st.dataframe(res_df, use_container_width=True, hide_index=True)
                        else:
                            st.info("चुनी गई अवधि में कोई सेटअप नहीं मिला।")
