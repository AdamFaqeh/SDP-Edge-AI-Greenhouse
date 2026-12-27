import json
import math
import os
import time
from typing import Dict, List

import pandas as pd
import requests
import streamlit as st

st.set_page_config(page_title="SDP2 Edge-AI Greenhouse", layout="wide")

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
    "soil dry": {"label": "dry_soil", "conf": 0.91},
    "high heat": {"label": "high_heat", "conf": 0.89},
    "high humidity": {"label": "high_humidity", "conf": 0.90},
    "burning": {"label": "burning_smoke", "conf": 0.97},
    "night": {"label": "night_dark", "conf": 0.93},
}

PREDICTED_PRESETS = {
    "none": {"tag": "stable_30_60m", "delta": {}},
    "soil dry": {"tag": "incoming_dry_soil", "delta": {"Soil Moisture (%)": -16.0}},
    "high heat": {"tag": "incoming_high_heat", "delta": {"Temp BME280 (C)": +6.5}},
    "high humidity": {"tag": "incoming_high_humidity", "delta": {"RH BME280 (%)": +18.0}},
    "burning": {
        "tag": "incoming_burning",
        "delta": {"PM2.5 (ug/m3)": +190.0, "TVOC (ppb)": +420.0, "CO2 SCD41 (ppm)": +650.0},
    },
}


def get_secret(key: str, default: str = "") -> str:
    try:
        if key in st.secrets:
            return str(st.secrets[key]).strip()
    except Exception:
        pass
    return os.getenv(key, default).strip()


WEBHOOK_URL = get_secret("GSHEET_WEBHOOK_URL")
BOT_TOKEN = get_secret("TELEGRAM_BOT_TOKEN")


def api_get(action: str, extra: Dict = None):
    if not WEBHOOK_URL:
        return None
    params = {"action": action}
    if extra:
        params.update(extra)
    r = requests.get(WEBHOOK_URL, params=params, timeout=10)
    r.raise_for_status()
    return r.json()


def api_post(payload: Dict):
    if not WEBHOOK_URL:
        return None
    r = requests.post(WEBHOOK_URL, data=json.dumps(payload), headers={"Content-Type": "application/json"}, timeout=10)
    r.raise_for_status()
    return r.json()


def send_telegram_alert(binding: Dict[str, str], message: str) -> str:
    chat_id = (binding.get("chat_id") or "").strip()
    if BOT_TOKEN and chat_id:
        try:
            url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
            resp = requests.post(url, data={"chat_id": chat_id, "text": message}, timeout=8)
            if resp.status_code == 200:
                return f"Sent to {binding['name']} ({binding['phone']})"
            return f"Telegram HTTP {resp.status_code} for {binding['name']}"
        except Exception as exc:
            return f"Telegram error for {binding['name']}: {exc}"
    return f"Queued for {binding['name']} ({binding['phone']}) [add TELEGRAM_BOT_TOKEN & chat_id]"


def normalize_telemetry(items: List[Dict]) -> List[Dict]:
    rows = []
    for it in items:
        reading = it.get("reading") if isinstance(it.get("reading"), dict) else it
        row = {k: float(reading.get(k, 0.0) or 0.0) for k, *_ in PARAM_META}
        row["ts"] = str(it.get("timestamp") or it.get("_received_at") or "")[-8:]
        conds = it.get("current_conditions") or []
        row["label"] = ", ".join(conds) if isinstance(conds, list) and conds else str(it.get("label", "normal"))
        row["active_relays"] = it.get("active_relays") or []
        row["override_seq"] = int(it.get("override_seq", 0) or 0)
        row["preds"] = it.get("preds") or {}
        rows.append(row)
    return rows


def fallback_rows() -> List[Dict]:
    now = time.time()
    out = []
    for i in range(15):
        p = i * 0.35
        out.append({
            "ts": time.strftime("%H:%M:%S", time.localtime(now - (15 - i) * 15)),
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
            "active_relays": [],
            "override_seq": 0,
            "preds": {},
        })
    return out


def apply_injection(row: Dict, clf_choice: str) -> Dict:
    out = dict(row)
    if clf_choice == "soil dry":
        out["Soil Moisture (%)"] = 22.0
    elif clf_choice == "high heat":
        out["Temp BME280 (C)"] = 39.5
    elif clf_choice == "high humidity":
        out["RH BME280 (%)"] = 92.0
    elif clf_choice == "burning":
        out["PM2.5 (ug/m3)"] = 240.0
        out["PM10 (ug/m3)"] = 310.0
        out["TVOC (ppb)"] = 780.0
        out["CO2 SCD41 (ppm)"] = 1650.0
    elif clf_choice == "night":
        out["Light (lx)"] = 8.0
    return out


def compute_forecast_30_60m(current_row: Dict, pred_choice: str, device_preds: Dict) -> pd.DataFrame:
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


def compute_automation(current_row: Dict, clf_choice: str, pred_choice: str, device_relays: List[str]) -> List[str]:
    active = {str(r).upper() for r in device_relays}
    if clf_choice in ("high heat", "burning") or pred_choice in ("high heat", "burning") or current_row["Temp BME280 (C)"] >= 36.0 or current_row["PM2.5 (ug/m3)"] >= 150.0:
        active.add("FAN")
    if clf_choice == "soil dry" or pred_choice == "soil dry" or current_row["Soil Moisture (%)"] < 30.0:
        active.add("PUMP")
    if clf_choice == "night" and current_row["Light (lx)"] < 30.0:
        active.add("LIGHTS")
    return [f"{name} ON" for name in sorted(active)]


st.session_state.setdefault("show_history_table", True)
st.session_state.setdefault("telegram_log", [])
st.session_state.setdefault("last_alert_sig", "")

# Load live telemetry & shared override from Apps Script
live_rows = []
remote_ov = {"seq": 0, "clf_choice": "normal", "pred_choice": "none"}
bindings = []
backend_err = ""

if WEBHOOK_URL:
    try:
        raw_items = api_get("telemetry", {"limit": 30}) or []
        live_rows = normalize_telemetry(raw_items)
        ov_res = api_get("override")
        if isinstance(ov_res, dict):
            remote_ov = ov_res
        b_res = api_get("bindings")
        if isinstance(b_res, list):
            bindings = b_res
    except Exception as e:
        backend_err = str(e)

history = live_rows if live_rows else fallback_rows()
clf_choice = st.session_state.get("clf_choice", remote_ov.get("clf_choice", "normal"))
pred_choice = st.session_state.get("pred_choice", remote_ov.get("pred_choice", "none"))
if clf_choice not in CLASSIFIER_PRESETS:
    clf_choice = "normal"
if pred_choice not in PREDICTED_PRESETS:
    pred_choice = "none"

latest = history[-1]
current_row = apply_injection(latest, clf_choice)
forecast_df = compute_forecast_30_60m(current_row, pred_choice, latest.get("preds") or {})
active_autos = compute_automation(current_row, clf_choice, pred_choice, latest.get("active_relays") or [])

if backend_err:
    st.caption(f"Sheets sync warning: {backend_err}")
elif not WEBHOOK_URL:
    st.caption("Set GSHEET_WEBHOOK_URL in Streamlit Secrets to pull live Pico W data.")

# Telegram alert when automation state changes to active
alert_sig = "|".join(active_autos)
if active_autos and alert_sig != st.session_state.last_alert_sig and bindings:
    selected_name = st.session_state.get("selected_binding_name")
    binding = next((b for b in bindings if b["name"] == selected_name), bindings[0])
    msg = f"[SDP2] Automation active: {', '.join(active_autos)} | State={clf_choice} | Pred={pred_choice}"
    status = send_telegram_alert(binding, msg)
    st.session_state.telegram_log.insert(0, f"{time.strftime('%H:%M:%S')} — {status}")
    st.session_state.last_alert_sig = alert_sig
elif not active_autos:
    st.session_state.last_alert_sig = ""

# 1. Top automation banner (blank when nothing is ON)
if active_autos:
    st.success(" • ".join(active_autos))
else:
    st.empty()

# 2. Equal Left / Right split (Soil Raw omitted)
left_col, right_col = st.columns(2, gap="large")
with left_col:
    st.subheader("Sensor Parameters")
    for key, label, unit in PARAM_META:
        st.markdown(f"**{label}:** {current_row[key]:.1f} {unit}")

with right_col:
    st.subheader("Condition & Forecast")
    clf_info = CLASSIFIER_PRESETS[clf_choice]
    pred_info = PREDICTED_PRESETS[pred_choice]
    c1, c2 = st.columns(2)
    c1.metric("Current Condition", clf_info["label"], f"{clf_info['conf']*100:.0f}% conf")
    c2.metric("Future Predicted (30–60m)", pred_info["tag"], pred_choice)

    st.divider()
    st.caption("Remaining Forecast Targets (60-min Horizon)")
    end_row = forecast_df.iloc[-1]
    for key, label, unit in PARAM_META:
        if key in ("Soil Moisture (%)", "Temp BME280 (C)", "RH BME280 (%)", "PM2.5 (ug/m3)"):
            continue
        delta = float(end_row[key]) - float(current_row[key])
        st.markdown(f"**{label}:** {end_row[key]:.1f} {unit} (`{delta:+.1f}`)")

st.divider()

# 3. Chart + dropdown + toggleable 10-row table
view_mode = st.selectbox("Graph View", ["all", "classify", "prediction", "history"], index=0)
hist_df = pd.DataFrame(history)

if view_mode == "prediction":
    st.line_chart(forecast_df.set_index("horizon_min")[["Temp BME280 (C)", "RH BME280 (%)", "Soil Moisture (%)", "PM2.5 (ug/m3)"]])
elif view_mode == "classify":
    st.line_chart(hist_df.set_index("ts")[["CO2 SCD41 (ppm)", "TVOC (ppb)", "PM2.5 (ug/m3)", "Light (lx)"]])
elif view_mode == "history":
    st.line_chart(hist_df.set_index("ts")[[k for k, *_ in PARAM_META]])
else:
    st.line_chart(hist_df.tail(10).set_index("ts")[["Temp BME280 (C)", "RH BME280 (%)", "Soil Moisture (%)", "PM2.5 (ug/m3)"]])
    toggle_label = f"Shows History: {'On' if st.session_state.show_history_table else 'Off'}"
    if st.button(toggle_label):
        st.session_state.show_history_table = not st.session_state.show_history_table
        st.rerun()
    if st.session_state.show_history_table:
        cols = ["ts", "label"] + [k for k, *_ in PARAM_META]
        st.dataframe(hist_df[cols].tail(10), use_container_width=True, hide_index=True)

st.divider()

# 4. Telegram contact bindings (persisted in Google Sheets)
st.subheader("Telegram Alert Contacts")
phone_input = st.text_area("Phone Number", height=68, placeholder="+60123456789")
name_input = st.text_input("Bind Name", placeholder="e.g. Adam / Duty")
chat_id_input = st.text_input("Optional Telegram chat_id", placeholder="e.g. 123456789")

if st.button("Save Contact Binding"):
    if phone_input.strip() and name_input.strip() and WEBHOOK_URL:
        api_post({
            "action": "save_binding",
            "name": name_input.strip(),
            "phone": phone_input.strip(),
            "chat_id": chat_id_input.strip(),
        })
        st.success(f"Saved {name_input.strip()}")
        st.rerun()

names = [b["name"] for b in bindings]
st.selectbox("Saved Contacts", options=names if names else ["No contacts saved"], key="selected_binding_name")
for log_line in st.session_state.telegram_log[:5]:
    st.caption(log_line)

st.divider()

# 5. Demo Inject (writes shared override seq for Pico W upload window)
st.subheader("Demo Inject")
inj_c1, inj_c2 = st.columns(2)
clf_opts = list(CLASSIFIER_PRESETS.keys())
pred_opts = list(PREDICTED_PRESETS.keys())
clf_inject = inj_c1.selectbox("Classifier (Current)", clf_opts, index=clf_opts.index(clf_choice))
pred_inject = inj_c2.selectbox("Predicted (30–60m)", pred_opts, index=pred_opts.index(pred_choice))

if st.button("Inject"):
    st.session_state.clf_choice = clf_inject
    st.session_state.pred_choice = pred_inject
    st.session_state.last_alert_sig = ""
    if WEBHOOK_URL:
        res = api_post({
            "action": "set_override",
            "clf_choice": clf_inject,
            "pred_choice": pred_inject,
            "ttl_s": 180,
        })
        st.success(f"Queued override seq={res.get('override', {}).get('seq', '?')} for Pico W upload window")
    st.rerun()
