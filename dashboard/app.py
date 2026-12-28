import json
import math
import os
import time
from typing import Dict, List

import pandas as pd
import requests
import streamlit as st

st.set_page_config(page_title="Edge-AI Greenhouse", layout="wide")

PARAM_META = [
    ("CO2 SCD41 (ppm)", "CO2 Concentration", "ppm"),
    ("TVOC (ppb)", "Total VOC", "ppb"),
    ("Temp BME280 (C)", "Air Temperature", "°C"),
    ("RH BME280 (%)", "Relative Humidity", "%"),
    ("Pressure (hPa)", "Barometric Pressure", "hPa"),
    ("Light (lx)", "Light Intensity", "lx"),
    ("PM1.0 (ug/m3)", "Particulate Matter PM1.0", "µg/m³"),
    ("PM2.5 (ug/m3)", "Particulate Matter PM2.5", "µg/m³"),
    ("PM10 (ug/m3)", "Particulate Matter PM10", "µg/m³"),
    ("Soil Moisture (%)", "Soil Moisture", "%"),
]

CLASSIFIER_PRESETS = {
    "normal": {"label": "normal", "conf": 0.94},
    "soil dry": {"label": "dry soil", "conf": 0.91},
    "high heat": {"label": "high heat", "conf": 0.89},
    "high humidity": {"label": "high humidity", "conf": 0.90},
    "burning": {"label": "burning smoke", "conf": 0.97},
    "night": {"label": "night dark", "conf": 0.93},
}

PREDICTED_PRESETS = {
    "none": {"tag": "stable", "delta": {}},
    "soil dry": {"tag": "incoming dry soil", "delta": {"Soil Moisture (%)": -16.0}},
    "high heat": {"tag": "incoming high heat", "delta": {"Temp BME280 (C)": +6.5}},
    "high humidity": {"tag": "incoming high humidity", "delta": {"RH BME280 (%)": +18.0}},
    "burning": {
        "tag": "incoming burning",
        "delta": {"PM2.5 (ug/m3)": +190.0, "TVOC (ppb)": +420.0, "CO2 SCD41 (ppm)": +650.0},
    },
}

DEVICE_PRED_MAP = {
    "incoming_dry_soil": "soil dry",
    "incoming dry soil": "soil dry",
    "incoming_heat": "high heat",
    "incoming heat": "high heat",
    "incoming_high_heat": "high heat",
    "incoming high heat": "high heat",
    "incoming_high_humid": "high humidity",
    "incoming high humid": "high humidity",
    "incoming_high_humidity": "high humidity",
    "incoming high humidity": "high humidity",
    "incoming_burning": "burning",
    "incoming burning": "burning",
}


def clean_label(val: str) -> str:
    return " ".join(str(val or "").replace("_", " ").split()).strip()


def get_secret(key: str, default: str = "") -> str:
    try:
        if key in st.secrets:
            return str(st.secrets[key]).strip()
    except Exception:
        pass
    return os.getenv(key, default).strip()


WEBHOOK_URL = get_secret("GSHEET_WEBHOOK_URL")
BOT_TOKEN = get_secret("TELEGRAM_BOT_TOKEN")


def _parse_json_response(resp: requests.Response):
    resp.raise_for_status()
    text = resp.text.strip()
    if text.startswith("<!DOCTYPE") or text.startswith("<html"):
        raise RuntimeError("Apps Script returned HTML (check Web App access is 'Anyone' and redeployed).")
    return json.loads(text)


@st.cache_data(ttl=2, show_spinner=False)
def cached_get(webhook_url: str, action: str, limit: int = 50):
    params = {"action": action}
    if action == "telemetry":
        params["limit"] = limit
    r = requests.get(webhook_url, params=params, timeout=12, allow_redirects=True)
    return _parse_json_response(r)


def api_post(payload: Dict):
    if not WEBHOOK_URL:
        return None
    r = requests.post(
        WEBHOOK_URL,
        data=json.dumps(payload),
        headers={"Content-Type": "text/plain; charset=utf-8"},
        timeout=12,
        allow_redirects=True,
    )
    data = _parse_json_response(r)
    cached_get.clear()
    return data


def send_telegram_alert(binding: Dict[str, str], message: str) -> str:
    chat_id = (binding.get("chat_id") or "").strip()
    if not BOT_TOKEN:
        return f"Queued for {binding['name']} ({binding['phone']}) [missing TELEGRAM_BOT_TOKEN]"
    if not chat_id:
        return f"Skipped {binding['name']} ({binding['phone']}) [missing chat_id]"
    try:
        url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
        resp = requests.post(url, data={"chat_id": chat_id, "text": message}, timeout=10)
        if resp.status_code == 200:
            return f"Sent to {binding['name']} ({chat_id})"
        return f"Telegram HTTP {resp.status_code}: {resp.text[:120]}"
    except Exception as exc:
        return f"Telegram error for {binding['name']}: {exc}"


def normalize_relays(val) -> List[str]:
    if isinstance(val, list):
        return [str(x).strip().upper() for x in val if str(x).strip()]
    if isinstance(val, str) and val.strip():
        return [x.strip().upper() for x in val.split(",") if x.strip()]
    return []


def normalize_telemetry(items: List[Dict]) -> List[Dict]:
    rows = []
    for idx, it in enumerate(items):
        if not isinstance(it, dict):
            continue
        reading = it.get("reading") if isinstance(it.get("reading"), dict) else it
        row = {k: float(reading.get(k, 0.0) or 0.0) for k, *_ in PARAM_META}
        stamp = str(it.get("timestamp") or it.get("_received_at") or f"row_{idx}")
        ts_parsed = pd.to_datetime(stamp, errors="coerce")
        row["ts_raw"] = stamp
        row["ts_dt"] = ts_parsed
        row["ts_label"] = f"{stamp[-8:]} #{idx+1}"
        conds = it.get("current_conditions") or []
        if isinstance(conds, list) and conds:
            row["label"] = ", ".join(clean_label(c) for c in conds if c)
        else:
            row["label"] = clean_label(it.get("label", "normal")) or "normal"
        pred_conds = it.get("predicted_conditions") or []
        if isinstance(pred_conds, list):
            row["predicted_conditions"] = [clean_label(c) for c in pred_conds if c]
        elif pred_conds:
            row["predicted_conditions"] = [clean_label(pred_conds)]
        else:
            row["predicted_conditions"] = []
        row["active_relays"] = normalize_relays(it.get("active_relays"))
        row["override_seq"] = int(it.get("override_seq", 0) or 0)
        row["preds"] = it.get("preds") or {}
        rows.append(row)

    if rows and any(pd.notna(r.get("ts_dt")) for r in rows):
        rows.sort(key=lambda r: (pd.isna(r.get("ts_dt")), r.get("ts_dt")))
    for i, r in enumerate(rows):
        stamp = str(r.get("ts_raw") or f"row_{i}")
        r["ts_label"] = f"{stamp[-8:]} #{i+1}"
    return rows


def fallback_rows() -> List[Dict]:
    now = time.time()
    out = []
    for i in range(15):
        p = i * 0.35
        ts_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now - (15 - i) * 15))
        out.append({
            "ts_raw": ts_str,
            "ts_dt": pd.to_datetime(ts_str),
            "ts_label": f"{ts_str[-8:]} #{i+1}",
            "CO2 SCD41 (ppm)": round(540 + 40 * math.sin(p), 1),
            "TVOC (ppb)": round(115 + 15 * math.cos(p), 1),
            "Temp BME280 (C)": round(29.8 + 1.2 * math.sin(p * 0.6), 1),
            "RH BME280 (%)": round(67.0 + 3.0 * math.cos(p * 0.5), 1),
            "Pressure (hPa)": round(1010.2 + 0.5 * math.sin(p * 0.2), 1),
            "Light (lx)": round(max(5.0, 410.0 + 120.0 * math.sin(p * 0.4)), 1),
            "PM1.0 (ug/m3)": round(13.0 + 2.0 * abs(math.sin(p)), 1),
            "PM2.5 (ug/m3)": round(20.0 + 3.0 * abs(math.sin(p)), 1),
            "PM10 (ug/m3)": round(29.0 + 4.0 * abs(math.sin(p)), 1),
            "Soil Moisture (%)": round(49.0 + 2.0 * math.cos(p * 0.3), 1),
            "label": "normal",
            "predicted_conditions": [],
            "active_relays": [],
            "override_seq": 0,
            "preds": {},
        })
    return out


def compute_forecast(current_row: Dict, pred_choice: str, device_preds: Dict) -> pd.DataFrame:
    deltas = PREDICTED_PRESETS[pred_choice]["delta"]
    horizons = [30, 35, 40, 45, 50, 55, 60]
    recs = []
    for m in horizons:
        frac = (m - 25) / 35.0
        rec = {"horizon_min": m}
        for key, *_ in PARAM_META:
            base = float(current_row[key])
            if pred_choice == "none" and key in device_preds:
                target_val = float(device_preds[key])
                rec[key] = round(base + (target_val - base) * frac, 2)
            else:
                rec[key] = round(base + deltas.get(key, 0.0) * frac, 2)
        recs.append(rec)
    return pd.DataFrame(recs)


def compute_automation(latest_row: Dict, clf_choice: str, pred_choice: str, using_live: bool) -> List[str]:
    # Always mirror the latest device-reported relays first; never carry forward stale ONs
    active = set(normalize_relays(latest_row.get("active_relays")))
    if not using_live:
        if clf_choice in ("high heat", "burning") or pred_choice in ("high heat", "burning"):
            active.add("FAN")
        if clf_choice == "soil dry" or pred_choice == "soil dry":
            active.add("PUMP")
        if clf_choice == "night":
            active.add("LIGHTS")
    return [f"{name} ON" for name in sorted(active)]


st.session_state.setdefault("show_history_table", True)
st.session_state.setdefault("telegram_log", [])
st.session_state.setdefault("last_alert_sig", "")
st.session_state.setdefault("override_synced_seq", -1)
st.session_state.setdefault("auto_refresh", True)

# App title & top sync controls
title_col, ref_col, tog_col = st.columns([3.2, 1, 1], vertical_alignment="center")
with title_col:
    st.title("Edge-AI Greenhouse")
with ref_col:
    if st.button("Refresh Now", use_container_width=True):
        cached_get.clear()
        st.rerun()
with tog_col:
    st.session_state.auto_refresh = st.toggle("Auto 5s", value=st.session_state.auto_refresh)

live_rows = []
remote_ov = {"seq": 0, "clf_choice": "normal", "pred_choice": "none"}
bindings = []
backend_err = ""

if WEBHOOK_URL:
    try:
        raw_items = cached_get(WEBHOOK_URL, "telemetry", 50)
        if isinstance(raw_items, list):
            live_rows = normalize_telemetry(raw_items)
        ov_res = cached_get(WEBHOOK_URL, "override", 50)
        if isinstance(ov_res, dict):
            remote_ov = ov_res
        b_res = cached_get(WEBHOOK_URL, "bindings", 50)
        if isinstance(b_res, list):
            bindings = b_res
    except Exception as e:
        backend_err = str(e)

using_live = len(live_rows) > 0
history = live_rows if using_live else fallback_rows()

# Follow remote override seq whenever it advances
remote_seq = int(remote_ov.get("seq", 0) or 0)
if remote_seq != st.session_state.override_synced_seq:
    st.session_state.override_synced_seq = remote_seq
    st.session_state.clf_choice = clean_label(remote_ov.get("clf_choice", "normal"))
    st.session_state.pred_choice = clean_label(remote_ov.get("pred_choice", "none"))

clf_choice = st.session_state.get("clf_choice", "normal")
pred_choice = st.session_state.get("pred_choice", "none")
if clf_choice not in CLASSIFIER_PRESETS:
    clf_choice = "normal"
if pred_choice not in PREDICTED_PRESETS:
    pred_choice = "none"

# Strictly latest row for live KPIs & actuators
latest = history[-1]
device_pred_conds = [clean_label(c) for c in (latest.get("predicted_conditions") or []) if c]
device_pred_choice = next(
    (DEVICE_PRED_MAP[c] for c in device_pred_conds if c in DEVICE_PRED_MAP),
    "none",
)
effective_pred_choice = pred_choice if pred_choice != "none" else device_pred_choice

current_row = dict(latest)
forecast_df = compute_forecast(current_row, effective_pred_choice, latest.get("preds") or {})
active_autos = compute_automation(latest, clf_choice, effective_pred_choice, using_live)
active_names = {item.replace(" ON", "").strip().upper() for item in active_autos}

if backend_err:
    st.caption(f"Sheets sync warning: {backend_err}")
elif not WEBHOOK_URL:
    st.caption("Set GSHEET_WEBHOOK_URL in Streamlit Secrets to pull live Pico W data.")
else:
    st.caption(
        f"Source: {'LIVE Google Sheets (sheet)' if using_live else 'Fallback demo'} "
        f"| Latest sample: {latest.get('ts_raw')} | ov_seq: {remote_seq} | dev_ov: {latest.get('override_seq', 0)}"
    )

# Telegram alert on active state transition
alert_sig = "|".join(active_autos)
if active_autos and alert_sig != st.session_state.last_alert_sig and bindings:
    selected_name = st.session_state.get("selected_binding_name")
    binding = next((b for b in bindings if b["name"] == selected_name), bindings[0])
    msg = (
        f"[SDP2] Automation active: {', '.join(active_autos)} | "
        f"State={clean_label(clf_choice)} | Pred={clean_label(effective_pred_choice)}"
    )
    status = send_telegram_alert(binding, msg)
    st.session_state.telegram_log.insert(0, f"{time.strftime('%H:%M:%S')} — {status}")
    st.session_state.last_alert_sig = alert_sig
elif not active_autos:
    st.session_state.last_alert_sig = ""

# 1. Top automation banner
if active_autos:
    st.success(" • ".join(active_autos))

# 2. Equal Left / Right split — LATEST values only
left_col, right_col = st.columns(2, gap="large")
with left_col:
    st.subheader("Sensor Parameters (Latest)")
    for key, label, unit in PARAM_META:
        st.markdown(f"**{label}:** {current_row[key]:.1f} {unit}")

with right_col:
    st.subheader("Condition & Forecast (Latest)")
    clf_info = CLASSIFIER_PRESETS[clf_choice]
    pred_info = PREDICTED_PRESETS[effective_pred_choice]
    raw_pred_tag = ", ".join(device_pred_conds) if device_pred_conds else pred_info["tag"]
    latest_cond_label = latest.get("label") if using_live and clf_choice == "normal" else clean_label(clf_info["label"])
    st.metric("Current Condition", latest_cond_label, f"{clf_info['conf']*100:.0f}% conf")
    st.metric("Future Predicted", clean_label(raw_pred_tag), clean_label(effective_pred_choice))

    st.divider()
    st.subheader("Active Actuators (Latest)")
    if active_autos:
        st.markdown("\n".join(f"* **{name}**" for name in active_autos))
    else:
        st.caption("No actuators currently ON.")

    a1, a2, a3 = st.columns(3)
    a1.metric("Fan", "ON" if "FAN" in active_names else "OFF")
    a2.metric("Pump", "ON" if "PUMP" in active_names else "OFF")
    a3.metric("Lights", "ON" if "LIGHTS" in active_names else "OFF")

st.divider()

# 3. Chart + dropdown + toggleable history table (older data ONLY here)
view_mode = st.selectbox("Graph View", ["all", "classify", "prediction", "history"], index=0)
hist_df = pd.DataFrame(history)

if view_mode == "prediction":
    st.line_chart(forecast_df.set_index("horizon_min")[["Temp BME280 (C)", "RH BME280 (%)", "Soil Moisture (%)", "PM2.5 (ug/m3)"]])
elif view_mode == "classify":
    st.line_chart(hist_df.set_index("ts_label")[["CO2 SCD41 (ppm)", "TVOC (ppb)", "PM2.5 (ug/m3)", "Light (lx)"]])
elif view_mode == "history":
    st.line_chart(hist_df.set_index("ts_label")[[k for k, *_ in PARAM_META]])
else:
    st.line_chart(hist_df.tail(10).set_index("ts_label")[["Temp BME280 (C)", "RH BME280 (%)", "Soil Moisture (%)", "PM2.5 (ug/m3)"]])
    toggle_label = f"Shows History: {'On' if st.session_state.show_history_table else 'Off'}"
    if st.button(toggle_label):
        st.session_state.show_history_table = not st.session_state.show_history_table
        st.rerun()
    if st.session_state.show_history_table:
        cols = ["ts_label", "label"] + [k for k, *_ in PARAM_META]
        st.dataframe(hist_df[cols].tail(10), use_container_width=True, hide_index=True)

st.divider()

# 4. Telegram contact bindings
st.subheader("Telegram Alert Contacts")
phone_input = st.text_area("Phone Number", height=68, placeholder="+60123456789")
name_input = st.text_input("Bind Name", placeholder="e.g. Adam / Duty")
chat_id_input = st.text_input("Optional Telegram chat_id", placeholder="e.g. 1097285424")

c_save, c_test = st.columns(2)
if c_save.button("Save Contact Binding"):
    if phone_input.strip() and name_input.strip() and WEBHOOK_URL:
        try:
            api_post({
                "action": "save_binding",
                "name": name_input.strip(),
                "phone": phone_input.strip(),
                "chat_id": chat_id_input.strip(),
            })
            st.success(f"Saved {name_input.strip()}")
            st.rerun()
        except Exception as e:
            st.error(f"Save failed: {e}")

names = [b["name"] for b in bindings]
selected_contact = st.selectbox("Saved Contacts", options=names if names else ["No contacts saved"], key="selected_binding_name")

if c_test.button("Send Test Alert") and bindings:
    binding = next((b for b in bindings if b["name"] == selected_contact), bindings[0])
    status = send_telegram_alert(binding, "[SDP2] Test alert from Streamlit Cloud.")
    st.session_state.telegram_log.insert(0, f"{time.strftime('%H:%M:%S')} — {status}")

for log_line in st.session_state.telegram_log[:5]:
    st.caption(log_line)

st.divider()

# 5. Demo Inject
st.subheader("Demo Inject")
inj_c1, inj_c2 = st.columns(2)
clf_opts = list(CLASSIFIER_PRESETS.keys())
pred_opts = list(PREDICTED_PRESETS.keys())
clf_inject = inj_c1.selectbox("Classifier (Current)", clf_opts, index=clf_opts.index(clf_choice))
pred_inject = inj_c2.selectbox("Predicted", pred_opts, index=pred_opts.index(effective_pred_choice))

if st.button("Inject"):
    st.session_state.last_alert_sig = ""
    if WEBHOOK_URL:
        try:
            res = api_post({
                "action": "set_override",
                "clf_choice": clf_inject,
                "pred_choice": pred_inject,
                "ttl_s": 180,
            })
            new_seq = int((res or {}).get("override", {}).get("seq", 0) or 0)
            st.session_state.override_synced_seq = new_seq
            st.session_state.clf_choice = clf_inject
            st.session_state.pred_choice = pred_inject
            st.success(f"Queued override seq={new_seq} for Pico W upload window")
        except Exception as e:
            st.error(f"Inject failed: {e}")
    st.rerun()

# Auto-refresh every 5s when enabled
if st.session_state.auto_refresh and WEBHOOK_URL:
    time.sleep(5)
    st.rerun()
