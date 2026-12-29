#!/usr/bin/env python3
"""Refresh 12306 route JSON files under data/routes/ with graceful fallback.

Uses Python 3 standard library only so it runs both locally and on GitHub Actions.
If 12306 is unreachable from a runner region, existing valid JSON files are preserved
without breaking the deployed site.
"""

from __future__ import annotations

import argparse
import datetime as dt
import http.cookiejar
import json
import re
import ssl
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = REPO_ROOT / "data"
ROUTES_DIR = DATA_DIR / "routes"
META_PATH = DATA_DIR / "meta.json"

STATION_CODES = {
    "CAN": "IZQ",  # 广州南 (12306 returns same-city Guangzhou stations too)
    "SZX": "IOQ",  # 深圳北
    "CSX": "CWQ",  # 长沙南
    "KWL": "GBZ",  # 桂林北
    "SWA": "CBQ",  # 潮汕
    "XMN": "XKS",  # 厦门北
    "SHA": "AOH",  # 上海虹桥
    "PEK": "VNP",  # 北京南
    "CTU": "ICW",  # 成都东
    "XIY": "EAY",  # 西安北
    "WUH": "WHN",  # 武汉
    "HGH": "HGH",  # 杭州东
}

DEFAULT_ROUTES = {
    "CAN-CSX": {
        "out_dates": ["2026-12-29", "2026-12-30", "2026-12-31", "2027-01-01", "2027-01-02"],
        "in_dates": ["2027-01-01", "2027-01-02", "2027-01-03", "2027-01-04"],
        "max_dur_min": 360,
    },
    "CAN-KWL": {
        "out_dates": ["2026-12-30"],
        "in_dates": ["2027-01-01"],
        "max_dur_min": 360,
    },
    "CAN-SWA": {
        "out_dates": ["2026-12-30"],
        "in_dates": ["2027-01-01"],
        "max_dur_min": 360,
    },
    "CAN-XMN": {
        "out_dates": ["2026-12-30"],
        "in_dates": ["2027-01-01"],
        "max_dur_min": 360,
    },
}

OUT_FLIGHT_SLOTS = [
    {"code": "CZ3380", "dep": "09:30", "arr": "10:55", "dur": "1h25m", "from": "白云T2", "to": "黄花T2", "evening": False, "tag": "上午直飞", "note": "南航直飞，含20kg托运估算"},
    {"code": "CZ3388", "dep": "15:05", "arr": "16:25", "dur": "1h20m", "from": "白云T2", "to": "黄花T2", "evening": False, "tag": "下午直飞", "note": "南航直飞，落地傍晚进城吃晚饭"},
    {"code": "CZ6043", "dep": "21:00", "arr": "22:20", "dur": "1h20m", "from": "白云T2", "to": "黄花T2", "evening": True, "tag": "晚班直飞", "note": "下班直飞，落地可赶地铁6号线末班"},
    {"code": "CZ5592", "dep": "22:50", "arr": "00:10+1", "dur": "1h20m", "from": "白云T2", "to": "黄花T2", "evening": True, "tag": "跨夜红眼", "note": "凌晨落地无地铁，需另算深夜打车约¥80"},
]

IN_FLIGHT_SLOTS = [
    {"code": "CZ3387", "dep": "08:10", "arr": "09:50", "dur": "1h40m", "from": "黄花T2", "to": "白云T2", "tag": "早班直飞", "note": "早起去机场，上午到广州"},
    {"code": "CZ6044", "dep": "09:50", "arr": "11:20", "dur": "1h30m", "from": "黄花T2", "to": "白云T2", "tag": "上午直飞", "note": "上午直飞返穗"},
    {"code": "CZ3379", "dep": "12:20", "arr": "14:00", "dur": "1h40m", "from": "黄花T2", "to": "白云T2", "tag": "午间直飞", "note": "午间返程"},
    {"code": "CZ5591", "dep": "18:00", "arr": "19:40", "dur": "1h40m", "from": "黄花T2", "to": "白云T2", "tag": "傍晚推荐", "note": "白天照常玩，傍晚直飞回广州"},
]

CSX_OUT_PRICES = {
    "2026-12-29": [420, 420, 380, 350],
    "2026-12-30": [480, 480, 410, 350],
    "2026-12-31": [520, 540, 480, 360],
    "2027-01-01": [450, 450, 410, 340],
    "2027-01-02": [1280, 410, 540, 260],
}

CSX_IN_PRICES = {
    "2027-01-01": [350, 380, 400, 420],
    "2027-01-02": [380, 410, 430, 460],
    "2027-01-03": [520, 560, 580, 620],
    "2027-01-04": [350, 350, 350, 410],
}


def now_cn_str() -> str:
    tz = dt.timezone(dt.timedelta(hours=8))
    return dt.datetime.now(tz).strftime("%Y-%m-%d %H:%M")


def dur_to_min(dur_str: str) -> int:
    parts = dur_str.split(":")
    if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
        return int(parts[0]) * 60 + int(parts[1])
    return 999


def dur_label(dur_str: str) -> str:
    m = dur_to_min(dur_str)
    h, mm = divmod(m, 60)
    return f"{h}h{mm:02d}m"


def parse_12306_payload(payload: dict[str, Any], date_str: str, is_out: bool, max_dur_min: int) -> list[dict[str, Any]]:
    data = payload.get("data") or {}
    smap = data.get("map") or {}
    trains, seen = [], set()
    for row in data.get("result") or []:
        p = row.split("|")
        if len(p) < 40:
            continue
        code, dep, arr, dur = p[3], p[8], p[9], p[10]
        um = dur_to_min(dur)
        if not dep or not arr or um > max_dur_min:
            continue
        m = re.search(r"O(\d{5})", p[39]) or re.search(r"F(\d{5})", p[39])
        if not m:
            continue
        price: int | float = round(int(m.group(1)) / 10, 1)
        if price == int(price):
            price = int(price)
        frm = smap.get(p[6], p[6])
        to = smap.get(p[7], p[7])
        seat2 = p[30] or "无"
        uid = f"{date_str.replace('-','')[-4:]}-{code}-{p[6]}-{p[7]}-{dep.replace(':','')}"
        if uid in seen:
            continue
        seen.add(uid)
        dep_h = int(dep.split(":")[0]) if ":" in dep else 0
        avail = seat2 not in ("", "无", "--", "*")
        item: dict[str, Any] = {
            "id": uid, "m": "G", "c": code, "d": dep, "a": arr,
            "u": dur_label(dur), "um": um, "f": frm, "t": to,
            "b": price, "x": 0, "s": seat2, "av": 1 if avail else 0,
        }
        if not avail:
            alts = []
            for lbl, idx in (("1等", 31), ("商务", 32), ("无座", 26)):
                val = p[idx] if len(p) > idx else ""
                if val not in ("", "无", "--", "*"):
                    alts.append(f"{lbl}{val}")
            if alts:
                item["alt"] = "/".join(alts[:2])
        if is_out and dep_h >= 18:
            item["ev"] = 1
        trains.append(item)
    trains.sort(key=lambda x: x["d"])
    return trains


def csx_flights(date_str: str, is_out: bool) -> list[dict[str, Any]]:
    slots = OUT_FLIGHT_SLOTS if is_out else IN_FLIGHT_SLOTS
    prices = (CSX_OUT_PRICES if is_out else CSX_IN_PRICES).get(date_str, [450, 450, 420, 380])
    res = []
    for slot, bp in zip(slots, prices):
        item: dict[str, Any] = {
            "id": f"{date_str.replace('-','')[-4:]}-{slot['code']}",
            "m": "F", "c": slot["code"], "d": slot["dep"], "a": slot["arr"],
            "u": slot["dur"], "um": 85 if is_out else 100,
            "f": slot["from"], "t": slot["to"], "b": bp, "x": 130,
            "s": "查实时", "av": 1, "n": slot["note"], "tg": slot["tag"],
        }
        if is_out and slot.get("evening"):
            item["ev"] = 1
        res.append(item)
    return res


def make_opener() -> urllib.request.OpenerDirector:
    cj = http.cookiejar.CookieJar()
    ctx = ssl.create_default_context()
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(cj),
        urllib.request.HTTPSHandler(context=ctx),
    )
    opener.addheaders = [
        ("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
        ("Accept", "application/json, text/plain, */*"),
        ("Referer", "https://kyfw.12306.cn/otn/leftTicket/init"),
    ]
    return opener


def fetch_12306_live(opener: urllib.request.OpenerDirector, train_date: str, from_st: str, to_st: str, timeout: int = 12) -> dict[str, Any]:
    url = (
        f"https://kyfw.12306.cn/otn/leftTicket/queryG"
        f"?leftTicketDTO.train_date={train_date}"
        f"&leftTicketDTO.from_station={from_st}"
        f"&leftTicketDTO.to_station={to_st}"
        f"&purpose_codes=ADULT"
    )
    with opener.open(url, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    parsed = json.loads(raw)
    if not isinstance(parsed, dict) or "data" not in parsed or not isinstance(parsed["data"], dict):
        raise ValueError("Unexpected 12306 payload format")
    return parsed


def load_existing_json(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description="Refresh modular route JSON files from 12306.")
    parser.add_argument("--routes", default=",".join(DEFAULT_ROUTES.keys()), help="Comma-separated route keys, e.g. CAN-CSX,CAN-KWL")
    parser.add_argument("--from-raw-dir", default="", help="Optional local raw12306 directory to seed from without network")
    parser.add_argument("--out-date", default="", help="Optional extra outbound date YYYY-MM-DD to refresh")
    parser.add_argument("--in-date", default="", help="Optional extra inbound date YYYY-MM-DD to refresh")
    args = parser.parse_args()

    ROUTES_DIR.mkdir(parents=True, exist_ok=True)
    ts = now_cn_str()
    route_keys = [r.strip().upper() for r in args.routes.split(",") if r.strip()]

    opener = None
    live_ready = False
    if not args.from_raw_dir:
        try:
            opener = make_opener()
            with opener.open("https://kyfw.12306.cn/otn/leftTicket/init", timeout=10) as r:
                r.read(2048)
            live_ready = True
            print("[OK] Initialized 12306 session")
        except Exception as exc:
            print(f"[WARN] Could not reach 12306 init ({exc}); will preserve existing route snapshots.")

    meta = load_existing_json(META_PATH) or {"updated_at": ts, "routes": {}}
    meta_routes: dict[str, Any] = meta.get("routes") or {}
    any_updated = False

    for rk in route_keys:
        orig, dest = rk.split("-")
        cfg = DEFAULT_ROUTES.get(rk, {"out_dates": ["2026-12-30"], "in_dates": ["2027-01-01"], "max_dur_min": 340})
        out_dates = list(cfg["out_dates"])
        in_dates = list(cfg["in_dates"])
        if args.out_date and args.out_date not in out_dates:
            out_dates.append(args.out_date)
        if args.in_date and args.in_date not in in_dates:
            in_dates.append(args.in_date)

        route_path = ROUTES_DIR / f"{rk}.json"
        existing = load_existing_json(route_path) or {"route": rk, "updated_at": ts, "out": {}, "in": {}}
        out_map = dict(existing.get("out") or {})
        in_map = dict(existing.get("in") or {})
        refreshed_count = 0
        errors = []

        f_st = STATION_CODES.get(orig)
        t_st = STATION_CODES.get(dest)

        for is_out, dates, target_map in [(True, out_dates, out_map), (False, in_dates, in_map)]:
            for d in dates:
                payload = None
                if args.from_raw_dir:
                    raw_dir = Path(args.from_raw_dir)
                    if rk == "CAN-CSX":
                        fp = raw_dir / f"{'out' if is_out else 'in'}_{d}.json"
                    else:
                        fp = raw_dir / f"{orig}_{dest}_{'out' if is_out else 'in'}.json"
                    if fp.exists():
                        payload = json.loads(fp.read_text(encoding="utf-8"))
                elif live_ready and opener and f_st and t_st:
                    try:
                        payload = fetch_12306_live(opener, d, f_st if is_out else t_st, t_st if is_out else f_st)
                        time.sleep(0.35)
                    except Exception as exc:
                        errors.append(f"{'out' if is_out else 'in'} {d}: {exc}")

                if payload:
                    trains = parse_12306_payload(payload, d, is_out, cfg["max_dur_min"])
                    if trains:
                        flights = csx_flights(d, is_out) if rk == "CAN-CSX" else []
                        target_map[d] = trains + flights
                        refreshed_count += 1

        if refreshed_count > 0:
            out_obj = {
                "route": rk,
                "updated_at": ts,
                "out": out_map,
                "in": in_map,
            }
            route_path.write_bytes(
                (json.dumps(out_obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
            )
            any_updated = True
            total_out = sum(len([x for x in v if x.get("m") == "G"]) for v in out_map.values())
            total_in = sum(len([x for x in v if x.get("m") == "G"]) for v in in_map.values())
            meta_routes[rk] = {
                "updated_at": ts,
                "out_dates": sorted(out_map.keys()),
                "in_dates": sorted(in_map.keys()),
                "train_count": total_out + total_in,
                "file": f"./data/routes/{rk}.json",
                "status": "ok" if not errors else "partial",
            }
            print(f"[OK] {rk}: refreshed {refreshed_count} day-slices, trains={total_out + total_in}, size={route_path.stat().st_size}B")
        else:
            print(f"[KEEP] {rk}: 0 live refreshes ({len(errors)} errors); preserved existing file={route_path.exists()}")
            if rk in meta_routes:
                meta_routes[rk]["last_attempt_at"] = ts
                meta_routes[rk]["last_attempt_status"] = "fallback_preserved"

    if any_updated or not META_PATH.exists():
        meta["updated_at"] = ts if any_updated else meta.get("updated_at", ts)
        meta["last_run_at"] = ts
        meta["last_run_mode"] = "seed" if args.from_raw_dir else ("live_ok" if any_updated else "fallback_preserved")
        meta["routes"] = meta_routes
        META_PATH.write_bytes((json.dumps(meta, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        print(f"[OK] Wrote {META_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
