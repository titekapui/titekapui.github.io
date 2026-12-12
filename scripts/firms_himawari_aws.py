#!/usr/bin/env python3
"""Deteksi anomali panas provisional dari Himawari-9 AHI-L1b AWS.

Sumber AWS menyediakan HSD mentah, bukan FRP-PIXEL. Script ini memilih slot
10-menit terakhir yang memiliki kanal B07 (3.9 um) dan B14 (11.2 um) lengkap,
kemudian memakai beda brightness temperature B07-B14 sebagai indikator panas.
Hasil sengaja diberi label provisional dan tidak disebut FRP-PIXEL.
"""
from __future__ import annotations

import argparse
import bz2
import csv
import io
import json
import os
import re
import tempfile
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
from global_land_mask import globe
from satpy import Scene

BBOX = (95.0, -11.0, 141.0, 6.5)
KEY_RE = re.compile(r"HS_H09_(\d{8})_(\d{4})_B(\d{2})_FLDK_R(\d+)_S(\d+)\.DAT\.bz2$")


def args():
    p = argparse.ArgumentParser()
    p.add_argument("--output-csv", required=True)
    p.add_argument("--output-json", required=True)
    p.add_argument("--hours", type=int, default=6)
    p.add_argument("--threshold", type=float, default=10.0)
    return p.parse_args()


def s3_list(prefix):
    q = urllib.parse.urlencode({"list-type": "2", "prefix": prefix, "max-keys": "1000"})
    url = "https://noaa-himawari9.s3.amazonaws.com/?" + q
    root = __import__("xml.etree.ElementTree", fromlist=["fromstring"]).fromstring(
        urllib.request.urlopen(url, timeout=60).read()
    )
    ns = {"s": "http://s3.amazonaws.com/doc/2006-03-01/"}
    return [x.text for x in root.findall("s:Contents/s:Key", ns) if x.text]


def candidates(hours):
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    groups = {}
    for back in range(hours + 1):
        hour = now - timedelta(hours=back)
        prefix = f"AHI-L1b-FLDK/{hour:%Y/%m/%d/%H}"
        for key in s3_list(prefix):
            m = KEY_RE.search(key.rsplit("/", 1)[-1])
            if not m:
                continue
            stamp = datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M").replace(tzinfo=timezone.utc)
            band, segment = m.group(3), m.group(5)
            groups.setdefault(stamp, {}).setdefault(band, {})[segment] = key
    ready = []
    for stamp, bands in groups.items():
        if "07" not in bands or "14" not in bands:
            continue
        common = sorted(set(bands["07"]) & set(bands["14"]))
        # Full Disk has ten segments. Avoid processing partially uploaded slots.
        if len(common) >= 10:
            ready.append((stamp, {b: {s: bands[b][s] for s in common} for b in ("07", "14")}))
    return sorted(ready, reverse=True)


def download_hsd(keys, directory):
    paths = []
    for band in ("07", "14"):
        for segment, key in sorted(keys[band].items()):
            target = Path(directory) / key.rsplit("/", 1)[-1][:-4]
            if not target.exists():
                url = "https://noaa-himawari9.s3.amazonaws.com/" + urllib.parse.quote(key, safe="/")
                raw = urllib.request.urlopen(url, timeout=120).read()
                target.write_bytes(bz2.decompress(raw))
            paths.append(str(target))
    return paths


def detect(slot, paths, threshold):
    scene = Scene(reader="ahi_hsd", filenames=paths)
    scene.load(["B07", "B14"], calibration="brightness_temperature")
    scene = scene.crop(ll_bbox=BBOX)
    b07 = np.asarray(scene["B07"].values, dtype=np.float32)
    b14 = np.asarray(scene["B14"].values, dtype=np.float32)
    # Remove invalid/cloud-edge values. This is an alert indicator, not FRP.
    delta = b07 - b14
    mask = np.isfinite(b07) & np.isfinite(b14) & (b07 >= 330.0) & (delta >= threshold)
    area = scene["B07"].attrs["area"]
    lons, lats = area.get_lonlats()
    yy, xx = np.where(mask)
    if len(yy):
        land = globe.is_land(lats[yy, xx], lons[yy, xx])
        yy, xx = yy[land], xx[land]
    rows = []
    for y, x in zip(yy, xx):
        # Keep every qualifying pixel; spatial deduplication below handles neighbors.
        rows.append({
            "latitude": round(float(lats[y, x]), 4),
            "longitude": round(float(lons[y, x]), 4),
            "frp": round(float(delta[y, x]), 1),
            "confidence": "provisional",
            "acq_date": slot.strftime("%Y-%m-%d"),
            "acq_time": slot.strftime("%H%M"),
            "daynight": "D" if 6 <= slot.hour < 18 else "N",
            "satelit": "Himawari-9-AWS",
            "sumber": "NOAA AWS AHI B07-B14 thermal anomaly",
        })
    # Satu marker per sel ~1 km, menyimpan anomali tertinggi untuk membatasi
    # duplikasi piksel dan menjaga ukuran keluaran statis tetap wajar.
    best = {}
    for row in rows:
        key = (round(row["longitude"], 2), round(row["latitude"], 2))
        if key not in best or row["frp"] > best[key]["frp"]:
            best[key] = row
    return sorted(best.values(), key=lambda r: r["frp"], reverse=True)[:5000]


def write(rows, csv_path, json_path, slot):
    rows.sort(key=lambda r: r["frp"], reverse=True)
    Path(csv_path).parent.mkdir(parents=True, exist_ok=True)
    fields = ["latitude", "longitude", "frp", "confidence", "acq_date", "acq_time", "daynight", "satelit", "sumber"]
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields); w.writeheader(); w.writerows(rows)
    # Existing UI format: aggregate detections by 0.02-degree cell.
    cells = {}
    for r in rows:
        key = (round(r["longitude"], 2), round(r["latitude"], 2))
        c = cells.setdefault(key, [0.0, 0])
        c[0] = max(c[0], r["frp"]); c[1] += 1
    data = [[lon, lat, round(v[0], 1), v[1], [0], ["", "", "", ""]] for (lon, lat), v in cells.items()]
    obj = {"generated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ"), "base": slot.strftime("%Y-%m-%dT%H:%MZ"), "fields": ["lon", "lat", "frp", "n", "hrs"], "data": data}
    Path(json_path).parent.mkdir(parents=True, exist_ok=True)
    for path in (json_path, str(Path(json_path).with_name("hotspots-wilayah.json"))):
        with open(path, "w", encoding="utf-8") as f: json.dump(obj, f, separators=(",", ":"))


def main():
    a = args()
    ready = candidates(a.hours)
    if not ready:
        raise RuntimeError("tidak ditemukan slot B07+B14 Full Disk lengkap")
    slot, keys = ready[0]
    with tempfile.TemporaryDirectory(prefix="himawari-aws-") as d:
        paths = download_hsd(keys, d)
        rows = detect(slot, paths, a.threshold)
    # Slot terbaru yang berhasil diproses tetap diterbitkan walau tidak ada anomali,
    # agar data lama tidak tertinggal di peta seolah-olah masih merupakan deteksi terbaru.
    write(rows, a.output_csv, a.output_json, slot)
    print(f"AWS Himawari: slot {slot:%Y-%m-%d %H:%MZ}, {len(rows)} anomali panas provisional")


if __name__ == "__main__":
    main()
