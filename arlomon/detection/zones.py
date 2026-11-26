"""Zone membership: a detection belongs to a zone if its bottom-centre point
(roughly where a person's feet are) lies inside the zone polygon."""
from __future__ import annotations

from ..models import Detection


def point_in_polygon(x: float, y: float, poly: list[list[float]]) -> bool:
    inside = False
    n = len(poly)
    j = n - 1
    for i in range(n):
        xi, yi = poly[i]
        xj, yj = poly[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-12) + xi:
            inside = not inside
        j = i
    return inside


def assign_zones(dets: list[Detection], zones: dict[str, list[list[float]]]) -> list[Detection]:
    if not zones:
        return dets
    for d in dets:
        x, y, w, h = d.box
        px, py = x + w / 2, min(y + h, 0.999)
        d.zone = next((name for name, poly in zones.items() if point_in_polygon(px, py, poly)), None)
    return dets
