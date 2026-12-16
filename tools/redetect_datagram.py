#!/usr/bin/env python3
"""Re-run SonarViewer's own bottom detection on recorded datagrams.

Reads datagram CSVs that contain profile_data, runs the same detector +
tracker the live acquisition uses (backend/bottom_detect.py) ping by ping,
and writes <name>_own.csv next to the input (or into --out) with the
bottom_* / track_state columns filled in. With --use-own, depth_m, valid and
reject_reason are recomputed from our detection (depth_source = own), so
the file can be loaded in the Data panel and gridded/exported as usual.

Usage:
    python tools/redetect_datagram.py LOG.csv [LOG2.csv ...] [--use-own]
        [--min-conf 50] [--method onset|threshold] [--out DIR]
"""
import argparse
import csv
import statistics
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from backend.bottom_detect import (BottomTracker, DetectParams,  # noqa: E402
                                   detect, sample_spacing)

NEW_COLS = ["ctrl_mode", "depth_source", "bottom_mm", "bottom_conf_pct",
            "bottom_accepted", "bottom_peak", "bottom_sat_n", "track_state"]


def _t(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() if s else None


def process(path: Path, out_dir: Path | None, use_own: bool, min_conf: int,
            params: DetectParams) -> dict:
    with open(path, newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        cols = list(reader.fieldnames or [])
        rows = list(reader)
    if "profile_data" not in cols:
        return {"file": path.name, "error": "no profile_data column"}
    if "ping_interval_ms" in cols:                    # same place as live logs
        at = cols.index("ping_interval_ms") + 1
        cols = cols[:at] + [c for c in NEW_COLS if c not in cols] + cols[at:]
    else:
        cols += [c for c in NEW_COLS if c not in cols]

    trk = BottomTracker()
    diffs, n_det, n_valid = [], 0, 0
    for r in rows:
        prof = [int(x) for x in (r.get("profile_data") or "").split()]
        t = _t(r.get("utc_ping"))
        start_m = float(r.get("scan_start_mm") or 0) / 1000.0
        length_m = float(r.get("scan_length_mm") or 0) / 1000.0
        if not prof or t is None or length_m <= 0:
            continue
        det = detect(prof, start_m, length_m, params, gate=trk.gate(t))
        accepted, conf = trk.update(t, det, sample_spacing(length_m, len(prof)))
        if not r.get("ctrl_mode"):
            r["ctrl_mode"] = "default"
        r["bottom_mm"] = int(round(det.range_m * 1000)) if det.range_m is not None else ""
        r["bottom_conf_pct"] = conf
        r["bottom_accepted"] = int(accepted)
        r["bottom_peak"] = det.peak
        r["bottom_sat_n"] = det.sat_n
        r["track_state"] = trk.state
        r["depth_source"] = "own" if use_own else (r.get("depth_source") or "sensor")
        if det.range_m is not None:
            n_det += 1
            if accepted and r.get("distance_mm"):
                diffs.append(float(r["distance_mm"]) / 1000.0 - det.range_m)
        if use_own:
            wl = float(r.get("waterline_sonar_z") or 0.0)
            ok = det.range_m is not None and accepted and conf >= min_conf
            r["depth_m"] = f"{det.range_m + wl:.3f}" if det.range_m is not None else ""
            nav_reason = r.get("reject_reason") if r.get("reject_reason") in ("nav_gap", "no_nav") else ""
            if nav_reason:
                r["valid"], r["reject_reason"] = 0, nav_reason
            else:
                r["valid"] = int(ok)
                r["reject_reason"] = "" if ok else ("no_bottom" if det.range_m is None else "low_confidence")
            n_valid += int(r["valid"])

    out = (out_dir or path.parent) / f"{path.stem}_own.csv"
    with open(out, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    res = {"file": path.name, "out": str(out), "pings": len(rows), "detected": n_det}
    if diffs:
        diffs.sort()
        res["sensor_minus_own_m"] = {
            "median": round(statistics.median(diffs), 3),
            "p10": round(diffs[len(diffs) // 10], 3),
            "p90": round(diffs[9 * len(diffs) // 10], 3)}
    if use_own:
        res["valid"] = n_valid
    return res


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("files", nargs="+", type=Path)
    ap.add_argument("--use-own", action="store_true", help="recompute depth_m/valid from our detection")
    ap.add_argument("--min-conf", type=int, default=50, help="validity threshold for --use-own (%%)")
    ap.add_argument("--method", choices=["onset", "threshold"], default="onset")
    ap.add_argument("--edge-frac", type=float, default=0.5, help="threshold method level")
    ap.add_argument("--out", type=Path, default=None, help="output folder (default: next to input)")
    a = ap.parse_args()
    params = DetectParams(method=a.method, edge_frac=a.edge_frac)
    if a.out:
        a.out.mkdir(parents=True, exist_ok=True)
    for f in a.files:
        print(process(f, a.out, a.use_own, a.min_conf, params))


if __name__ == "__main__":
    main()
