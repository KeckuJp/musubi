"""Check the mounted body and its nearest support post against each rotor disc."""

from math import dist, hypot


def closest_on_segment(point, start, end):
    direction = [b - a for a, b in zip(start, end)]
    span_sq = sum(v*v for v in direction)
    if not span_sq:
        return start
    t = sum((p-a)*v for p, a, v in zip(point, start, direction)) / span_sq
    t = min(1., max(0., t))
    return [a + t*v for a, v in zip(start, direction)]


def attach_point(point, supports):
    candidates = []
    for support in supports:
        if "box_m" in support:
            lo, hi = support["box_m"]
            nearest = [min(b, max(a, p)) for p, a, b in zip(point, lo, hi)]
        else:
            center = closest_on_segment(point, *support["seg_m"])
            distance = dist(point, center)
            radius = support["radius_m"]
            nearest = point if distance <= radius else [
                c + (p-c)*radius/distance for c, p in zip(center, point)]
        candidates.append(nearest)
    return min(candidates, key=lambda c: dist(point, c), default=None)


def rotor_strike(pos, half, at, rotor, scale):
    axis, u, v = (2, 0, 1) if rotor["axis"] == "z" else (0, 1, 2)
    hub = [a * scale for a in rotor["pos_m"]]
    radius = rotor["radius_m"] * scale
    lo, hi = [d * scale + hub[axis] for d in rotor["keepout_z_m"]]
    if (pos[axis] + half[axis] >= lo and pos[axis] - half[axis] <= hi and
            hypot(pos[u] - hub[u], pos[v] - hub[v]) < radius + .75 * hypot(half[u], half[v])):
        return True
    if at is None:
        return False
    if pos[axis] == at[axis]:
        if pos[axis] != hub[axis]:
            return False
        crossing = closest_on_segment(hub, pos, at)
    else:
        t = (hub[axis] - pos[axis]) / (at[axis] - pos[axis])
        if t < 0 or t > 1:
            return False
        crossing = [p + (a-p)*t for p, a in zip(pos, at)]
    return hypot(crossing[u] - hub[u], crossing[v] - hub[v]) < radius + .006


def interferes(pos, half, chassis, scale):
    if not chassis["rotors"]:
        return False
    # Uniform scaling preserves the nearest point. Query native geometry, then
    # return to physical meters so the part size and post clearance stay fixed.
    at = attach_point([v / scale for v in pos], chassis["supports"])
    if at is not None:
        at = [v * scale for v in at]
    return any(rotor_strike(pos, half, at, rotor, scale) for rotor in chassis["rotors"])
