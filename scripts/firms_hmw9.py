#!/usr/bin/env python3
"""Ambil produk FRP-PIXEL Himawari (HMWR) dan buat keluaran repo.

Sumber CAMS/IPMA mendistribusikan file HMWR melalui FTP. Parser ini sengaja
mencari dataset HDF5 berdasarkan nama umum karena versi produk dapat memakai
nama grup yang sedikit berbeda.
"""
from __future__ import annotations

import argparse
import bz2
import csv
import io
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from ftplib import FTP

import h5py

BBOX = (95.0, -11.0, 141.0, 6.5)  # west, south, east, north
TIME_RE = re.compile(r"(20\d{6})[_-]?(\d{4})")
LAT_NAMES = ("latitude", "lat", "fire_latitude", "fire_lat")
LON_NAMES = ("longitude", "lon", "fire_longitude", "fire_lon")
FRP_NAMES = ("frp", "fire_radiative_power", "firepower", "power")
QUALITY_NAMES = ("quality_flag", "quality", "confidence", "fire_quality")


def parse_args():
    p = argparse.ArgumentParser()
    p.add_argument("--output-csv", required=True)
    p.add_argument("--output-json", required=True)
    p.add_argument("--hours", type=float, default=24)
    p.add_argument("--host", default=os.getenv("HMWR_FTP_HOST", "geoland2.meteo.pt"))
    p.add_argument("--base", default=os.getenv("HMWR_FTP_BASE", "/HMWR"))
    p.add_argument("--user", default=os.getenv("HMWR_FTP_USER", "frp_public"))
    p.add_argument("--password", default=os.getenv("HMWR_FTP_PASS", "frp"))
    return p.parse_args()


def parse_time(name: str):
    m = TIME_RE.search(name)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def list_files(ftp: FTP, base: str):
    """Cari file HMWR, membatasi kedalaman agar tidak menyapu seluruh arsip."""
    found = []
    queue = [(base.rstrip("/"), 0)]
    while queue:
        path, depth = queue.pop()
        if depth > 5:
            continue
        try:
            entries = list(ftp.mlsd(path))
        except Exception:
            entries = []
            try:
                for item in ftp.nlst(path):
                    name = item.rstrip("/").split("/")[-1]
                    entries.append((name, {"type": "unknown"}))
            except Exception:
                continue
        for name, facts in entries:
            if name in (".", ".."):
                continue
            full = path + "/" + name
            typ = facts.get("type")
            if typ == "dir":
                queue.append((full, depth + 1))
            elif typ == "file" or re.search(r"\.(?:h5|hdf5)(?:\.bz2)?$", name, re.I):
                t = parse_time(name)
                if t:
                    found.append((t, full))
    return found


def find_dataset(h5, names):
    wanted = {n.lower() for n in names}
    result = None
    def visit(name, obj):
        nonlocal result
        if result is not None or not isinstance(obj, h5py.Dataset):
            return
        leaf = name.rsplit("/", 1)[-1].lower()
        if leaf in wanted or any(leaf.startswith(n) for n in wanted):
            result = obj[()]
    h5.visititems(visit)
    return result


def flatten(value):
    try:
        return value.reshape(-1).tolist()
    except AttributeError:
        return list(value)


def as_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def read_hdf5(raw: bytes, timestamp: datetime):
    if raw[:2] == b"BZ":
        raw = bz2.decompress(raw)
    with h5py.File(io.BytesIO(raw), "r") as h5:
        lat = find_dataset(h5, LAT_NAMES)
        lon = find_dataset(h5, LON_NAMES)
        frp = find_dataset(h5, FRP_NAMES)
        quality = find_dataset(h5, QUALITY_NAMES)
        if lat is None or lon is None:
            raise ValueError("dataset latitude/longitude tidak ditemukan")
        lats, lons = flatten(lat), flatten(lon)
        frps = flatten(frp) if frp is not None else [0.0] * len(lats)
        quals = flatten(quality) if quality is not None else ["FRP_APL_FRP"] * len(lats)
        rows = []
        for i, (la, lo) in enumerate(zip(lats, lons)):
            la, lo = as_float(la), as_float(lo)
            if la is None or lo is None or not (BBOX[1] <= la <= BBOX[3] and BBOX[0] <= lo <= BBOX[2]):
                continue
            power = as_float(frps[i]) if i < len(frps) else 0.0
            if power is None:
                power = 0.0
            q = str(quals[i]) if i < len(quals) else ""
            # FRP_APL_* values other than confirmed fire are not published.
            if "NOBCK" in q or "BCKNOT" in q or "NOTPOT" in q or "CLOUD" in q:
                continue
            rows.append({
                "latitude": round(la, 5), "longitude": round(lo, 5),
                "frp": round(power, 2), "confidence": q or "nominal",
                "acq_date": timestamp.strftime("%Y-%m-%d"),
                "acq_time": timestamp.strftime("%H%M"),
                "daynight": "D" if 6 <= timestamp.hour < 18 else "N",
                "satelit": "Himawari-9", "sumber": "CAMS FRP-PIXEL HMWR",
            })
        return rows


def write_outputs(rows, csv_path, json_path):
    os.makedirs(os.path.dirname(csv_path), exist_ok=True)
    os.makedirs(os.path.dirname(json_path), exist_ok=True)
    rows.sort(key=lambda r: (r["acq_date"], r["acq_time"], r["frp"]), reverse=True)
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        fields = ["latitude", "longitude", "frp", "confidence", "acq_date", "acq_time", "daynight", "satelit", "sumber"]
        w = csv.DictWriter(f, fieldnames=fields); w.writeheader(); w.writerows(rows)
    # Format yang sudah dipahami UI lama: satu titik per sel dan jam deteksi.
    cells = {}
    for r in rows:
        key = (round(r["longitude"], 2), round(r["latitude"], 2))
        t = datetime.strptime(r["acq_date"] + r["acq_time"], "%Y-%m-%d%H%M").replace(tzinfo=timezone.utc)
        c = cells.setdefault(key, {"frp": 0.0, "n": 0, "times": []})
        c["frp"] = max(c["frp"], r["frp"]); c["n"] += 1; c["times"].append(t)
    if cells:
        base = min(t for c in cells.values() for t in c["times"]).replace(minute=0, second=0, microsecond=0)
        data = []
        for (lon, lat), c in cells.items():
            hours = sorted({int((t - base).total_seconds() // 3600) for t in c["times"]})
            data.append([lon, lat, round(c["frp"], 2), c["n"], hours, ["", "", "", ""]])
        obj = {"generated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ"), "base": base.strftime("%Y-%m-%dT%H:%MZ"), "fields": ["lon", "lat", "frp", "n", "hrs"], "data": data}
    else:
        obj = {"generated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ"), "base": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:00Z"), "fields": ["lon", "lat", "frp", "n", "hrs"], "data": []}
    for path in (json_path, os.path.join(os.path.dirname(json_path), "hotspots-wilayah.json")):
        with open(path, "w", encoding="utf-8") as f:
            import json; json.dump(obj, f, separators=(",", ":"))


def main():
    args = parse_args(); cutoff = datetime.now(timezone.utc).timestamp() - args.hours * 3600
    ftp = FTP(args.host, timeout=90); ftp.login(args.user, args.password); ftp.set_pasv(True)
    files = [(t, p) for t, p in list_files(ftp, args.base) if t.timestamp() >= cutoff]
    files.sort()
    if not files:
        raise RuntimeError("tidak ada file HMWR terbaru")
    rows, errors = [], []
    for timestamp, path in files[-144:]:
        try:
            buf = io.BytesIO(); ftp.retrbinary("RETR " + path, buf.write)
            rows.extend(read_hdf5(buf.getvalue(), timestamp))
        except Exception as e:
            errors.append(f"{path}: {e}")
    try: ftp.quit()
    except Exception: pass
    if not rows:
        raise RuntimeError("tidak ada deteksi Indonesia yang dapat diparse; contoh error: " + (errors[0] if errors else "n/a"))
    write_outputs(rows, args.output_csv, args.output_json)
    print(f"HMWR: {len(rows)} deteksi dari {len(files)} file; {len(errors)} file gagal")


if __name__ == "__main__":
    main()
