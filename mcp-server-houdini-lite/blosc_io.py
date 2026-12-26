"""
blosc_io.py — Random access to the bytes of a Houdini geometry cache

A .bgeo.sc file is a sequence of independently compressed Blosc chunks with an
index at the end. BgeoStream reads the index and then decompresses only the
chunks the parser touches, so a header that spans a multi-GB file costs a few
chunks rather than the whole file.
"""

import struct
from itertools import pairwise
from pathlib import Path

import blosc

SCF_HEADER_MAGIC = b"scf1"
SCF_FOOTER_MAGIC = b"1fcs"
SCF_HEADER_SIZE = 12
_SCF_TAIL_SIZE = 12  # int64 index size + footer magic
_MAX_CHUNK_SIZE = 256 * 1024 * 1024

_PLAIN_MAGICS = (b"\x7fNSJ", b"Bgeo")
_PLAIN_CHUNK_SIZE = 1_048_576


class BloscDecompressError(Exception):
    pass


class BgeoStream:
    """The uncompressed bytes of a cache, indexed and sliced like bytes.

    Reads .bgeo.sc and uncompressed .bgeo files. Use as a context manager.
    """

    def __init__(self, path):
        path = Path(path)
        if not path.exists():
            raise FileNotFoundError(f"file not found: {path}")
        self._file = open(path, "rb")
        try:
            magic = self._file.read(4)
            size = self._file.seek(0, 2)
            if magic == SCF_HEADER_MAGIC:
                self._open_scf(size)
            elif magic in _PLAIN_MAGICS:
                self._open_plain(size)
            else:
                self._open_single_blosc()
        except BaseException:
            self._file.close()
            raise

    def __enter__(self) -> "BgeoStream":
        return self

    def __exit__(self, *exc_info) -> None:
        self._file.close()

    def _open_scf(self, size: int) -> None:
        """Read the chunk index written at the end of the file.

        Layout, all big-endian int64: the end offset of every chunk but the
        last, relative to the end of the header; the uncompressed chunk size;
        the uncompressed size of the last chunk; the byte size of these
        entries. The footer magic follows.
        """
        self._file.seek(max(0, size - _SCF_TAIL_SIZE))
        tail = self._file.read(_SCF_TAIL_SIZE)
        if tail[-4:] != SCF_FOOTER_MAGIC:
            raise BloscDecompressError("file is truncated: the chunk index at its end is missing")
        index_size = struct.unpack(">q", tail[:8])[0]
        index_start = size - _SCF_TAIL_SIZE - index_size
        if index_size < 16 or index_size % 8 or index_start < SCF_HEADER_SIZE:
            raise BloscDecompressError(f"implausible chunk index size: {index_size}")
        self._file.seek(index_start)
        *ends, chunk_size, last_size = struct.unpack(
            f">{index_size // 8}q", self._file.read(index_size)
        )
        if not 0 < last_size <= chunk_size <= _MAX_CHUNK_SIZE:
            raise BloscDecompressError(f"implausible chunk size: {chunk_size}")

        self._compressed = True
        self._chunk_size = chunk_size
        self._size = chunk_size * len(ends) + last_size
        self._offsets = [SCF_HEADER_SIZE, *(SCF_HEADER_SIZE + end for end in ends), index_start]
        if any(start >= end for start, end in pairwise(self._offsets)):
            raise BloscDecompressError("implausible chunk offsets: the chunk index is damaged")
        self._load(0)

    def _open_plain(self, size: int) -> None:
        self._compressed = False
        self._chunk_size = _PLAIN_CHUNK_SIZE
        self._size = size
        self._offsets = [*range(0, size, _PLAIN_CHUNK_SIZE), size]
        self._load(0)

    def _open_single_blosc(self) -> None:
        """Older Houdini versions wrote one bare Blosc buffer."""
        self._file.seek(0)
        try:
            self._chunk = blosc.decompress(self._file.read(4 * 1_048_576))
        except Exception as e:
            raise BloscDecompressError(f"blosc failed: {e}") from e
        self._chunk_start = 0
        self._size = self._chunk_size = len(self._chunk)

    def _load(self, index: int) -> None:
        start, end = self._offsets[index], self._offsets[index + 1]
        self._file.seek(start)
        data = self._file.read(end - start)
        if self._compressed:
            try:
                data = blosc.decompress(data)
            except Exception as e:
                raise BloscDecompressError(f"blosc failed on chunk {index}: {e}") from e
        expected = min(self._chunk_size, self._size - index * self._chunk_size)
        if len(data) != expected:
            raise BloscDecompressError(
                f"chunk {index} holds {len(data)} bytes, the index says {expected}"
            )
        self._chunk = data
        self._chunk_start = index * self._chunk_size

    def __len__(self) -> int:
        return self._size

    def __getitem__(self, key):
        if isinstance(key, slice):
            start, stop, _ = key.indices(self._size)
            return self._read(start, stop)
        offset = key - self._chunk_start
        if not 0 <= offset < len(self._chunk):
            if not 0 <= key < self._size:
                raise IndexError(key)
            self._load(key // self._chunk_size)
            offset = key - self._chunk_start
        return self._chunk[offset]

    def _read(self, start: int, stop: int) -> bytes:
        parts = []
        while start < stop:
            offset = start - self._chunk_start
            if not 0 <= offset < len(self._chunk):
                self._load(start // self._chunk_size)
                offset = start - self._chunk_start
            part = self._chunk[offset: offset + stop - start]
            parts.append(part)
            start += len(part)
        return parts[0] if len(parts) == 1 else b"".join(parts)
