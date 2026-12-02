"""Dual wire encodings of the profile QC vocabulary."""

FLAGS = ("good", "probably_good", "probably_bad", "bad", "changed", "interpolated",
         "missing", "not_evaluated")
_CODES = {0: "not_evaluated", 1: "good", 2: "probably_good", 3: "probably_bad",
          4: "bad", 5: "changed", 8: "interpolated", 9: "missing"}
_INVERSE = {flag: code for code, flag in _CODES.items()}


def decode_iode(code):
    if type(code) is not int or not 0 <= code <= 9:
        raise ValueError(f"invalid IODE QC: {code!r}")
    if code not in _CODES:
        return "not_evaluated", f"raw-qc:{code}"
    return _CODES[code], None


def encode_iode(flag, reason=None):
    if reason in ("raw-qc:6", "raw-qc:7"):
        if flag != "not_evaluated":
            raise ValueError("raw QC conflicts with normalized flag")
        return int(reason[-1])
    if flag not in _INVERSE:
        raise ValueError(f"unknown quality flag {flag!r}")
    return _INVERSE[flag]


def decode_argo(code):
    if isinstance(code, str):
        code = code.encode("ascii")
    if not isinstance(code, bytes) or len(code) != 1 or not code.isdigit():
        raise ValueError(f"invalid Argo QC: {code!r}")
    return decode_iode(int(code))


def encode_argo(flag, reason=None):
    return str(encode_iode(flag, reason)).encode("ascii")
