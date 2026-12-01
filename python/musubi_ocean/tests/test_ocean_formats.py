import copy
import math
from pathlib import Path
import struct
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from musubi_ocean import (FIELDS, envelope, netcdf3 as nc, qc, read_argo_netcdf,
                          read_oceangliders_netcdf, write_argo_netcdf, write_oceangliders_netcdf)
from musubi_ocean.oceangliders import CONVENTIONS, PARAMS


def profile(glider=False):
    levels = []
    for i in range(10):
        flag, reason = qc.decode_iode(i)
        values = dict(PRES=i + 0.5, TEMP=10 - i / 3, PSAL=33 + i / 8, CNDC=3.4)
        if glider:
            values.update(CT=8.5, SA=34.9, SNDV=1480.0)
        items = []
        for k, v in values.items():
            prov = "measured"
            if k in ("SA", "CT") or k == "SNDV" and i % 2:
                prov = {"formula_id": "test-equation"}
            items.append(dict(quantity=FIELDS[k], value=None if i == 9 and k == "TEMP" else v,
                              qc=flag, qc_reason=reason, provenance=prov))
        levels.append(dict(depth_m=float(i) if glider else None, pressure_dbar=i + 0.5,
                           level_qc="good", qc_reason_codes=[], measurements=items))
    return dict(profile_id="cast-1", platform_id="1234567", kind="observed",
                location=dict(lat_deg=45.5, lon_deg=-179.5, depth_m=None, pressure_dbar=None,
                              vertical_datum="sea_surface"),
                timestamps=dict(observed_at=1_700_000_000_123456, received_at=1_700_000_002_000,
                                time_confidence=0.75), levels=levels, argo=dict(data_mode="R", cycle_number=3))


class ClassicTests(unittest.TestCase):
    def test_all_types_attributes_shapes_padding(self):
        ds = nc.Dataset({"m": 2, "n": 3}, attributes={"title": nc.chars("海")})
        for typ in range(1, 7):
            char = typ == nc.NC_CHAR
            ds.variables[str(typ)] = nc.Variable(typ, ("m", "n"), b"abc123" if char else tuple(range(6)),
                {"_FillValue": nc.Attribute(typ, b" " if char else (-11,))})
        ds.variables["odd"] = nc.Variable(nc.NC_BYTE, ("n",), (-1, 0, 1))
        ds.variables["scalar"] = nc.Variable(nc.NC_FLOAT, (), (2.5,))
        raw = nc.dumps(ds)
        self.assertEqual(raw[:4], b"CDF\x01")
        self.assertEqual(nc.loads(raw), ds)
        self.assertEqual(nc.dumps(nc.loads(raw)), raw)

    def test_records(self):
        for count in (0, 2):
            for paired in (False, True):
                ds = nc.Dataset({"time": None, "n": 3}, num_records=count)
                ds.variables["a"] = nc.Variable(nc.NC_CHAR, ("time", "n"), b"xyz" * count)
                ds.variables["fixed"] = nc.Variable(nc.NC_SHORT, ("n",), (1, 2, 3))
                if paired:
                    ds.variables["b"] = nc.Variable(nc.NC_BYTE, ("time",), (-12,) * count)
                self.assertEqual(nc.loads(nc.dumps(ds)), ds)

    def test_single_record_scipy_vsize(self):
        # SciPy uses the slab size in the header as well as for the stride.
        ds = nc.Dataset({"t": None}, {"x": nc.Variable(nc.NC_BYTE, ("t",), (1, 2, 3))},
                        num_records=3)
        raw = nc.dumps(ds)
        header = raw[:-11] + struct.pack(">I", 1) + raw[-7:]
        self.assertEqual(nc.loads(header), ds)

    def test_external_classic_vector(self):
        # Independent XDR field layout for int x[n=2] = {-3, 33}.
        words = (0, 10, 1, 1, 0x6e000000, 2, 0, 0, 11, 1, 1, 0x78000000, 1,
                 0, 0, 0, 4, 8, 80, 0xfffffffd, 33)
        raw = b"CDF\1" + struct.pack(">21I", *words)
        self.assertEqual(nc.loads(raw).variables["x"].data, (-3, 33))
        self.assertEqual(nc.dumps(nc.loads(raw)), raw)

    def test_malformed_input(self):
        raw = write_argo_netcdf(profile())
        for broken in (b"CDF\2", raw[:10], raw[:-1], raw[:8] + b"XXXX" + raw[12:]):
            with self.assertRaises(ValueError):
                nc.loads(broken)

    def test_invalid_fill(self):
        ds = nc.Dataset({"n": 1}, {"x": nc.Variable(nc.NC_BYTE, ("n",), (1,),
                        {"_FillValue": nc.Attribute(nc.NC_DOUBLE, (3.0,))})})
        with self.assertRaisesRegex(ValueError, "_FillValue"):
            nc.dumps(ds)


class FormatTests(unittest.TestCase):
    def test_argo_modes_flags_and_missing(self):
        for mode in "RAD":
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as folder:
                p = profile()
                p["argo"]["data_mode"] = mode
                path = Path(folder) / "profile.nc"
                raw = write_argo_netcdf(p, path)
                ds = nc.read(path)
                key = "TEMP" if mode == "R" else "TEMP_ADJUSTED"
                self.assertEqual(ds.variables[key + "_QC"].data, b"0123456789")
                self.assertEqual(ds.variables[key].data[-1], ds.variables[key].attributes["_FillValue"].values[0])
                self.assertAlmostEqual(ds.variables["JULD"].data[0], 7305 + 1700000000.123456 / 86400)
                self.assertEqual(read_argo_netcdf(path)["profile"], p)
                self.assertEqual(write_argo_netcdf(read_argo_netcdf(raw)), raw)

    def test_external_argo_without_extensions(self):
        ds = nc.loads(write_argo_netcdf(profile()))
        del ds.attributes["musubi_profile_metadata"]
        ds.variables.pop("CNDC")
        ds.variables.pop("CNDC_QC")
        got = read_argo_netcdf(nc.dumps(ds))
        self.assertEqual(got["profile"]["profile_id"], "1234567:3")
        self.assertIsNone(got["profile"]["timestamps"]["received_at"])
        self.assertEqual(got["digest_scheme"], "musubi-offline-profile-v1")
        self.assertIn("time-suspect", got["mark"]["reason_code"])
        self.assertEqual(read_oceangliders_netcdf(write_oceangliders_netcdf(got)), got)
        for i, level in enumerate(got["profile"]["levels"]):
            self.assertEqual(len(level["measurements"]), 3)
            for m in level["measurements"]:
                self.assertEqual(qc.encode_argo(m["qc"], m["qc_reason"]), str(i).encode())

    def test_glider_cf_flags_coordinates_and_provenance(self):
        p = profile(True)
        p["kind"] = "estimated"
        p["sample_coordinates"] = {"lat_deg": [45.5 + i / 100 for i in range(10)],
                                   "lon_deg": [-179.5] * 10,
                                   "observed_at": [p["timestamps"]["observed_at"] + i for i in range(10)]}
        p["coordinate_qc"] = {"DEPTH": list(range(10))}
        raw = write_oceangliders_netcdf(p)
        ds = nc.loads(raw)
        self.assertEqual(ds.attributes["Conventions"].values.decode(), CONVENTIONS)
        self.assertEqual(ds.variables["DEPTH"].attributes["positive"].values, b"down")
        self.assertEqual(ds.variables["DEPTH"].attributes["vertical_datum"].values, b"sea_surface")
        for key, (standard, units) in PARAMS.items():
            attrs = ds.variables[key].attributes
            self.assertEqual(attrs["standard_name"].values.decode(), standard)
            self.assertEqual(attrs["units"].values.decode(), units)
            self.assertEqual(ds.variables[key + "_QC"].type, nc.NC_BYTE)
            self.assertEqual(ds.variables[key + "_QC"].data, tuple(range(10)))
        result = read_oceangliders_netcdf(raw)
        self.assertEqual(result["profile"], p)
        self.assertEqual(write_oceangliders_netcdf(result), raw)

    def test_cross_format_mark_digest(self):
        a = read_argo_netcdf(write_argo_netcdf(profile()))
        g = read_oceangliders_netcdf(write_oceangliders_netcdf(a))
        self.assertEqual(a, g)
        self.assertEqual(g["mark"], dict(status="DEGRADED", reason_code="measurement-qc", provenance=[]))
        self.assertRegex(g["digest"], r"^[0-9a-f]{64}$")
        changed = copy.deepcopy(g["profile"])
        changed["levels"][6]["measurements"][0]["qc_reason"] = "raw-qc:7"
        self.assertNotEqual(envelope(changed)["digest"], g["digest"])

    def test_sparse_levels_and_level_reasons(self):
        p = profile()
        p["levels"][1]["measurements"] = []
        p["levels"][2]["qc_reason_codes"] = ["gradient"]
        p["levels"][3]["measurements"][0]["qc_reason"] = "sensor-check"
        p["kind"] = "forecast"
        self.assertEqual(read_argo_netcdf(write_argo_netcdf(p))["profile"], p)

    def test_required_fields_and_units(self):
        for writer, reader, name in ((write_argo_netcdf, read_argo_netcdf, "TEMP"),
                                     (write_oceangliders_netcdf, read_oceangliders_netcdf, "DEPTH")):
            ds = nc.loads(writer(profile()))
            ds.variables[name].attributes["units"] = nc.chars("Pa")
            with self.assertRaisesRegex(ValueError, "units"):
                reader(nc.dumps(ds))
            del ds.variables[name]
            with self.assertRaises(ValueError):
                reader(nc.dumps(ds))

    def test_nonfinite(self):
        for writer, reader in ((write_argo_netcdf, read_argo_netcdf),
                               (write_oceangliders_netcdf, read_oceangliders_netcdf)):
            ds = nc.loads(writer(profile()))
            ds.variables["TEMP"].data = (math.inf,) + ds.variables["TEMP"].data[1:]
            with self.assertRaisesRegex(ValueError, "nonfinite"):
                reader(nc.dumps(ds))
            p = profile()
            p["levels"][0]["measurements"][0]["value"] = math.nan
            with self.assertRaisesRegex(ValueError, "nonfinite"):
                writer(p)

    def test_reject_quantity_or_datum_substitution(self):
        p = profile()
        p["levels"][0]["measurements"][0]["quantity"] = "total_pressure_dbar"
        with self.assertRaisesRegex(ValueError, "unsupported"):
            write_oceangliders_netcdf(p)
        p = profile(True)
        p["location"]["vertical_datum"] = "unknown"
        with self.assertRaisesRegex(ValueError, "datum"):
            write_oceangliders_netcdf(p)

    def test_core_digest_golden(self):
        # Sealed by the Rust normalize_vertical_profile + seal_digest implementation.
        p = dict(profile_id="cast", platform_id="float", kind="observed",
                 location=dict(lat_deg=None, lon_deg=-180.0, depth_m=None, pressure_dbar=None,
                               vertical_datum="sea_surface"),
                 timestamps=dict(observed_at=10, received_at=20, time_confidence=0.5),
                 levels=[dict(depth_m=1.0, pressure_dbar=None, level_qc="good", qc_reason_codes=["test"],
                              measurements=[dict(quantity=FIELDS["SNDV"], value=1490.0,
                                  provenance={"formula_id": "声"}, qc="not_evaluated", qc_reason="raw-qc:7")])])
        result = read_oceangliders_netcdf(write_oceangliders_netcdf(p))
        self.assertEqual(result["content_digest"], "944a833235830a5320b1578ba714105c1911879b2b4253c3bd1e8dffe89401cb")

    def test_supplied_receipt(self):
        ds = nc.loads(write_argo_netcdf(profile()))
        del ds.attributes["musubi_profile_metadata"]
        raw = nc.dumps(ds)
        self.assertIsNone(read_argo_netcdf(raw)["content_digest"])
        result = read_argo_netcdf(raw, received_at=1700000002000)
        self.assertEqual(result["profile"]["timestamps"]["received_at"], 1700000002000)
        self.assertEqual(result["content_digest"], result["digest"])
        self.assertEqual(result["digest_scheme"], "musubi-core")

    def test_invalid_mark_and_qc(self):
        p = profile()
        p["location"]["lat_deg"] = 100
        mark = read_argo_netcdf(write_argo_netcdf(p))["mark"]
        self.assertEqual(mark["status"], "INVALID")
        self.assertIn("latitude-invalid", mark["reason_code"])
        for bad in (10, -1, 1.5, True):
            with self.assertRaises(ValueError):
                qc.decode_iode(bad)
        with self.assertRaises(ValueError):
            qc.encode_iode("good", "raw-qc:7")


if __name__ == "__main__":
    unittest.main()
