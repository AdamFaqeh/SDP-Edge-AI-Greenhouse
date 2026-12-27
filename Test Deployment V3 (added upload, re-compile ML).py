import gc
import json
import math
import os
import struct
import time
from machine import I2C, Pin, RTC, UART

# ── Configuration ─────────────────────────────────────────────────────────────
MODEL_DIR = ""                  # root folder (/)
SOIL_INJECT_PCT = None          # e.g. 15.0 for dry-soil demo, or None for ADS1115
RESET_AFTER_CYCLE = False       # Keep False for demo loop
SCAN_INTERVAL_S = 15            # Cycle period for scan phases
MIN_SETTLE_MS = 5200            # Mandatory wait so SCD41 (~5s) & UART frames settle

# Phased Wi-Fi & Google Sheets upload (3 scan cycles -> dedicated upload window)
WIFI_ENABLED = True
WIFI_SSID = "Afmoza"
WIFI_PASSWORD = "adamfaqeh12"
GSHEET_ENABLED = True
GSHEET_WEBHOOK_URL = "https://script.google.com/macros/s/AKfycbwpqkJSWURtJaaIbsDy0QwKTP9OTviHOdMqjqg8x_YwsdomnQacrEtssS1nCM7IiHcK/exec"         # Paste Apps Script /exec URL here
SCAN_CYCLES_BEFORE_UPLOAD = 3
UPLOAD_WINDOW_S = 15            # 10–20 s dedicated upload window
UPLOAD_QUEUE_FILE = "upload_queue.jsonl"
MAX_QUEUE_ROWS = 12

OLED_ENABLED = True
OLED_ADDR = 0x3C
OLED_WIDTH = 128
OLED_HEIGHT = 32
OLED_DOT_MS = 250               # Speed of each blinking dot in sequence
OLED_NUM_DOTS = 14              # 14 chars = 112 px (8 px margin on left & right)

PRINT_PREDS = False             # False = single compact status line under each row
DEBUG_CLF = False
DEBUG_REG_FREE = False          # True = print heap right before regressors.jsonl

# Current condition thresholds
TEMP_HOT_C = 34.0
RH_HUMID_PCT = 80.0
SOIL_DRY_PCT = 35.0
TVOC_BURN_PPB = 250.0
PM25_BURN_UGM3 = 35.0

# Incoming (predicted) condition thresholds
INCOMING_SOIL_DROP_PCT = 10.0
INCOMING_RH_RISE_PCT = 8.0
INCOMING_TEMP_RISE_C = 2.5
INCOMING_TVOC_RISE_PPB = 80.0
INCOMING_PM25_RISE_UGM3 = 15.0

I2C_ID, SDA_PIN, SCL_PIN = 1, 2, 3
UART_ID, PMS_TX, PMS_RX = 0, 12, 13

SCD41_ADDR = 0x62
SGP30_ADDR = 0x58
BME_ADDR = 0x76
BH_ADDR = 0x23
BH_MTREG = 31
ADS_ADDR = 0x48
ADS_CHANNEL = 0
ADS_GAIN = 1
SOIL_SAMPLES = 5

DRY_MULT, DRY_OFFSET = 50.0, 9000
WET_MULT, WET_OFFSET = 50.0, 2500
SOIL_DRY, SOIL_WET = 0, 12000

HIST_FILE = "hist_state.json"
LAST_OUT_FILE = "last_prediction.json"

rtc = RTC()
HEADER_LINE = (
    "Timestamp           | CO2 (ppm) | TVOC (ppb) | PM1.0 (ug/m3) | PM2.5 (ug/m3) | "
    "PM10 (ug/m3) | Light (lx) | Temp (C) | RH (%) | Press (hPa) | Soil Raw | Soil (%)"
)
HEADER_PRINTED = False

try:
    from ssd1306 import SSD1306_I2C
except ImportError:
    SSD1306_I2C = None


def model_path(name):
    return name if not MODEL_DIR else MODEL_DIR.rstrip("/") + "/" + name


def get_timestamp():
    t = rtc.datetime()
    return f"{t[0]:04d}-{t[1]:02d}-{t[2]:02d} {t[4]:02d}:{t[5]:02d}:{t[6]:02d}"


def format_aligned_row(reading, ts):
    return (
        f"{ts:<19} | "
        f"{reading['CO2 SCD41 (ppm)']:>9.0f} | "
        f"{reading['TVOC (ppb)']:>10.0f} | "
        f"{reading['PM1.0 (ug/m3)']:>13.1f} | "
        f"{reading['PM2.5 (ug/m3)']:>13.1f} | "
        f"{reading['PM10 (ug/m3)']:>13.1f} | "
        f"{reading['Light (lx)']:>10.1f} | "
        f"{reading['Temp BME280 (C)']:>8.1f} | "
        f"{reading['RH BME280 (%)']:>6.1f} | "
        f"{reading['Pressure (hPa)']:>11.1f} | "
        f"{reading['Soil Raw']:>8.0f} | "
        f"{reading['Soil Moisture (%)']:>8.1f}"
    )


def _disconnect_wifi():
    try:
        import network

        wlan = network.WLAN(network.STA_IF)
        if wlan.isconnected():
            wlan.disconnect()
        wlan.active(False)
    except Exception:
        pass
    gc.collect()


def queue_telemetry(record):
    rows = []
    try:
        with open(UPLOAD_QUEUE_FILE, "r") as f:
            for line in f:
                s = line.strip()
                if s:
                    rows.append(s)
    except OSError:
        pass
    rows.append(json.dumps(record))
    if len(rows) > MAX_QUEUE_ROWS:
        rows = rows[-MAX_QUEUE_ROWS:]
    with open(UPLOAD_QUEUE_FILE, "w") as f:
        for r in rows:
            f.write(r + "\n")


def flush_upload_queue(oled=None, disp_bus=None, window_s=UPLOAD_WINDOW_S):
    if not GSHEET_ENABLED or not GSHEET_WEBHOOK_URL or not WIFI_ENABLED or not WIFI_SSID:
        return
    try:
        with open(UPLOAD_QUEUE_FILE, "r") as f:
            lines = [ln.strip() for ln in f if ln.strip()]
    except OSError:
        return
    if not lines:
        return

    print(f"  [PHASE] Upload window ({window_s}s) — flushing {len(lines)} queued row(s)")
    deadline = time.ticks_add(time.ticks_ms(), int(window_s * 1000))
    remaining = []
    wlan = None
    ureq = None

    try:
        import network
        import urequests as _ureq

        ureq = _ureq
        wlan = network.WLAN(network.STA_IF)
        wlan.active(True)
        if not wlan.isconnected():
            wlan.connect(WIFI_SSID, WIFI_PASSWORD)
            while not wlan.isconnected() and time.ticks_diff(deadline, time.ticks_ms()) > 0:
                if oled is not None and disp_bus is not None:
                    oled.attach_bus(disp_bus)
                    oled.tick()
                    oled.detach_bus()
                time.sleep_ms(250)

        for i, raw_line in enumerate(lines):
            if oled is not None and disp_bus is not None:
                oled.attach_bus(disp_bus)
                oled.tick(force=True)
                oled.detach_bus()

            if not wlan.isconnected() or time.ticks_diff(deadline, time.ticks_ms()) <= 1500:
                remaining.extend(lines[i:])
                break

            resp = None
            try:
                resp = ureq.post(
                    GSHEET_WEBHOOK_URL,
                    data=raw_line,
                    headers={"Content-Type": "application/json"},
                )
                ok = 200 <= resp.status_code < 300
                print(f"  [SHEETS] row {i + 1}/{len(lines)} status={resp.status_code} ok={ok}")
                if not ok:
                    remaining.append(raw_line)
            except Exception as e:
                print(f"  [SHEETS] flush failed: {e}")
                remaining.extend(lines[i:])
                break
            finally:
                if resp is not None:
                    try:
                        resp.close()
                    except Exception:
                        pass
                resp = None
                gc.collect()

        while time.ticks_diff(deadline, time.ticks_ms()) > 0:
            if oled is not None and disp_bus is not None:
                oled.attach_bus(disp_bus)
                oled.tick()
                oled.detach_bus()
            time.sleep_ms(min(OLED_DOT_MS, max(1, time.ticks_diff(deadline, time.ticks_ms()))))
    finally:
        try:
            if wlan is not None:
                if wlan.isconnected():
                    wlan.disconnect()
                wlan.active(False)
        except Exception:
            pass
        del wlan, ureq
        gc.collect()

    if remaining:
        with open(UPLOAD_QUEUE_FILE, "w") as f:
            for r in remaining[-MAX_QUEUE_ROWS:]:
                f.write(r + "\n")
    else:
        try:
            os.remove(UPLOAD_QUEUE_FILE)
        except Exception:
            pass


def crc8(data):
    crc = 0xFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = ((crc << 1) ^ 0x31) & 0xFF if (crc & 0x80) else (crc << 1) & 0xFF
    return crc


def valid_crc(data):
    for i in range(0, len(data), 3):
        if crc8(data[i : i + 2]) != data[i + 2]:
            return False
    return True


def abs_humidity(temp_c, rh):
    svp = 6.112 * math.exp((17.62 * temp_c) / (243.12 + temp_c))
    return 216.7 * ((rh / 100.0) * svp) / (273.15 + temp_c)


# ── Lightweight OLED Animation (centered "Running" + 14 sequential dots) ───
class RunningOled:
    def __init__(self, bus, addr=OLED_ADDR, num_dots=OLED_NUM_DOTS):
        self.oled = None
        self.num_dots = num_dots
        self.dot_idx = 0
        self.last_ms = time.ticks_ms()
        if OLED_ENABLED and SSD1306_I2C is not None:
            try:
                self.oled = SSD1306_I2C(OLED_WIDTH, OLED_HEIGHT, bus, addr=addr)
            except Exception:
                self.oled = None

    def attach_bus(self, bus):
        if self.oled is not None:
            self.oled.i2c = bus

    def detach_bus(self):
        if self.oled is not None:
            self.oled.i2c = None

    def draw(self, active_idx):
        if self.oled is None or self.oled.i2c is None:
            return
        title = "Running"
        x_title = max(0, (OLED_WIDTH - len(title) * 8) // 2)

        dots_line = "".join("." if i == active_idx else " " for i in range(self.num_dots))
        x_dots = (OLED_WIDTH - len(dots_line) * 8) // 2

        try:
            self.oled.fill(0)
            self.oled.text(title, x_title, 4)
            self.oled.text(dots_line, x_dots, 18)
            self.oled.show()
        except OSError:
            pass

    def tick(self, force=False):
        if self.oled is None or self.oled.i2c is None:
            return
        now = time.ticks_ms()
        if force or time.ticks_diff(now, self.last_ms) >= OLED_DOT_MS:
            self.draw(self.dot_idx)
            self.dot_idx = (self.dot_idx + 1) % self.num_dots
            self.last_ms = now


# ── Sensor Drivers ────────────────────────────────────────────────────────────
class SCD41:
    def __init__(self, bus, addr=SCD41_ADDR):
        self.bus, self.addr = bus, addr
        self.stop()
        time.sleep_ms(500)
        self._cmd(0x21B1)

    def _cmd(self, cmd):
        self.bus.writeto(self.addr, bytes([cmd >> 8, cmd & 0xFF]))

    def stop(self):
        try:
            self._cmd(0x3F86)
        except OSError:
            pass

    def ready(self):
        self._cmd(0xE4B8)
        time.sleep_ms(1)
        d = self.bus.readfrom(self.addr, 3)
        return (((d[0] << 8) | d[1]) & 0x07FF) != 0

    def read(self):
        self._cmd(0xEC05)
        time.sleep_ms(1)
        d = self.bus.readfrom(self.addr, 9)
        if not valid_crc(d):
            return None
        co2 = (d[0] << 8) | d[1]
        temp = -45.0 + 175.0 * ((d[3] << 8) | d[4]) / 65535.0
        rh = 100.0 * ((d[6] << 8) | d[7]) / 65535.0
        return co2, temp, rh


class SGP30:
    def __init__(self, bus, addr=SGP30_ADDR):
        self.bus, self.addr = bus, addr
        self.bus.writeto(self.addr, b"\x20\x03")
        time.sleep_ms(20)

    def set_humidity(self, g_m3):
        val = max(1, min(int(g_m3 * 256), 0xFFFF))
        raw = bytes([val >> 8, val & 0xFF])
        self.bus.writeto(self.addr, b"\x20\x61" + raw + bytes([crc8(raw)]))

    def read_tvoc(self):
        try:
            self.bus.writeto(self.addr, b"\x20\x08")
            time.sleep_ms(15)
            d = self.bus.readfrom(self.addr, 6)
            if not valid_crc(d):
                return None
            return (d[3] << 8) | d[4]
        except OSError:
            return None


class BH1750:
    def __init__(self, bus, addr=BH_ADDR, mtreg=BH_MTREG):
        self.bus, self.addr, self.mtreg = bus, addr, mtreg
        bus.writeto(addr, b"\x01")
        bus.writeto(addr, bytes([0x40 | (mtreg >> 5)]))
        bus.writeto(addr, bytes([0x60 | (mtreg & 0x1F)]))
        bus.writeto(addr, b"\x10")
        time.sleep_ms(180)

    def read(self):
        try:
            d = self.bus.readfrom(self.addr, 2)
            return ((d[0] << 8) | d[1]) / 1.2 * (69.0 / self.mtreg)
        except OSError:
            return None


class BME280:
    def __init__(self, bus, addr=BME_ADDR):
        self.bus, self.addr = bus, addr
        c1 = bus.readfrom_mem(addr, 0x88, 24)
        self.T = struct.unpack("<Hhh", c1[0:6])
        self.P = struct.unpack("<Hhhhhhhhh", c1[6:24])
        self.H1 = bus.readfrom_mem(addr, 0xA1, 1)[0]
        c2 = bus.readfrom_mem(addr, 0xE1, 7)
        self.H2 = struct.unpack("<h", c2[0:2])[0]
        self.H3 = c2[2]
        s8 = lambda x: x - 256 if x > 127 else x
        self.H4 = (s8(c2[3]) << 4) | (c2[4] & 0x0F)
        self.H5 = (s8(c2[5]) << 4) | (c2[4] >> 4)
        self.H6 = s8(c2[6])
        bus.writeto_mem(addr, 0xF2, b"\x01")
        bus.writeto_mem(addr, 0xF5, b"\x00")
        bus.writeto_mem(addr, 0xF4, b"\x27")
        time.sleep_ms(50)

    def read(self):
        try:
            d = self.bus.readfrom_mem(self.addr, 0xF7, 8)
            adc_p = (d[0] << 12) | (d[1] << 4) | (d[2] >> 4)
            adc_t = (d[3] << 12) | (d[4] << 4) | (d[5] >> 4)
            adc_h = (d[6] << 8) | d[7]

            T1, T2, T3 = self.T
            tv1 = (((adc_t >> 3) - (T1 << 1)) * T2) >> 11
            tv2 = (((((adc_t >> 4) - T1) * ((adc_t >> 4) - T1)) >> 12) * T3) >> 14
            t_fine = tv1 + tv2
            temp = ((t_fine * 5 + 128) >> 8) / 100.0

            P1, P2, P3, P4, P5, P6, P7, P8, P9 = self.P
            pv1 = t_fine - 128000
            pv2 = pv1 * pv1 * P6 + ((pv1 * P5) << 17) + (P4 << 35)
            pv1 = ((pv1 * pv1 * P3) >> 8) + ((pv1 * P2) << 12)
            pv1 = (((1 << 47) + pv1) * P1) >> 33
            press = None
            if pv1 != 0:
                p = 1048576 - adc_p
                p = (((p << 31) - pv2) * 3125) // pv1
                pv1 = (P9 * (p >> 13) * (p >> 13)) >> 25
                pv2 = (P8 * p) >> 19
                p = ((p + pv1 + pv2) >> 8) + (P7 << 4)
                press = p / 25600.0

            var_h = t_fine - 76800
            var_h = (
                (((adc_h << 14) - (self.H4 << 20) - (self.H5 * var_h)) + 16384) >> 15
            ) * (
                (
                    (
                        ((((var_h * self.H6) >> 10) * (((var_h * self.H3) >> 11) + 32768)) >> 10)
                        + 2097152
                    )
                    * self.H2
                    + 8192
                )
                >> 14
            )
            var_h = var_h - (((((var_h >> 15) * (var_h >> 15)) >> 7) * self.H1) >> 4)
            var_h = max(0, min(419430400, var_h))
            hum = (var_h >> 12) / 1024.0
            return temp, hum, press
        except OSError:
            return None


class PMS5003:
    def __init__(self, port):
        self.port = port
        self.buf = b""
        self.last = (None, None, None)

    def poll(self):
        n = self.port.any()
        if n:
            chunk = self.port.read(n)
            if chunk:
                self.buf += chunk
        while len(self.buf) >= 32:
            idx = self.buf.find(b"\x42\x4d")
            if idx < 0:
                self.buf = self.buf[-1:]
                break
            if idx > 0:
                self.buf = self.buf[idx:]
            if len(self.buf) < 32:
                break
            frame = self.buf[:32]
            if sum(frame[:30]) == ((frame[30] << 8) | frame[31]):
                w = struct.unpack(">16H", frame)
                self.last = (float(w[5]), float(w[6]), float(w[7]))
                self.buf = self.buf[32:]
            else:
                self.buf = self.buf[1:]
        if len(self.buf) > 128:
            self.buf = self.buf[-64:]
        return self.last


class ADS1115Soil:
    MUX_MAP = {0: 0x4000, 1: 0x5000, 2: 0x6000, 3: 0x7000}
    PGA_MAP = {0: 0x0000, 1: 0x0200, 2: 0x0400, 3: 0x0600, 4: 0x0800, 5: 0x0A00}

    def __init__(self, bus, addr=ADS_ADDR, channel=ADS_CHANNEL, gain=ADS_GAIN):
        self.bus, self.addr, self.channel, self.gain = bus, addr, channel, gain

    def read_avg(self, samples=SOIL_SAMPLES):
        cfg = 0x8000 | self.MUX_MAP[self.channel] | self.PGA_MAP[self.gain] | 0x0100 | 0x0080 | 0x0003
        total = cnt = 0
        for _ in range(samples):
            try:
                self.bus.writeto_mem(self.addr, 0x01, bytes([(cfg >> 8) & 0xFF, cfg & 0xFF]))
                time.sleep_ms(10)
                d = self.bus.readfrom_mem(self.addr, 0x00, 2)
                v = (d[0] << 8) | d[1]
                if v & 0x8000:
                    v -= 0x10000
                total += v
                cnt += 1
            except OSError:
                pass
        return (total // cnt) if cnt else None


def map_soil(ads_avg, inject_pct=None):
    if inject_pct is not None:
        pct = max(0.0, min(100.0, float(inject_pct)))
        return pct * 120.0, round(pct, 1)
    if ads_avg is None:
        return None, None
    aligned = int(round(ads_avg * DRY_MULT)) + DRY_OFFSET if ads_avg <= 125 else int(round(ads_avg * WET_MULT)) + WET_OFFSET
    pct = 0.0 if SOIL_WET == SOIL_DRY else max(0.0, min(100.0, (aligned - SOIL_DRY) * 100.0 / (SOIL_WET - SOIL_DRY)))
    return float(aligned), round(pct, 1)


# ── History & Tree Walkers ────────────────────────────────────────────────────
def load_hist():
    try:
        with open(HIST_FILE, "r") as f:
            return json.load(f)
    except Exception:
        return {}


def save_hist(hist):
    try:
        with open(HIST_FILE, "w") as f:
            json.dump(hist, f)
    except Exception:
        pass


def fallback_from_hist(hist, key):
    buf = hist.get(key)
    return float(buf[-1]) if buf else 0.0


def build_feat_map(base, hist, all_features, window=5):
    feat_map = dict(base)
    for col, val in base.items():
        buf = hist.get(col, [])
        buf.append(float(val))
        if len(buf) > window:
            buf = buf[-window:]
        hist[col] = buf
        feat_map[f"{col}__roll5"] = sum(buf) / len(buf)
        feat_map[f"{col}__diff5"] = buf[-1] - buf[0]
    for col in all_features:
        if col not in feat_map:
            feat_map[col] = 0.0
    return feat_map


def walk_clf(tree, x_env):
    cl, cr, feat, thr, val = tree["children_left"], tree["children_right"], tree["feature"], tree["threshold"], tree["value"]
    idx = 0
    while cl[idx] != -1:
        idx = cl[idx] if x_env[feat[idx]] <= thr[idx] else cr[idx]
    counts = val[idx]
    s = sum(counts) or 1.0
    return [c / s for c in counts]


def walk_reg(tree, x_all):
    cl, cr, feat, thr, val = tree["children_left"], tree["children_right"], tree["feature"], tree["threshold"], tree["value"]
    idx = 0
    while cl[idx] != -1:
        idx = cl[idx] if x_all[feat[idx]] <= thr[idx] else cr[idx]
    return float(val[idx][0])


# ── Current & Predicted Condition Layers ──────────────────────────────────────
def classify_conditions(base, rf_conf):
    temp_c = float(base.get("Temp BME280 (C)", 0.0))
    rh = float(base.get("RH BME280 (%)", 0.0))
    tvoc = float(base.get("TVOC (ppb)", 0.0))
    pm25 = float(base.get("PM2.5 (ug/m3)", 0.0))
    soil_pct = float(base.get("Soil Moisture (%)", 0.0))

    conds = []
    if tvoc >= TVOC_BURN_PPB or pm25 >= PM25_BURN_UGM3:
        conds.append("burning")
    if rh >= RH_HUMID_PCT:
        conds.append("humid")
    if temp_c >= TEMP_HOT_C:
        conds.append("hot")
    if soil_pct <= SOIL_DRY_PCT:
        conds.append("dry_soil")

    if not conds:
        return ["normal"], rf_conf
    conf = max(rf_conf, 0.85) if "burning" in conds else rf_conf
    return conds, conf


def derive_incoming_conditions(base, feat_map, preds):
    incoming = []

    soil_cur = float(base.get("Soil Moisture (%)", 0.0))
    soil_pred = float(preds.get("Soil Moisture (%)", soil_cur))
    soil_diff = float(feat_map.get("Soil Moisture (%)__diff5", 0.0))
    if soil_pred <= SOIL_DRY_PCT or ((soil_pred - soil_cur) <= -INCOMING_SOIL_DROP_PCT and soil_diff < 0):
        incoming.append("incoming_dry_soil")

    rh_cur = float(base.get("RH BME280 (%)", 0.0))
    rh_pred = float(preds.get("RH BME280 (%)", rh_cur))
    rh_diff = float(feat_map.get("RH BME280 (%)__diff5", 0.0))
    if (rh_pred >= RH_HUMID_PCT and (rh_pred - rh_cur) >= 2.0) or (rh_diff >= INCOMING_RH_RISE_PCT):
        incoming.append("incoming_high_humid")

    t_cur = float(base.get("Temp BME280 (C)", 0.0))
    t_pred = float(preds.get("Temp BME280 (C)", t_cur))
    t_diff = float(feat_map.get("Temp BME280 (C)__diff5", 0.0))
    if (t_pred >= TEMP_HOT_C and (t_pred - t_cur) >= 0.5) or (t_diff >= INCOMING_TEMP_RISE_C):
        incoming.append("incoming_heat")

    tvoc_cur = float(base.get("TVOC (ppb)", 0.0))
    tvoc_pred = float(preds.get("TVOC (ppb)", tvoc_cur))
    tvoc_diff = float(feat_map.get("TVOC (ppb)__diff5", 0.0))
    if (tvoc_pred >= TVOC_BURN_PPB * 0.7) or (tvoc_diff >= INCOMING_TVOC_RISE_PPB):
        incoming.append("incoming_high_tvoc")

    pm_cur = float(base.get("PM2.5 (ug/m3)", 0.0))
    pm_pred = float(preds.get("PM2.5 (ug/m3)", pm_cur))
    pm_diff = float(feat_map.get("PM2.5 (ug/m3)__diff5", 0.0))
    if (pm_pred >= PM25_BURN_UGM3 * 0.7) or (pm_diff >= INCOMING_PM25_RISE_UGM3):
        incoming.append("incoming_burning")

    return incoming if incoming else ["normal"]


# ── Phase 1: Parameter Scan (mandatory settle wait + OLED dots) ────────────
def scan_parameters(hist, oled=None, soil_inject_pct=SOIL_INJECT_PCT, settle_ms=MIN_SETTLE_MS):
    i2c = I2C(I2C_ID, sda=Pin(SDA_PIN), scl=Pin(SCL_PIN), freq=100_000)
    uart = UART(UART_ID, baudrate=9600, tx=Pin(PMS_TX), rx=Pin(PMS_RX))
    found = set(i2c.scan())

    if oled is not None:
        oled.attach_bus(i2c)
        oled.tick(force=True)

    scd = SCD41(i2c) if SCD41_ADDR in found else None
    sgp = SGP30(i2c) if SGP30_ADDR in found else None
    bme = BME280(i2c) if BME_ADDR in found else None
    bh = BH1750(i2c) if BH_ADDR in found else None
    ads = ADS1115Soil(i2c) if ADS_ADDR in found else None
    pms = PMS5003(uart)

    scd_val = (None, None, None)
    tvoc_val = None
    deadline = time.ticks_add(time.ticks_ms(), settle_ms)
    while time.ticks_diff(deadline, time.ticks_ms()) > 0:
        if scd and scd.ready():
            d = scd.read()
            if d:
                scd_val = d
        tv = sgp.read_tvoc() if sgp else None
        if tv is not None and tv > 0:
            tvoc_val = tv
        pms.poll()
        if oled is not None:
            oled.tick()
        time.sleep_ms(min(250, max(1, time.ticks_diff(deadline, time.ticks_ms()))))

    b_res = bme.read() if bme else None
    if b_res and sgp and b_res[0] is not None and b_res[1] is not None:
        try:
            sgp.set_humidity(abs_humidity(b_res[0], b_res[1]))
        except OSError:
            pass
    if sgp:
        tv = sgp.read_tvoc()
        if tv is not None and tv > 0:
            tvoc_val = tv

    lux_val = bh.read() if bh else None
    pm1, pm25, pm10 = pms.last
    ads_avg = ads.read_avg(SOIL_SAMPLES) if ads else None
    soil_raw, soil_pct = map_soil(ads_avg, soil_inject_pct)

    temp_c = b_res[0] if (b_res and b_res[0] is not None) else scd_val[1]
    rh = b_res[1] if (b_res and b_res[1] is not None) else scd_val[2]
    press = b_res[2] if b_res else None

    reading = {
        "CO2 SCD41 (ppm)": scd_val[0] if scd_val[0] is not None else fallback_from_hist(hist, "CO2 SCD41 (ppm)"),
        "TVOC (ppb)": tvoc_val if tvoc_val is not None else fallback_from_hist(hist, "TVOC (ppb)"),
        "Temp BME280 (C)": temp_c if temp_c is not None else fallback_from_hist(hist, "Temp BME280 (C)"),
        "RH BME280 (%)": rh if rh is not None else fallback_from_hist(hist, "RH BME280 (%)"),
        "Pressure (hPa)": press if press is not None else fallback_from_hist(hist, "Pressure (hPa)"),
        "Light (lx)": lux_val if lux_val is not None else fallback_from_hist(hist, "Light (lx)"),
        "PM1.0 (ug/m3)": pm1 if pm1 is not None else fallback_from_hist(hist, "PM1.0 (ug/m3)"),
        "PM2.5 (ug/m3)": pm25 if pm25 is not None else fallback_from_hist(hist, "PM2.5 (ug/m3)"),
        "PM10 (ug/m3)": pm10 if pm10 is not None else fallback_from_hist(hist, "PM10 (ug/m3)"),
        "Soil Raw": soil_raw if soil_raw is not None else fallback_from_hist(hist, "Soil Raw"),
        "Soil Moisture (%)": soil_pct if soil_pct is not None else fallback_from_hist(hist, "Soil Moisture (%)"),
    }
    if scd:
        scd.stop()
    if oled is not None:
        oled.detach_bus()
    del scd, sgp, bme, bh, ads, pms, i2c, uart
    gc.collect()
    return reading


# ── Phase 2: ML Analysis ──────────────────────────────────────────────────────
def run_classifier_pass(env_features, feat_map):
    with open(model_path("classifier.json"), "r") as f:
        doc = json.load(f)
    clf = doc["classifier"] if "classifier" in doc else doc
    del doc
    gc.collect()

    x_env = [float(feat_map.get(c, 0.0)) for c in env_features]
    trees = clf["trees"]
    probs = [0.0] * len(clf["classes"])
    for tr in trees:
        p = walk_clf(tr, x_env)
        for j in range(len(probs)):
            probs[j] += p[j]
    probs = [p / len(trees) for p in probs]
    conf = max(probs) if probs else 0.0
    if DEBUG_CLF:
        print("[CLF PROBS]", [round(p, 3) for p in probs])
    del clf, trees, x_env, probs
    gc.collect()
    return conf


def run_regressor_pass(all_features, feat_map):
    x_all = [float(feat_map.get(c, 0.0)) for c in all_features]
    preds = {}
    gc.collect()
    if DEBUG_REG_FREE:
        print("  [REG_FREE]", gc.mem_free())
    with open(model_path("regressors.jsonl"), "r") as f:
        for line in f:
            s = line.strip()
            if not s:
                continue
            del line
            try:
                row = json.loads(s)
            except MemoryError:
                gc.collect()
                row = json.loads(s)
            del s
            target = row["target"]
            trees = row["trees"]
            n_trees = len(trees)
            total = 0.0
            for i in range(n_trees):
                total += walk_reg(trees[i], x_all)
            raw = (total / n_trees) if n_trees else 0.0
            y_min = row["y_min"]
            y_max = row["y_max"]
            preds[target] = y_min if raw < y_min else (y_max if raw > y_max else raw)
            row = None
            trees = None
            gc.collect()
    del x_all
    gc.collect()
    return preds


def run_once(oled=None, soil_inject_pct=SOIL_INJECT_PCT, settle_ms=MIN_SETTLE_MS):
    global HEADER_PRINTED
    gc.collect()
    hist = load_hist()

    # 1) Scan parameters first (mandatory settle wait + heap reset)
    reading = scan_parameters(hist, oled=oled, soil_inject_pct=soil_inject_pct, settle_ms=settle_ms)

    # 2) ML analysis
    with open(model_path("manifest.json"), "r") as f:
        manifest = json.load(f)
    all_features = manifest["all_features"]
    env_features = manifest["env_features"]
    del manifest
    gc.collect()

    feat_map = build_feat_map(reading, hist, all_features, window=5)
    save_hist(hist)
    del hist
    gc.collect()

    rf_conf = run_classifier_pass(env_features, feat_map)
    now_conds, now_conf = classify_conditions(reading, rf_conf)

    gc.collect()
    preds = run_regressor_pass(all_features, feat_map)
    pred_conds = derive_incoming_conditions(reading, feat_map, preds)

    if not HEADER_PRINTED:
        print(HEADER_LINE)
        HEADER_PRINTED = True

    ts = get_timestamp()
    print(format_aligned_row(reading, ts))
    print(
        f"  [NOW] {', '.join(now_conds)} ({now_conf:.2f}) | "
        f"[PRED] {', '.join(pred_conds)} | free={gc.mem_free()} B"
    )
    if PRINT_PREDS:
        for k in sorted(preds.keys()):
            print(f"  {k:<20}: {preds[k]:.2f}")

    out_payload = {
        "timestamp": ts,
        "current_conditions": now_conds,
        "current_conf": now_conf,
        "predicted_conditions": pred_conds,
        "preds": preds,
    }
    try:
        with open(LAST_OUT_FILE, "w") as f:
            json.dump(out_payload, f)
    except Exception:
        pass
    del out_payload
    gc.collect()

    queue_payload = {
        "timestamp": ts,
        "reading": reading,
        "current_conditions": now_conds,
        "current_conf": now_conf,
        "predicted_conditions": pred_conds,
        "preds": preds,
        "free_heap": gc.mem_free(),
    }
    queue_telemetry(queue_payload)
    del queue_payload, reading, feat_map, preds, now_conds, pred_conds
    gc.collect()

    if RESET_AFTER_CYCLE:
        import machine
        time.sleep_ms(200)
        machine.reset()


def run_loop(interval_s=SCAN_INTERVAL_S, soil_inject_pct=SOIL_INJECT_PCT):
    interval_ms = int(interval_s * 1000)
    settle_ms = max(1000, min(MIN_SETTLE_MS, interval_ms - 2500))

    # Keep Wi-Fi off during scan/ML phases so heap stays clean
    _disconnect_wifi()

    disp_bus = I2C(I2C_ID, sda=Pin(SDA_PIN), scl=Pin(SCL_PIN), freq=400_000)
    oled = RunningOled(disp_bus, addr=OLED_ADDR, num_dots=OLED_NUM_DOTS)
    oled.detach_bus()
    gc.collect()

    scan_count = 0
    while True:
        # Scan phase
        t0 = time.ticks_ms()
        run_once(oled=oled, soil_inject_pct=soil_inject_pct, settle_ms=settle_ms)
        scan_count += 1
        elapsed = time.ticks_diff(time.ticks_ms(), t0)
        rem_ms = interval_ms - elapsed

        while rem_ms > 0:
            oled.attach_bus(disp_bus)
            oled.tick()
            oled.detach_bus()
            step_ms = min(rem_ms, OLED_DOT_MS)
            time.sleep_ms(step_ms)
            rem_ms -= step_ms

        # Dedicated upload phase after N scan cycles
        if SCAN_CYCLES_BEFORE_UPLOAD > 0 and (scan_count % SCAN_CYCLES_BEFORE_UPLOAD) == 0:
            flush_upload_queue(oled=oled, disp_bus=disp_bus, window_s=UPLOAD_WINDOW_S)
            scan_count = 0


if __name__ == "__main__":
    run_loop()