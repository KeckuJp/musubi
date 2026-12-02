"""Single-profile projection of Argo 3.1 core profile files."""
from . import (envelope, metadata, nc, number, numeric, pack_columns, qc,
               unpack_profile, variable)

PROFILE = ("N_PROF",)
LEVELS = ("N_PROF", "N_LEVELS")
UNITS = {"PRES": ("decibar", "decibars", "dbar"), "TEMP": ("degree_Celsius", "degree_C"),
         "PSAL": ("psu",), "CNDC": ("S/m", "S m-1", "mhos/m")}
JULD = ("days since 1950-01-01T00:00:00Z", "days since 1950-01-01 00:00:00 UTC",
        "days since 1950-01-01 00:00:00", "days since 1950-01-01T00:00:00")
DAY_US = 86_400_000_000
EPOCH_US = -7305 * DAY_US


def read_argo_netcdf(path_or_bytes, *, received_at=None):
    ds = nc.read(path_or_bytes)
    for key, expected in (("FORMAT_VERSION", b"3.1"), ("REFERENCE_DATE_TIME", b"19500101000000")):
        if key in ds.variables:
            v = ds.variables[key]
            if v.type != nc.NC_CHAR or v.data.rstrip(b" \0") != expected:
                raise ValueError(f"unsupported {key}")
    count = ds.dimensions.get("N_PROF", -1)
    if (ds.num_records if count is None else count) != 1:
        raise ValueError("expected exactly one Argo profile")
    if "PARAMETER_DATA_MODE" in ds.variables:
        raise ValueError("per-parameter data modes require a BGC adapter")
    platform_var = ds.variables.get("PLATFORM_NUMBER")
    if not platform_var or len(platform_var.dimensions) != 2 or platform_var.dimensions[:1] != PROFILE:
        raise ValueError("invalid PLATFORM_NUMBER dimensions")
    platform = variable(ds, "PLATFORM_NUMBER", platform_var.dimensions, (nc.NC_CHAR,)).data
    platform = platform.decode("ascii").rstrip(" \0")
    mode = variable(ds, "DATA_MODE", PROFILE, (nc.NC_CHAR,)).data.decode("ascii")
    if mode not in ("R", "A", "D"):
        raise ValueError("invalid DATA_MODE")
    cv = variable(ds, "CYCLE_NUMBER", PROFILE, (nc.NC_INT,))
    cycle = cv.data[0]
    if cycle < 0 or cycle == cv.attributes.get("_FillValue", nc.Attribute(nc.NC_INT, (-1,))).values[0]:
        raise ValueError("invalid cycle number")
    lat = numeric(ds, "LATITUDE", PROFILE, ("degree_north", "degrees_north"))[0]
    lon = numeric(ds, "LONGITUDE", PROFILE, ("degree_east", "degrees_east"))[0]
    days = numeric(ds, "JULD", PROFILE, JULD)[0]
    observed = None if days is None else EPOCH_US + round(days * DAY_US)
    columns = {}
    for key, units in UNITS.items():
        name = key if mode == "R" else key + "_ADJUSTED"
        if key == "CNDC" and name not in ds.variables and key not in ds.variables:
            continue
        values = numeric(ds, name, LEVELS, units)
        flags = variable(ds, name + "_QC", LEVELS, (nc.NC_CHAR,)).data
        decoded = [qc.decode_argo(flags[i:i+1]) for i in range(len(flags))]
        columns[key] = values, decoded
    profile = unpack_profile(ds, f"{platform}:{cycle}", platform, lat, lon, observed,
                             "unknown", [None] * len(columns["PRES"][0]), columns)
    profile["argo"] = dict(cycle_number=cycle, data_mode=mode)
    return envelope(profile, received_at)


def write_argo_netcdf(profile_dict, path_or_none=None):
    p = profile_dict.get("profile", profile_dict)
    envelope(p)
    if any(level["depth_m"] is not None for level in p["levels"]):
        raise ValueError("Argo projection has no level DEPTH")
    if p.get("sample_coordinates") or p.get("coordinate_qc"):
        raise ValueError("Argo projection cannot encode per-sample coordinates")
    columns = pack_columns(p, UNITS, ("PRES", "TEMP", "PSAL"))
    platform = p["platform_id"].encode("ascii")
    if len(platform) > 8 or not platform or platform.rstrip(b" \0") != platform:
        raise ValueError("PLATFORM_NUMBER must fit STRING8 without trailing padding")
    info = p.get("argo", {})
    mode = info.get("data_mode", "R")
    cycle = info.get("cycle_number")
    if mode not in ("R", "A", "D") or type(cycle) is not int or not 0 <= cycle < 2**31:
        raise ValueError("Argo needs a nonnegative cycle_number and data_mode R/A/D")
    ds = nc.Dataset({"N_PROF": 1, "N_LEVELS": len(p["levels"]), "STRING8": 8, "DATE_TIME": 14,
                     "STRING4": 4})
    ds.attributes["Conventions"] = nc.chars("Argo-3.1 CF-1.6")
    ds.variables["FORMAT_VERSION"] = nc.Variable(nc.NC_CHAR, ("STRING4",), b"3.1 ")
    ds.variables["REFERENCE_DATE_TIME"] = nc.Variable(nc.NC_CHAR, ("DATE_TIME",), b"19500101000000")
    ds.variables["PLATFORM_NUMBER"] = nc.Variable(nc.NC_CHAR, ("N_PROF", "STRING8"), platform.ljust(8))
    ds.variables["CYCLE_NUMBER"] = nc.Variable(nc.NC_INT, PROFILE, (cycle,))
    ds.variables["DATA_MODE"] = nc.Variable(nc.NC_CHAR, PROFILE, mode.encode())
    number(ds, "LATITUDE", PROFILE, [p["location"]["lat_deg"]], "degrees_north", "latitude")
    number(ds, "LONGITUDE", PROFILE, [p["location"]["lon_deg"]], "degrees_east", "longitude")
    observed = p["timestamps"]["observed_at"]
    days = None if observed is None else (observed - EPOCH_US) / DAY_US
    if days is not None and EPOCH_US + round(days * DAY_US) != observed:
        raise ValueError("JULD cannot represent this observation microsecond")
    number(ds, "JULD", PROFILE, [days], JULD[0], "time")
    for key, rows in columns.items():
        names = [key] if mode == "R" else [key, key + "_ADJUSTED"]
        for name in names:
            active = mode == "R" or name.endswith("_ADJUSTED")
            number(ds, name, LEVELS, [r[0] if active else None for r in rows], UNITS[key][0])
            flags = b"".join(qc.encode_argo(flag, reason) if active else b"9" for _, flag, reason in rows)
            ds.variables[name + "_QC"] = nc.Variable(nc.NC_CHAR, LEVELS, flags,
                {"_FillValue": nc.Attribute(nc.NC_CHAR, b" ")})
    metadata(ds, p)
    return nc.write(ds, path_or_none)
