import argparse
import json
import sys
from pathlib import Path


def inside(point, edge, bbox):
    x, y = point
    min_lon, min_lat, max_lon, max_lat = bbox
    if edge == 0:
        return x >= min_lon
    if edge == 1:
        return y >= min_lat
    if edge == 2:
        return x <= max_lon
    return y <= max_lat


def crossing(a, b, edge, bbox):
    ax, ay = a
    bx, by = b
    min_lon, min_lat, max_lon, max_lat = bbox
    if edge == 0:
        x = min_lon
        return (x, ay) if bx == ax else (x, ay + (min_lon - ax) * (by - ay) / (bx - ax))
    if edge == 2:
        x = max_lon
        return (x, ay) if bx == ax else (x, ay + (max_lon - ax) * (by - ay) / (bx - ax))
    y = min_lat if edge == 1 else max_lat
    return (ax, y) if by == ay else (ax + (y - ay) * (bx - ax) / (by - ay), y)


def clip_ring(ring, bbox):
    out = list(ring)
    for edge in range(4):
        src = out
        out = []
        if len(src) < 3:
            return []
        for i in range(len(src)):
            a = src[i]
            b = src[(i + 1) % len(src)]
            ka = inside(a, edge, bbox)
            kb = inside(b, edge, bbox)
            if ka:
                out.append(a)
            if ka != kb:
                out.append(crossing(a, b, edge, bbox))
    return out


def douglas_peucker(points, tolerance):
    if len(points) < 3:
        return points
    keep = [False] * len(points)
    keep[0] = True
    keep[-1] = True
    stack = [(0, len(points) - 1)]
    while stack:
        start, end = stack.pop()
        if end <= start + 1:
            continue
        ax, ay = points[start]
        bx, by = points[end]
        dx, dy = bx - ax, by - ay
        norm = (dx * dx + dy * dy) ** 0.5
        worst = -1.0
        worst_idx = -1
        for i in range(start + 1, end):
            px, py = points[i]
            d = ((px - ax) ** 2 + (py - ay) ** 2) ** 0.5 if norm == 0 else abs(dy * (px - ax) - dx * (py - ay)) / norm
            if d > worst:
                worst = d
                worst_idx = i
        if worst > tolerance and worst_idx > 0:
            keep[worst_idx] = True
            stack.append((start, worst_idx))
            stack.append((worst_idx, end))
    return [p for i, p in enumerate(points) if keep[i]]


def simplify_ring(ring, tolerance):
    if len(ring) < 4:
        return ring
    open_ring = ring[:-1] if ring[0] == ring[-1] else ring
    simplified = douglas_peucker(open_ring, tolerance)
    if len(simplified) < 3:
        simplified = open_ring
    if simplified[0] != simplified[-1]:
        simplified = simplified + [simplified[0]]
    return simplified


def ring_area(ring):
    s = 0.0
    for i in range(len(ring) - 1):
        x1, y1 = ring[i]
        x2, y2 = ring[i + 1]
        s += x1 * y2 - x2 * y1
    return abs(s) / 2.0


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="python3 -m scripts.clip_basemap",
        description="Clip and simplify a Natural Earth GeoJSON to a committed basemap asset.",
    )
    parser.add_argument("--src", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument(
        "--bbox",
        nargs=4,
        type=float,
        default=[103.4, 0.9, 105.5, 1.6],
        metavar=("MIN_LON", "MIN_LAT", "MAX_LON", "MAX_LAT"),
    )
    parser.add_argument("--tolerance", type=float, default=0.0005)
    parser.add_argument(
        "--source-url",
        default="https://raw.githubusercontent.com/nvkelso/natural-earth-vector/master/geojson/ne_10m_land.geojson",
    )
    parser.add_argument("--source-sha256", required=True)
    args = parser.parse_args(argv)

    data = json.loads(Path(args.src).read_text(encoding="utf-8"))
    polygons = []
    for feature in data.get("features", []):
        geom = feature.get("geometry") or {}
        gtype = geom.get("type")
        if gtype == "Polygon":
            rings = geom.get("coordinates") or []
        elif gtype == "MultiPolygon":
            rings = [r for poly in (geom.get("coordinates") or []) for r in poly]
        else:
            continue
        for ring in rings:
            if len(ring) < 4:
                continue
            closed = ring if ring[0] == ring[-1] else ring + [ring[0]]
            clipped = clip_ring(closed, args.bbox)
            if len(clipped) < 4:
                continue
            simplified = simplify_ring(clipped, args.tolerance)
            if len(simplified) < 4 or ring_area(simplified) < 1e-8:
                continue
            polygons.append(simplified)

    polygons.sort(key=lambda r: (round(r[0][0], 6), round(r[0][1], 6)))
    coordinates = [[ring] for ring in polygons]
    asset = {
        "type": "FeatureCollection",
        "properties": {
            "source": args.source_url,
            "source_sha256": args.source_sha256,
            "source_name": "ne_10m_land",
            "clip_bbox": args.bbox,
            "tolerance_deg": args.tolerance,
            "generated_by": "scripts/clip_basemap.py",
            "license": "Natural Earth, public domain",
        },
        "features": [
            {
                "type": "Feature",
                "properties": {"name": "singapore-basemap"},
                "geometry": {"type": "MultiPolygon", "coordinates": coordinates},
            }
        ],
    }
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(asset, separators=(",", ":")) + "\n", encoding="utf-8")
    points = sum(len(r) for r in polygons)
    print(f"polygons={len(polygons)} points={points} bytes={out_path.stat().st_size}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
