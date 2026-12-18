#!/usr/bin/env python3
"""Build web/map.json, the ADS-B scope's background map, around the home position.

Needs the internet once (run it on any connected machine); the result is a plain file
that is packaged with the radio, so the bunker machines draw the map offline.

    python3 deploy/build_map.py [--radius 250] [--lat 40.7128 --lon -74.0060]

Sources:
  coastline, towns   OpenStreetMap via the Overpass API  (c) OpenStreetMap contributors, ODbL
  airports, runways  OurAirports (public domain)

Home defaults to adsb.py's (adsb.json if set). Only the standard library.
"""

import argparse
import csv
import io
import json
import math
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "web" / "map.json"
OVERPASS = "https://overpass-api.de/api/interpreter"
OURAIRPORTS = "https://davidmegginson.github.io/ourairports-data/"
UA = "bunker-radio-scope-mapbuilder/1"
NM = 1852.0


def fetch(url, data=None, timeout=300):
    req = urllib.request.Request(url, data=data, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def overpass(query):
    for attempt in range(3):
        try:
            return json.loads(fetch(OVERPASS, urllib.parse.urlencode({"data": query}).encode()))
        except OSError as e:
            print(f"  overpass: {e}; retrying", file=sys.stderr)
            time.sleep(10 * (attempt + 1))
    raise SystemExit("Overpass API not answering; try again later.")


def dist_nm(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 2 * math.asin(min(1, math.sqrt(a))) * 3440.065


def simplify(pts, tol_m, lat0):
    """Douglas-Peucker on (lat, lon) points, tolerance in metres."""
    if len(pts) < 3:
        return pts
    ky, kx = 111_320.0, 111_320.0 * math.cos(math.radians(lat0))
    xy = [(p[1] * kx, p[0] * ky) for p in pts]
    keep = [False] * len(pts)
    keep[0] = keep[-1] = True
    stack = [(0, len(pts) - 1)]
    while stack:
        a, b = stack.pop()
        (ax, ay), (bx, by) = xy[a], xy[b]
        dx, dy = bx - ax, by - ay
        L = math.hypot(dx, dy)
        best, bi = -1.0, -1
        for i in range(a + 1, b):
            px, py = xy[i]
            d = abs(dy * (px - ax) - dx * (py - ay)) / L if L else math.hypot(px - ax, py - ay)
            if d > best:
                best, bi = d, i
        if best > tol_m:
            keep[bi] = True
            stack += [(a, bi), (bi, b)]
    return [p for p, k in zip(pts, keep) if k]


def join_ways(ways):
    """Coastline ways share end nodes; join them into longer lines."""
    lines = [list(w) for w in ways if len(w) >= 2]
    by_start = {}
    for i, l in enumerate(lines):
        by_start.setdefault(l[0], []).append(i)
    used, out = set(), []
    for i, l in enumerate(lines):
        if i in used:
            continue
        used.add(i)
        cur = l[:]
        while True:
            nxt = next((j for j in by_start.get(cur[-1], []) if j not in used), None)
            if nxt is None:
                break
            used.add(nxt)
            cur += lines[nxt][1:]
        out.append(cur)
    return out


def main():
    sys.path.insert(0, str(ROOT))
    import adsb
    home = adsb.load_config()["home"]
    if not home and not {"--lat", "--lon"} <= set(sys.argv):
        sys.exit("no location set: set it in Settings > LOCATION, or pass --lat and --lon")
    home = home or {"lat": 0.0, "lon": 0.0}
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--lat", type=float, default=home["lat"])
    ap.add_argument("--lon", type=float, default=home["lon"])
    ap.add_argument("--radius", type=float, default=250, help="nm around home (default 250)")
    ap.add_argument("--out", type=Path, default=OUT, help="where to write it (default web/map.json)")
    a = ap.parse_args()
    lat0, lon0, R = a.lat, a.lon, a.radius
    dlat = R / 60
    dlon = R / (60 * math.cos(math.radians(lat0)))
    bbox = f"{lat0 - dlat:.3f},{lon0 - dlon:.3f},{lat0 + dlat:.3f},{lon0 + dlon:.3f}"
    near = lambda la, lo: dist_nm(lat0, lon0, la, lo) <= R
    r4 = lambda v: round(v, 4)

    print(f"Home {lat0}, {lon0}; radius {R:g} nm; bbox {bbox}")
    print("Coastline (Overpass)...")
    doc = overpass(f"[out:json][timeout:240];way[natural=coastline]({bbox});out geom;")
    ways = [tuple((p["lat"], p["lon"]) for p in el.get("geometry", []) if p)
            for el in doc.get("elements", []) if el.get("type") == "way"]
    raw_pts = sum(map(len, ways))
    lines = join_ways([[(r4(la), r4(lo)) for la, lo in w] for w in ways])
    lines = [l for l in lines if any(near(*p) for p in l)]
    fine = [s for s in (simplify(l, 40, lat0) for l in lines) if len(s) >= 2]
    coarse = [s for s in (simplify(l, 400, lat0) for l in lines) if len(s) >= 2]
    print(f"  {len(ways)} ways, {raw_pts} points -> {sum(map(len, fine))} fine, {sum(map(len, coarse))} coarse")

    print("Towns (Overpass)...")
    doc = overpass(f"[out:json][timeout:120];node[place~\"^(city|town)$\"][name]({bbox});out;")
    places = []
    for el in doc.get("elements", []):
        t = el.get("tags", {})
        if not near(el["lat"], el["lon"]):
            continue
        try:
            pop = int(str(t.get("population", "0")).replace(",", "").split()[0])
        except ValueError:
            pop = 0
        places.append({"name": t.get("name"), "lat": r4(el["lat"]), "lon": r4(el["lon"]),
                       "kind": t["place"], "pop": pop})
    places.sort(key=lambda p: (p["kind"] != "city", -p["pop"]))
    print(f"  {len(places)} towns")

    print("Airports and runways (OurAirports)...")
    rows = csv.DictReader(io.StringIO(fetch(OURAIRPORTS + "airports.csv").decode("utf-8")))
    airports = {}
    for r in rows:
        if r["type"] not in ("large_airport", "medium_airport", "small_airport", "seaplane_base"):
            continue
        try:
            la, lo = float(r["latitude_deg"]), float(r["longitude_deg"])
        except ValueError:
            continue
        if not near(la, lo):
            continue
        ident = r.get("icao_code") or r.get("gps_code") or r["ident"]
        airports[r["id"]] = {"id": ident, "iata": r.get("iata_code") or "", "name": r["name"],
                             "type": r["type"].split("_")[0], "lat": r4(la), "lon": r4(lo), "rwy": []}
    rows = csv.DictReader(io.StringIO(fetch(OURAIRPORTS + "runways.csv").decode("utf-8")))
    for r in rows:
        apt = airports.get(r["airport_ref"])
        if not apt or r.get("closed") == "1":
            continue
        try:
            rw = [r4(float(r["le_latitude_deg"])), r4(float(r["le_longitude_deg"])),
                  r4(float(r["he_latitude_deg"])), r4(float(r["he_longitude_deg"]))]
        except ValueError:
            # no end coordinates: centre it on the airport from its heading and length
            try:
                hdg = float(r["le_heading_degT"]) if r["le_heading_degT"] else float(r["le_ident"].rstrip("LRC")) * 10
                half = float(r["length_ft"]) * 0.3048 / 2 / NM / 60      # degrees of latitude
            except ValueError:
                continue              # nothing to go on: the airport symbol stands in
            dla = half * math.cos(math.radians(hdg))
            dlo = half * math.sin(math.radians(hdg)) / math.cos(math.radians(apt["lat"]))
            rw = [r4(apt["lat"] - dla), r4(apt["lon"] - dlo), r4(apt["lat"] + dla), r4(apt["lon"] + dlo)]
        apt["rwy"].append(rw + [f'{r["le_ident"]}/{r["he_ident"]}'])
    order = {"large": 0, "medium": 1, "small": 2, "seaplane": 3}
    apts = sorted(airports.values(), key=lambda x: (order[x["type"]], x["id"]))
    print(f"  {len(apts)} airports, {sum(len(x['rwy']) for x in apts)} runways")

    out = {"home": {"lat": lat0, "lon": lon0}, "radius_nm": R, "built": time.strftime("%Y-%m-%d"),
           "attribution": "(c) OpenStreetMap contributors, ODbL; OurAirports",
           "coast_fine": fine, "coast_coarse": coarse, "places": places, "airports": apts}
    tmp = a.out.with_suffix(".tmp")
    tmp.write_text(json.dumps(out, separators=(",", ":")))
    tmp.replace(a.out)          # the scope never reads a half-written map
    print(f"Wrote {a.out} ({a.out.stat().st_size // 1024} KB)")


if __name__ == "__main__":
    main()
