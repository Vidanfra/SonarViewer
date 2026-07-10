#!/usr/bin/env python3
"""Navigation simulator - broadcasts boat nav JSON like the ControlUSV
JsonBroadcaster (newline JSON over UDP).

Usage:
    python tools/nav_simulator.py                 # send to 127.0.0.1:9000 (local test)
    python tools/nav_simulator.py --broadcast     # send to 255.255.255.255:9000
    python tools/nav_simulator.py --rate 5 --speed 1.5
"""
import argparse
import json
import math
import random
import socket
import time
from datetime import datetime, timezone

START_LAT = 39.4400
START_LON = -0.3300


def iso_now() -> str:
    return (datetime.now(timezone.utc)
            .isoformat(timespec="milliseconds").replace("+00:00", "Z"))


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--port", type=int, default=9000)
    ap.add_argument("--rate", type=float, default=5.0, help="fixes per second")
    ap.add_argument("--speed", type=float, default=1.5, help="boat speed m/s")
    ap.add_argument("--broadcast", action="store_true",
                    help="send to 255.255.255.255 instead of 127.0.0.1")
    args = ap.parse_args()

    target = ("255.255.255.255" if args.broadcast else "127.0.0.1", args.port)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    if args.broadcast:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)

    lat, lon = START_LAT, START_LON
    heading = 45.0
    t0 = time.time()
    n = 0
    print(f"nav_simulator -> udp://{target[0]}:{target[1]} @ {args.rate} Hz "
          f"(boat {args.speed} m/s). Ctrl+C to stop.")

    try:
        while True:
            t = time.time() - t0
            # slowly weaving course: lawnmower-ish sweeps
            heading = (45.0 + 60.0 * math.sin(t / 40.0)
                       + 8.0 * math.sin(t / 7.0)) % 360.0
            d = args.speed / args.rate     # meters this step
            lat += d * math.cos(math.radians(heading)) / 110_540.0
            lon += d * math.sin(math.radians(heading)) / (111_320.0 * math.cos(math.radians(lat)))

            msg = {
                "timestamp_utc": iso_now(),
                "state_lat": round(lat, 8),
                "state_lon": round(lon, 8),
                "state_altitude": round(random.gauss(0.4, 0.15), 2),
                "state_speed": round(args.speed + random.gauss(0, 0.05), 3),
                "state_course": round((heading + random.gauss(0, 1.5)) % 360, 2),
                "state_heading": round((heading + random.gauss(0, 0.8)) % 360, 2),
                "state_roll": round(2.0 * math.sin(t / 3.0) + random.gauss(0, 0.3), 2),
                "state_pitch": round(1.0 * math.sin(t / 4.5) + random.gauss(0, 0.2), 2),
                "state_yaw": round(heading, 2),
                "state_heading_status": "ok",
                "state_source": "SIM",
            }
            sock.sendto((json.dumps(msg) + "\n").encode("utf-8"), target)
            n += 1
            if n % (int(args.rate) * 10 or 10) == 0:
                print(f"  sent {n} fixes  lat={lat:.6f} lon={lon:.6f} hdg={heading:.0f}")
            time.sleep(1.0 / args.rate)
    except KeyboardInterrupt:
        print(f"\nstopped after {n} fixes")


if __name__ == "__main__":
    main()
