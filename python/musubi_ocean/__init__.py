"""Shared VerticalProfile projection, quality assessment and canonical encoding."""
import hashlib
import json
import math
import struct

from . import netcdf3 as nc
from . import qc

QUANTITIES = ("in_situ_temperature_deg_c", "conservative_temperature_deg_c",
              "practical_salinity_psu", "absolute_salinity_g_per_kg", "total_pressure_dbar",
              "sea_pressure_dbar", "conductivity_s_m", "conductivity_ms_per_cm", "sound_speed_m_per_s")
DATUMS = ("wgs84_ellipsoid", "mean_sea_level", "sea_surface", "seafloor", "unknown")
KINDS = ("observed", "estimated", "forecast", "unknown")
FIELDS = {"PRES": QUANTITIES[5], "TEMP": QUANTITIES[0], "CT": QUANTITIES[1],
          "PSAL": QUANTITIES[2], "SA": QUANTITIES[3], "CNDC": QUANTITIES[6], "SNDV": QUANTITIES[8]}
FILL = 99999.0


def attr(attrs, name, default=None):
    a = attrs.get(name)
    if a is None:
        return default
    if a.type != nc.NC_CHAR:
        raise ValueError(f"{name}: expected text attribute")
    return a.values.decode().rstrip("\0")


def variable(ds, name, dims, types):
    v = ds.variables.get(name)
    if v is None or v.dimensions != dims or v.type not in types:
        raise ValueError(f"{name}: missing or incompatible variable")
    if set(v.attributes) & {"scale_factor", "add_offset", "_Unsigned"}:
        raise ValueError(f"{name}: packed variables unsupported")
    return v


def numeric(ds, name, dims, units, standard=None):
    v = variable(ds, name, dims, (nc.NC_FLOAT, nc.NC_DOUBLE, nc.NC_SHORT, nc.NC_INT))
    if attr(v.attributes, "units") not in units:
        raise ValueError(f"{name}: unsupported units")
    if standard and attr(v.attributes, "standard_name") != standard:
        raise ValueError(f"{name}: unexpected standard_name")
    fills = [nc.DEFAULT_FILL[v.type]]
    if "_FillValue" in v.attributes:
        fills = list(v.attributes["_FillValue"].values)
    if "missing_value" in v.attributes:
        fills.extend(v.attributes["missing_value"].values)
    values = []
    for x in v.data:
        if any(x == f or math.isnan(x) and math.isnan(f) for f in fills):
            values.append(None)
        elif not math.isfinite(x):
            raise ValueError(f"{name}: nonfinite reading")
        else:
            values.append(float(x))
    return values


def number(ds, name, dims, values, units, standard=None, **attrs):
    if standard:
        attrs["standard_name"] = standard
    attributes = {k: nc.chars(v) for k, v in dict(attrs, units=units).items()}
    attributes["_FillValue"] = nc.Attribute(nc.NC_DOUBLE, (FILL,))
    data = []
    for v in values:
        if v is not None and (not math.isfinite(v) or v == FILL):
            raise ValueError(f"{name}: nonfinite value or fill collision")
        data.append(FILL if v is None else v)
    ds.variables[name] = nc.Variable(nc.NC_DOUBLE, dims, data, attributes)


def metadata(ds, profile):
    """Only store fields without a native wire representation in the extension."""
    levels = []
    for level in profile["levels"]:
        items = [[m["quantity"], m["provenance"], m.get("qc_reason")]
                 for m in level["measurements"]]
        levels.append([level["level_qc"], level["qc_reason_codes"], items])
    loc = profile["location"]
    meta = {k: profile[k] for k in ("profile_id", "kind")}
    meta.update({k: loc.get(k) for k in ("vertical_datum", "depth_m", "pressure_dbar")})
    meta.update({k: profile["timestamps"].get(k) for k in ("received_at", "time_confidence")})
    meta["levels"] = levels
    ds.attributes["musubi_profile_metadata"] = nc.chars(json.dumps(
        meta, sort_keys=True, separators=(",", ":"), allow_nan=False))


def unpack_profile(ds, profile_id, platform, lat, lon, observed, datum, depths, columns,
                   default_provenance=None):
    meta = json.loads(attr(ds.attributes, "musubi_profile_metadata", "{}"))
    levels = []
    level_meta = meta.get("levels")
    if level_meta is not None and len(level_meta) != len(depths):
        raise ValueError("metadata level count mismatch")
    for i, depth in enumerate(depths):
        measurements = {}
        for key, (values, flags) in columns.items():
            flag, reason = flags[i]
            quantity = FIELDS[key]
            measurements[quantity] = dict(quantity=quantity, value=values[i], qc=flag,
                qc_reason=reason, provenance=(default_provenance or {}).get(key, "measured"))
        level_qc, reasons = "not_evaluated", []
        if level_meta is not None:
            level_qc, reasons, items = level_meta[i]
            ordered = {}
            for quantity, provenance, reason in items:
                if quantity in ordered or quantity not in measurements:
                    raise ValueError("metadata quantity mismatch")
                m = measurements.pop(quantity)
                if m["qc_reason"] and reason != m["qc_reason"]:
                    raise ValueError("metadata conflicts with raw QC")
                if reason in ("raw-qc:6", "raw-qc:7") and reason != m["qc_reason"]:
                    raise ValueError("metadata conflicts with wire QC")
                m.update(provenance=provenance, qc_reason=reason)
                ordered[quantity] = m
            for q, m in measurements.items():
                expected = "not_evaluated" if q == FIELDS["PRES"] and m["value"] is not None else "missing"
                if m["qc"] != expected or m["qc_reason"] is not None or (
                        q != FIELDS["PRES"] and m["value"] is not None):
                    raise ValueError("unlisted measurement or QC in metadata")
            measurements = ordered
        pressure = columns["PRES"][0][i] if "PRES" in columns else None
        levels.append(dict(depth_m=depth, pressure_dbar=pressure, measurements=list(measurements.values()),
                           level_qc=level_qc, qc_reason_codes=reasons))
    return dict(profile_id=meta.get("profile_id", profile_id), platform_id=platform,
                kind=meta.get("kind", "observed"), levels=levels,
                location=dict(lat_deg=lat, lon_deg=lon, depth_m=meta.get("depth_m"),
                              pressure_dbar=meta.get("pressure_dbar"),
                              vertical_datum=meta.get("vertical_datum", datum)),
                timestamps=dict(observed_at=observed, received_at=meta.get("received_at"),
                                time_confidence=meta.get("time_confidence", 0.0)))


def pack_columns(profile, allowed, required):
    """Transpose ordered, possibly sparse levels; reject unrepresentable quantities."""
    levels = profile["levels"]
    if not levels:
        raise ValueError("empty profile")
    rows = []
    used = set(required)
    names = {FIELDS[k]: k for k in allowed}
    for level in levels:
        row = {}
        for m in level["measurements"]:
            key = names.get(m["quantity"])
            if key is None or key in row:
                raise ValueError(f"unsupported or duplicate quantity: {m['quantity']}")
            row[key] = m["value"], m["qc"], m.get("qc_reason")
            used.add(key)
        pressure = level["pressure_dbar"]
        if "PRES" in row and pressure != row["PRES"][0]:
            raise ValueError("pressure coordinate and measurement disagree")
        if pressure is not None:
            used.add("PRES")
            row.setdefault("PRES", (pressure, "not_evaluated", None))
        rows.append(row)
    return {k: [row.get(k, (None, "missing", None)) for row in rows] for k in allowed if k in used}


def _string(s):
    raw = s.encode()
    return struct.pack("<I", len(raw)) + raw


def _strings(items):
    return struct.pack("<I", len(items)) + b"".join(map(_string, items))


def _optional(v, encode):
    return b"\0" if v is None else b"\1" + encode(v)


def _reading(v):
    if v is not None and not math.isfinite(v):
        raise ValueError("nonfinite profile value")
    return _optional(v, lambda x: struct.pack("<d", x))


def envelope(p, received_at=None):
    """Mirror core/ocean.rs MARK and core canonical bytes when a receipt exists."""
    if received_at is not None:
        if p["timestamps"]["received_at"] not in (None, received_at):
            raise ValueError("supplied receipt conflicts with stored receipt")
        p = dict(p, timestamps=dict(p["timestamps"], received_at=received_at))
    invalid, degraded = set(), set()
    for name in ("profile_id", "platform_id"):
        if not p[name].strip():
            invalid.add(name.replace("_", "-") + "-missing")
    loc, ts = p["location"], p["timestamps"]
    for key, limit, reason in (("lat_deg", 90, "latitude"), ("lon_deg", 180, "longitude")):
        if loc[key] is not None and not -limit <= loc[key] <= limit:
            invalid.add(reason + "-invalid")
    if loc["vertical_datum"] == "unknown":
        degraded.add("vertical-datum-unknown")
    if p["kind"] == "unknown":
        degraded.add("kind-unknown")
    if not p["levels"]:
        invalid.add("levels-empty")
    confidence = struct.unpack("<f", struct.pack("<f", ts["time_confidence"]))[0]
    if not math.isfinite(confidence):
        raise ValueError("nonfinite time confidence")
    if not 0 <= confidence <= 1:
        invalid.add("time-confidence-invalid")
    elif confidence < 0.5:
        degraded.add("time-suspect")
    data = bytearray(b"\x04" + _string(p["profile_id"]) + _string(p["platform_id"]))
    for key in ("lat_deg", "lon_deg", "depth_m", "pressure_dbar"):
        data += _reading(loc[key])
    data.extend((DATUMS.index(loc["vertical_datum"]), KINDS.index(p["kind"])))
    data += _optional(ts["observed_at"], lambda x: struct.pack("<q", x))
    receipt = ts["received_at"]
    if receipt is None:
        data[:0] = b"musubi-offline-profile-v1\0"
    else:
        data += struct.pack("<q", receipt)
    data += struct.pack("<fQ", confidence, len(p["levels"]))
    suspect = {"probably_bad", "bad", "missing", "not_evaluated"}
    for level in p["levels"]:
        depth, pressure = level["depth_m"], level["pressure_dbar"]
        if depth is None and pressure is None:
            degraded.add("level-vertical-missing")
        data += _reading(depth) + _reading(pressure)
        data += struct.pack("<Q", len(level["measurements"]))
        for m in level["measurements"]:
            data.append(QUANTITIES.index(m["quantity"]))
            data += _reading(m["value"])
            prov = m["provenance"]
            if prov == "measured":
                data.append(0)
            elif isinstance(prov, dict) and set(prov) == {"formula_id"} and prov["formula_id"]:
                data += b"\1" + _string(prov["formula_id"])
            else:
                raise ValueError("expected measured or a derived formula_id")
            data.append(qc.FLAGS.index(m["qc"]))
            data += _optional(m.get("qc_reason"), _string)
            if m["qc"] in suspect:
                degraded.add("measurement-qc")
        flag = level["level_qc"]
        data.append(qc.FLAGS.index(flag))
        data += _strings(level["qc_reason_codes"])
        if flag in suspect:
            degraded.add("level-qc")
    status = "INVALID" if invalid else "DEGRADED" if degraded else "OK"
    reason = "|".join(sorted(invalid | degraded)) or "normalized"
    mark = dict(status=status, reason_code=reason, provenance=[])
    # Offline normalization assigns no claim confidence or classification.
    data += _string(p["profile_id"]) + struct.pack("<fB", 0, ("OK", "DEGRADED", "INVALID").index(status))
    data += _string(reason) + _strings([]) + b"\0\0"
    digest = hashlib.sha256(data).hexdigest()
    claim = dict(claim_id=p["profile_id"], confidence=0.0, confidence_basis=None, mark=mark)
    return dict(profile=p, mark=mark, claim=claim, digest=digest,
                content_digest=digest if receipt is not None else None,
                digest_scheme="musubi-core" if receipt is not None else "musubi-offline-profile-v1")


from .argo import read_argo_netcdf, write_argo_netcdf
from .oceangliders import read_oceangliders_netcdf, write_oceangliders_netcdf

__all__ = ["read_argo_netcdf", "write_argo_netcdf", "read_oceangliders_netcdf",
           "write_oceangliders_netcdf"]
