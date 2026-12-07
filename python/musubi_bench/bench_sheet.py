"""One printable page for the physical bench: caliper offsets, wiring and props-off checks.

Offsets are measured from the flight controller center in Studio body axes
(FLU: +X forward, +Y left, +Z up). The page is self-contained and carries no clock time.
"""

from html import escape
import math

from .catalog_loader import catalog
from .fc_params import parse_binding, uart_allocations
from .spatial import forward_vec

SCHEMA = "musubi.studio.bench-sheet/1"
ORIGIN_NOTE = "FC center reference [0, 0, 0] FLU (+X Forward, +Y Left, +Z Up)"
BODY_ORIGIN_NOTE = "Body origin [0, 0, 0] FLU (+X Forward, +Y Left, +Z Up); no flight controller mounted"
PROPS_OFF_CHECKS = (
    ("caliper_offsets", "Caliper offsets (+/- 5 mm vs sheet) & fasteners torqued"),
    ("harness_strain", "Harness slack, connector locks & FC anti-vibration pad clearance"),
    ("compass_keepout", "High-current battery/ESC leads clear compass keep-out zone"),
    ("attitude_pitch_roll", "Props OFF: Nose up = Pitch +, Right bank = Roll + in QGC"),
    ("heading_ned_enu", "Props OFF: North/East 90 deg heading matches QGC compass & GNSS"),
)
AXES = (("+X", "-X"), ("+Y", "-Y"), ("+Z", "-Z"))
CSS = """
@page { size: A4; margin: 10mm; }
* { box-sizing: border-box; }
body { font: 10px/1.35 system-ui, -apple-system, "Segoe UI", sans-serif; color: #111; margin: 0; }
h1 { font-size: 15px; margin: 0 0 2px; }
h2 { font-size: 11px; margin: 8px 0 3px; text-transform: uppercase; letter-spacing: .04em; }
p { margin: 2px 0; }
table { width: 100%; border-collapse: collapse; margin-bottom: 4px; }
th, td { border: 1px solid #999; padding: 2px 4px; text-align: left; vertical-align: top; }
th { background: #eee; }
td.num { text-align: right; font-variant-numeric: tabular-nums; }
.meta { color: #444; }
.box { display: inline-block; width: 9px; height: 9px; border: 1px solid #111; margin-right: 5px; }
@media print { body { -webkit-print-color-adjust: exact; print-color-adjust: exact; } }
"""


def mm(value):
    return round(value * 1000, 1) + 0.


def fmt(value):
    return f"{value:g}"


def cell(value):
    return str(value).replace("|", "\\|")


def arrow(rpy):
    vector = forward_vec(rpy)
    axis = max(range(3), key=lambda i: abs(vector[i]))
    label = AXES[axis][0 if vector[axis] >= 0 else 1]
    return f"Fwd {label} ({', '.join(fmt(round(v, 1) + 0.) for v in rpy)} deg)"


def address_or_baud(row):
    scheme, endpoint, _ = parse_binding(row["binding"])
    if row["bus"] == "uart":
        return f"{row['baud']} bps"
    if row["bus"] == "i2c" and row["port_label"]:
        return f"I2C {row['port_label']}"
    if row["bus"] == "can":
        return f"CAN {endpoint or 'bus'}"
    return endpoint or scheme or "-"


def param_text(row):
    groups = []
    for name, key in (("PX4", "px4_params"), ("AP", "ardupilot_params")):
        if row[key]:
            groups.append(f"{name}: " + ", ".join(f"{k}={v}" for k, v in row[key].items()))
    return " | ".join(groups) or "-"


def wiring_rows(rig, definitions):
    rows = []
    counts = {}
    for row in uart_allocations(rig, definitions)["allocations"]:
        key = (row["host_id"], row["bus"])
        counts[key] = counts.get(key, 0) + 1
        port = f"{row['bus'].upper()}{counts[key]}"
        if row["port_label"]:
            port += f" ({row['port_label']})"
        if row["conflict"]:
            port += " CONFLICT"
        rows.append(dict(host_port=f"{row['host_id']} : {port}", device_id=row["part_id"],
                         device_label=row["part_label"], bus=row["bus"], binding=row["binding"],
                         address_or_baud=address_or_baud(row), qgc_params=param_text(row)))
    return rows


def caliper_rows(rig, definitions, origin):
    rows = []
    for p in rig["parts"]:
        xyz = p["mount_xyz_m"]
        offset = [mm(v - o) for v, o in zip(xyz, origin)]
        rows.append(dict(part_id=p["part_id"], label=p["label"], kind=p["kind"], fwd_x_mm=offset[0],
                         left_y_mm=offset[1], up_z_mm=offset[2], body_xyz_mm=[mm(v) for v in xyz],
                         rpy_deg=[round(v, 1) + 0. for v in p["mount_rpy_deg"]],
                         orientation_arrow=arrow(p["mount_rpy_deg"]),
                         mass_g=round(p.get("mass_g", definitions["part_defs"][p["kind"]]["mass_g"]), 1) + 0.))
    return rows


def summary_lines(qgc_diff, drc_report):
    lines = []
    if drc_report:
        s = drc_report["summary"]
        lines.append(f"Agent DRC: {'PASS' if drc_report['passed'] else 'FAIL'} ({s['error_count']} errors, "
                     f"{s['warn_count']} warnings, {s['pass_count']}/{s['total_rules']} rules pass)")
    if qgc_diff:
        reboot = ", ".join(qgc_diff["reboot_params"]) or "none"
        lines.append(f"QGC safe patch ({qgc_diff['active_stack']}): [REBOOT REQUIRED] {reboot}")
    lines.append("Sign-off: human only. Agents never tick these boxes.")
    return lines


def markdown(sheet, notes):
    cog = sheet["target_cog_mm"]
    out = ["# 1-Page Bench Wiring & Caliper Sheet",
           f"{sheet['rig_name']} · {sheet['chassis']} · rig {sheet['rig_id']} rev {sheet['revision_num']}",
           f"Origin: {sheet['origin_note']} (reference part: {sheet['reference_part_id'] or 'none'})",
           f"Total mass {fmt(sheet['total_mass_g'])} g · target CoG x {fmt(cog['x_mm'])} / y {fmt(cog['y_mm'])} / "
           f"z {fmt(cog['z_mm'])} mm · XY offset {fmt(cog['xy_offset_mm'])} of {fmt(cog['xy_limit_mm'])} mm",
           *notes, "", "## Caliper offsets from FC center (mm)",
           "| Part | Kind | Fwd X | Left Y | Up Z | Orientation | Mass g |", "|---|---|---:|---:|---:|---|---:|"]
    out.extend("| " + " | ".join(cell(v) for v in (
        f"{r['part_id']} ({r['label']})", r["kind"], fmt(r["fwd_x_mm"]), fmt(r["left_y_mm"]), fmt(r["up_z_mm"]),
        r["orientation_arrow"], fmt(r["mass_g"]))) + " |" for r in sheet["caliper_rows"])
    out += ["", "## Wiring matrix", "| Host port | Device | Bus | Binding | Address / baud | QGC parameters |",
            "|---|---|---|---|---|---|"]
    out.extend("| " + " | ".join(cell(v) for v in (
        r["host_port"], f"{r['device_id']} ({r['device_label']})", r["bus"], r["binding"] or "-",
        r["address_or_baud"], r["qgc_params"])) + " |" for r in sheet["wiring_matrix"])
    if not sheet["wiring_matrix"]:
        out.append("| - | No wired peripheral | - | - | - | - |")
    out += ["", "## Props-off final checks (human)"]
    out.extend(f"- [ ] {c['label']}" for c in sheet["props_off_checks"])
    return "\n".join(out) + "\n"


def page(sheet, notes):
    e = escape
    cog = sheet["target_cog_mm"]
    caliper = "".join(
        f"<tr><td>{e(r['part_id'])}<br><span class=\"meta\">{e(r['label'])}</span></td><td>{e(r['kind'])}</td>"
        f"<td class=\"num\">{fmt(r['fwd_x_mm'])}</td><td class=\"num\">{fmt(r['left_y_mm'])}</td>"
        f"<td class=\"num\">{fmt(r['up_z_mm'])}</td><td>{e(r['orientation_arrow'])}</td>"
        f"<td class=\"num\">{fmt(r['mass_g'])}</td><td></td></tr>" for r in sheet["caliper_rows"])
    wiring = "".join(
        f"<tr><td>{e(r['host_port'])}</td><td>{e(r['device_id'])}<br><span class=\"meta\">{e(r['device_label'])}"
        f"</span></td><td>{e(r['bus'])}</td><td>{e(r['binding'] or '-')}</td><td>{e(r['address_or_baud'])}</td>"
        f"<td>{e(r['qgc_params'])}</td><td></td></tr>" for r in sheet["wiring_matrix"]) or (
        "<tr><td colspan=\"7\">No wired peripheral</td></tr>")
    checks = "".join(f"<li><span class=\"box\"></span>{e(c['label'])}</li>" for c in sheet["props_off_checks"])
    meta = "".join(f"<p>{e(line)}</p>" for line in notes)
    return (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        f"<title>{e(sheet['filename_html'])}</title><style>{CSS}</style></head><body>"
        "<h1>1-Page Bench Wiring &amp; Caliper Sheet</h1>"
        f"<p class=\"meta\">{e(sheet['rig_name'])} · {e(sheet['chassis'])} · rig {e(sheet['rig_id'])} "
        f"rev {sheet['revision_num']}</p>"
        f"<p>Origin: {e(sheet['origin_note'])} (reference part: {e(sheet['reference_part_id'] or 'none')})</p>"
        f"<p>Total mass {fmt(sheet['total_mass_g'])} g · target CoG x {fmt(cog['x_mm'])} / y {fmt(cog['y_mm'])} / "
        f"z {fmt(cog['z_mm'])} mm · XY offset {fmt(cog['xy_offset_mm'])} of {fmt(cog['xy_limit_mm'])} mm</p>{meta}"
        "<h2>Caliper offsets from FC center (mm)</h2><table><thead><tr><th>Part</th><th>Kind</th><th>Fwd X</th>"
        "<th>Left Y</th><th>Up Z</th><th>Orientation</th><th>Mass g</th><th>Measured</th></tr></thead>"
        f"<tbody>{caliper}</tbody></table>"
        "<h2>Wiring matrix</h2><table><thead><tr><th>Host port</th><th>Device</th><th>Bus</th><th>Binding</th>"
        "<th>Address / baud</th><th>QGC parameters</th><th>OK</th></tr></thead>"
        f"<tbody>{wiring}</tbody></table>"
        f"<h2>Props-off final checks (human)</h2><ul style=\"list-style:none;padding:0\">{checks}</ul>"
        "</body></html>\n")


def build_bench_sheet(rig, *, asset_catalog=None, qgc_diff=None, drc_report=None):
    definitions = asset_catalog if asset_catalog is not None else catalog()
    reference = next((p for p in rig["parts"] if p["kind"] in ("flight_controller", "fc_h7_redundant")), None)
    origin = reference["mount_xyz_m"] if reference else [0., 0., 0.]
    budget = rig["budget"]
    cog = budget["cog_xyz_m"]
    stem = f"{rig['chassis']}-rev{rig.get('revision_num', 1)}-bench-sheet"
    sheet = dict(schema=SCHEMA, rig_id=rig["rig_id"], rig_name=rig["name"], chassis=rig["chassis"],
                 revision_num=rig.get("revision_num", 1), origin_note=ORIGIN_NOTE if reference else BODY_ORIGIN_NOTE,
                 reference_part_id=reference["part_id"] if reference else None,
                 reference_mount_xyz_m=[round(v, 4) + 0. for v in origin],
                 target_cog_mm=dict(x_mm=mm(cog[0] - origin[0]), y_mm=mm(cog[1] - origin[1]),
                                    z_mm=mm(cog[2] - origin[2]), xy_offset_mm=mm(budget["cog_offset_xy_m"]),
                                    xy_limit_mm=mm(budget["cog_limit_m"])),
                 total_mass_g=round(budget["total_mass_g"], 1) + 0., caliper_rows=caliper_rows(rig, definitions, origin),
                 wiring_matrix=wiring_rows(rig, definitions),
                 props_off_checks=[dict(id=key, label=label) for key, label in PROPS_OFF_CHECKS],
                 filename_md=stem + ".md", filename_html=stem + ".html")
    notes = summary_lines(qgc_diff, drc_report)
    sheet["markdown"] = markdown(sheet, notes)
    sheet["html"] = page(sheet, notes)
    if any(not math.isfinite(v) for v in sheet["target_cog_mm"].values()):
        raise ValueError("bench sheet outside numeric range")
    return sheet
