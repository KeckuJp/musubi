"""Classic CDF-1 datasets. Numeric vectors are flat, row-major tuples; CHAR is bytes."""
import math
import struct
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

NC_BYTE, NC_CHAR, NC_SHORT, NC_INT, NC_FLOAT, NC_DOUBLE = range(1, 7)
_FORMAT = {1: "b", 2: "c", 3: "h", 4: "i", 5: "f", 6: "d"}
DEFAULT_FILL = {1: -127, 2: b"\0", 3: -32767, 4: -2147483647,
                5: 9.969209968386869e36, 6: 9.969209968386869e36}


@dataclass
class Attribute:
    type: int
    values: object


@dataclass
class Variable:
    type: int
    dimensions: tuple
    data: object
    attributes: dict = field(default_factory=dict)


@dataclass
class Dataset:
    dimensions: dict = field(default_factory=dict)  # None = unlimited
    variables: dict = field(default_factory=dict)
    attributes: dict = field(default_factory=dict)
    num_records: int = 0


def chars(value):
    return Attribute(NC_CHAR, value.encode("utf-8"))


def _fmt(t):
    if t not in _FORMAT:
        raise ValueError(f"unknown NetCDF type {t}")
    return _FORMAT[t]


def _pack(t, values):
    if t == NC_CHAR:
        if not isinstance(values, bytes):
            raise ValueError("NC_CHAR expects bytes")
        return values
    return struct.pack(f">{len(values)}{_fmt(t)}", *values)


def _unpack(t, raw):
    if t == NC_CHAR:
        return raw
    fmt = _fmt(t)
    return struct.unpack(f">{len(raw) // struct.calcsize(fmt)}{fmt}", raw)


def _uint(n):
    if not 0 <= n <= 0x7fffffff:
        raise ValueError("outside supported CDF-1 integer range")
    return struct.pack(">I", n)


def _pad(data, unit=b"\0"):
    n = -len(data) % 4
    return data + (unit * n)[:n]


def _name(name):
    encoded = name.encode("utf-8")
    if (not name or name[-1].isspace() or "/" in name or
            any(ord(c) < 32 or ord(c) == 127 for c in name) or
            (name[0].isascii() and not (name[0].isalnum() or name[0] == "_")) or
            unicodedata.normalize("NFC", name) != name):
        raise ValueError(f"invalid NetCDF name {name!r}")
    return _uint(len(encoded)) + _pad(encoded)


def _items(tag, items, encode):
    if not items:
        return bytes(8)
    return _uint(tag) + _uint(len(items)) + b"".join(
        _name(k) + encode(k, v) for k, v in items.items())


def _attributes(attrs):
    return _items(12, attrs, lambda _, a: _uint(a.type) + _uint(len(a.values))
                  + _pad(_pack(a.type, a.values)))


def _layout(ds, var):
    dims = [ds.dimensions[d] for d in var.dimensions]
    record = dims[:1] == [None]
    if None in dims[1:]:
        raise ValueError("unlimited dimension must be first")
    size = math.prod(dims[1:] if record else dims) * struct.calcsize(_fmt(var.type))
    fill = var.attributes.get("_FillValue")
    if fill and (fill.type != var.type or len(fill.values) != 1):
        raise ValueError("_FillValue must be a scalar of the variable type")
    return record, size, (size + 3) & ~3


def _check_dims(ds):
    dims = list(ds.dimensions.values())
    if dims.count(None) > 1 or any(d is not None and d <= 0 for d in dims):
        raise ValueError("invalid dimensions")
    if ds.num_records and None not in dims:
        raise ValueError("record count without unlimited dimension")


def dumps(ds):
    """Encode a fixed or unlimited-dimension dataset in insertion order."""
    _check_dims(ds)
    names = list(ds.dimensions)
    prefix = b"CDF\x01" + _uint(ds.num_records) + _items(
        10, ds.dimensions, lambda _, n: _uint(n or 0)) + _attributes(ds.attributes)
    layouts = {k: _layout(ds, v) for k, v in ds.variables.items()}
    offsets = dict.fromkeys(layouts, 0)

    def header():
        def describe(k, v):
            ids = b"".join(_uint(names.index(d)) for d in v.dimensions)
            return (_uint(len(v.dimensions)) + ids + _attributes(v.attributes)
                    + _uint(v.type) + _uint(layouts[k][2]) + _uint(offsets[k]))
        return prefix + _items(11, ds.variables, describe)

    start = len(header())
    fixed = bytearray()
    records = {}
    for k, var in ds.variables.items():
        record, size, padded = layouts[k]
        raw = _pack(var.type, var.data)
        if len(raw) != size * (ds.num_records if record else 1):
            raise ValueError(f"{k}: dimension/data length mismatch")
        fill = var.attributes.get("_FillValue")
        unit = _pack(var.type, fill.values if fill else
                     (b"\0" if var.type == NC_CHAR else (DEFAULT_FILL[var.type],)))
        if record:
            records[k] = (raw, size, unit)
        else:
            offsets[k] = start + len(fixed)
            fixed.extend(_pad(raw, unit))
    offset = start + len(fixed)
    for k in records:
        offsets[k] = offset
        offset += layouts[k][2]
    body = bytearray(fixed)
    if records:
        for i in range(ds.num_records):
            for raw, size, unit in records.values():
                slab = raw[i * size:(i + 1) * size]
                body.extend(_pad(slab, unit) if len(records) > 1 else slab)
    return header() + body


class _Reader:
    def __init__(self, data):
        self.data = data
        self.pos = 0

    def take(self, size):
        end = self.pos + size
        if end > len(self.data):
            raise ValueError("truncated NetCDF file")
        value = self.data[self.pos:end]
        self.pos = end
        return value

    def uint(self):
        return struct.unpack(">I", self.take(4))[0]

    def padded(self, n):
        raw = self.take(n)
        self.take(-n % 4)
        return raw

    def items(self, tag, decode):
        actual, count = self.uint(), self.uint()
        if (actual, count) == (0, 0):
            return {}
        if actual != tag:
            raise ValueError("invalid NetCDF list tag")
        items = {}
        for _ in range(count):
            name = self.padded(self.uint()).decode("utf-8")
            _name(name)
            if name in items:
                raise ValueError(f"duplicate {name}")
            items[name] = decode()
        return items

    def attribute(self):
        t, n = self.uint(), self.uint()
        return Attribute(t, _unpack(t, self.padded(n * struct.calcsize(_fmt(t)))))


def loads(data):
    """Decode a complete CDF-1 or CDF-2 file, including interleaved record variables."""
    r = _Reader(data)
    magic = r.take(4)
    if magic not in (b"CDF\x01", b"CDF\x02"):
        raise ValueError("expected NetCDF-3 classic magic")
    ds = Dataset(num_records=r.uint())
    if ds.num_records == 0xffffffff:
        raise ValueError("streaming record count unsupported")
    ds.dimensions = r.items(10, lambda: r.uint() or None)
    _check_dims(ds)
    ds.attributes = r.items(12, r.attribute)
    names = list(ds.dimensions)

    record_vsizes = []

    def describe():
        ids = [r.uint() for _ in range(r.uint())]
        if any(i >= len(names) for i in ids):
            raise ValueError("invalid dimension ID")
        attrs = r.items(12, r.attribute)
        var = Variable(r.uint(), tuple(names[i] for i in ids), (), attrs)
        record, size, padded = _layout(ds, var)
        vsize = r.uint()
        if record:
            record_vsizes.append((vsize, size, padded))
        elif vsize != padded:
            raise ValueError("invalid variable size")
        offset = int.from_bytes(r.take(8 if magic == b"CDF\x02" else 4), "big")
        return var, record, size, padded, offset

    headers = r.items(11, describe)
    for vsize, size, padded in record_vsizes:
        # scipy also emits the unpadded vsize for a single record variable.
        if vsize != padded and not (len(record_vsizes) == 1 and vsize == size):
            raise ValueError("invalid record variable size")
    ranges = []
    records = []
    for var, record, size, padded, start in headers.values():
        if start < r.pos or start % 4:
            raise ValueError("invalid variable offset")
        if record:
            records.append((start, padded, size))
        else:
            ranges.append((start, start + padded))
    if records:
        first = records[0][0]
        stride = sum(padded for _, padded, _ in records)
        if len(records) == 1:
            stride = records[0][2]
        cursor = first
        for start, padded, _ in records:
            if start != cursor:
                raise ValueError("invalid record layout")
            cursor += padded
        if any(end > first for _, end in ranges):
            raise ValueError("record section overlaps fixed data")
        ranges.append((first, first + ds.num_records * stride))
    end = r.pos
    for start, stop in sorted(ranges):
        if start < end or stop > len(data):
            raise ValueError("overlapping or truncated data")
        end = stop
    for k, (var, record, size, _, start) in headers.items():
        if record:
            raw = b"".join(data[i:i + size] for i in
                           range(start, start + stride * ds.num_records, stride))
        else:
            raw = data[start:start + size]
        var.data = _unpack(var.type, raw)
        ds.variables[k] = var
    return ds


def read(source):
    return loads(source if isinstance(source, bytes) else Path(source).read_bytes())


def write(ds, path=None):
    data = dumps(ds)
    if path is not None:
        Path(path).write_bytes(data)
    return data
