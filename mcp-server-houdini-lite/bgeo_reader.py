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

import array
import re
import struct
from dataclasses import dataclass
from itertools import chain, repeat
from typing import NamedTuple

# ── Constants ─────────────────────────────────────────────────────────────────

_V5_MAGIC = 0x4267656F   # 'Bgeo'
BJSON_MAGIC = b'\x7fNSJ'

# ── Data structures ───────────────────────────────────────────────────────────

class InvalidMagicError(Exception):
    pass


class ParseError(Exception):
    pass


class _BudgetSpent(Exception):
    """The reader has read as many values as it was allowed to."""


@dataclass
class BgeoHeader:
    version: int
    npoints: int
    nprims: int


class BgeoAttrib(NamedTuple):
    """One attribute definition from a cache header.

    kind is the file's attribute type: "numeric", "string", "arraydata",
    "stringarray" or "dict". role is the numeric type info ("point", "vector",
    "color", ...), None when the attribute carries none.
    """
    name: str
    size: int
    storage: str
    kind: str = "numeric"
    role: str | None = None


# ── Public entry point ────────────────────────────────────────────────────────
#
# Every parser takes the uncompressed cache from its first byte: plain bytes, or
# a blosc_io.BgeoStream, which decompresses only what is read.

def parse_header(data) -> BgeoHeader:
    """
    Auto-detect format and parse the bgeo/BJSON geometry cache header.
    Returns only reliable metadata (point/prim counts).
    """
    if len(data) < 4:
        raise ParseError("data too short")

    if data[:4] == BJSON_MAGIC:
        return _parse_bjson(data)

    magic = struct.unpack(">I", data[:4])[0]
    if magic == _V5_MAGIC:
        return _parse_v5_binary(data[:41])

    raise InvalidMagicError(f"unknown format magic: {data[:4].hex()}")


# ═══════════════════════════════════════════════════════════════════════════════
# BJSON parser (Houdini Binary JSON, Houdini 18+)
# ═══════════════════════════════════════════════════════════════════════════════

class _UniformArray:
    """A numeric or boolean uniform array, skipped rather than decoded."""

    __slots__ = ("count", "kind", "start")

    def __init__(self, count: int, kind: int, start: int):
        self.count = count
        self.kind = kind
        self.start = start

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

    def __init__(self, data, pos: int = 0):
        self.data = data
        self.size = len(data)
        self.pos = pos
        self.strtab: dict[int, str] = {}
        self.budget: int | None = None  # values left to read, None for no limit

    def _skip(self, n: int) -> None:
        if self.pos + n > self.size:
            raise ParseError(f"data ends at byte {self.size}, needed {n} more at {self.pos}")
        self.pos += n

    def _take(self, n: int) -> bytes:
        start = self.pos
        self._skip(n)
        return self.data[start: start + n]

    def _b(self) -> int:
        byte = self._peek()
        self.pos += 1
        return byte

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
        if self.pos >= self.size:
            raise ParseError(f"data ends at byte {self.size}")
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
        if self.budget is not None:
            self.budget -= 1
            if self.budget < 0:
                raise _BudgetSpent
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

    def enter_array(self) -> None:
        if self._peek_value() != _JID_ARRAY_BEGIN:
            raise ParseError(f"expected an array at byte {self.pos}")
        self.pos += 1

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
        start = self.pos
        if kind == 0x10:
            # Booleans are packed 32 to a word.
            self._skip(((count + 31) // 32) * 4)
            return _UniformArray(count, kind, start)
        if kind in _SCALAR:
            self._skip(count * struct.calcsize(_SCALAR[kind]))
            return _UniformArray(count, kind, start)
        raise ParseError(f"uniform array of unsupported type {kind:#x}")


def _open_bjson(data) -> _BJsonReader:
    """A reader placed at the first key of the file's top-level array."""
    pos = 4
    if data[pos: pos + 1] == b"b":
        pos += 1
    if data[pos: pos + 1] != b"[":
        raise ParseError("expected '['")
    return _BJsonReader(data, pos + 1)


def _element_count(key: str, value) -> int:
    if not isinstance(value, int):
        raise ParseError(f"{key} is not a number: {value!r}")
    return value


def _parse_bjson(data) -> BgeoHeader:
    reader = _open_bjson(data)
    counts: dict[str, int] = {}
    while len(counts) < 2 and reader._peek_value() != _JID_ARRAY_END:
        key = reader.read()
        val = reader.read()
        if key in ("pointcount", "primitivecount"):
            counts[key] = _element_count(key, val)
    return BgeoHeader(
        version=-1,
        npoints=counts.get("pointcount", 0),
        nprims=counts.get("primitivecount", 0),
    )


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


def _pairs(items) -> dict:
    """The [key, value, key, value, ...] lists BJSON uses for small records."""
    if not isinstance(items, list):
        return {}
    return {k: v for k, v in zip(items[::2], items[1::2]) if isinstance(k, str)}


def _extract_attr_entry(entry) -> tuple[BgeoAttrib, list | None, object] | None:
    """Extract (attribute, string table, stored values) from an attribute entry."""
    if not isinstance(entry, list) or len(entry) < 2:
        return None
    meta, data = _pairs(entry[0]), _pairs(entry[1])
    if "name" not in meta:
        return None
    kind = meta.get("type", "numeric")
    options = meta.get("options")
    role = options.get("type", {}).get("value") if isinstance(options, dict) else None
    # A string attribute stores int32 indices into its string table, and the
    # file reports that index storage. Its values are strings, which is what
    # callers mapping storage to a value type need.
    storage = "string" if kind in ("string", "stringarray") else data.get("storage")
    size = data.get("size")
    if not isinstance(size, int) or not isinstance(storage, str):
        raise ParseError(f"attribute {meta['name']!r} has no size or storage")
    strings = data.get("strings")
    return (
        BgeoAttrib(meta["name"], size, storage, kind, role),
        strings if isinstance(strings, list) else None,
        data.get("indices", data.get("values")),
    )


def _string_indices(data, name: str, stored, count: int) -> array.array:
    """The string table index of each of `count` elements, -1 where it has none.

    Values are stored in pages, and a page of equal ones as a single value. See
    _rawPageDataToTupleArray in the hgeo.py that ships with Houdini.
    """
    fields = _pairs(stored)
    raw, page_size = fields.get("rawpagedata"), fields.get("pagesize")
    if not isinstance(raw, _UniformArray) or raw.kind != 0x13 or not page_size or fields.get("size") != 1:
        raise ParseError(f"attribute {name!r} does not store one string per element in pages")
    values = array.array("i", data[raw.start: raw.start + 4 * raw.count])

    flags = (fields.get("constantpageflags") or [None])[0]
    if isinstance(flags, _UniformArray):
        # Booleans are packed 32 to a word, the first one in the lowest bit.
        constant = int.from_bytes(data[flags.start: flags.start + (flags.count + 31) // 32 * 4], "little")
        packed, values, pos = values, array.array("i"), 0
        for page in range(flags.count):
            length = min(page_size, count - len(values))
            if constant >> page & 1:
                values.extend(packed[pos: pos + 1] * length)
                pos += 1
            else:
                values.extend(packed[pos: pos + length])
                pos += length
    if len(values) != count:
        raise ParseError(f"attribute {name!r} has {len(values)} values for {count} elements")
    return values


def _read_parts(data, runs: list[tuple[str, int]], columns: list[tuple[str, list, object]]) -> list[tuple[str, str]]:
    """The distinct (name, type) pairs of the elements, in order of appearance.

    An element is named by the first of the columns, (attribute, string table,
    stored values), in which it has a string, and "" when there is none.
    """
    types = list(dict.fromkeys(kind for kind, _ in runs))
    if not columns:
        return [("", kind) for kind in types]
    count = sum(n for _, n in runs)
    indices = [_string_indices(data, name, stored, count) for name, _, stored in columns]
    kinds = repeat(types[0]) if len(types) == 1 else chain.from_iterable(repeat(k, n) for k, n in runs)
    parts: dict[tuple[str, str], None] = {}
    for *row, kind in dict.fromkeys(zip(*indices, kinds)):
        strings = (table[i] for (_, table, _), i in zip(columns, row) if 0 <= i < len(table))
        parts[next(filter(None, strings), ""), kind] = None
    return list(parts)


# Houdini abbreviates the run types it writes for consecutive primitives.
_PRIM_TYPE_NAMES = {"p_r": "Polygon", "c_r": "PolygonCurve", "t_r": "Tetrahedron"}

# Polygons and volumes are mostly numeric arrays, which are skipped, but packed
# primitives are records, and a cache can hold millions of them.
_MAX_PRIM_VALUES = 100_000


def _read_prim_runs(reader: _BJsonReader, runs: list[tuple[str, int]]) -> None:
    """Append (type, how many) to runs for each entry of the primitives section,
    which lists the primitives in order."""
    reader.enter_array()
    while reader._peek_value() != _JID_ARRAY_END:
        reader.enter_array()
        definition = _pairs(reader.read())
        name = definition.get("runtype", definition.get("type"))
        if not isinstance(name, str):
            raise ParseError(f"primitive without a type at byte {reader.pos}")
        name = _PRIM_TYPE_NAMES.get(name, name)
        runs.append((name, 1))
        if "runtype" in definition:
            count = 0
            reader.enter_array()
            while reader._peek_value() != _JID_ARRAY_END:
                reader.read()
                count += 1
            reader.pos += 1
        else:
            count = _pairs(reader.read()).get("n_p", 1)
        runs[-1] = (name, count)
        while reader._peek_value() != _JID_ARRAY_END:
            reader.read()
        reader.pos += 1
    reader.pos += 1


def _read_prim_types(reader: _BJsonReader) -> tuple[list[str], bool]:
    """Distinct primitive types in the primitives section, and whether all of
    it was read. When not, the reader is left inside the section."""
    runs: list[tuple[str, int]] = []
    reader.budget = _MAX_PRIM_VALUES
    try:
        _read_prim_runs(reader, runs)
        complete = True
    except _BudgetSpent:
        complete = False
    reader.budget = None
    return list(dict.fromkeys(name for name, _ in runs)), complete


_ATTRIB_SECTIONS = {
    "pointattributes":     "point",
    "primitiveattributes": "prim",
    "vertexattributes":    "vertex",
    "globalattributes":    "detail",
    "detailattributes":    "detail",
}


def _iter_attribs(sections):
    """Yield (scope, attribute, string table, stored values) from the attributes
    section, a flat [section name, entries, ...] list."""
    if not isinstance(sections, list):
        return
    for section, entries in zip(sections[::2], sections[1::2]):
        if not isinstance(section, str):
            raise ParseError(f"attribute section without a name: {section!r}")
        scope = _ATTRIB_SECTIONS.get(section)
        if scope is None or not isinstance(entries, list):
            continue
        for entry in entries:
            extracted = _extract_attr_entry(entry)
            if extracted is not None:
                yield scope, *extracted


def _unique_strings(strings: list | None) -> list[str]:
    return list(dict.fromkeys(s for s in strings or [] if isinstance(s, str)))


# usdconfig* detail attributes that decide what read_bgeo_clip_metadata returns.
_USED_OPTIONS = {"usdconfigpathprefix", "usdconfigsampleframe", "usdconfigpathattr"}


def read_bgeo_clip_metadata(data, with_parts: bool = True) -> dict:
    """
    Extract USD clip configuration from an uncompressed BJSON cache.

    Without with_parts, prim_types and parts stay empty. They take reading the
    primitives and a value per element, which a scan over many files can skip.

    Returns:
        npoints       int
        nprims        int
        path_prefix   str | None   — value of usdconfigpathprefix as stored
        sample_frame_text str | None — value of usdconfigsampleframe as stored,
                                     None when it is absent or not a string
                                     attribute, which Houdini ignores
        sample_frame  int | None   — the same value when it is a whole number
        prim_types    list[str]    — distinct primitive types, e.g. "Polygon"
        nvertices     int
        parts         list[(str, str)] — distinct (name, primitive type) pairs,
                                     in order of appearance. An element is named
                                     by the first attribute it has a value for
                                     ('path', then 'name', unless
                                     usdconfigpathattr says otherwise), or "".
                                     Without primitives the elements are the
                                     points, of type "Point"
        other_options list[str]    — usdconfig* attributes not covered above
        point_attribs, prim_attribs, vertex_attribs, detail_attribs
                      list[BgeoAttrib] — without usdconfig* and the attributes
                                     that name prims

    Raises:
        ParseError — the header is malformed or ends early. A partial answer
                     would send the stitcher to the wrong prims.
    """
    if data[:4] != BJSON_MAGIC:
        raise ParseError(f"not a Houdini binary JSON cache: {data[:4].hex()}")
    reader = _open_bjson(data)
    npoints = nprims = nvertices = 0
    config: dict[str, str] = {}
    entries: list = []
    runs: list[tuple[str, int]] = []
    attribs: dict[str, list[BgeoAttrib]] = {"point": [], "prim": [], "vertex": [], "detail": []}

    while reader._peek_value() != _JID_ARRAY_END:
        key = reader.read()
        if key == "primitives":
            # Everything the stitcher needs comes before the end of this section.
            if with_parts:
                _read_prim_runs(reader, runs)
            break
        val = reader.read()
        if key == "pointcount":
            npoints = _element_count(key, val)
        elif key == "primitivecount":
            nprims = _element_count(key, val)
        elif key == "vertexcount":
            nvertices = _element_count(key, val)
        elif key == "attributes":
            entries = list(_iter_attribs(val))

    options = [a.name for scope, a, _, _ in entries if scope == "detail" and a.name.startswith("usdconfig")]
    for scope, attrib, strings, _ in entries:
        if scope == "detail" and attrib.name in options and attrib.kind == "string":
            config[attrib.name] = (_unique_strings(strings) or [""])[0]

    path_names = re.split(r"[,\s]+", config.get("usdconfigpathattr") or "path,name")
    columns = {}
    for scope, attrib, strings, values in entries:
        if attrib.name in path_names:
            if attrib.kind == "string" and scope == ("prim" if nprims else "point"):
                columns[attrib.name] = (attrib.name, strings or [], values)
        elif not (scope == "detail" and attrib.name in options):
            attribs[scope].append(attrib)

    parts = []
    if with_parts:
        if sum(n for _, n in runs) != nprims:
            raise ParseError(f"the primitives section does not hold the {nprims} primitives of the header")
        parts = _read_parts(
            data, runs or [("Point", npoints)], [columns[n] for n in path_names if n in columns]
        )

    frame_text = config.get("usdconfigsampleframe")
    try:
        frame = float(frame_text) if frame_text is not None else None
    except ValueError:
        frame = None
    return {
        "npoints": npoints,
        "nprims": nprims,
        "nvertices": nvertices,
        "path_prefix": config.get("usdconfigpathprefix"),
        "sample_frame_text": frame_text,
        "sample_frame": int(frame) if frame is not None and frame.is_integer() else None,
        "prim_types": list(dict.fromkeys(name for name, _ in runs)),
        "parts": parts,
        "other_options": [n for n in options if n not in _USED_OPTIONS],
        "point_attribs": attribs["point"],
        "prim_attribs": attribs["prim"],
        "vertex_attribs": attribs["vertex"],
        "detail_attribs": attribs["detail"],
    }


# ═══════════════════════════════════════════════════════════════════════════════
# bgeo full-metadata inspector (BJSON, single-pass)
# ═══════════════════════════════════════════════════════════════════════════════

def parse_inspect(data) -> dict:
    """
    Auto-detect format and return rich geometry metadata from the file header.

    Returns a JSON-serializable dict with:
      fileversion, npoints, nprims, nvertices, info, prim_types, prim_paths,
      attributes (point / prim / vertex / detail — each entry has name, size,
      storage, values where values is a list[str] for string attrs or null).
      complete / incomplete_reason — whether the whole file was walked.
      When it was not, attributes listed with size and storage null come from
      info.attribute_summary, and prim_types / prim_paths may be partial.
    """
    if len(data) < 4:
        raise ParseError("data too short")

    if data[:4] == BJSON_MAGIC:
        return _inspect_bjson(data)

    magic = struct.unpack(">I", data[:4])[0]
    if magic == _V5_MAGIC:
        h = _parse_v5_binary(data[:41])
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


def _inspect_bjson(data) -> dict:
    reader = _open_bjson(data)

    fileversion: str | None = None
    npoints = nprims = nvertices = 0
    info_out: dict = {}
    prim_types: list[str] = []
    prim_paths: list[str] = []
    attribs: dict = {"point": [], "prim": [], "vertex": [], "detail": []}
    incomplete_reason: str | None = None

    try:
        while reader._peek_value() != _JID_ARRAY_END:
            key = reader.read()
            if key == "primitives":
                prim_types, all_read = _read_prim_types(reader)
                if not all_read:
                    incomplete_reason = (
                        "too many primitive records to read them all, so prim_types "
                        "may be partial; info.primcount_summary counts every primitive"
                    )
                    break
                continue
            val = reader.read()

            if key == "fileversion":
                fileversion = str(val) if val is not None else None

            elif key == "pointcount":
                npoints = _element_count(key, val)
            elif key == "vertexcount":
                nvertices = _element_count(key, val)
            elif key == "primitivecount":
                nprims = _element_count(key, val)

            elif key == "info" and isinstance(val, dict):
                info_out = {
                    "software":          val.get("software"),
                    "date":              val.get("date"),
                    "timetocook":        val.get("timetocook"),
                    "primcount_summary": (val.get("primcount_summary") or "").strip() or None,
                    "attribute_summary": (val.get("attribute_summary") or "").strip() or None,
                }

            elif key == "attributes":
                for scope, attrib, strings, _ in _iter_attribs(val):
                    if scope == "prim" and attrib.name == "path" and strings is not None:
                        prim_paths = _unique_strings(strings)
                    attribs[scope].append({
                        "name": attrib.name,
                        "size": attrib.size,
                        "storage": attrib.storage,
                        "values": (
                            [s for s in strings if isinstance(s, str)]
                            if strings is not None else None
                        ),
                    })

    except (ParseError, struct.error) as e:
        incomplete_reason = f"parsing stopped before the end of the file ({e})"

    # Fallback: supplement an attribute list cut short using attribute_summary.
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
