#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
米家智能插座实时监测台（本地 Web 应用）

- 实时开启/关闭监测，随时启停，秒级刷新功率、电压、电流、累计电量与曲线
- 用米家 App 扫码添加设备，自动获取插座 IP 与 32 位 Token
- 每次停止自动生成一条记录，支持多设备、多条历史记录查看、CSV 导出与汇总
- 仅监听 127.0.0.1，零外部前端依赖，数据全部保存在本地

运行: python plug_monitor.py [--port 8765] [--no-browser] [--import-csv path.csv]
"""

from __future__ import annotations

import argparse
import base64
import bisect
import csv
import hashlib
import io
import json
import os
import random
import secrets
import sys
import threading
import time
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

def _app_root() -> Path:
    # PyInstaller 冻结后 __file__ 指向临时解压目录，数据应放在 exe 同目录
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


ROOT = _app_root()
DATA_DIR = ROOT / "power_logs"
RECORDS_DIR = DATA_DIR / "records"
TRASH_DIR = DATA_DIR / "trash"
DEVICES_PATH = ROOT / "devices.json"

SIID_POWER = 5
PIID = {"raw_energy": 1, "current": 2, "voltage": 3, "power": 6, "surge": 7}
SCALE = {"power": 0.01, "voltage": 1.0, "current": 0.01}

# 开源信息：页面底部展示
APP_VERSION = "1.1.3"
GITHUB_USER = "One3dp"
GITHUB_REPO = "MiPlugMonitor"
AUTHOR_NAME = "一言智造"


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def load_devices() -> list[dict]:
    if DEVICES_PATH.exists():
        try:
            return json.loads(DEVICES_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    # 首次运行：从 plug_config.json 导入
    cfg = ROOT / "plug_config.json"
    devices = []
    if cfg.exists():
        c = json.loads(cfg.read_text(encoding="utf-8"))
        if c.get("ip") and c.get("token"):
            devices.append(
                {
                    "id": "dev_default",
                    "name": "米家智能插座 2 (H3C)",
                    "model": "chuangmi.plug.212a01",
                    "ip": c["ip"],
                    "token": c["token"],
                    "siid": SIID_POWER,
                }
            )
    save_devices(devices)
    return devices


def save_devices(devices: list[dict]) -> None:
    DEVICES_PATH.write_text(json.dumps(devices, ensure_ascii=False, indent=2), encoding="utf-8")


def mask_token(token: str) -> str:
    if not token:
        return ""
    return token[:4] + "****" + token[-4:] if len(token) > 10 else "****"


def public_device(d: dict) -> dict:
    return {
        "id": d["id"],
        "name": d.get("name", ""),
        "model": d.get("model", ""),
        "ip": d.get("ip", ""),
        "token_masked": mask_token(d.get("token", "")),
        "siid": d.get("siid", SIID_POWER),
    }


def stats_of(points: list[dict]) -> dict:
    if not points:
        return {"peak_w": 0, "avg_w": 0, "min_w": 0, "kwh": 0}
    ws = [p["w"] for p in points]
    return {
        "peak_w": round(max(ws), 3),
        "avg_w": round(sum(ws) / len(ws), 3),
        "min_w": round(min(ws), 3),
        "kwh": round(points[-1]["kwh"], 6),
    }


def points_to_csv(points: list[dict]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["timestamp", "power_w", "voltage_v", "current_a", "raw_energy", "cumulative_kwh"])
    for p in points:
        writer.writerow(
            [
                datetime.fromtimestamp(p["t"]).strftime("%Y-%m-%d %H:%M:%S"),
                f"{p['w']:.3f}",
                "" if p.get("v") is None else f"{p['v']:.1f}",
                "" if p.get("a") is None else f"{p['a']:.3f}",
                "" if p.get("raw") is None else f"{p['raw']:.0f}",
                f"{p['kwh']:.6f}",
            ]
        )
    return buf.getvalue()


def save_record(meta: dict, points: list[dict]) -> str:
    RECORDS_DIR.mkdir(parents=True, exist_ok=True)
    rid = "rec_" + datetime.now().strftime("%Y%m%d_%H%M%S")
    rec = {
        "id": rid,
        "device_name": meta.get("device_name", ""),
        "device_model": meta.get("device_model", ""),
        "ip": meta.get("ip", ""),
        "interval": meta.get("interval", 2.0),
        "started_at": datetime.fromtimestamp(points[0]["t"]).strftime("%Y-%m-%d %H:%M:%S"),
        "ended_at": datetime.fromtimestamp(points[-1]["t"]).strftime("%Y-%m-%d %H:%M:%S"),
        "duration": round(points[-1]["t"] - points[0]["t"], 1),
        "count": len(points),
        "stats": stats_of(points),
        "points": points,
    }
    (RECORDS_DIR / f"{rid}.json").write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
    (RECORDS_DIR / f"{rid}.csv").write_text(points_to_csv(points), encoding="utf-8-sig")
    return rid


def list_records() -> list[dict]:
    RECORDS_DIR.mkdir(parents=True, exist_ok=True)
    out = []
    for p in sorted(RECORDS_DIR.glob("rec_*.json"), reverse=True):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            out.append({k: v for k, v in d.items() if k != "points"})
        except Exception:
            pass
    return out


def archive_record(rid: str) -> None:
    """将记录移入回收站而不是直接删除，避免批量 unlink 被系统拦截，且可恢复。"""
    if not rid or not all(c.isalnum() or c in "-_" for c in rid):
        raise ValueError("无效的记录 ID")
    TRASH_DIR.mkdir(parents=True, exist_ok=True)
    stamp = str(int(time.time() * 1000))
    for ext in (".json", ".csv"):
        p = RECORDS_DIR / f"{rid}{ext}"
        if p.exists():
            p.replace(TRASH_DIR / f"{rid}_{stamp}{ext}")


def compare_csv(ids: list[str], align: str) -> str:
    """把多条记录对齐成一张宽表，列名为各记录功率（W），便于 Excel 叠加作图。"""
    recs = []
    for rid in ids[:8]:
        p = RECORDS_DIR / f"{rid}.json"
        if p.exists():
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
                if d.get("points"):
                    recs.append(d)
            except Exception:
                pass
    if len(recs) < 2:
        raise ValueError("至少需要 2 条有效记录")

    min_t = min(r["points"][0]["t"] for r in recs)
    series = []
    for i, r in enumerate(recs):
        base = r["points"][0]["t"] if align == "relative" else min_t
        xs = [round(pt["t"] - base, 2) for pt in r["points"]]
        ws = [pt["w"] for pt in r["points"]]
        series.append((i, r, xs, ws))
    all_x = sorted({x for _, _, xs, _ in series for x in xs})

    buf = io.StringIO()
    w = csv.writer(buf)
    head = ["elapsed_s" if align == "relative" else "timestamp"] + [
        f"#{i+1} {r['device_name']} {r['started_at']} (W)" for i, r, _, _ in series
    ]
    w.writerow(head)
    for x in all_x:
        row = [f"{x:.2f}" if align == "relative" else datetime.fromtimestamp(min_t + x).strftime("%Y-%m-%d %H:%M:%S")]
        for _, _, xs, ws in series:
            j = bisect.bisect_left(xs, x)
            best = None
            if j < len(xs):
                best = (abs(xs[j] - x), ws[j])
            if j > 0:
                cand = (abs(xs[j - 1] - x), ws[j - 1])
                if best is None or cand[0] < best[0]:
                    best = cand
            row.append(f"{best[1]:.3f}" if best and best[0] <= 2.0 else "")
        w.writerow(row)
    return "\ufeff" + buf.getvalue()


def import_legacy_csv(path: Path) -> str | None:
    """把旧版 mi_plug_power_logger 生成的 CSV 导入为一条历史记录。"""
    points = []
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            try:
                dt = datetime.strptime(row["timestamp"], "%Y-%m-%d %H:%M:%S")
                points.append(
                    {
                        "t": dt.timestamp(),
                        "w": float(row["power_w"]),
                        "v": None,
                        "a": None,
                        "raw": float(row["raw"]) if row.get("raw") else None,
                        "kwh": float(row["cumulative_kwh"]),
                    }
                )
            except Exception:
                continue
    if not points:
        return None
    return save_record(
        {
            "device_name": "米家智能插座 2 (历史导入)",
            "device_model": "chuangmi.plug.212a01",
            "ip": "192.168.1.14",
            "interval": 2.0,
        },
        points,
    )


TARGET_MODEL = "chuangmi.plug.212a01"
SERVERS = ["cn", "de", "us", "ru", "tw", "sg", "in", "i2"]
DEVICES_LOCK = threading.RLock()


# ===================== 米家扫码登录（自动获取 IP + Token） =====================
def _mi_json(text: str) -> dict:
    return json.loads(text.replace("&&&START&&&", ""))


def _mi_nonce(millis: int) -> str:
    return base64.b64encode(os.urandom(8) + int(millis / 60000).to_bytes(4, "big")).decode()


def _mi_signed_nonce(nonce: str, ssecurity: str) -> str:
    digest = hashlib.sha256(base64.b64decode(ssecurity) + base64.b64decode(nonce)).digest()
    return base64.b64encode(digest).decode()


def _rc4(password: str, data: bytes) -> bytes:
    from Crypto.Cipher import ARC4

    cipher = ARC4.new(base64.b64decode(password))
    cipher.encrypt(bytes(1024))
    return cipher.encrypt(data)


def _mi_enc_signature(url: str, method: str, signed_n: str, params: dict) -> str:
    parts = [method.upper(), url.split("com")[1].replace("/app/", "/")]
    parts.extend(f"{k}={v}" for k, v in params.items())
    parts.append(signed_n)
    return base64.b64encode(hashlib.sha1("&".join(parts).encode()).digest()).decode()


class MiCloudQR:
    """米家扫码登录 + 云接口读取设备 token（与 mi_setup.py 同一流程）。"""

    def __init__(self):
        import requests

        self.session = requests.Session()
        self.session.trust_env = False  # 小米云直连，绕过本地代理
        self.agent = (
            "".join(random.choice("ABCDE") for _ in range(13))
            + "-"
            + "".join(random.choice("abcdefghijklmnopqrstuvwxyz") for _ in range(18))
            + " APP/com.xiaomi.mihome APPV/10.5.201"
        )
        self.user_id = None
        self.ssecurity = None
        self.service_token = None

    def get_qr(self) -> tuple[str, str, str, int]:
        params = {
            "_qrsize": "480",
            "qs": "%3Fsid%3Dxiaomiio%26_json%3Dtrue",
            "callback": "https://sts.api.io.mi.com/sts",
            "_hasLogo": "false",
            "sid": "xiaomiio",
            "serviceParam": "",
            "_locale": "en_GB",
            "_dc": str(int(time.time() * 1000)),
        }
        r = self.session.get("https://account.xiaomi.com/longPolling/loginUrl", params=params, timeout=15)
        r.raise_for_status()
        data = _mi_json(r.text)
        img = self.session.get(data["qr"], timeout=15)
        img.raise_for_status()
        ctype = (img.headers.get("Content-Type") or "image/jpeg").split(";")[0]
        data_url = f"data:{ctype};base64," + base64.b64encode(img.content).decode()
        return data["loginUrl"], data["lp"], data_url, int(data.get("timeout", 180))

    def wait_scan(self, lp_url: str, timeout_sec: int, cancel: threading.Event | None = None) -> bool:
        start = time.time()
        limit = max(timeout_sec, 180)
        while time.time() - start < limit:
            if cancel is not None and cancel.is_set():
                return False
            try:
                r = self.session.get(lp_url, timeout=8)
                if r.status_code == 200:
                    data = _mi_json(r.text)
                    self.user_id = data["userId"]
                    self.ssecurity = data["ssecurity"]
                    resp = self.session.get(
                        data["location"],
                        headers={"content-type": "application/x-www-form-urlencoded"},
                        timeout=15,
                    )
                    self.service_token = resp.cookies.get("serviceToken")
                    return bool(self.service_token)
            except Exception:
                pass
            time.sleep(0.6)
        return False

    def api(self, country: str, path: str, data: dict):
        url = f"https://{'' if country == 'cn' else country + '.'}api.io.mi.com/app{path}"
        headers = {
            "Accept-Encoding": "identity",
            "User-Agent": self.agent,
            "Content-Type": "application/x-www-form-urlencoded",
            "x-xiaomi-protocal-flag-cli": "PROTOCAL-HTTP2",
            "MIOT-ENCRYPT-ALGORITHM": "ENCRYPT-RC4",
        }
        cookies = {
            "userId": str(self.user_id),
            "yetAnotherServiceToken": str(self.service_token),
            "serviceToken": str(self.service_token),
            "locale": "en_GB",
            "timezone": "GMT+08:00",
            "is_daylight": "0",
            "dst_offset": "0",
            "channel": "MI_APP_STORE",
        }
        params = {"data": json.dumps(data, separators=(",", ":"))}
        nonce = _mi_nonce(round(time.time() * 1000))
        signed_n = _mi_signed_nonce(nonce, self.ssecurity)
        fields = dict(params)
        fields["rc4_hash__"] = _mi_enc_signature(url, "POST", signed_n, fields)
        for k in list(fields):
            fields[k] = base64.b64encode(_rc4(signed_n, fields[k].encode())).decode()
        fields["signature"] = _mi_enc_signature(url, "POST", signed_n, fields)
        fields["ssecurity"] = self.ssecurity
        fields["_nonce"] = nonce
        r = self.session.post(url, headers=headers, cookies=cookies, params=fields, timeout=15)
        if r.status_code != 200:
            return None
        return json.loads(_rc4(signed_n, base64.b64decode(r.text)))

    def list_devices(self, country: str = "cn") -> list[dict]:
        homes = self.api(
            country,
            "/v2/homeroom/gethome",
            {"fg": True, "fetch_share": True, "fetch_share_dev": True, "limit": 300, "app_ver": 7},
        )
        cnt = self.api(country, "/v2/user/get_device_cnt", {"fetch_own": True, "fetch_share": True})
        home_list = []
        if homes and "result" in homes:
            for h in homes["result"].get("homelist", []):
                home_list.append({"home_id": h["id"], "home_owner": self.user_id})
        if cnt and "result" in cnt:
            for h in cnt["result"].get("share", {}).get("share_family", []):
                home_list.append({"home_id": h["home_id"], "home_owner": h["home_owner"]})
        out = []
        for home in home_list:
            resp = self.api(
                country,
                "/v2/home/home_device_list",
                {
                    "home_owner": home["home_owner"],
                    "home_id": home["home_id"],
                    "limit": 200,
                    "get_split_device": True,
                    "support_smart_home": True,
                },
            )
            if resp and "result" in resp:
                out.extend(resp["result"].get("device_info") or [])
        return out


def merge_cloud_devices(devices: list[dict], plugs: list[dict]) -> tuple[int, int, list[str]]:
    added = updated = 0
    names: list[str] = []
    with DEVICES_LOCK:
        for p in plugs:
            cur = next((d for d in devices if d.get("ip") == p["ip"]), None)
            if cur:
                if cur.get("token") != p["token"] or cur.get("name") != p["name"] or cur.get("model") != p["model"]:
                    cur.update({"name": p["name"], "model": p["model"], "token": p["token"], "siid": SIID_POWER})
                    updated += 1
                    names.append(p["name"])
            else:
                devices.append(
                    {
                        "id": "dev_" + secrets.token_hex(4),
                        "name": p["name"],
                        "model": p["model"],
                        "ip": p["ip"],
                        "token": p["token"],
                        "siid": SIID_POWER,
                    }
                )
                added += 1
                names.append(p["name"])
        if added or updated:
            save_devices(devices)
    return added, updated, names


class QRLogin:
    """一次扫码登录会话：生成二维码 → 等待扫码 → 拉取设备 → 写入 devices。"""

    def __init__(self, devices: list[dict]):
        self.devices = devices
        self.lock = threading.Lock()
        self.sid = ""
        self.cancel: threading.Event | None = None
        self.state = "idle"
        self.msg = ""
        self.qr = ""
        self.extra: dict = {}

    def _set(self, sid: str, **kw) -> bool:
        with self.lock:
            if sid != self.sid:
                return False
            for k, v in kw.items():
                if k == "extra":
                    self.extra = v
                else:
                    setattr(self, k, v)
            return True

    def status(self) -> dict:
        with self.lock:
            out = {"state": self.state, "msg": self.msg, "qr": self.qr}
            out.update(self.extra)
            return out

    def start(self) -> None:
        with self.lock:
            if self.cancel is not None:
                self.cancel.set()
            self.sid = secrets.token_hex(4)
            self.cancel = threading.Event()
            self.state, self.msg, self.qr, self.extra = "starting", "正在生成二维码…", "", {}
            sid, cancel = self.sid, self.cancel
        threading.Thread(target=self._run, args=(sid, cancel), daemon=True).start()

    def cancel_current(self) -> None:
        with self.lock:
            if self.cancel is not None:
                self.cancel.set()
            if self.state != "done":
                self.state, self.msg, self.qr = "idle", "", ""
                self.extra = {}

    def _run(self, sid: str, cancel: threading.Event) -> None:
        try:
            cloud = MiCloudQR()
            _, lp_url, data_url, timeout_sec = cloud.get_qr()
        except Exception as e:
            self._set(sid, state="error", msg=f"生成二维码失败：{type(e).__name__}")
            return
        if not self._set(sid, state="waiting", qr=data_url, msg="请用米家 App 扫一扫授权"):
            return
        if not cloud.wait_scan(lp_url, timeout_sec, cancel):
            if cancel.is_set():
                self._set(sid, state="idle", msg="", qr="")
            else:
                self._set(sid, state="timeout", msg="二维码已过期，请重新生成")
            return
        if cancel.is_set() or not self._set(sid, state="fetching", msg="登录成功，正在读取设备…", qr=""):
            return
        found: list[dict] = []
        for server in SERVERS:
            try:
                found = cloud.list_devices(server)
            except Exception:
                found = []
            if found:
                break
        plugs = []
        for d in found:
            model = str(d.get("model") or "")
            token = str(d.get("token") or "")
            ip = str(d.get("localip") or "")
            if len(token) == 32 and ip and ("plug" in model.lower() or model == TARGET_MODEL):
                plugs.append({"name": str(d.get("name") or "米家插座"), "model": model, "ip": ip, "token": token})
        added, updated, names = merge_cloud_devices(self.devices, plugs)
        if added and updated:
            msg = f"已添加 {added} 台、更新 {updated} 台设备"
        elif added:
            msg = f"已添加 {added} 台设备：{'、'.join(names)}"
        elif updated:
            msg = f"已更新 {updated} 台设备的 Token"
        else:
            msg = "登录成功，但未发现可添加的插座（请确认插座已联网）"
        self._set(
            sid,
            state="done",
            msg=msg,
            qr="",
            extra={"added": added, "updated": updated, "names": names},
        )


class Monitor:
    def __init__(self, devices: list[dict]):
        self.devices = devices
        self.lock = threading.RLock()
        self.running = False
        self.device_id = None
        self.interval = 2.0
        self.points: list[dict] = []
        self.current: dict = {}
        self.error = ""
        self.thread: threading.Thread | None = None

    def get_device(self, did: str) -> dict | None:
        with DEVICES_LOCK:
            return next((d for d in self.devices if d["id"] == did), None)

    def start(self, device_id: str, interval: float) -> tuple[bool, str]:
        with self.lock:
            if self.running:
                return False, "已在监测中，请先停止"
            dev = self.get_device(device_id)
            if not dev:
                return False, "未找到设备"
            self.interval = max(0.5, min(interval, 30.0))
            self.device_id = device_id
            self.points = []
            self.current = {}
            self.error = ""
            self.running = True
            self.thread = threading.Thread(target=self._worker, args=(dev,), daemon=True)
            self.thread.start()
            return True, "已开始监测"

    def stop(self) -> tuple[bool, str | None]:
        with self.lock:
            if not self.running:
                return False, "当前未在监测"
            self.running = False
            dev = self.get_device(self.device_id) or {}
            points = list(self.points)
        if self.thread:
            self.thread.join(timeout=5)
        if not points:
            return True, None
        rid = save_record(
            {
                "device_name": dev.get("name", ""),
                "device_model": dev.get("model", ""),
                "ip": dev.get("ip", ""),
                "interval": self.interval,
            },
            points,
        )
        return True, rid

    def _worker(self, dev: dict) -> None:
        from miio import MiotDevice

        try:
            miot = MiotDevice(ip=dev["ip"], token=dev["token"])
        except Exception as e:
            with self.lock:
                self.error = f"连接失败: {e}"
                self.running = False
            return

        siid = int(dev.get("siid", SIID_POWER))
        props = [
            {"did": "power", "siid": siid, "piid": PIID["power"]},
            {"did": "voltage", "siid": siid, "piid": PIID["voltage"]},
            {"did": "current", "siid": siid, "piid": PIID["current"]},
            {"did": "raw_energy", "siid": siid, "piid": PIID["raw_energy"]},
        ]
        kwh = 0.0
        prev_w = None
        prev_t = None
        fails = 0

        while True:
            with self.lock:
                if not self.running:
                    return
                interval = self.interval

            t0 = time.time()
            try:
                resp = miot.send("get_properties", props)
                vals = {}
                for item in resp:
                    vals[item.get("did")] = item.get("value")
                raw_p = float(vals["power"])
                w = raw_p * SCALE["power"]
                v = float(vals["voltage"]) * SCALE["voltage"] if vals.get("voltage") is not None else None
                a = float(vals["current"]) * SCALE["current"] if vals.get("current") is not None else None
                raw_e = vals.get("raw_energy")
                now = time.time()
                if prev_w is not None and prev_t is not None:
                    kwh += (prev_w + w) / 2 * (now - prev_t) / 3600 / 1000
                prev_w, prev_t = w, now
                pt = {"t": now, "w": round(w, 3), "v": v, "a": a, "raw": raw_e, "kwh": round(kwh, 6)}
                with self.lock:
                    self.points.append(pt)
                    self.current = pt
                    self.error = ""
                fails = 0
            except Exception as e:
                fails += 1
                with self.lock:
                    self.error = f"读取异常({fails}): {type(e).__name__}: {str(e)[:120]}"
                if fails >= 10:
                    with self.lock:
                        self.running = False
                    return
            time.sleep(max(interval - (time.time() - t0), 0.05))

    def status(self) -> dict:
        with self.lock:
            pts = list(self.points)
            return {
                "running": self.running,
                "device_id": self.device_id,
                "interval": self.interval,
                "current": dict(self.current),
                "error": self.error,
                "count": len(pts),
                "stats": stats_of(pts),
                "points": pts[-900:],
            }


PAGE_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>米家插座实时监测台</title>
<style>
  /* ============ 主题变量：浅色 / 深色 ============ */
  :root {
    color-scheme: light;
    --bg:#f2f3f5; --panel:#ffffff; --panel-2:#f0f2f4; --inset:#f7f8fa; --hover:#f2f4f6;
    --line:#e6e8ec; --line-2:#eef0f2;
    --text:#111418; --text-2:#5b6370; --text-3:#8b93a1;
    --accent:#2563eb; --accent-fg:#ffffff; --accent-soft:rgba(37,99,235,.09);
    --ok:#16a34a; --ok-soft:rgba(22,163,74,.12);
    --warn:#d97706; --danger:#dc2626; --danger-soft:rgba(220,38,38,.09);
    --shadow:0 1px 2px rgba(16,24,40,.04);
    --tip-bg:rgba(17,20,24,.94); --tip-fg:#ffffff;
    --scroll:#cfd4dc;
    --chart-bg:#fcfcfd; --chart-grid:#eceef1; --chart-text:#7c8494;
    --chart-idle:#9aa3b1; --chart-hover:#9aa3b1;
    --chart-cut-fill:rgba(217,119,6,.14);
    --palette:#2563eb,#dc2626,#16a34a,#d97706,#7c3aed,#0891b2,#db2777,#65a30d;
  }
  html[data-theme="dark"] {
    color-scheme: dark;
    --bg:#0c0e11; --panel:#14171c; --panel-2:#0f1216; --inset:#101317; --hover:#1d2229;
    --line:#242a32; --line-2:#1b2027;
    --text:#e7eaee; --text-2:#98a1af; --text-3:#69717f;
    --accent:#4c8dff; --accent-fg:#ffffff; --accent-soft:rgba(76,141,255,.15);
    --ok:#22c55e; --ok-soft:rgba(34,197,94,.14);
    --warn:#f59e0b; --danger:#ef4444; --danger-soft:rgba(239,68,68,.14);
    --shadow:none;
    --tip-bg:#262c35; --tip-fg:#e7eaee;
    --scroll:#2c333d;
    --chart-bg:#111419; --chart-grid:#20252d; --chart-text:#818b9b;
    --chart-idle:#5d6675; --chart-hover:#6b7584;
    --chart-cut-fill:rgba(245,158,11,.16);
    --palette:#60a5fa,#f87171,#4ade80,#fbbf24,#a78bfa,#22d3ee,#f472b6,#a3e635;
  }

  * { box-sizing:border-box; }
  html, body { height:100%; }
  body { margin:0; background:var(--bg); color:var(--text); font:13px/1.45 -apple-system,"Segoe UI","Microsoft YaHei UI","Microsoft YaHei",system-ui,sans-serif; overflow:hidden; -webkit-font-smoothing:antialiased; transition:background .18s, color .18s; }
  ::-webkit-scrollbar { width:6px; height:6px; }
  ::-webkit-scrollbar-thumb { background:var(--scroll); border-radius:3px; }
  ::-webkit-scrollbar-track { background:transparent; }
  ::selection { background:var(--accent-soft); }

  .app { height:100vh; padding:8px 12px 6px; display:flex; flex-direction:column; gap:8px; position:relative; }
  .card { background:var(--panel); border:1px solid var(--line); border-radius:12px; padding:10px 12px; box-shadow:var(--shadow); transition:background .18s, border-color .18s; }
  .row { display:flex; align-items:center; gap:6px; flex-wrap:wrap; }
  .grow { flex:1; }
  .muted { color:var(--text-2); }
  .hint { font-size:11px; color:var(--text-3); margin-top:5px; }
  .link { color:var(--accent); cursor:pointer; text-decoration:none; }
  .link:hover { text-decoration:underline; }

  /* 按钮 */
  button { font:inherit; font-size:12px; line-height:1.3; color:var(--text); background:var(--panel); border:1px solid var(--line); border-radius:8px; padding:5px 11px; cursor:pointer; display:inline-flex; align-items:center; justify-content:center; gap:5px; transition:background .15s, border-color .15s, color .15s, opacity .15s; white-space:nowrap; }
  button:hover { background:var(--hover); }
  button:active { transform:translateY(.5px); }
  button:focus-visible { outline:2px solid var(--accent); outline-offset:1px; }
  button:disabled { opacity:.4; cursor:not-allowed; }
  button.primary { background:var(--accent); border-color:transparent; color:var(--accent-fg); font-weight:600; }
  button.primary:hover { filter:brightness(1.07); background:var(--accent); }
  button.danger { background:var(--danger); border-color:transparent; color:#fff; font-weight:600; }
  button.danger:hover { filter:brightness(1.06); background:var(--danger); }
  button.danger-ghost { background:transparent; border-color:transparent; color:var(--danger); }
  button.danger-ghost:hover { background:var(--danger-soft); color:var(--danger); }
  button.ghost { background:transparent; border-color:transparent; color:var(--text-2); }
  button.ghost:hover { background:var(--hover); color:var(--text); }
  button.sm { padding:3px 9px; font-size:11.5px; border-radius:7px; }
  button.icon { width:28px; height:28px; padding:0; }
  button.icon svg { width:15px; height:15px; display:block; }

  /* 表单控件 */
  select, input { font:inherit; font-size:12px; color:var(--text); background:var(--panel); border:1px solid var(--line); border-radius:8px; padding:4px 8px; height:28px; transition:border-color .15s, box-shadow .15s; }
  select:hover, input:hover { border-color:var(--text-3); }
  select:focus, input:focus { outline:none; border-color:var(--accent); box-shadow:0 0 0 3px var(--accent-soft); }
  select { appearance:none; -webkit-appearance:none; padding-right:24px; cursor:pointer;
    background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='10' height='6' viewBox='0 0 10 6'%3E%3Cpath d='M1 1l4 4 4-4' stroke='%238b93a1' stroke-width='1.5' fill='none' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E");
    background-repeat:no-repeat; background-position:right 8px center; }
  input[type=number] { width:54px; }
  input[type=checkbox] { width:14px; height:14px; padding:0; height:auto; cursor:pointer; accent-color:var(--accent); }
  input[type=datetime-local] { width:170px; }
  #deviceSel { max-width:260px; }
  #interval { text-align:center; padding:4px 4px; }
  .unit { color:var(--text-3); font-size:11.5px; }

  /* 顶栏 */
  .topbar { display:flex; align-items:center; gap:8px; padding:6px 12px; flex-wrap:wrap; row-gap:6px; flex-shrink:0; }
  .brand { display:flex; align-items:center; gap:8px; min-width:0; }
  .logo { width:26px; height:26px; border-radius:8px; background:var(--text); color:var(--panel); display:grid; place-items:center; flex-shrink:0; }
  .logo svg { width:15px; height:15px; display:block; }
  .brand-txt { display:flex; flex-direction:column; gap:0; min-width:0; }
  h1 { font-size:14px; font-weight:650; margin:0; letter-spacing:.2px; white-space:nowrap; line-height:1.3; }
  .sub { color:var(--text-3); font-size:11px; white-space:nowrap; line-height:1.3; }

  .pill { display:inline-flex; align-items:center; gap:6px; height:26px; padding:0 10px; border-radius:999px; background:var(--panel-2); color:var(--text-2); font-size:11.5px; white-space:nowrap; }
  .pill.on { background:var(--ok-soft); color:var(--ok); font-weight:600; }
  .dot { width:7px; height:7px; border-radius:50%; background:var(--text-3); flex-shrink:0; }
  .dot.on { background:var(--ok); box-shadow:0 0 0 3px var(--ok-soft); }

  #btnTheme .i-sun { display:none; }
  html[data-theme="dark"] #btnTheme .i-moon { display:none; }
  html[data-theme="dark"] #btnTheme .i-sun { display:block; }

  /* 统计条 */
  .stats { display:grid; grid-template-columns:repeat(5,1fr); gap:8px; flex-shrink:0; }
  .stat { background:var(--panel); border:1px solid var(--line); border-radius:10px; padding:6px 12px; box-shadow:var(--shadow); min-width:0; transition:background .18s, border-color .18s; }
  .stat .k { font-size:10.5px; color:var(--text-3); letter-spacing:.3px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  .stat .v { font-size:18px; font-weight:650; margin-top:1px; font-variant-numeric:tabular-nums; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; line-height:1.25; }
  .stat .v.sm { font-size:13.5px; font-weight:600; padding-top:3px; }
  .stat .u { font-size:11px; font-weight:500; color:var(--text-3); margin-left:2px; }
  .stat.big .v { color:var(--accent); }
  .err { color:var(--danger); font-size:11.5px; padding:0 4px; margin-top:-2px; }
  .err:empty { display:none; }

  /* 主体布局：左侧整块曲线，右侧历史记录 + 对比面板 */
  .app-body { flex:1; min-height:0; display:grid; grid-template-columns:minmax(0,1fr) clamp(380px,27vw,500px); gap:8px; align-items:stretch; }
  .main-col { display:flex; flex-direction:column; min-width:0; min-height:0; }
  .side-col { display:flex; flex-direction:column; gap:8px; min-height:0; min-width:0; }
  .side-col > .card { padding:8px 10px 9px; }
  .side-col .row { gap:5px; }
  .side-col button { padding:3px 8px; font-size:11.5px; }
  .side-col select { height:26px; font-size:11.5px; padding:3px 22px 3px 7px; }

  /* 曲线卡：占满左列，画布随可用空间自适应 */
  #chartCard { display:flex; flex-direction:column; flex:1; min-height:0; width:100%; padding:8px 10px 10px; }
  .chart-head { display:flex; align-items:center; gap:8px; flex-wrap:wrap; row-gap:4px; margin-bottom:6px; flex-shrink:0; }
  .wheel-hint { margin-left:auto; font-size:11px; color:var(--text-3); white-space:nowrap; }
  .tabs { display:inline-flex; gap:2px; padding:3px; background:var(--panel-2); border-radius:9px; }
  .tab { border:0; background:transparent; color:var(--text-2); padding:0 12px; height:26px; font-size:12px; font-weight:600; border-radius:7px; }
  .tab:hover { color:var(--text); background:transparent; }
  .tab.active { background:var(--panel); color:var(--text); box-shadow:0 1px 2px rgba(0,0,0,.10); }
  html[data-theme="dark"] .tab.active { box-shadow:0 1px 2px rgba(0,0,0,.45); }

  .bar { display:flex; align-items:center; gap:6px; flex-wrap:wrap; font-size:11.5px; }
  .bar select { height:26px; font-size:11.5px; padding:3px 22px 3px 7px; }
  .bar button { padding:3px 8px; font-size:11.5px; }
  #clipInfo, #cutInfo { font-size:11px; }
  #clipStart, #clipEnd { font-size:11px; height:26px; padding:3px 6px; }
  #cutSource { max-width:240px; }
  #clipBar, #cutBar { margin-left:auto; justify-content:flex-end; }

  canvas.fixed-chart { width:100%; height:100%; display:block; border-radius:8px; }
  #chartLive, #chartCmp, #chartCut { flex:1; min-height:0; display:none; flex-direction:column; overflow:hidden; }
  .cmp-wrap { position:relative; flex:1; min-height:0; width:100%; }
  #cutChart { cursor:crosshair; user-select:none; -webkit-user-select:none; touch-action:none; }
  #chartCut .hint { flex-shrink:0; margin-top:5px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }

  .legend { display:flex; flex-wrap:wrap; gap:5px; margin-top:6px; flex-shrink:0; max-height:56px; overflow:auto; }
  .lg { display:inline-flex; align-items:center; gap:5px; font-size:11px; padding:2px 8px 2px 6px; border:1px solid var(--line); border-radius:999px; cursor:pointer; user-select:none; background:var(--panel); color:var(--text-2); transition:background .15s, color .15s, opacity .15s; }
  .lg:hover { background:var(--hover); color:var(--text); }
  .lg.off { opacity:.38; text-decoration:line-through; }
  .lg .sw { width:11px; height:3px; border-radius:2px; display:inline-block; flex-shrink:0; }

  #cmpTip, #liveTip { position:absolute; pointer-events:none; display:none; background:var(--tip-bg); color:var(--tip-fg); font-size:11px; padding:6px 8px; border-radius:7px; z-index:20; white-space:nowrap; line-height:1.55; box-shadow:0 4px 14px rgba(0,0,0,.22); font-variant-numeric:tabular-nums; }
  #cmpTip b, #liveTip b { font-weight:650; }

  /* 表格 / 滚动区 */
  .sec-title { font-size:12.5px; font-weight:650; margin:0; white-space:nowrap; display:inline-flex; align-items:center; gap:6px; min-width:0; }
  .badge { display:inline-grid; place-items:center; min-width:18px; height:18px; padding:0 5px; border-radius:9px; background:var(--panel-2); color:var(--text-2); font-size:11px; font-weight:600; font-variant-numeric:tabular-nums; }
  table { width:100%; border-collapse:collapse; font-size:11.5px; font-variant-numeric:tabular-nums; }
  th, td { text-align:left; padding:3px 6px; border-bottom:1px solid var(--line-2); white-space:nowrap; vertical-align:middle; }
  th { color:var(--text-3); font-weight:600; background:var(--inset); position:sticky; top:0; z-index:1; border-bottom:1px solid var(--line); padding:4px 6px; }
  td.num, th.num { text-align:right; }
  tbody tr:last-child td { border-bottom:0; }
  .scroll { max-height:clamp(96px,18vh,210px); overflow:auto; border:1px solid var(--line-2); border-radius:8px; background:var(--panel); }

  /* 右侧：历史记录（随右栏高度伸缩） */
  #histCard { display:flex; flex-direction:column; flex:1; min-height:0; padding:8px 10px 9px; }
  .app-body.cmp-on #histCard { flex:0 0 46%; }
  .hist-head { display:flex; align-items:center; gap:6px; margin-bottom:6px; flex-wrap:wrap; flex-shrink:0; }
  .hist-tools { margin-left:auto; display:flex; align-items:center; gap:4px; }
  #histCard .scroll { flex:1; min-height:0; max-height:none; }
  table.hist { table-layout:fixed; }
  #recBody tr[data-id] { cursor:pointer; }
  #recBody tr[data-id]:hover td { background:var(--hover); }
  #recBody tr.sel td { background:var(--accent-soft); }
  #recBody td { color:var(--text-2); }
  #recBody td.t { color:var(--text); font-weight:500; overflow:hidden; text-overflow:ellipsis; }
  #recBody td.t .dev { color:var(--text-3); font-weight:400; }
  @media (max-width:1560px) { #recBody td.t .dev { display:none; } }
  #recBody td.num { color:var(--text); }
  .c-chk { width:26px; padding-right:2px; }
  .c-act { width:46px; text-align:right; padding-left:0; }
  .icon-act { display:inline-grid; place-items:center; width:22px; height:22px; border:0; background:transparent; color:var(--text-3); border-radius:6px; padding:0; opacity:.55; }
  tr:hover .icon-act, .icon-act:focus-visible { opacity:1; }
  .icon-act:hover { background:var(--panel-2); color:var(--text); }
  .icon-act.del:hover { background:var(--danger-soft); color:var(--danger); }
  .icon-act svg { width:13px; height:13px; display:block; }

  /* 右侧：叠加对比面板（仅「叠加对比」标签激活时显示） */
  .side-col .hint { margin-top:5px; }
  #cmpCard { display:none; flex:1; min-height:0; flex-direction:column; }
  .app-body.cmp-on #cmpCard { display:flex; }
  #cmpStatsWrap { flex:1; min-height:0; flex-direction:column; }
  #cmpStatsWrap .scroll { flex:1; max-height:none; min-height:0; margin-top:6px; }
  #cmpStats td, #cmpStats th { padding:3px 4px; }
  #cmpStats td:first-child { overflow:hidden; text-overflow:ellipsis; max-width:120px; }

  /* 详情抽屉 */
  .drawer-mask { position:fixed; inset:0; z-index:60; background:rgba(8,10,14,.36); opacity:0; pointer-events:none; transition:opacity .2s; }
  .drawer-mask.open { opacity:1; pointer-events:auto; }
  .drawer { position:fixed; top:0; right:0; bottom:0; z-index:61; width:clamp(360px,32vw,540px); max-width:calc(100vw - 20px); display:flex; flex-direction:column; padding:12px 12px 12px; background:var(--panel); border-left:1px solid var(--line); box-shadow:-14px 0 36px rgba(0,0,0,.22); transform:translateX(102%); transition:transform .22s ease, background .18s, border-color .18s; }
  .drawer.open { transform:translateX(0); }
  .drawer-head { display:flex; align-items:center; gap:6px; margin-bottom:2px; }
  .drawer-head #detailTitle { overflow:hidden; text-overflow:ellipsis; }
  #detailSub { font-size:11px; color:var(--text-3); margin-bottom:8px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  #detailBody { flex:1; min-height:0; display:flex; flex-direction:column; }
  #detailBody .scroll { flex:1; max-height:none; overflow:auto; }

  /* 扫码浮层 / toast */
  .mask { position:fixed; inset:0; z-index:80; display:none; align-items:center; justify-content:center; background:rgba(8,10,14,.55); backdrop-filter:blur(2px); }
  .mask.open { display:flex; }
  .modal { width:304px; max-width:calc(100vw - 32px); background:var(--panel); border:1px solid var(--line); border-radius:16px; padding:14px 16px 16px; box-shadow:0 20px 50px rgba(0,0,0,.4); display:flex; flex-direction:column; gap:10px; }
  .m-title { font-size:14px; font-weight:650; }
  .qr-box { width:212px; height:212px; margin:0 auto; border:1px solid var(--line); border-radius:10px; display:flex; align-items:center; justify-content:center; background:#fff; }
  .qr-box img { width:200px; height:200px; object-fit:contain; display:none; }
  #qrState { font-size:12px; color:var(--text-2); text-align:center; min-height:17px; }
  #qrState.ok { color:var(--ok); font-weight:600; }
  #qrState.bad { color:var(--danger); }
  #qrRetry { display:none; align-self:center; }
  #toast { position:fixed; left:50%; bottom:22px; z-index:120; max-width:86vw; padding:8px 14px; border-radius:8px; background:var(--tip-bg); color:var(--tip-fg); font-size:12px; opacity:0; transform:translate(-50%,10px); transition:.22s; pointer-events:none; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  #toast.show { opacity:1; transform:translate(-50%,0); }

  /* 页脚 */
  .app-foot { display:flex; align-items:center; gap:6px; padding:0 4px; font-size:11px; color:var(--text-3); flex-shrink:0; }
  .app-foot a { color:var(--text-3); text-decoration:none; transition:color .15s; }
  .app-foot a:hover { color:var(--accent); }

  @media (max-width:1200px) {
    .app-body { grid-template-columns:minmax(0,1fr) 360px; }
  }
</style>
<script>
(function(){
  var t = null;
  try { t = localStorage.getItem('mpm-theme'); } catch(e) {}
  if(!t) t = (window.matchMedia && matchMedia('(prefers-color-scheme: dark)').matches) ? 'dark' : 'light';
  document.documentElement.setAttribute('data-theme', t);
})();
</script>
</head>
<body>
<div class="app">
  <header class="card topbar">
    <div class="brand">
      <span class="logo" aria-hidden="true"><svg viewBox="0 0 24 24" fill="currentColor"><path d="M13.2 2 4.5 13.4h5.9L9 22l8.7-11.6h-5.9L13.2 2z"/></svg></span>
      <div class="brand-txt">
        <h1>米家插座监测台</h1>
        <div class="sub">局域网直连 · 停止时自动保存记录</div>
      </div>
    </div>
    <span class="grow"></span>
    <span class="pill" id="statusPill"><span class="dot" id="dot"></span><span id="statusText">未开始</span></span>
    <select id="deviceSel" title="监测设备"></select>
    <span class="unit" title="采样间隔（秒）">间隔</span>
    <input id="interval" type="number" min="0.5" max="30" step="0.5" value="2" title="采样间隔（秒）">
    <span class="unit">秒</span>
    <button id="btnToggle" class="primary" style="min-width:92px">开始监测</button>
    <button id="btnAdd">＋ 扫码添加设备</button>
    <button id="btnTheme" class="icon" title="切换浅色 / 深色主题" aria-label="切换主题">
      <svg class="i-moon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M20 14.5A8.5 8.5 0 1 1 9.5 4a7 7 0 0 0 10.5 10.5z"/></svg>
      <svg class="i-sun" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg>
    </button>
  </header>

  <div class="stats">
    <div class="stat big"><div class="k">瞬时功率</div><div class="v"><span id="sW">--</span><span class="u">W</span></div></div>
    <div class="stat"><div class="k">电压 / 电流</div><div class="v"><span id="sV">--</span><span class="u">V</span><span class="u" style="margin:0 3px">/</span><span id="sA">--</span><span class="u">A</span></div></div>
    <div class="stat"><div class="k">累计电量（积分）</div><div class="v"><span id="sKwh">--</span><span class="u">kWh</span></div></div>
    <div class="stat"><div class="k">本次峰值 / 均值</div><div class="v sm"><span id="sPeak">--</span><span class="u">/</span> <span id="sAvg">--</span><span class="u">W</span></div></div>
    <div class="stat"><div class="k">采样点数</div><div class="v"><span id="sCount">0</span></div></div>
  </div>
  <div id="err" class="err"></div>

  <div class="app-body">
    <main class="main-col">
      <div class="card" id="chartCard">
        <div class="chart-head">
          <div class="tabs" role="tablist">
            <button class="tab active" data-chart="live">实时监测</button>
            <button class="tab" data-chart="cmp">叠加对比</button>
            <button class="tab" data-chart="cut">截取曲线</button>
          </div>
          <div class="bar" id="clipBar">
            <span class="muted">时间范围</span>
            <select id="clipMode">
              <option value="all">全部</option>
              <option value="last1">最近 1 分钟</option>
              <option value="last5">最近 5 分钟</option>
              <option value="last15">最近 15 分钟</option>
              <option value="last60">最近 1 小时</option>
              <option value="custom">自定义时间段</option>
            </select>
            <span id="clipCustom" style="display:none;align-items:center;gap:5px">
              <input id="clipStart" type="datetime-local" step="1">
              <span class="muted">至</span>
              <input id="clipEnd" type="datetime-local" step="1">
              <button id="btnClipApply" class="primary">应用</button>
            </span>
            <button id="btnClipCancel" class="ghost" style="display:none">取消截取</button>
            <span id="clipInfo" class="muted"></span>
          </div>
          <div class="bar" id="cutBar" style="display:none">
            <span class="muted">数据源</span>
            <select id="cutSource"></select>
            <button id="btnCutAdd" class="primary" disabled>添加为对比片段</button>
            <button id="btnCutClear" class="ghost">清除选区</button>
            <span id="cutInfo" class="muted"></span>
          </div>
          <span class="wheel-hint" title="在曲线上滚动滚轮缩放时间轴；按住右键拖动（或按住右键滚动滚轮）查看前后时段；双击还原">滚轮缩放 · 右键拖动平移 · 双击还原</span>
        </div>
        <div id="chartLive">
          <div class="cmp-wrap">
            <canvas id="liveChart" class="fixed-chart" title="滚轮缩放时间 · 按住右键拖动/滚轮平移 · 双击还原"></canvas>
            <div id="liveTip"></div>
          </div>
        </div>
        <div id="chartCmp" style="display:none">
          <div class="cmp-wrap">
            <canvas id="cmpChart" class="fixed-chart" title="滚轮缩放时间 · 按住右键拖动/滚轮平移 · 双击还原"></canvas>
            <div id="cmpTip"></div>
          </div>
          <div class="legend" id="cmpLegend"></div>
        </div>
        <div id="chartCut" style="display:none">
          <div class="cmp-wrap">
            <canvas id="cutChart" class="fixed-chart" title="滚轮缩放时间 · 按住右键拖动/滚轮平移 · 双击还原"></canvas>
          </div>
          <div class="hint">拖动选择时间段，拖手柄微调、拖中间平移；滚轮缩放、右键拖动平移、双击还原；点「添加为对比片段」加入叠加对比。</div>
        </div>
      </div>
    </main>

    <aside class="side-col">
      <div class="card" id="histCard">
        <div class="hist-head">
          <div class="sec-title">历史记录 <span class="badge" id="recTotal">0</span></div>
          <div class="hist-tools">
            <button id="btnCompare" class="primary sm" disabled>对比 <span id="selCount">0</span></button>
            <button id="btnDelSel" class="danger-ghost sm" disabled>删除 <span id="delCount">0</span></button>
            <button id="btnSummary" class="ghost sm">汇总 CSV</button>
            <button id="btnRefresh" class="ghost icon" title="刷新列表" aria-label="刷新列表">
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M20 11a8 8 0 1 0-2.3 6.3M20 5v6h-6"/></svg>
            </button>
          </div>
        </div>
        <div class="scroll">
          <table class="hist">
            <colgroup><col style="width:26px"><col><col style="width:104px"><col style="width:74px"><col style="width:46px"></colgroup>
            <thead><tr>
              <th class="c-chk"><input type="checkbox" id="chkAll" title="全选 / 取消"></th>
              <th>开始时间</th>
              <th class="num" title="峰值 / 均值">峰值/均值 W</th>
              <th class="num">kWh</th><th class="c-act"></th>
            </tr></thead>
            <tbody id="recBody"></tbody>
          </table>
        </div>
      </div>

      <div class="card" id="cmpCard">
        <div class="row">
          <div class="sec-title grow">叠加对比</div>
          <select id="cmpAlign" title="时间轴">
            <option value="relative">相对起点</option>
            <option value="absolute">绝对时间</option>
          </select>
          <button id="btnCmpCsv" class="ghost">导出 CSV</button>
          <button id="btnCmpClear" class="ghost">清空</button>
        </div>
        <div id="cmpEmpty" class="muted" style="font-size:11.5px;margin-top:6px">在历史记录中勾选 ≥2 条后点「对比」；片段来自「截取曲线」。</div>
        <div id="cmpStatsWrap" style="display:none">
          <div class="scroll">
            <table>
              <thead><tr><th>曲线</th><th class="num">峰值</th><th class="num">均值</th><th class="num">kWh</th><th class="c-act"></th></tr></thead>
              <tbody id="cmpStats"></tbody>
            </table>
          </div>
          <div class="hint">点图例显隐曲线；悬停读同时刻功率。</div>
        </div>
      </div>
    </aside>
  </div>
  <footer class="app-foot">
    <span>MiPlugMonitor v__APP_VERSION__</span><span>·</span><span>MIT License</span><span>·</span><span>© 2026 __AUTHOR__</span>
    <span class="grow"></span>
    <a href="__GH_URL__" target="_blank" rel="noopener">GitHub · @__GH_USER__ ↗</a>
  </footer>
</div>

<div class="mask" id="qrMask">
  <div class="modal">
    <div class="row"><strong class="m-title grow">扫码添加设备</strong><button id="qrClose" class="ghost icon" title="关闭" aria-label="关闭">✕</button></div>
    <div class="qr-box"><img id="qrImg" alt="米家登录二维码"></div>
    <div id="qrState">正在生成二维码…</div>
    <div class="hint" style="margin:0;text-align:left">打开米家 App →「我的」→ 右上角「扫一扫」，确认登录后自动读取插座的 IP 和 32 位 Token 并添加。</div>
    <button id="qrRetry" class="primary">重新生成二维码</button>
  </div>
</div>
<div id="toast"></div>

<div class="drawer-mask" id="drawerMask"></div>
<aside class="drawer" id="detailDrawer" aria-label="记录详情">
  <div class="drawer-head">
    <div class="sec-title grow" id="detailTitle">记录详情</div>
    <a id="detailCsv" class="link" href="#" download style="display:none">导出 CSV</a>
    <button id="drawerClose" class="ghost icon" title="关闭" aria-label="关闭">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M6 6l12 12M18 6L6 18"/></svg>
    </button>
  </div>
  <div id="detailSub"></div>
  <div id="detailBody" style="display:none">
    <div class="scroll">
      <table>
        <thead><tr><th>时间</th><th>功率 W</th><th>电压 V</th><th>电流 A</th><th>累计 kWh</th></tr></thead>
        <tbody id="pointBody"></tbody>
      </table>
    </div>
  </div>
</aside>
<script>
const $ = id => document.getElementById(id);
let TC = null;   /* 当前主题色板，随 data-theme 切换 */
const PAD = {l:62,r:18,t:16,b:30};
const MIN_CW = 480, MIN_CH = 220;
let CW = 960, CH = 420;
let PLOT = {x0:PAD.l, x1:CW-PAD.r, y0:PAD.t, y1:CH-PAD.b, w:CW-PAD.r-PAD.l, h:CH-PAD.b-PAD.t};
const LAST_SEC = {last1:60, last5:300, last15:900, last60:3600};
const LAST_LABEL = {last1:'最近 1 分钟（滑动）', last5:'最近 5 分钟（滑动）', last15:'最近 15 分钟（滑动）', last60:'最近 1 小时（滑动）'};

let devices = [], lastRecs = [], selectedRec = null, lastStatus = null, activeChart = 'live';
let busyToggle = false;
let checkedIds = new Set(), cmpSeries = [], cmpHidden = new Set();
let clip = {mode:'all', start:0, end:0};
let cutCache = {id:'', points:[]}, cutSel = null, cutDrag = null, cutGeom = null;
let cmpHoverX = null, fragSeq = 0;
let liveHoverX = null, liveGeom = null, cmpGeom = null;
/* 时间轴视图：滚轮缩放 / 右键拖动或右键滚轮平移，null 表示显示全部 */
const viewState = {live:null, cmp:null, cut:null};

/* ===================== 主题（浅色 / 深色） ===================== */
function readTheme(){
  const cs = getComputedStyle(document.documentElement);
  const g = n => cs.getPropertyValue(n).trim();
  TC = {
    bg:g('--chart-bg'), grid:g('--chart-grid'), text:g('--chart-text'),
    idle:g('--chart-idle'), hover:g('--chart-hover'), accent:g('--accent'), warn:g('--warn'),
    cutFill:g('--chart-cut-fill'),
    palette:g('--palette').split(',').map(x=>x.trim()).filter(Boolean),
  };
}
function setTheme(name){
  document.documentElement.setAttribute('data-theme', name);
  try{ localStorage.setItem('mpm-theme', name); }catch(e){}
  readTheme();
  liveHoverX = null; if($('liveTip')) $('liveTip').style.display = 'none';
  cmpHoverX = null; if($('cmpTip')) $('cmpTip').style.display = 'none';
  redrawCurrentChart();
  renderCompare(false);
}
readTheme();

function fmtDur(s){ s=Math.round(s||0); return `${Math.floor(s/3600)}h${String(Math.floor(s%3600/60)).padStart(2,'0')}m${String(s%60).padStart(2,'0')}s`; }
function hhmmss(t){ return new Date(t*1000).toLocaleTimeString('zh-CN',{hour12:false}); }
function toLocalInput(ts){
  const d = new Date(ts*1000), p = n=>String(n).padStart(2,'0');
  return `${d.getFullYear()}-${p(d.getMonth()+1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}
function fromLocalInput(v){
  if(!v) return null;
  const t = new Date(v).getTime()/1000;
  return Number.isFinite(t) ? t : null;
}
async function api(path, opts){
  const r = await fetch(path, opts);
  if(!r.ok) throw new Error(await r.text());
  return (r.headers.get('content-type')||'').includes('json') ? await r.json() : await r.text();
}
const post = (p, body) => api(p, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body||{})});

/* ===================== 画布与绘图 ===================== */
function chartBegin(canvas){
  const r = canvas.getBoundingClientRect();
  CW = Math.max(MIN_CW, Math.round(r.width) || 960);
  CH = Math.max(MIN_CH, Math.round(r.height) || 420);
  PLOT = {x0:PAD.l, x1:CW-PAD.r, y0:PAD.t, y1:CH-PAD.b, w:CW-PAD.r-PAD.l, h:CH-PAD.b-PAD.t};
  const dpr = window.devicePixelRatio || 1;
  canvas.width = CW*dpr; canvas.height = CH*dpr;
  const ctx = canvas.getContext('2d');
  ctx.setTransform(dpr,0,0,dpr,0,0);
  ctx.fillStyle = TC.bg; ctx.fillRect(0,0,CW,CH);
  return ctx;
}
function chartGrid(ctx, ymax, ticks){
  ctx.font = '11px -apple-system,"Segoe UI","Microsoft YaHei",sans-serif'; ctx.lineWidth = 1;
  for(let i=0;i<=4;i++){
    const yy = Math.round(PLOT.y1 - (PLOT.h*i/4)) + .5;
    ctx.strokeStyle = TC.grid;
    ctx.beginPath(); ctx.moveTo(PLOT.x0, yy); ctx.lineTo(PLOT.x1, yy); ctx.stroke();
    if(ymax){
      ctx.fillStyle = TC.text; ctx.textAlign = 'right';
      ctx.fillText((ymax*i/4).toFixed(1)+' W', PLOT.x0-8, yy+4);
    }
  }
  (ticks||[]).forEach(t=>{
    ctx.fillStyle = TC.text;
    ctx.textAlign = t.x > PLOT.x1 - 32 ? 'right' : (t.x < PLOT.x0 + 32 ? 'left' : 'center');
    ctx.fillText(t.label, t.x, CH-9);
  });
}
function chartMsg(ctx, msg){
  ctx.fillStyle = TC.text; ctx.font = '12.5px -apple-system,"Segoe UI","Microsoft YaHei",sans-serif'; ctx.textAlign = 'center';
  ctx.fillText(msg, CW/2, CH/2);
}
function plotLine(ctx, points, xFn, yFn, color, fill){
  if(!points.length) return;
  if(fill){
    const grad = ctx.createLinearGradient(0, PLOT.y0, 0, PLOT.y1);
    grad.addColorStop(0, color+'33'); grad.addColorStop(1, color+'05');
    ctx.beginPath(); ctx.moveTo(xFn(points[0].t), PLOT.y1);
    points.forEach(p=>ctx.lineTo(xFn(p.t), yFn(p.w)));
    ctx.lineTo(xFn(points[points.length-1].t), PLOT.y1); ctx.closePath();
    ctx.fillStyle = grad; ctx.fill();
  }
  ctx.beginPath();
  points.forEach((p,i)=> i ? ctx.lineTo(xFn(p.t), yFn(p.w)) : ctx.moveTo(xFn(p.t), yFn(p.w)));
  ctx.strokeStyle = color; ctx.lineWidth = 2; ctx.lineJoin = 'round'; ctx.stroke();
}
function canvasX(canvas, clientX){
  const r = canvas.getBoundingClientRect();
  return (clientX - r.left) * (CW / (r.width || 1));
}

/* ===================== 时间轴视图：滚轮缩放 / 右键平移 ===================== */
function viewOf(key, d0, d1){
  const full = d1 - d0;
  if(!(full > 0)) return [d0, d1];
  const v = viewState[key];
  if(!v) return [d0, d1];
  const a = Math.max(d0, v.a), b = Math.min(d1, v.b);
  if(!(b > a) || (b - a) >= full * 0.999){ viewState[key] = null; return [d0, d1]; }
  return [a, b];
}
function hideTipFor(key){
  if(key === 'live'){ liveHoverX = null; if($('liveTip')) $('liveTip').style.display = 'none'; }
  if(key === 'cmp'){ cmpHoverX = null; if($('cmpTip')) $('cmpTip').style.display = 'none'; }
}
function onWheelZoom(key, e, d0, d1){
  const full = d1 - d0;
  if(!(full > 0)) return;
  e.preventDefault();
  const delta = e.deltaMode === 1 ? e.deltaY * 24 : (e.deltaMode === 2 ? e.deltaY * 400 : e.deltaY);
  if(!delta) return;
  const [v0, v1] = viewOf(key, d0, d1);
  const span = v1 - v0;
  const pan = (e.buttons & 2) || e.ctrlKey || e.shiftKey;   /* 按住右键滚轮 = 平移 */
  if(pan){
    if(span >= full * 0.999) return;
    const dt = delta * 0.0016 * span;
    let a = v0 + dt, b = a + span;
    if(a < d0){ a = d0; b = d0 + span; }
    if(b > d1){ b = d1; a = d1 - span; }
    viewState[key] = {a, b};
  } else {
    const canvas = e.target;
    const px = Math.max(PLOT.x0, Math.min(PLOT.x1, canvasX(canvas, e.clientX)));
    const tM = v0 + (px - PLOT.x0) / (PLOT.w || 1) * span;
    const k = Math.exp((delta > 0 ? 1 : -1) * Math.min(Math.abs(delta), 180) * 0.0018);
    const minSpan = Math.min(full, Math.max(3, full * 0.004));
    const nSpan = Math.max(minSpan, Math.min(full, span * k));
    if(nSpan >= full * 0.999){ viewState[key] = null; }
    else {
      let a = tM - (tM - v0) * (nSpan / span);
      a = Math.max(d0, Math.min(d1 - nSpan, a));
      viewState[key] = {a, b:a + nSpan};
    }
  }
  hideTipFor(key);
  redrawCurrentChart();
}
function drawZoomBadge(ctx, key, full, span){
  if(!viewState[key] || !(span > 0) || span >= full * 0.999) return;
  const z = full / span;
  const txt = `缩放 ${z >= 10 ? z.toFixed(0) : z.toFixed(1)}× · 双击还原`;
  ctx.save();
  ctx.font = '11px -apple-system,"Segoe UI","Microsoft YaHei",sans-serif';
  const w = ctx.measureText(txt).width;
  const x = PLOT.x1 - w - 10, y = PLOT.y0 + 8;
  ctx.globalAlpha = .92; ctx.fillStyle = TC.bg; ctx.fillRect(x - 7, y, w + 14, 20);
  ctx.globalAlpha = 1;
  ctx.strokeStyle = TC.grid; ctx.lineWidth = 1; ctx.strokeRect(x - 6.5, y + .5, w + 13, 19);
  ctx.fillStyle = TC.text; ctx.textAlign = 'left'; ctx.fillText(txt, x, y + 14);
  ctx.restore();
}
function drawDots(ctx, pts, X, Y, color){
  ctx.save(); ctx.fillStyle = color;
  pts.forEach(p=>{ ctx.beginPath(); ctx.arc(X(p.t), Y(p.w), 2.2, 0, Math.PI*2); ctx.fill(); });
  ctx.restore();
}
function enableCanvasView(key, canvas){
  let pan = null;
  const dom = ()=>{ const g = key==='live' ? liveGeom : key==='cmp' ? cmpGeom : cutGeom; return g ? [g.d0, g.d1] : null; };
  canvas.addEventListener('contextmenu', e=>e.preventDefault());
  canvas.addEventListener('wheel', e=>{
    const dm = dom();
    if(dm) onWheelZoom(key, e, dm[0], dm[1]);
  }, {passive:false});
  canvas.addEventListener('dblclick', ()=>{
    if(!viewState[key]) return;
    viewState[key] = null; hideTipFor(key); redrawCurrentChart();
  });
  canvas.addEventListener('mousedown', e=>{
    if(e.button !== 2) return;
    const dm = dom(); if(!dm) return;
    const full = dm[1] - dm[0]; if(!(full > 0)) return;
    const [v0, v1] = viewOf(key, dm[0], dm[1]);
    if(v1 - v0 >= full * 0.999) return;
    e.preventDefault();
    pan = {x:e.clientX, v0, span:v1 - v0, d0:dm[0], d1:dm[1]};
    canvas.style.cursor = 'grabbing';
  });
  window.addEventListener('mousemove', e=>{
    if(!pan) return;
    if((e.buttons & 2) === 0){ pan = null; canvas.style.cursor = ''; return; }
    const rect = canvas.getBoundingClientRect();
    const dx = (e.clientX - pan.x) * (CW / (rect.width || 1));
    const dt = -(dx / PLOT.w) * pan.span;
    let a = pan.v0 + dt, b = a + pan.span;
    if(a < pan.d0){ a = pan.d0; b = pan.d0 + pan.span; }
    if(b > pan.d1){ b = pan.d1; a = pan.d1 - pan.span; }
    viewState[key] = {a, b};
    hideTipFor(key);
    redrawCurrentChart();
  });
  window.addEventListener('mouseup', e=>{
    if(e.button !== 2) return;
    pan = null; canvas.style.cursor = '';
  });
}

/* ===================== 时间范围截取（实时 / 对比） ===================== */
function clipBounds(){
  if(clip.mode === 'all') return null;
  if(clip.mode === 'custom') return [clip.start, clip.end];
  const n = Date.now()/1000;
  return [n - (LAST_SEC[clip.mode]||300), n];
}
function clipPoints(points){
  const b = clipBounds();
  return (!b || !points) ? (points||[]) : points.filter(p=>p.t>=b[0] && p.t<=b[1]);
}
function setClipInfo(){
  const el = $('clipInfo');
  if(clip.mode === 'all'){ el.textContent = ''; return; }
  const n = activeChart === 'live'
    ? clipPoints(lastStatus ? lastStatus.points : []).length
    : cmpSeries.reduce((k,s)=>k+clipPoints(s.points).length, 0);
  const range = clip.mode === 'custom' ? `${hhmmss(clip.start)} ~ ${hhmmss(clip.end)}` : (LAST_LABEL[clip.mode]||'');
  el.textContent = `截取：${range} · 显示 ${n} 点`;
}
function updateClipUI(){
  $('clipCustom').style.display = $('clipMode').value === 'custom' ? 'inline-flex' : 'none';
  $('btnClipCancel').style.display = clip.mode === 'all' ? 'none' : 'inline-block';
}
function defaultClipRange(){
  const pts = activeChart === 'live' ? (lastStatus ? lastStatus.points : []) : cmpSeries.flatMap(s=>s.points);
  if(pts.length) return [pts[0].t, pts[pts.length-1].t];
  const n = Date.now()/1000;
  return [n-300, n];
}
function applyClip(){
  const mode = $('clipMode').value;
  if(mode === 'custom'){
    const s = fromLocalInput($('clipStart').value), e = fromLocalInput($('clipEnd').value);
    if(s==null || e==null){ alert('请选择完整的起止时间'); return; }
    if(e<=s){ alert('结束时间必须晚于开始时间'); return; }
    clip = {mode:'custom', start:s, end:e};
  } else {
    clip = {mode, start:0, end:0};
  }
  updateClipUI();
  viewState.live = null; viewState.cmp = null;
  redrawCurrentChart();
}
function clearClip(){
  clip = {mode:'all', start:0, end:0};
  $('clipMode').value = 'all';
  updateClipUI();
  viewState.live = null; viewState.cmp = null;
  redrawCurrentChart();
}
$('clipMode').onchange = ()=>{
  if($('clipMode').value === 'custom'){
    $('clipCustom').style.display = 'inline-flex';
    const [s,e] = defaultClipRange();
    $('clipStart').value = toLocalInput(s);
    $('clipEnd').value = toLocalInput(e);
    return;
  }
  applyClip();
};
$('btnClipApply').onclick = applyClip;
$('btnClipCancel').onclick = clearClip;

/* ===================== 图表切换 ===================== */
function redrawCurrentChart(){
  if(activeChart === 'live'){
    const pts = lastStatus ? clipPoints(lastStatus.points) : [];
    drawChart($('liveChart'), pts, !!(lastStatus && lastStatus.running));
  } else if(activeChart === 'cmp'){
    drawCompareChart();
  } else {
    drawCutChart(); updateCutInfo();
  }
  setClipInfo();
}
function switchChart(name){
  activeChart = name;
  document.querySelectorAll('.tab[data-chart]').forEach(b=>b.classList.toggle('active', b.dataset.chart===name));
  $('chartLive').style.display = name==='live' ? 'flex' : 'none';
  $('chartCmp').style.display = name==='cmp' ? 'flex' : 'none';
  $('chartCut').style.display = name==='cut' ? 'flex' : 'none';
  $('clipBar').style.display = name==='cut' ? 'none' : 'flex';
  $('cutBar').style.display = name==='cut' ? 'flex' : 'none';
  document.querySelector('.app-body').classList.toggle('cmp-on', name==='cmp');
  if(name === 'cut'){
    refreshCutSources();
    if($('cutSource').value !== cutCache.id){ loadCutSource(); return; }
  }
  redrawCurrentChart();
}
document.querySelectorAll('.tab[data-chart]').forEach(b=>b.onclick=()=>switchChart(b.dataset.chart));
let resizeRaf = null;
window.addEventListener('resize', ()=>{
  if(resizeRaf) cancelAnimationFrame(resizeRaf);
  resizeRaf = requestAnimationFrame(()=>{ resizeRaf = null; redrawCurrentChart(); });
});

/* ===================== 实时监测曲线 ===================== */
function livePoints(){
  return lastStatus ? clipPoints(lastStatus.points) : [];
}
function drawChart(canvas, points, running){
  const ctx = chartBegin(canvas);
  const prev = liveGeom;
  liveGeom = null;
  if(!points || !points.length){
    chartGrid(ctx, 0, []);
    chartMsg(ctx, '暂无数据，点击「开始监测」开始采集');
    if($('liveTip')) $('liveTip').style.display = 'none';
    return;
  }
  const d0 = points[0].t, d1 = points[points.length-1].t;
  /* 正在监测且视图贴在右边缘：随新数据一起前移 */
  if(viewState.live && prev && d1 > prev.d1 && prev.b > prev.a){
    const tol = Math.max(2, (prev.b - prev.a) * 0.003);
    if(viewState.live.b >= prev.d1 - tol){
      const sh = d1 - prev.d1;
      viewState.live.a += sh; viewState.live.b += sh;
    }
  }
  const [v0, v1] = viewOf('live', d0, d1);
  const span = Math.max(v1 - v0, 1e-6);
  const vis = points.filter(p=>p.t >= v0 - 1e-6 && p.t <= v1 + 1e-6);
  let peak = 0; vis.forEach(p=>{ if(p.w > peak) peak = p.w; });
  const ymax = Math.max((peak || 1)*1.15, 1);
  const X = t => PLOT.x0 + (t-v0)/span*PLOT.w;
  const Y = v => PLOT.y1 - (v/ymax)*PLOT.h;
  const ticks = [];
  if(span > 2) for(let i=0;i<=4;i++){ const tt = v0 + span*i/4; ticks.push({x:X(tt), label: span >= 120 ? hhmmss(tt).slice(0,5) : hhmmss(tt)}); }
  chartGrid(ctx, ymax, ticks);
  ctx.save(); ctx.beginPath(); ctx.rect(PLOT.x0, PLOT.y0, PLOT.w, PLOT.h); ctx.clip();
  plotLine(ctx, points, X, Y, running ? TC.accent : TC.idle, true);
  if(viewState.live && vis.length && vis.length <= 80) drawDots(ctx, vis, X, Y, running ? TC.accent : TC.idle);
  ctx.restore();
  liveGeom = {pts:points, d0, d1, a:v0, b:v1, span, ymax, X, Y, vis};
  if(!vis.length) chartMsg(ctx, '此时间段内无数据 · 双击还原');
  drawZoomBadge(ctx, 'live', d1-d0, span);
  if(liveHoverX != null){
    const hx = Math.max(PLOT.x0, Math.min(PLOT.x1, liveHoverX));
    const p = pointAt(points, v0 + (hx - PLOT.x0)/PLOT.w*span, Math.max(span*0.02, 1.5));
    if(p){
      ctx.save();
      ctx.setLineDash([4,3]); ctx.strokeStyle = TC.hover; ctx.lineWidth = 1;
      ctx.beginPath(); ctx.moveTo(X(p.t), PLOT.y0); ctx.lineTo(X(p.t), PLOT.y1); ctx.stroke();
      ctx.setLineDash([]);
      ctx.beginPath(); ctx.arc(X(p.t), Y(p.w), 3.5, 0, Math.PI*2);
      ctx.fillStyle = TC.accent; ctx.fill();
      ctx.strokeStyle = TC.bg; ctx.lineWidth = 1.5; ctx.stroke();
      ctx.restore();
    }
  }
}
$('liveChart').addEventListener('mousemove', e=>{
  if(e.buttons & 2) return;
  const pts = livePoints();
  if(!pts.length || !liveGeom) return;
  const canvas = $('liveChart'), rect = canvas.getBoundingClientRect();
  liveHoverX = canvasX(canvas, e.clientX);
  drawChart(canvas, pts, !!(lastStatus && lastStatus.running));
  const tip = $('liveTip'), g = liveGeom;
  if(!g){ tip.style.display = 'none'; return; }
  const hx = Math.max(PLOT.x0, Math.min(PLOT.x1, liveHoverX));
  const p = pointAt(g.pts, g.a + (hx - PLOT.x0)/PLOT.w*g.span, Math.max(g.span*0.02, 1.5));
  if(!p){ tip.style.display = 'none'; return; }
  const detail = [p.w.toFixed(2)+' W'];
  if(p.v != null) detail.push(p.v.toFixed(0)+' V');
  if(p.a != null) detail.push(p.a.toFixed(2)+' A');
  tip.innerHTML = `<b>${hhmmss(p.t)}</b><br>${detail.join(' · ')}`;
  tip.style.display = 'block';
  const px = g.X(p.t);
  const left = px + 14 + tip.offsetWidth > CW ? px - tip.offsetWidth - 14 : px + 14;
  tip.style.left = Math.max(4, left)+'px';
  tip.style.top = Math.max(4, Math.min(e.clientY - rect.top - 12, CH - tip.offsetHeight - 4))+'px';
});
$('liveChart').addEventListener('mouseleave', ()=>{
  if(liveHoverX == null) return;
  liveHoverX = null;
  $('liveTip').style.display = 'none';
  drawChart($('liveChart'), livePoints(), !!(lastStatus && lastStatus.running));
});

/* ===================== 叠加对比 ===================== */
function curveName(s){ return s.isFrag ? s.name : s.started_at; }
function buildCmpSeries(){
  const pal = TC.palette;
  cmpSeries.forEach((s,i)=>s.color = pal[i%pal.length]);
  const ids = new Set(cmpSeries.map(s=>s.id));
  for(const id of [...cmpHidden]) if(!ids.has(id)) cmpHidden.delete(id);
}
function pointAt(pts, t, tol){
  let best = null, bd = 1e18;
  for(const p of pts){ const d = Math.abs(p.t - t); if(d < bd){ bd = d; best = p; } }
  return best && bd <= tol ? best : null;
}
function drawCompareChart(){
  const ctx = chartBegin($('cmpChart'));
  const mode = $('cmpAlign').value;
  const items = cmpSeries.filter(s=>!cmpHidden.has(s.id))
    .map(s=>({s, pts: clipPoints(s.points)}))
    .filter(o=>o.pts.length);
  if(!items.length){
    let msg = '勾选 2 条及以上记录点「叠加对比」，或在「截取曲线」截取片段';
    if(cmpSeries.length) msg = cmpSeries.every(s=>cmpHidden.has(s.id)) ? '所有曲线已隐藏，点击图例恢复' : '所选时间段内无数据';
    chartGrid(ctx, 0, []); chartMsg(ctx, msg);
    cmpGeom = null; return;
  }
  let d0, d1;
  if(mode === 'relative'){
    d0 = 0; d1 = Math.max(...items.map(o=>o.pts[o.pts.length-1].t - o.pts[0].t), 1);
  } else {
    d0 = Math.min(...items.map(o=>o.pts[0].t));
    d1 = Math.max(...items.map(o=>o.pts[o.pts.length-1].t));
    if(d1 <= d0) d1 = d0 + 1;
  }
  const [v0, v1] = viewOf('cmp', d0, d1);
  const span = Math.max(v1 - v0, 1e-6);
  /* 视图坐标 u：相对起点模式为「距各自起点的秒数」，绝对时间模式为时间戳 */
  const uOf = (o, t) => mode === 'relative' ? t - o.pts[0].t : t;
  items.forEach(o=>{
    o.vis = o.pts.filter(p=>{ const u = uOf(o, p.t); return u >= v0 - 1e-6 && u <= v1 + 1e-6; });
  });
  let maxW = 0;
  items.forEach(o=>o.vis.forEach(p=>{ if(p.w > maxW) maxW = p.w; }));
  const ymax = Math.max((maxW || 1)*1.15, 1);
  const X = (o,t) => PLOT.x0 + (uOf(o,t) - v0) / span * PLOT.w;
  const Y = v => PLOT.y1 - (v/ymax)*PLOT.h;
  cmpGeom = {mode, d0, d1, a:v0, b:v1, span, ymax, items};
  const ticks = [];
  for(let i=0;i<=5;i++){
    const u = v0 + span*i/5;
    ticks.push({x:PLOT.x0+PLOT.w*i/5, label: mode==='relative' ? '+'+fmtDur(u) : (span >= 120 ? hhmmss(u).slice(0,5) : hhmmss(u))});
  }
  chartGrid(ctx, ymax, ticks);
  ctx.save(); ctx.beginPath(); ctx.rect(PLOT.x0, PLOT.y0, PLOT.w, PLOT.h); ctx.clip();
  items.forEach(o=>plotLine(ctx, o.pts, t=>X(o,t), Y, o.s.color, false));
  if(viewState.cmp) items.forEach(o=>{ if(o.vis.length && o.vis.length <= 80) drawDots(ctx, o.vis, t=>X(o,t), Y, o.s.color); });
  ctx.restore();
  if(!items.some(o=>o.vis.length)) chartMsg(ctx, '此时间段内无数据 · 双击还原');
  drawZoomBadge(ctx, 'cmp', d1-d0, span);
  if(cmpHoverX != null){
    const hx = Math.max(PLOT.x0, Math.min(PLOT.x1, cmpHoverX));
    ctx.save(); ctx.setLineDash([4,3]); ctx.strokeStyle = TC.hover; ctx.lineWidth = 1;
    ctx.beginPath(); ctx.moveTo(hx, PLOT.y0); ctx.lineTo(hx, PLOT.y1); ctx.stroke(); ctx.restore();
  }
}
function renderCompareLegend(){
  $('cmpLegend').innerHTML = cmpSeries.map((s,i)=>`<span class="lg ${cmpHidden.has(s.id)?'off':''}" data-id="${s.id}" title="${s.device_name}">
    <span class="sw" style="background:${s.color}"></span>#${i+1} ${curveName(s)}</span>`).join('');
  document.querySelectorAll('#cmpLegend .lg').forEach(el=>{
    el.onclick = ()=>{
      const id = el.dataset.id;
      if(cmpHidden.has(id)) cmpHidden.delete(id); else cmpHidden.add(id);
      renderCompareLegend(); drawCompareChart(); setClipInfo();
    };
  });
}
function renderCompare(show){
  buildCmpSeries();
  const has = cmpSeries.length > 0;
  $('cmpEmpty').style.display = has ? 'none' : 'block';
  $('cmpStatsWrap').style.display = has ? 'flex' : 'none';
  if(has){
    $('cmpStats').innerHTML = cmpSeries.map((s,i)=>`<tr title="${curveName(s)} · ${s.device_name}">
      <td><span style="display:inline-block;width:14px;height:3px;background:${s.color};border-radius:2px"></span> #${i+1} ${curveName(s)}</td>
      <td>${s.stats.peak_w.toFixed(2)}</td><td>${s.stats.avg_w.toFixed(2)}</td>
      <td>${s.stats.kwh.toFixed(5)}</td>
      <td>${s.isFrag ? '<span class="link act-rmfrag" data-id="'+s.id+'">移除</span>' : ''}</td></tr>`).join('');
    document.querySelectorAll('#cmpStats .act-rmfrag').forEach(el=>{
      el.onclick = ()=>{ cmpSeries = cmpSeries.filter(f=>f.id!==el.dataset.id); renderCompare(); };
    });
    renderCompareLegend();
  } else {
    $('cmpLegend').innerHTML = '';
  }
  if(show) switchChart('cmp');
  else { drawCompareChart(); if(activeChart==='cmp') setClipInfo(); }
}
async function runCompare(){
  const ids = [...checkedIds];
  if(ids.length < 2){ alert('请至少勾选 2 条记录再叠加对比'); return; }
  if(ids.length > 8){ alert('最多同时对比 8 条记录'); return; }
  try{
    const recs = await Promise.all(ids.map(id=>api('/api/records/'+id)));
    cmpSeries = [...cmpSeries.filter(s=>s.isFrag), ...recs];
    cmpHoverX = null; $('cmpTip').style.display = 'none';
    viewState.cmp = null;
    renderCompare(true);
  }catch(e){ alert('加载对比数据失败: '+e.message); }
}
$('cmpChart').addEventListener('mousemove', e=>{
  if(e.buttons & 2) return;
  if(!cmpGeom || !cmpSeries.length) return;
  const canvas = $('cmpChart'), rect = canvas.getBoundingClientRect();
  cmpHoverX = canvasX(canvas, e.clientX);
  drawCompareChart();
  const g = cmpGeom; if(!g) return;
  const hx = Math.max(PLOT.x0, Math.min(PLOT.x1, cmpHoverX));
  const offset = g.a + (hx - PLOT.x0) / PLOT.w * g.span;
  const lines = [g.mode==='relative' ? '相对起点 +'+fmtDur(Math.max(offset,0)) : '时刻 '+hhmmss(offset)];
  g.items.forEach(o=>{
    const targetT = g.mode==='relative' ? o.pts[0].t + offset : offset;
    const p = pointAt(o.pts, targetT, Math.max(g.span*0.02, 2));
    lines.push(`<span style="color:${o.s.color}">●</span> #${cmpSeries.indexOf(o.s)+1} ${p ? p.w.toFixed(2)+' W' : '--'}`);
  });
  const tip = $('cmpTip');
  tip.innerHTML = lines.join('<br>');
  tip.style.display = 'block';
  const left = hx + 14 + tip.offsetWidth > rect.width ? hx - tip.offsetWidth - 14 : hx + 14;
  tip.style.left = Math.max(4, left)+'px';
  tip.style.top = Math.max(4, Math.min(e.clientY-rect.top-10, CH-tip.offsetHeight-4))+'px';
});
$('cmpChart').addEventListener('mouseleave', ()=>{
  cmpHoverX = null; $('cmpTip').style.display = 'none'; drawCompareChart();
});
$('cmpAlign').onchange = ()=>{ cmpHoverX = null; $('cmpTip').style.display = 'none'; viewState.cmp = null; drawCompareChart(); };

/* ===================== 截取曲线（拖动选区） ===================== */
function cutPts(){
  return cutCache.id === 'live' ? (lastStatus ? lastStatus.points : []) : cutCache.points;
}
function refreshCutSources(){
  const sel = $('cutSource');
  const prev = sel.value || cutCache.id;
  sel.innerHTML = '<option value="live">实时监测（当前数据）</option>' +
    lastRecs.map(r=>`<option value="${r.id}" title="${r.device_name}">${r.started_at} · ${r.count} 点 · ${fmtDur(r.duration)}</option>`).join('');
  if(prev && [...sel.options].some(o=>o.value===prev)) sel.value = prev;
  else sel.value = lastRecs.length ? lastRecs[0].id : 'live';
}
async function loadCutSource(){
  const id = $('cutSource').value || 'live';
  cutSel = null; cutDrag = null; cutGeom = null; cutCache = {id, points:[]};
  viewState.cut = null;
  if(id !== 'live'){
    try{
      const rec = await api('/api/records/'+id);
      if(($('cutSource').value||'live') === id) cutCache.points = rec.points || [];
    }catch(e){ cutCache.points = []; }
  }
  if(($('cutSource').value||'live') === id){ updateCutInfo(); drawCutChart(); }
}
function cutPtsInRange(){
  const pts = cutPts();
  if(!cutSel || !pts.length) return [];
  const a = Math.min(cutSel.start, cutSel.end), b = Math.max(cutSel.start, cutSel.end);
  return pts.filter(p=>p.t>=a && p.t<=b);
}
function updateCutInfo(){
  const info = $('cutInfo'), btn = $('btnCutAdd');
  if(!cutSel){ info.textContent = ''; btn.disabled = true; return; }
  const sel = cutPtsInRange();
  if(sel.length < 2){
    info.textContent = `选区 ${hhmmss(Math.min(cutSel.start,cutSel.end))} ~ ${hhmmss(Math.max(cutSel.start,cutSel.end))} · 数据点不足（${sel.length} 点）`;
    btn.disabled = true; return;
  }
  const ws = sel.map(p=>p.w);
  const peak = Math.max(...ws), avg = ws.reduce((x,y)=>x+y,0)/ws.length;
  const kwh = Math.max(sel[sel.length-1].kwh - sel[0].kwh, 0);
  info.textContent = `选区 ${hhmmss(sel[0].t)} ~ ${hhmmss(sel[sel.length-1].t)} · 时长 ${fmtDur(sel[sel.length-1].t-sel[0].t)} · ${sel.length} 点 · 峰值 ${peak.toFixed(2)} W · 均值 ${avg.toFixed(2)} W · ${kwh.toFixed(6)} kWh`;
  btn.disabled = false;
}
function cutPixelOf(t){
  const g = cutGeom; if(!g) return 0;
  return PLOT.x0 + (t - g.t0) / g.span * PLOT.w;
}
function cutTimeAtClientX(clientX){
  const g = cutGeom; if(!g) return null;
  const px = Math.max(PLOT.x0, Math.min(PLOT.x1, canvasX($('cutChart'), clientX)));
  return g.t0 + (px - PLOT.x0) / PLOT.w * g.span;
}
function drawCutChart(){
  const ctx = chartBegin($('cutChart'));
  const pts = cutPts();
  if(!pts.length){
    cutGeom = null;
    chartGrid(ctx, 0, []);
    chartMsg(ctx, (!cutCache.id || cutCache.id==='live') ? '暂无实时数据，点击「开始监测」后在此拖动截取' : '该记录暂无数据');
    return;
  }
  const t0 = pts[0].t, t1 = pts[pts.length-1].t;
  const [v0, v1] = viewOf('cut', t0, t1);
  const span = Math.max(v1-v0, 1e-6);
  const vis = pts.filter(p=>p.t >= v0 - 1e-6 && p.t <= v1 + 1e-6);
  let peak = 0; vis.forEach(p=>{ if(p.w > peak) peak = p.w; });
  const ymax = Math.max((peak || 1)*1.15, 1);
  const X = t => PLOT.x0 + (t-v0)/span*PLOT.w;
  const Y = v => PLOT.y1 - (v/ymax)*PLOT.h;
  cutGeom = {d0:t0, d1:t1, t0:v0, t1:v1, span};
  const ticks = [];
  if(span > 2) for(let i=0;i<=5;i++){ const tt = v0+span*i/5; ticks.push({x:X(tt), label: span >= 120 ? hhmmss(tt).slice(0,5) : hhmmss(tt)}); }
  chartGrid(ctx, ymax, ticks);
  ctx.save(); ctx.beginPath(); ctx.rect(PLOT.x0, PLOT.y0, PLOT.w, PLOT.h); ctx.clip();
  plotLine(ctx, pts, X, Y, TC.accent, true);
  if(viewState.cut && vis.length && vis.length <= 80) drawDots(ctx, vis, X, Y, TC.accent);
  ctx.restore();
  if(!vis.length) chartMsg(ctx, '此时间段内无数据 · 双击还原');
  drawZoomBadge(ctx, 'cut', t1-t0, span);
  if(cutSel){
    const s0 = Math.max(v0, Math.min(cutSel.start, cutSel.end));
    const s1 = Math.min(v1, Math.max(cutSel.start, cutSel.end));
    if(s1 >= s0){
      const xs = X(s0), xe = X(s1);
      ctx.save();
      ctx.fillStyle = TC.cutFill;
      ctx.fillRect(xs, PLOT.y0, Math.max(xe-xs, 1), PLOT.h);
      ctx.strokeStyle = TC.warn; ctx.lineWidth = 2;
      ctx.beginPath(); ctx.moveTo(xs, PLOT.y0); ctx.lineTo(xs, PLOT.y1);
      ctx.moveTo(xe, PLOT.y0); ctx.lineTo(xe, PLOT.y1); ctx.stroke();
      const hy = PLOT.y0 + PLOT.h/2;
      ctx.fillStyle = TC.warn;
      ctx.fillRect(xs-3.5, hy-16, 7, 32);
      ctx.fillRect(xe-3.5, hy-16, 7, 32);
      ctx.restore();
    }
  }
}
const cutCanvas = $('cutChart');
cutCanvas.addEventListener('mousedown', e=>{
  if(e.button !== 0) return;
  if(!cutGeom) return;
  const px = canvasX(cutCanvas, e.clientX);
  const t = cutTimeAtClientX(e.clientX);
  if(t==null) return;
  let mode = 'new';
  if(cutSel){
    const a = Math.min(cutSel.start, cutSel.end), b = Math.max(cutSel.start, cutSel.end);
    const xs = cutPixelOf(a), xe = cutPixelOf(b);
    if(Math.abs(px - xs) <= 7) mode = 'l';
    else if(Math.abs(px - xe) <= 7) mode = 'r';
    else if(px > xs && px < xe) mode = 'move';
  }
  const a = cutSel ? Math.min(cutSel.start, cutSel.end) : t;
  const b = cutSel ? Math.max(cutSel.start, cutSel.end) : t;
  cutDrag = {mode, anchor:t, startX:px, a, b};
  if(mode === 'new') cutSel = {start:t, end:t};
  drawCutChart(); updateCutInfo();
  e.preventDefault();
});
cutCanvas.addEventListener('mousemove', e=>{
  if(cutDrag || !cutGeom || (e.buttons & 2)) return;
  const px = canvasX(cutCanvas, e.clientX);
  let cursor = 'crosshair';
  if(cutSel){
    const xs = cutPixelOf(Math.min(cutSel.start, cutSel.end));
    const xe = cutPixelOf(Math.max(cutSel.start, cutSel.end));
    if(Math.abs(px - xs) <= 7 || Math.abs(px - xe) <= 7) cursor = 'ew-resize';
    else if(px > xs && px < xe) cursor = 'grab';
  }
  cutCanvas.style.cursor = cursor;
});
cutCanvas.addEventListener('mouseleave', e=>{ if(!cutDrag && !(e.buttons & 2)) cutCanvas.style.cursor = 'crosshair'; });
document.addEventListener('mousemove', e=>{
  if(!cutDrag || !cutGeom) return;
  const t = cutTimeAtClientX(e.clientX);
  if(t==null) return;
  const g = cutGeom, d = cutDrag;
  if(d.mode === 'new') cutSel = {start:d.anchor, end:t};
  else if(d.mode === 'l') cutSel = {start:t, end:d.b};
  else if(d.mode === 'r') cutSel = {start:d.a, end:t};
  else {
    const dt = t - d.anchor;
    let a = d.a + dt, b = d.b + dt;
    if(a < g.d0){ b += g.d0 - a; a = g.d0; }
    if(b > g.d1){ a -= b - g.d1; b = g.d1; }
    cutSel = {start:Math.max(g.d0, a), end:Math.min(g.d1, b)};
  }
  drawCutChart(); updateCutInfo();
});
document.addEventListener('mouseup', e=>{
  if(!cutDrag) return;
  const wasNew = cutDrag.mode === 'new', startX = cutDrag.startX;
  cutDrag = null;
  if(cutSel){
    const px = canvasX(cutCanvas, e.clientX);
    if(wasNew && Math.abs(px - startX) < 3) cutSel = null;
    else cutSel = {start:Math.min(cutSel.start, cutSel.end), end:Math.max(cutSel.start, cutSel.end)};
  }
  drawCutChart(); updateCutInfo();
});
$('cutSource').onchange = loadCutSource;
$('btnCutClear').onclick = ()=>{ cutSel = null; cutDrag = null; drawCutChart(); updateCutInfo(); };
$('btnCutAdd').onclick = ()=>{
  const sel = cutPtsInRange();
  if(!cutSel || sel.length < 2) return;
  const srcId = $('cutSource').value || 'live';
  const srcRec = srcId === 'live' ? null : lastRecs.find(r=>r.id===srcId);
  const devName = srcRec ? srcRec.device_name : ((devices.find(d=>d.id===(lastStatus&&lastStatus.device_id))||{}).name || '实时');
  const ws = sel.map(p=>p.w);
  cmpSeries.push({
    id:'frag_'+Date.now()+'_'+(++fragSeq), isFrag:true, rec_id:srcId,
    name:`片段 [${hhmmss(sel[0].t)}~${hhmmss(sel[sel.length-1].t)}]`,
    device_name:devName, started_at:hhmmss(sel[0].t), ended_at:hhmmss(sel[sel.length-1].t),
    duration:sel[sel.length-1].t - sel[0].t, count:sel.length,
    stats:{peak_w:Math.max(...ws), avg_w:ws.reduce((x,y)=>x+y,0)/ws.length, min_w:Math.min(...ws),
           kwh:Math.max(sel[sel.length-1].kwh - sel[0].kwh, 0)},
    points:sel,
  });
  renderCompare(true);
};

/* 三个曲线画布：滚轮缩放时间轴，按住右键拖动 / 右键滚轮平移，双击还原 */
enableCanvasView('live', $('liveChart'));
enableCanvasView('cmp', $('cmpChart'));
enableCanvasView('cut', $('cutChart'));

/* ===================== 设备 / 状态轮询 ===================== */
async function loadDevices(){
  devices = await api('/api/devices');
  const sel = $('deviceSel'), old = sel.value;
  sel.innerHTML = devices.map(d=>`<option value="${d.id}" title="${d.ip} · ${d.model}">${d.name}</option>`).join('');
  if(old && devices.some(d=>d.id===old)) sel.value = old;
}
function renderStatus(s){
  lastStatus = s;
  const running = !!s.running;
  $('dot').className = 'dot' + (running ? ' on' : '');
  $('statusPill').className = 'pill' + (running ? ' on' : '');
  $('statusText').textContent = running ? `监测中 · ${s.count} 点` : '未开始';
  $('btnToggle').textContent = running ? '停止并保存' : '开始监测';
  $('btnToggle').className = running ? 'danger' : 'primary';
  $('btnToggle').disabled = busyToggle;
  $('deviceSel').disabled = running;
  const cur = s.current && s.current.w != null ? s.current : null;
  $('sW').textContent = cur ? cur.w.toFixed(2) : '--';
  $('sV').textContent = cur && cur.v != null ? cur.v.toFixed(0) : '--';
  $('sA').textContent = cur && cur.a != null ? cur.a.toFixed(2) : '--';
  $('sKwh').textContent = cur ? cur.kwh.toFixed(5) : '--';
  $('sPeak').textContent = s.count ? s.stats.peak_w.toFixed(1) : '--';
  $('sAvg').textContent = s.count ? s.stats.avg_w.toFixed(1) : '--';
  $('sCount').textContent = s.count;
  $('err').textContent = s.error || '';
  if(activeChart === 'live') redrawCurrentChart();
  else if(activeChart === 'cut' && cutCache.id === 'live' && !cutDrag){ drawCutChart(); updateCutInfo(); }
}
async function poll(){
  try{ renderStatus(await api('/api/status')); }
  catch(e){ $('err').textContent = e.message; }
}

/* ===================== 历史记录 ===================== */
function syncSelUI(){
  const n = checkedIds.size;
  $('selCount').textContent = n;
  $('delCount').textContent = n;
  $('btnDelSel').disabled = n === 0;
  $('btnCompare').disabled = n < 2;
}
function updateCheckUI(recs){
  const valid = new Set(recs.map(r=>r.id));
  for(const id of [...checkedIds]) if(!valid.has(id)) checkedIds.delete(id);
  syncSelUI();
  $('chkAll').checked = recs.length > 0 && checkedIds.size === recs.length;
  $('chkAll').indeterminate = checkedIds.size > 0 && checkedIds.size < recs.length;
}
function openDetailDrawer(){
  $('detailDrawer').classList.add('open');
  $('drawerMask').classList.add('open');
}
function clearDetail(){
  selectedRec = null;
  $('detailDrawer').classList.remove('open');
  $('drawerMask').classList.remove('open');
  $('detailCsv').style.display = 'none';
  $('detailBody').style.display = 'none';
  $('pointBody').innerHTML = '';
  $('detailSub').textContent = '';
  document.querySelectorAll('#recBody tr.sel').forEach(tr=>tr.classList.remove('sel'));
}
async function loadRecords(){
  const recs = await api('/api/records');
  lastRecs = recs;
  $('recTotal').textContent = recs.length;
  const svgCsv = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3v12m0 0l-4.5-4.5M12 15l4.5-4.5M4 20h16"/></svg>';
  const svgDel = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13M10 11v6M14 11v6"/></svg>';
  $('recBody').innerHTML = recs.map(r=>`<tr data-id="${r.id}" class="${selectedRec===r.id?'sel':''}" title="${r.device_name} · ${r.started_at} · 时长 ${fmtDur(r.duration)} · ${r.count} 点 · 峰值 ${r.stats.peak_w.toFixed(2)} W · 均值 ${r.stats.avg_w.toFixed(2)} W · ${r.stats.kwh.toFixed(5)} kWh">
    <td class="c-chk"><input type="checkbox" class="rec-chk" ${checkedIds.has(r.id)?'checked':''}></td>
    <td class="t">${r.started_at.slice(5)} <span class="dev">· ${r.device_name}</span></td>
    <td class="num">${r.stats.peak_w.toFixed(2)} <span class="muted">/</span> ${r.stats.avg_w.toFixed(2)}</td>
    <td class="num">${r.stats.kwh.toFixed(5)}</td>
    <td class="c-act"><button class="icon-act act-csv" title="导出 CSV" aria-label="导出 CSV">${svgCsv}</button><button class="icon-act del act-del" title="删除" aria-label="删除">${svgDel}</button></td></tr>`).join('')
    || '<tr><td colspan="5" class="muted" style="padding:10px 8px">暂无历史记录，点「开始监测」采集后会自动保存</td></tr>';
  updateCheckUI(recs);
  refreshCutSources();
  if(activeChart === 'cut' && $('cutSource').value !== cutCache.id) loadCutSource();
  document.querySelectorAll('#recBody tr[data-id]').forEach(tr=>{
    const id = tr.dataset.id;
    const chk = tr.querySelector('.rec-chk');
    chk.onclick = e=>e.stopPropagation();
    chk.onchange = e=>{
      if(e.target.checked) checkedIds.add(id); else checkedIds.delete(id);
      updateCheckUI(recs);
    };
    tr.onclick = ()=>selectRecord(id);
    tr.querySelector('.act-csv').onclick = e=>{ e.stopPropagation(); location.href = '/api/records/'+id+'/csv'; };
    tr.querySelector('.act-del').onclick = async e=>{
      e.stopPropagation();
      if(!confirm('删除这条记录？')) return;
      await api('/api/records/'+id, {method:'DELETE'});
      checkedIds.delete(id);
      cmpSeries = cmpSeries.filter(s=> s.isFrag ? s.rec_id !== id : s.id !== id);
      if(selectedRec === id) clearDetail();
      await loadRecords();
      renderCompare();
    };
  });
}
async function selectRecord(id, openDrawer=true){
  selectedRec = id;
  const rec = await api('/api/records/'+id);
  $('detailTitle').textContent = `记录详情 · ${rec.started_at.slice(5)}（${rec.count} 点）`;
  $('detailTitle').title = `${rec.device_name} · ${rec.started_at} · ${rec.ip}`;
  $('detailSub').textContent = `${rec.device_name} · ${rec.ip} · 时长 ${fmtDur(rec.duration)} · 峰值 ${rec.stats.peak_w.toFixed(2)} W`;
  $('detailCsv').href = '/api/records/'+id+'/csv';
  $('detailCsv').style.display = 'inline';
  $('detailBody').style.display = 'flex';
  $('pointBody').innerHTML = rec.points.map(p=>`<tr><td>${hhmmss(p.t)}</td><td>${p.w.toFixed(2)}</td>
    <td>${p.v==null?'--':p.v.toFixed(0)}</td><td>${p.a==null?'--':p.a.toFixed(2)}</td><td>${p.kwh.toFixed(6)}</td></tr>`).join('');
  if(openDrawer) openDetailDrawer();
  loadRecords();
}

/* ===================== 事件绑定 ===================== */
$('btnCompare').onclick = runCompare;
$('chkAll').onchange = e=>{
  checkedIds.clear();
  document.querySelectorAll('#recBody tr[data-id]').forEach(tr=>{
    tr.querySelector('.rec-chk').checked = e.target.checked;
    if(e.target.checked) checkedIds.add(tr.dataset.id);
  });
  syncSelUI();
};
$('btnCmpClear').onclick = ()=>{
  checkedIds.clear(); cmpSeries = []; cmpHidden.clear();
  $('chkAll').checked = false; syncSelUI();
  document.querySelectorAll('.rec-chk').forEach(c=>c.checked = false);
  renderCompare();
};
$('btnDelSel').onclick = async()=>{
  const ids = [...checkedIds];
  if(!ids.length) return;
  if(!confirm(`确认删除选中的 ${ids.length} 条记录？删除后不可恢复。`)) return;
  let ok = 0, fail = 0;
  for(const id of ids){
    try{ await api('/api/records/'+id, {method:'DELETE'}); ok++; }catch(e){ fail++; }
  }
  checkedIds.clear();
  cmpSeries = cmpSeries.filter(s=> !ids.includes(s.isFrag ? s.rec_id : s.id));
  if(selectedRec && ids.includes(selectedRec)) clearDetail();
  await loadRecords();
  renderCompare();
  alert(`已删除 ${ok} 条记录${fail?`，失败 ${fail} 条`:''}`);
};
$('btnCmpCsv').onclick = ()=>{
  if(checkedIds.size < 2){ alert('请先勾选至少 2 条记录'); return; }
  location.href = '/api/compare.csv?ids='+encodeURIComponent([...checkedIds].join(','))+'&align='+$('cmpAlign').value;
};
$('btnToggle').onclick = async()=>{
  if(busyToggle) return;
  const running = !!(lastStatus && lastStatus.running);
  busyToggle = true; $('btnToggle').disabled = true;
  try{
    if(running){
      await post('/api/stop');
      await loadRecords();
    } else {
      const r = await post('/api/start', {device_id:$('deviceSel').value, interval:parseFloat($('interval').value)});
      if(!r.ok) alert(r.msg);
    }
  }catch(e){ alert(e.message); }
  busyToggle = false;
  await poll();
};

/* ===================== 扫码添加设备 ===================== */
let qrPoll = null, toastTimer = null;
function toast(msg, ms){
  const el = $('toast');
  el.textContent = msg; el.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(()=>el.classList.remove('show'), ms || 2800);
}
function qrState(text, cls){ const el = $('qrState'); el.textContent = text; el.className = cls || ''; }
function stopQRPoll(){ if(qrPoll){ clearInterval(qrPoll); qrPoll = null; } }
function closeQR(cancel){
  stopQRPoll();
  $('qrMask').classList.remove('open');
  if(cancel) post('/api/qr/cancel').catch(()=>{});
}
async function openQR(){
  stopQRPoll();
  $('qrMask').classList.add('open');
  $('qrImg').style.display = 'none';
  $('qrRetry').style.display = 'none';
  qrState('正在生成二维码…');
  try{ await post('/api/qr/start'); }
  catch(e){ qrState('启动失败：'+e.message, 'bad'); $('qrRetry').style.display = 'inline-block'; return; }
  qrPoll = setInterval(pollQR, 800);
  pollQR();
}
async function pollQR(){
  if(!$('qrMask').classList.contains('open')) return;
  let s;
  try{ s = await api('/api/qr/status'); }catch(e){ return; }
  if(!$('qrMask').classList.contains('open')) return;
  if(s.state === 'waiting'){
    if(s.qr){ $('qrImg').src = s.qr; $('qrImg').style.display = 'block'; }
    qrState(s.msg || '请用米家 App 扫一扫授权');
  } else if(s.state === 'starting' || s.state === 'fetching'){
    $('qrImg').style.display = 'none';
    qrState(s.msg || '处理中…');
  } else if(s.state === 'done'){
    closeQR(false);
    if(s.names && s.names.length){
      await loadDevices();
      const dev = devices.find(d=>d.name === s.names[0]);
      if(dev) $('deviceSel').value = dev.id;
    }
    toast(s.msg || '操作完成');
  } else if(s.state === 'timeout' || s.state === 'error'){
    stopQRPoll();
    $('qrImg').style.display = 'none';
    qrState(s.msg || '二维码已过期', 'bad');
    $('qrRetry').style.display = 'inline-block';
  }
}
$('btnAdd').onclick = openQR;
$('qrRetry').onclick = openQR;
$('qrClose').onclick = ()=>closeQR(true);
$('qrMask').onclick = e=>{ if(e.target === $('qrMask')) closeQR(true); };
document.addEventListener('keydown', e=>{
  if(e.key === 'Escape' && $('qrMask').classList.contains('open')) closeQR(true);
  else if(e.key === 'Escape' && $('detailDrawer').classList.contains('open')) clearDetail();
});
$('drawerClose').onclick = clearDetail;
$('drawerMask').onclick = clearDetail;
$('btnRefresh').onclick = loadRecords;
$('btnSummary').onclick = ()=>{ location.href = '/api/records/summary.csv'; };
$('btnTheme').onclick = ()=>{
  const cur = document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light';
  setTheme(cur === 'dark' ? 'light' : 'dark');
};
if(window.matchMedia){
  const mq = matchMedia('(prefers-color-scheme: dark)');
  const onChange = e=>{ let saved = null; try{ saved = localStorage.getItem('mpm-theme'); }catch(_){} if(!saved) setTheme(e.matches ? 'dark' : 'light'); };
  if(mq.addEventListener) mq.addEventListener('change', onChange);
}

function initCharts(){
  updateClipUI();
  drawChart($('liveChart'), [], false);
  drawCompareChart();
  drawCutChart();
  switchChart('live');
}
(async()=>{ initCharts(); await loadDevices(); await loadRecords(); if(lastRecs.length) await selectRecord(lastRecs[0].id, false); await poll(); setInterval(poll, 1500); })();
</script>
</body>
</html>
"""

PAGE_HTML = (
    PAGE_HTML.replace("__APP_VERSION__", APP_VERSION)
    .replace("__AUTHOR__", AUTHOR_NAME)
    .replace("__GH_USER__", GITHUB_USER)
    .replace("__GH_REPO__", GITHUB_REPO)
    .replace("__GH_URL__", f"https://github.com/{GITHUB_USER}/{GITHUB_REPO}")
)


class Handler(BaseHTTPRequestHandler):
    monitor: Monitor
    devices: list[dict]
    qr_login: QRLogin

    def log_message(self, fmt, *args):
        pass

    def _send(self, code: int, body: bytes | str, ctype: str = "text/plain; charset=utf-8", extra: dict | None = None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200):
        self._send(code, json.dumps(obj, ensure_ascii=False), "application/json; charset=utf-8")

    def _body_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        if length > 1024 * 1024:
            raise ValueError("请求体过大")
        raw = self.rfile.read(length) if length else b"{}"
        return json.loads(raw.decode("utf-8"))

    def do_GET(self):
        u = urlparse(self.path)
        path, qs = u.path, parse_qs(u.query)
        try:
            if path in ("/", "/index.html"):
                return self._send(200, PAGE_HTML, "text/html; charset=utf-8")
            if path == "/api/status":
                return self._json(self.monitor.status())
            if path == "/api/devices":
                with DEVICES_LOCK:
                    return self._json([public_device(d) for d in self.devices])
            if path == "/api/qr/status":
                return self._json(self.qr_login.status())
            if path == "/api/records":
                return self._json(list_records())
            if path == "/api/compare.csv":
                ids = [x for x in qs.get("ids", [""])[0].split(",") if x]
                align = "absolute" if qs.get("align", ["relative"])[0] == "absolute" else "relative"
                return self._send(200, compare_csv(ids, align), "text/csv; charset=utf-8",
                                  {"Content-Disposition": 'attachment; filename="power_compare.csv"'})
            if path == "/api/records/summary.csv":
                rows = list_records()
                buf = io.StringIO()
                w = csv.writer(buf)
                w.writerow(["id", "started_at", "ended_at", "device", "model", "ip", "duration_s", "points", "peak_w", "avg_w", "min_w", "kwh"])
                for r in rows:
                    s = r["stats"]
                    w.writerow([r["id"], r["started_at"], r["ended_at"], r["device_name"], r["device_model"], r["ip"],
                                r["duration"], r["count"], s["peak_w"], s["avg_w"], s["min_w"], s["kwh"]])
                return self._send(200, "\ufeff" + buf.getvalue(), "text/csv; charset=utf-8",
                                  {"Content-Disposition": 'attachment; filename="power_records_summary.csv"'})
            if path.startswith("/api/records/") and path.endswith("/csv"):
                rid = path.split("/")[3]
                p = RECORDS_DIR / f"{rid}.csv"
                if not p.exists():
                    return self._json({"ok": False, "msg": "记录不存在"}, 404)
                return self._send(200, p.read_text(encoding="utf-8-sig"), "text/csv; charset=utf-8",
                                  {"Content-Disposition": f'attachment; filename="{rid}.csv"'})
            if path.startswith("/api/records/"):
                rid = path.split("/")[3]
                p = RECORDS_DIR / f"{rid}.json"
                if not p.exists():
                    return self._json({"ok": False, "msg": "记录不存在"}, 404)
                return self._json(json.loads(p.read_text(encoding="utf-8")))
            return self._json({"ok": False, "msg": "not found"}, 404)
        except Exception as e:
            return self._json({"ok": False, "msg": str(e)}, 500)

    def do_POST(self):
        u = urlparse(self.path)
        try:
            body = self._body_json()
            if u.path == "/api/start":
                ok, msg = self.monitor.start(body.get("device_id"), float(body.get("interval", 2.0)))
                return self._json({"ok": ok, "msg": msg})
            if u.path == "/api/stop":
                ok, rid = self.monitor.stop()
                return self._json({"ok": ok, "record_id": rid})
            if u.path == "/api/qr/start":
                self.qr_login.start()
                return self._json({"ok": True})
            if u.path == "/api/qr/cancel":
                self.qr_login.cancel_current()
                return self._json({"ok": True})
            return self._json({"ok": False, "msg": "not found"}, 404)
        except Exception as e:
            return self._json({"ok": False, "msg": str(e)}, 500)

    def do_DELETE(self):
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        try:
            if u.path == "/api/devices":
                did = qs.get("id", [""])[0]
                with DEVICES_LOCK:
                    self.devices[:] = [d for d in self.devices if d["id"] != did]
                    save_devices(self.devices)
                return self._json({"ok": True})
            if u.path.startswith("/api/records/"):
                rid = u.path.split("/")[3]
                archive_record(rid)
                return self._json({"ok": True})
            return self._json({"ok": False, "msg": "not found"}, 404)
        except Exception as e:
            return self._json({"ok": False, "msg": str(e)}, 500)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="米家插座实时监测台（本地 Web 应用）",
        epilog="示例: python plug_monitor.py --port 8799 --no-browser --import-csv power_logs/xxx.csv",
    )
    parser.add_argument("--port", type=int, default=8765, help="监听端口，默认 8765")
    parser.add_argument("--import-csv", metavar="文件路径", help="导入旧版采集 CSV 作为一条历史记录")
    parser.add_argument("--no-browser", action="store_true", help="启动时不自动打开浏览器")
    args = parser.parse_args()

    RECORDS_DIR.mkdir(parents=True, exist_ok=True)
    Handler.devices = load_devices()
    Handler.monitor = Monitor(Handler.devices)
    Handler.qr_login = QRLogin(Handler.devices)
    if args.import_csv:
        rid = import_legacy_csv(Path(args.import_csv))
        print("已导入历史记录:", rid if rid else "无有效数据")

    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    url = f"http://127.0.0.1:{args.port}/"
    print(f"监测台已启动: {url}", flush=True)
    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        ok, rid = Handler.monitor.stop()
        if rid:
            print("已自动保存记录:", rid)
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
