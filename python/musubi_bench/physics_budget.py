"""Static mass, usable energy and physical connector estimates in body coordinates."""

from math import dist, isfinite

from .catalog_loader import BUSES

PORT_ISSUE = "Host bus capacity exceeded"


def compute_budget(rig, definitions):
    chassis = definitions["chassis_defs"][rig["chassis"]]
    parts = definitions["part_defs"]
    empty = chassis["empty_mass_g"]
    payload = watts = capacity = 0.
    moment = [0., 0., 0.]
    usage = {}
    for part in rig["parts"]:
        spec = parts[part["kind"]]
        mass = part.get("mass_g", spec["mass_g"])
        payload += mass
        watts += part.get("power_w", spec["power_w"])
        capacity += part.get("capacity_wh", spec["capacity_wh"])
        for axis, value in enumerate(part["mount_xyz_m"]):
            moment[axis] += mass * value
        usage[part["part_id"]] = {bus: dict(used=0, limit=n) for bus, n in spec["ports_provided"].items()}
    for part in rig["parts"]:
        host = part["connected_to"]
        scheme = (part["binding"] or "").partition("://")[0].lower()
        if not host or scheme in ("local", "unix"):
            continue
        bus = {"serial": "uart", "smbus": "power"}.get(scheme, scheme)
        if bus not in BUSES:
            bus = parts[part["kind"]]["bus_kind"]
        if bus:
            usage[host].setdefault(bus, dict(used=0, limit=0))["used"] += 1
    scale = rig["chassis_span_m"] / chassis["default_span_m"]
    lift = [r["pos_m"] for r in chassis["rotors"] if r["axis"] == "z"]
    center = [scale * sum(p[i] for p in lift) / len(lift) if lift else 0. for i in range(2)]
    total = empty + payload
    cog = [v / total for v in moment]
    thrust = chassis["max_thrust_g"]
    power = watts + total / 1000 * chassis["hover_power_w_per_kg"]
    ratio = thrust / total if thrust is not None else None
    endurance = 60 * .8 * capacity / power if capacity and power else None
    if any(v is not None and not isfinite(v) for v in (ratio, endurance)) or not power:
        raise ValueError("physical estimate outside numeric range")
    return dict(empty_mass_g=empty, payload_mass_g=payload, total_mass_g=total, max_thrust_g=thrust,
                thrust_to_weight=ratio, cog_xyz_m=cog,
                thrust_center_xy_m=center, cog_offset_xy_m=dist(cog[:2], center), cog_limit_m=chassis["cog_limit_m"],
                avionics_power_w=watts, est_total_power_w=power, battery_capacity_wh=capacity,
                est_endurance_min=endurance,
                port_usage={host: buses for host, buses in usage.items() if buses})


def budget_findings(rig, chassis):
    budget = rig["budget"]
    ratio = budget["thrust_to_weight"]
    if ratio is not None and ratio < 1.8 and any(r["axis"] == "z" for r in chassis["rotors"]):
        yield ("THRUST_SHORTFALL", None, "Low lift margin", f"Thrust to weight is {ratio:.2f}.",
               "Check installed mass and available thrust.", "error" if ratio < 1.3 else "warn")
    offset, limit = budget["cog_offset_xy_m"], budget["cog_limit_m"]
    if len(rig["parts"]) >= 2 and offset > limit:
        yield ("COG_IMBALANCE", None, "Off-center mass", f"XY offset {offset:.4f} m exceeds {limit:.4f} m.",
               "Review the mounting positions of heavy parts.", "error" if offset > 1.8 * limit else "warn")
    for host, buses in budget["port_usage"].items():
        for bus, row in buses.items():
            if row["used"] > row["limit"]:
                yield ("PORT_EXHAUSTED", host, PORT_ISSUE,
                       f"{host} uses {row['used']} of {row['limit']} {bus} ports.",
                       "Review the wiring and physical connector count.", "error")
