"""OceanGliders single-profile CF projection on the N_MEASUREMENTS axis."""
import json

from . import (FIELDS, attr, envelope, metadata, nc, number, numeric, pack_columns,
               qc, unpack_profile, variable)

AXIS = ("N_MEASUREMENTS",)
TIME = "seconds since 1970-01-01T00:00:00Z"
CONVENTIONS = "CF-1.8, OceanGliders-1.0"
PARAMS = {
    "PRES": ("sea_water_pressure", "dbar"),
    "TEMP": ("sea_water_temperature", "Celsius"),
    "CT": ("sea_water_conservative_temperature", "Celsius"),
    "PSAL": ("sea_water_practical_salinity", "1"),
    "SA": ("sea_water_absolute_salinity", "g kg-1"),
    "CNDC": ("sea_water_electrical_conductivity", "S m-1"),
    "SNDV": ("speed_of_sound_in_sea_water", "m s-1"),
}


def _flags(ds, key):
    data = variable(ds, key + "_QC", AXIS, (nc.NC_BYTE,)).data
    return [qc.decode_iode(x) for x in data]


def _write_flags(ds, key, codes):
    attrs = {"flag_values": nc.Attribute(nc.NC_BYTE, tuple(range(10))),
             "flag_meanings": nc.chars("not_evaluated good probably_good probably_bad bad changed "
                                       "reserved_6 reserved_7 interpolated missing")}
    ds.variables[key + "_QC"] = nc.Variable(nc.NC_BYTE, AXIS, codes, attrs)


def _coordinate(ds, key, units, standard):
    return numeric(ds, key, AXIS, (units,), standard)


def read_oceangliders_netcdf(path_or_bytes, *, received_at=None):
    ds = nc.read(path_or_bytes)
    lat = _coordinate(ds, "LATITUDE", "degrees_north", "latitude")
    lon = _coordinate(ds, "LONGITUDE", "degrees_east", "longitude")
    times = _coordinate(ds, "TIME", TIME, "time")
    times = [None if t is None else round(t * 1_000_000) for t in times]
    depths = numeric(ds, "DEPTH", AXIS, ("m", "metres", "meters"), "depth")
    attrs = ds.variables["DEPTH"].attributes
    if attr(attrs, "positive") != "down" or attr(attrs, "vertical_datum") != "sea_surface":
        raise ValueError("DEPTH must be positive down relative to sea_surface")
    if not depths:
        raise ValueError("empty profile")
    if "PROFILE_NUMBER" in ds.variables and len(set(variable(
            ds, "PROFILE_NUMBER", AXIS, (nc.NC_INT, nc.NC_SHORT)).data)) > 1:
        raise ValueError("expected one profile per dataset")
    columns = {}
    provenance = {}
    for key, (standard, units) in PARAMS.items():
        if key not in ds.variables:
            continue
        values = _coordinate(ds, key, units, standard)
        columns[key] = values, _flags(ds, key)
        va = ds.variables[key].attributes
        formula = attr(va, "musubi_formula_id")
        if formula:
            provenance[key] = {"formula_id": formula}
        elif key in ("CT", "SA", "SNDV") and attr(va, "musubi_provenance") != "measured":
            if "musubi_profile_metadata" not in ds.attributes:
                raise ValueError(f"{key}: explicit measurement provenance or formula required")
    if not columns:
        raise ValueError("no mapped ocean quantities")
    platform = attr(ds.attributes, "platform_id", attr(ds.attributes, "platform_serial_number", ""))
    profile = unpack_profile(ds, attr(ds.attributes, "id", ""), platform, lat[0], lon[0],
                             times[0], "sea_surface", depths, columns, provenance)
    coordinates = {"lat_deg": lat, "lon_deg": lon, "observed_at": times}
    if any(len(set(v)) > 1 for v in coordinates.values()):
        profile["sample_coordinates"] = coordinates
    coordinate_qc = {k: [qc.encode_iode(*flag) for flag in _flags(ds, k)]
                     for k in ("TIME", "LATITUDE", "LONGITUDE", "DEPTH") if k + "_QC" in ds.variables}
    if coordinate_qc:
        profile["coordinate_qc"] = coordinate_qc
    if "musubi_argo" in ds.attributes:
        profile["argo"] = json.loads(attr(ds.attributes, "musubi_argo"))
    return envelope(profile, received_at)


def _cast_profile(profile):
    """Accept the civil CSV bridge's spelling for sound speed in metres per second."""
    levels = []
    for level in profile["levels"]:
        measurements = [
            dict(m, quantity="sound_speed_m_per_s") if m["quantity"] == "sound_speed_m_s" else m
            for m in level["measurements"]
        ]
        levels.append(dict(level, measurements=measurements))
    return dict(profile, levels=levels)


def write_oceangliders_netcdf(profile_dict, path_or_none=None):
    p = _cast_profile(profile_dict.get("profile", profile_dict))
    envelope(p)
    columns = pack_columns(p, PARAMS, ())
    if not columns:
        raise ValueError("no mapped ocean quantities")
    n = len(p["levels"])
    ds = nc.Dataset({"N_MEASUREMENTS": n})
    ds.attributes.update(Conventions=nc.chars(CONVENTIONS), platform_id=nc.chars(p["platform_id"]),
                         id=nc.chars(p["profile_id"]))
    if "argo" in p:
        ds.attributes["musubi_argo"] = nc.chars(json.dumps(p["argo"], sort_keys=True))
    coords = p.get("sample_coordinates", {})
    for key, field, units, standard in (("LATITUDE", "lat_deg", "degrees_north", "latitude"),
                                         ("LONGITUDE", "lon_deg", "degrees_east", "longitude"),
                                         ("TIME", "observed_at", TIME, "time")):
        first = p["timestamps"][field] if key == "TIME" else p["location"][field]
        values = coords.get(field, [first] * n)
        if len(values) != n or first != values[0]:
            raise ValueError(f"{key}: inconsistent sample coordinates")
        if key == "TIME":
            seconds = [None if v is None else v / 1_000_000 for v in values]
            if any(v is not None and round(s * 1_000_000) != v for v, s in zip(values, seconds)):
                raise ValueError("TIME cannot represent this observation microsecond")
            values = seconds
        number(ds, key, AXIS, values, units, standard)
    depths = [level["depth_m"] for level in p["levels"]]
    if any(d is not None for d in depths) and p["location"]["vertical_datum"] != "sea_surface":
        raise ValueError("DEPTH requires a sea_surface datum")
    number(ds, "DEPTH", AXIS, depths, "m", "depth", positive="down", vertical_datum="sea_surface")
    for key, codes in p.get("coordinate_qc", {}).items():
        if key not in ("TIME", "LATITUDE", "LONGITUDE", "DEPTH"):
            raise ValueError("unsupported coordinate QC")
        _write_flags(ds, key, [qc.encode_iode(*qc.decode_iode(c)) for c in codes])
        ds.variables[key].attributes["ancillary_variables"] = nc.chars(key + "_QC")
    for key, rows in columns.items():
        standard, units = PARAMS[key]
        number(ds, key, AXIS, [r[0] for r in rows], units, standard,
               coordinates="TIME LATITUDE LONGITUDE DEPTH", ancillary_variables=key + "_QC")
        _write_flags(ds, key, [qc.encode_iode(flag, reason) for _, flag, reason in rows])
        origins = [m["provenance"] for level in p["levels"] for m in level["measurements"]
                   if m["quantity"] == FIELDS[key]]
        if origins and all(origin == origins[0] for origin in origins):
            attrs = ds.variables[key].attributes
            if origins[0] == "measured":
                attrs["musubi_provenance"] = nc.chars("measured")
            else:
                attrs["musubi_formula_id"] = nc.chars(origins[0]["formula_id"])
    metadata(ds, p)
    return nc.write(ds, path_or_none)
