"""
bgeo_reader.py — Houdini geometry cache format parser

Supports two formats:
  1. Classic bgeo V5 binary  (magic: 0x4267656F 'Bgeo')
  2. Houdini Binary JSON      (magic: \x7fNSJ)

Public entry points:
  parse_header()             — point/prim counts only (fast path)
  parse_inspect()            — rich metadata: counts, attributes, prim types, file info
  read_bgeo_clip_metadata()  — USD clip configuration for stitch workflow
"""

import re
import struct
from dataclasses import dataclass

# ── Constants ─────────────────────────────────────────────────────────────────

_V5_MAGIC = 0x4267656F   # 'Bgeo'
BJSON_MAGIC = b'\x7fNSJ'

# ── Data structures ───────────────────────────────────────────────────────────

class InvalidMagicError(Exception):
    pass


class ParseError(Exception):
    pass


@dataclass
class BgeoHeader:
    version: int
    npoints: int
    nprims: int


# ── Public entry point ────────────────────────────────────────────────────────

def parse_header(data: bytes) -> BgeoHeader:
    """
    Auto-detect format and parse the bgeo/BJSON geometry cache header.
    Returns only reliable metadata (point/prim counts).
    """
    if len(data) < 4:
        raise ParseError("data too short")

    if data[:4] == BJSON_MAGIC:
        return _parse_bjson(data)

    magic = struct.unpack_from(">I", data, 0)[0]
    if magic == _V5_MAGIC:
        return _parse_v5_binary(data)

    raise InvalidMagicError(f"unknown format magic: {data[:4].hex()}")


# ═══════════════════════════════════════════════════════════════════════════════
# BJSON parser (Houdini Binary JSON, Houdini 18+)
# ═══════════════════════════════════════════════════════════════════════════════

class _UniformArray:
    """A numeric or boolean uniform array, skipped rather than decoded."""

    __slots__ = ("count",)

    def __init__(self, count: int):
        self.count = count

    def __repr__(self) -> str:
        return f"<array:{self.count}>"


# Scalar token -> struct format. Values are little-endian; a byte-swapped
# file has a different magic and is rejected before parsing.
_SCALAR = {
    0x10: "<?",  # bool
    0x11: "<b",  # int8
    0x12: "<h",  # int16
    0x13: "<i",  # int32
    0x14: "<q",  # int64
    0x21: "<B",  # uint8
    0x22: "<H",  # uint16
    0x18: "<e",  # real16
    0x19: "<f",  # real32
    0x1a: "<d",  # real64
}

_JID_NULL = 0x00
_JID_STRING = 0x27
_JID_FALSE, _JID_TRUE = 0x30, 0x31
_JID_TOKENDEF, _JID_TOKENREF, _JID_TOKENUNDEF = 0x2b, 0x26, 0x2d
_JID_UNIFORM_ARRAY = 0x40
_JID_ARRAY_BEGIN, _JID_ARRAY_END = 0x5b, 0x5d
_JID_MAP_BEGIN, _JID_MAP_END = 0x7b, 0x7d
_JID_SEPARATORS = (0x3a, 0x2c)


class _BJsonReader:
    """Houdini binary JSON, as specified in the HDK's UT_JSONDefines.h.

    Lengths and token ids use the encoded-integer form (one byte below 0xf1,
    or 0xf2 / 0xf4 / 0xf8 followed by 2 / 4 / 8 bytes). Any malformed or
    truncated input raises ParseError; nothing is skipped silently, because
    reading on after a desync yields plausible garbage.
    """

    def __init__(self, data: bytes, pos: int = 0):
        self.data = data
        self.pos = pos
        self.strtab: dict[int, str] = {}

    def _take(self, n: int) -> bytes:
        if n < 0 or self.pos + n > len(self.data):
            raise ParseError(f"data ends at byte {len(self.data)}, needed {n} more at {self.pos}")
        chunk = self.data[self.pos: self.pos + n]
        self.pos += n
        return chunk

    def _b(self) -> int:
        return self._take(1)[0]

    def _len(self) -> int:
        first = self._b()
        if first < 0xf1:
            return first
        width = {0xf2: 2, 0xf4: 4, 0xf8: 8}.get(first)
        if width is None:
            raise ParseError(f"reserved length prefix {first:#x} at byte {self.pos - 1}")
        return int.from_bytes(self._take(width), "little")

    def _str(self) -> str:
        return self._take(self._len()).decode("utf-8", errors="replace")

    def _peek(self) -> int:
        if self.pos >= len(self.data):
            raise ParseError(f"data ends at byte {len(self.data)}")
        return self.data[self.pos]

    def read(self):
        while True:
            b = self._b()
            if b == _JID_TOKENDEF:
                sid = self._len()
                self.strtab[sid] = self._str()
            elif b == _JID_TOKENUNDEF:
                self.strtab.pop(self._len(), None)
            elif b in _JID_SEPARATORS:
                continue
            else:
                return self._value(b)

    def _value(self, b: int):
        if b == _JID_TOKENREF:
            sid = self._len()
            if sid not in self.strtab:
                raise ParseError(f"reference to undefined token {sid}")
            return self.strtab[sid]
        if b == _JID_STRING:
            return self._str()
        if b in _SCALAR:
            fmt = _SCALAR[b]
            return struct.unpack(fmt, self._take(struct.calcsize(fmt)))[0]
        if b == _JID_FALSE:
            return False
        if b == _JID_TRUE:
            return True
        if b == _JID_NULL:
            return None
        if b == _JID_ARRAY_BEGIN:
            items = []
            while self._peek_value() != _JID_ARRAY_END:
                items.append(self.read())
            self.pos += 1
            return items
        if b == _JID_MAP_BEGIN:
            d = {}
            while self._peek_value() != _JID_MAP_END:
                k = self.read()
                if not isinstance(k, str):
                    raise ParseError(f"map key is {type(k).__name__}, not a string, at byte {self.pos}")
                d[k] = self.read()
            self.pos += 1
            return d
        if b == _JID_UNIFORM_ARRAY:
            return self._uniform_array()
        raise ParseError(f"unknown BJSON token {b:#x} at byte {self.pos - 1}")

    def _peek_value(self) -> int:
        """The next token that is not a token definition or separator."""
        while True:
            b = self._peek()
            if b == _JID_TOKENDEF:
                self.pos += 1
                sid = self._len()
                self.strtab[sid] = self._str()
            elif b == _JID_TOKENUNDEF:
                self.pos += 1
                self.strtab.pop(self._len(), None)
            elif b in _JID_SEPARATORS:
                self.pos += 1
            else:
                return b

    def _uniform_array(self):
        kind = self._b()
        count = self._len()
        if kind == _JID_STRING:
            return [self._str() for _ in range(count)]
        if kind == _JID_TOKENREF:
            out = []
            for _ in range(count):
                sid = self._len()
                if sid not in self.strtab:
                    raise ParseError(f"reference to undefined token {sid}")
                out.append(self.strtab[sid])
            return out
        if kind == 0x10:
            # Booleans are packed 32 to a word.
            self._take(((count + 31) // 32) * 4)
            return _UniformArray(count)
        if kind in _SCALAR:
            self._take(count * struct.calcsize(_SCALAR[kind]))
            return _UniformArray(count)
        raise ParseError(f"uniform array of unsupported type {kind:#x}")


def _parse_bjson(data: bytes) -> BgeoHeader:
    pos = 4
    if pos < len(data) and data[pos] == ord('b'): pos += 1
    if pos >= len(data) or data[pos] != ord('['): raise ParseError("expected '['")
    pos += 1
    reader = _BJsonReader(data, pos)
    npoints = nprims = 0
    try:
        while reader._peek_value() != _JID_ARRAY_END:
            key = reader.read()
            val = reader.read()
            if key == "pointcount": npoints = int(val)
            elif key == "primitivecount": nprims = int(val)
    except (ParseError, struct.error): pass
    return BgeoHeader(version=-1, npoints=npoints, nprims=nprims)


_SUMMARY_SCOPE_MAP = {
    "point":     "point",
    "primitive": "prim",
    "vertex":    "vertex",
    "global":    "detail",
}

_SUMMARY_RE = re.compile(
    r'(\d+)\s+(point|primitive|vertex|global)\s+attributes?:\s*(.*)',
    re.IGNORECASE,
)


def _parse_attribute_summary(summary: str) -> dict[str, list[str]]:
    """Parse attribute_summary string into {scope: [name, ...]}."""
    result: dict[str, list[str]] = {s: [] for s in _SUMMARY_SCOPE_MAP.values()}
    for line in summary.splitlines():
        m = _SUMMARY_RE.search(line)
        if not m:
            continue
        scope = _SUMMARY_SCOPE_MAP[m.group(2).lower()]
        names_raw = m.group(3).strip()
        if names_raw:
            result[scope] = [n.strip() for n in names_raw.split(',') if n.strip()]
    return result


def _extract_attr_entry(entry) -> tuple:
    """Extract (name, size, storage, strings) from a BJSON attribute entry list."""
    if not isinstance(entry, list) or len(entry) < 2:
        return None, None, None, None
    meta, attr_data = entry[0], entry[1]
    if not isinstance(meta, list):
        return None, None, None, None
    try:
        name = meta[meta.index("name") + 1]
    except (ValueError, IndexError):
        return None, None, None, None
    size = storage = strings = None
    if isinstance(attr_data, list):
        try: size = attr_data[attr_data.index("size") + 1]
        except (ValueError, IndexError): pass
        try: storage = attr_data[attr_data.index("storage") + 1]
        except (ValueError, IndexError): pass
        try: strings = attr_data[attr_data.index("strings") + 1]
        except (ValueError, IndexError): pass
    # A string attribute stores int32 indices into its string table, and the
    # file reports that index storage. Its values are strings, which is what
    # callers mapping storage to a value type need.
    try:
        if meta[meta.index("type") + 1] == "string":
            storage = "string"
    except (ValueError, IndexError):
        pass
    return name, size, storage, strings


def read_bgeo_clip_metadata(data: bytes) -> dict:
    """
    Extract USD clip configuration from a decompressed BJSON buffer (after the 4-byte magic).

    Walks the BJSON top-level dict to find:
      - globalattributes: usdconfigpathprefix, usdconfigsampleframe
      - primitiveattributes: unique 'path' strings (sub-prim hierarchy)
      - pointattributes: (name, size, storage) tuples

    Returns:
        primpath      str | None   — value of usdconfigpathprefix
        sample_frame  int | None   — value of usdconfigsampleframe (converted to int)
        prim_paths    list[str]    — unique prim paths from 'path' primitive attribute
        point_attribs list[tuple]  — [(name, size, storage), ...] from pointattributes
        prim_attribs  list[tuple]  — [(name, size, storage), ...] excluding 'path'
    """
    pos = 0
    if pos < len(data) and data[pos] == ord('b'): pos += 1
    if pos >= len(data) or data[pos] != ord('['): raise ParseError("expected '['")
    pos += 1

    reader = _BJsonReader(data, pos)
    primpath = None
    sample_frame = None
    prim_paths: list[str] = []
    point_attribs: list[tuple] = []
    prim_attribs: list[tuple] = []
    vertex_attribs: list[tuple] = []
    detail_attribs: list[tuple] = []

    try:
        while reader._peek_value() != _JID_ARRAY_END:
            key = reader.read()
            val = reader.read()
            if key != "attributes":
                continue
            # val is a flat list: [section_name, section_data, ...]
            if not isinstance(val, list):
                break
            for i in range(0, len(val) - 1, 2):
                sname = val[i]
                sdata = val[i + 1]
                if not isinstance(sdata, list):
                    continue
                for entry in sdata:
                    name, size, storage, strings = _extract_attr_entry(entry)
                    if name is None:
                        continue

                    if sname in ("globalattributes", "detailattributes"):
                        if name == "usdconfigpathprefix":
                            if isinstance(strings, list) and strings:
                                primpath = strings[0]
                        elif name == "usdconfigsampleframe":
                            if isinstance(strings, list) and strings:
                                try: sample_frame = int(strings[0])
                                except (ValueError, TypeError): pass
                        elif size is not None and storage is not None:
                            detail_attribs.append((name, size, storage))
                    elif sname == "primitiveattributes":
                        if name == "path" and isinstance(strings, list):
                            prim_paths = list(dict.fromkeys(
                                s for s in strings if isinstance(s, str)
                            ))
                        elif size is not None and storage is not None:
                            prim_attribs.append((name, size, storage))
                    elif sname == "pointattributes":
                        if size is not None and storage is not None:
                            point_attribs.append((name, size, storage))
                    elif sname == "vertexattributes":
                        if size is not None and storage is not None:
                            vertex_attribs.append((name, size, storage))
            break
    except (ParseError, struct.error):
        pass

    return {
        "primpath": primpath,
        "sample_frame": sample_frame,
        "prim_paths": prim_paths,
        "point_attribs": point_attribs,
        "prim_attribs": prim_attribs,
        "vertex_attribs": vertex_attribs,
        "detail_attribs": detail_attribs,
    }


# ═══════════════════════════════════════════════════════════════════════════════
# bgeo full-metadata inspector (BJSON, single-pass)
# ═══════════════════════════════════════════════════════════════════════════════

def parse_inspect(data: bytes) -> dict:
    """
    Auto-detect format and return rich geometry metadata from the first Blosc chunk.

    Returns a JSON-serializable dict with:
      fileversion, npoints, nprims, nvertices, info, prim_types, prim_paths,
      attributes (point / prim / vertex / detail — each entry has name, size,
      storage, values where values is a list[str] for string attrs or null).
      complete / incomplete_reason — whether the whole file header was parsed.
      When it was not, attributes listed with size and storage null come from
      info.attribute_summary, and prim_types / prim_paths may be partial.
    """
    if len(data) < 4:
        raise ParseError("data too short")

    if data[:4] == BJSON_MAGIC:
        return _inspect_bjson(data)

    magic = struct.unpack_from(">I", data, 0)[0]
    if magic == _V5_MAGIC:
        h = _parse_v5_binary(data)
        return {
            "complete": False,
            "incomplete_reason": "classic bgeo V5: only point and primitive counts are read",
            "fileversion": None,
            "npoints": h.npoints,
            "nprims": h.nprims,
            "nvertices": 0,
            "info": {},
            "prim_types": [],
            "prim_paths": [],
            "attributes": {"point": [], "prim": [], "vertex": [], "detail": []},
        }

    raise InvalidMagicError(f"unknown format magic: {data[:4].hex()}")


def _inspect_bjson(data: bytes) -> dict:
    pos = 4
    if pos < len(data) and data[pos] == ord('b'): pos += 1
    if pos >= len(data) or data[pos] != ord('['): raise ParseError("expected '['")
    pos += 1

    reader = _BJsonReader(data, pos)

    fileversion: str | None = None
    npoints = nprims = nvertices = 0
    info_out: dict = {}
    prim_types: list[str] = []
    prim_paths: list[str] = []
    attribs: dict = {"point": [], "prim": [], "vertex": [], "detail": []}

    try:
        while reader._peek_value() != _JID_ARRAY_END:
            key = reader.read()
            val = reader.read()

            if key == "fileversion":
                fileversion = str(val) if val is not None else None

            elif key == "pointcount":
                npoints = int(val)
            elif key == "vertexcount":
                nvertices = int(val)
            elif key == "primitivecount":
                nprims = int(val)

            elif key == "info" and isinstance(val, dict):
                info_out = {
                    "software":          val.get("software"),
                    "date":              val.get("date"),
                    "timetocook":        val.get("timetocook"),
                    "primcount_summary": (val.get("primcount_summary") or "").strip() or None,
                    "attribute_summary": (val.get("attribute_summary") or "").strip() or None,
                }

            elif key == "attributes" and isinstance(val, list):
                for i in range(0, len(val) - 1, 2):
                    sname = val[i]
                    sdata = val[i + 1]
                    if not isinstance(sdata, list):
                        continue
                    for entry in sdata:
                        name, size, storage, strings = _extract_attr_entry(entry)
                        if name is None:
                            continue
                        values = (
                            [s for s in strings if isinstance(s, str)]
                            if isinstance(strings, list) else None
                        )
                        rec = {"name": name, "size": size, "storage": storage, "values": values}

                        if sname in ("globalattributes", "detailattributes"):
                            attribs["detail"].append(rec)
                        elif sname == "primitiveattributes":
                            if name == "path" and isinstance(strings, list):
                                prim_paths = list(dict.fromkeys(
                                    s for s in strings if isinstance(s, str)
                                ))
                            attribs["prim"].append(rec)
                        elif sname == "pointattributes":
                            attribs["point"].append(rec)
                        elif sname == "vertexattributes":
                            attribs["vertex"].append(rec)

            elif key == "primitives" and isinstance(val, list):
                seen_types: set[str] = set()
                for entry in val:
                    if not isinstance(entry, list) or not entry:
                        continue
                    meta = entry[0]
                    if not isinstance(meta, list):
                        continue
                    t: str | None = None
                    if "runtype" in meta:
                        try: t = meta[meta.index("runtype") + 1]
                        except IndexError: pass
                    elif "type" in meta:
                        try:
                            t = meta[meta.index("type") + 1]
                            if t == "run": t = None
                        except IndexError: pass
                    if t and isinstance(t, str) and t not in seen_types:
                        prim_types.append(t)
                        seen_types.add(t)

    except (ParseError, struct.error) as e:
        incomplete_reason: str | None = (
            f"parsing stopped before the end of the file header ({e}); only the "
            f"first Blosc chunk is read, so a large cache can end mid-header"
        )
    else:
        incomplete_reason = None

    # Fallback: supplement truncated attribute lists using attribute_summary.
    # Occurs when large binary arrays in the first chunk push later attr
    # definitions beyond the 1MB boundary.
    summary_str = info_out.get("attribute_summary") or ""
    if summary_str:
        summary_attrs = _parse_attribute_summary(summary_str)
        for scope in ("point", "prim", "vertex", "detail"):
            existing = {a["name"] for a in attribs[scope]}
            for name in summary_attrs.get(scope, []):
                if name not in existing:
                    attribs[scope].append(
                        {"name": name, "size": None, "storage": None, "values": None}
                    )

    return {
        "complete": incomplete_reason is None,
        "incomplete_reason": incomplete_reason,
        "fileversion": fileversion,
        "npoints": npoints,
        "nprims": nprims,
        "nvertices": nvertices,
        "info": info_out,
        "prim_types": prim_types,
        "prim_paths": prim_paths,
        "attributes": attribs,
    }


# ═══════════════════════════════════════════════════════════════════════════════
# bgeo V5 binary parser
# ═══════════════════════════════════════════════════════════════════════════════

def _parse_v5_binary(data: bytes) -> BgeoHeader:
    if len(data) < 41: raise ParseError("data too short")
    (version,) = struct.unpack_from(">i", data, 5)
    counts = struct.unpack_from(">iiii", data, 9)
    return BgeoHeader(version=version, npoints=counts[0], nprims=counts[1])
