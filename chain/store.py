"""The chain in memory: recent blocks whole, older ones on disk.

A block with jobs is ~135 KB as Python objects (post-quantum signatures), so
a node that keeps all of them grows by ~190 MB a day. `BlockList` behaves like
the list of blocks it replaces, but a block that is in the block log, and is
not among the last `keep`, is dropped from memory and read back from the log
when someone asks for it. What stays for each block is its height, its hash
and a small digest (work, coins minted, votes), so nothing that walks the
whole chain has to read the whole log.

Nothing is written twice: an old block is a position in the log the node keeps
anyway. The log's file stays open while a block points into it, so replacing
the log (a reorg, pruning) can't pull a block from under a reader.

Slices share their blocks with the list they came from, so taking one copies
no block: use `blocks[:]`, not `list(blocks)`, for a snapshot.
"""

from __future__ import annotations

import json
import os
import zlib
from collections.abc import Callable, Iterable, Iterator, MutableSequence
from pathlib import Path
from typing import Any, NamedTuple

# Reading at an offset needs os.pread. Windows has none, and there an open log
# could not be replaced either: a node on Windows keeps every block in memory.
CAN_SPILL = hasattr(os, "pread")

KEEP_FIRST = 2  # genesis and block 1 (it names the chain) never leave memory

_CHUNK = 1 << 20


class LogFile:
    """A block log open for reading, for as long as any block points into it."""

    def __init__(self, fd: int, gz: bool) -> None:
        self.fd, self.gz = fd, gz
        st = os.fstat(fd)
        self.key = (st.st_dev, st.st_ino)

    @classmethod
    def open(cls, path: str | os.PathLike[str], gz: bool) -> "LogFile":
        return cls(os.open(path, os.O_RDONLY), gz)

    def __deepcopy__(self, memo: Any) -> "LogFile":
        return self  # one owner: a second one would close the file under the first

    __copy__ = lambda self: self  # noqa: E731

    def __del__(self) -> None:
        try:
            os.close(self.fd)
        except (AttributeError, OSError):
            pass


class Ref(NamedTuple):
    """Where a block is: one gzip member, or one line, of a log."""

    file: LogFile
    offset: int
    length: int

    def raw(self) -> bytes:
        out = b""
        while len(out) < self.length:
            part = os.pread(self.file.fd, self.length - len(out), self.offset + len(out))
            if not part:
                raise OSError(f"the block log ends inside the block at byte {self.offset}")
            out += part
        return out

    def text(self) -> bytes:
        data = self.raw()
        return (zlib.decompress(data, wbits=31) if self.file.gz else data).strip()


class _Slot:
    """One block: in memory (`block`), on disk (`ref`), or both. The header
    fields are only read once `block` is gone: until then the block answers."""

    __slots__ = ("block", "ref", "height", "hash", "digest")

    def __init__(self, block: Any = None, ref: Ref | None = None) -> None:
        self.block, self.ref = block, ref
        self.height = self.hash = self.digest = None

    def note(self, block: dict[str, Any], digest_of: Callable[[dict[str, Any]], Any] | None) -> None:
        self.height, self.hash = block.get("height"), block.get("hash")
        try:
            self.digest = digest_of(block) if digest_of else None
        except (AttributeError, KeyError, TypeError, ValueError):
            self.digest = None  # malformed, so not checked yet: whoever needs it works it out and fails there

    def load(self) -> dict[str, Any]:
        block = self.block  # read once: another thread may be dropping it
        return block if block is not None else json.loads(self.ref.text())


class BlockList(MutableSequence):
    """A list of blocks, indexed by height, whose old blocks live on disk."""

    def __init__(self, blocks: Iterable[Any] = (), *, keep: int = 256,
                 digest_of: Callable[[dict[str, Any]], Any] | None = None) -> None:
        self.keep = max(4, int(keep))
        self.digest_of = digest_of
        self._slots: list[_Slot] = self._slots_of(blocks)
        self._trimmed = KEEP_FIRST  # every slot from KEEP_FIRST up to here has been looked at

    @staticmethod
    def _slots_of(blocks: Iterable[Any]) -> list[_Slot]:
        return list(blocks._slots) if isinstance(blocks, BlockList) else [_Slot(b) for b in blocks]

    def _like(self, slots: list[_Slot]) -> "BlockList":
        out = BlockList(keep=self.keep, digest_of=self.digest_of)
        out._slots = slots
        return out

    def _is_recent(self, i: int) -> bool:
        return i < KEEP_FIRST or i >= len(self._slots) - self.keep

    def _trim(self) -> None:
        """Drop from memory the blocks that are on disk and no longer recent."""
        end = len(self._slots) - self.keep
        while self._trimmed < end:
            s = self._slots[self._trimmed]
            if s.ref is not None and s.block is not None:
                s.note(s.block, self.digest_of)
                s.block = None
            self._trimmed += 1

    # -- the list it replaces

    def __len__(self) -> int:
        return len(self._slots)

    def __getitem__(self, i: Any) -> Any:
        if isinstance(i, slice):
            return self._like(self._slots[i])
        s = self._slots[i]
        block = s.load()
        if s.block is None and self._is_recent(i if i >= 0 else i + len(self._slots)):
            s.block = block
        return block

    def __iter__(self) -> Iterator[Any]:
        for s in list(self._slots):
            yield s.load()

    def __setitem__(self, i: Any, value: Any) -> None:
        if isinstance(i, slice):
            self._slots[i] = self._slots_of(value)
            self._trimmed = KEEP_FIRST
            self._trim()
        else:
            self._slots[i] = _Slot(value)  # stays in memory until put_on_disk says where it is

    def __delitem__(self, i: Any) -> None:
        del self._slots[i]
        self._trimmed = KEEP_FIRST

    def insert(self, i: int, value: Any) -> None:
        self._slots.insert(i, _Slot(value))
        self._trimmed = KEEP_FIRST

    def append(self, block: Any, ref: Ref | None = None) -> None:
        self._slots.append(_Slot(block, ref))
        self._trim()

    def extend(self, blocks: Iterable[Any]) -> None:
        self._slots.extend(self._slots_of(blocks))
        self._trim()

    def clear(self) -> None:
        self._slots.clear()
        self._trimmed = KEEP_FIRST

    def __add__(self, blocks: Iterable[Any]) -> "BlockList":
        return self._like(self._slots + self._slots_of(blocks))

    def __eq__(self, other: Any) -> bool:
        if not isinstance(other, (list, BlockList)):
            return NotImplemented
        return len(self) == len(other) and all(a == b for a, b in zip(self, other))

    __hash__ = None  # type: ignore[assignment]

    # -- without reading blocks back

    def height_at(self, i: int) -> Any:
        s = self._slots[i]
        block = s.block
        return block.get("height") if block is not None else s.height

    def hash_at(self, i: int) -> Any:
        s = self._slots[i]
        block = s.block
        return block.get("hash") if block is not None else s.hash

    def find_hash(self, block_hash: str) -> int | None:
        return next((i for i in range(len(self._slots)) if self.hash_at(i) == block_hash), None)

    def digest_at(self, i: int) -> Any:
        s = self._slots[i]
        block, digest = s.block, s.digest
        if block is None and digest is not None:
            return digest
        return self.digest_of(block if block is not None else s.load())

    def json_at(self, i: int) -> bytes:
        """The block as JSON: straight from the log for one that is not in memory."""
        s = self._slots[i]
        block = s.block
        return s.ref.text() if block is None else json.dumps(block, separators=(",", ":")).encode()

    # -- where blocks are

    def put_on_disk(self, i: int, ref: Ref | None) -> None:
        """Block `i` is in the log at `ref`: it may leave memory once it is old."""
        s = self._slots[i]
        s.ref = ref
        if ref is not None and s.block is not None and i < self._trimmed and not self._is_recent(i):
            s.note(s.block, self.digest_of)
            s.block = None

    def ref_at(self, i: int) -> Ref | None:
        """Where block `i` is, if its copy on disk is the only one."""
        s = self._slots[i]
        return s.ref if s.block is None else None

    def add_stored(self, block: dict[str, Any], ref: Ref) -> None:
        """Append a block known to be on disk, keeping only its header in memory."""
        s = _Slot(None, ref)
        s.note(block, self.digest_of)
        self._slots.append(s)

    def take(self, other: "BlockList", i: int, block: dict[str, Any]) -> None:
        """Append `other[i]`, just read as `block`, sharing its place on disk."""
        s = other._slots[i]
        s.block = block
        self._slots.append(s)
        self._trim()

    def turned_round(self) -> "BlockList":
        return self._like(self._slots[::-1])


def scan_log(path: Path, gz: bool) -> Iterator[tuple[int, int, bytes] | None]:
    """(offset, length, text) of each gzip member, or line, of a block log, reading a little at
    a time. A last None means a torn write: a member that does not decompress to its end. That
    one and everything after it are left out."""
    with path.open("rb") as f:
        if not gz:
            offset = 0
            for line in f:
                yield offset, len(line), line
                offset += len(line)
            return
        offset, data = 0, f.read(_CHUNK)
        while data:
            member, length, parts = zlib.decompressobj(wbits=31), 0, []
            while not member.eof:
                if not data:
                    yield None
                    return
                try:
                    parts.append(member.decompress(data))
                except zlib.error:
                    yield None
                    return
                length += len(data) - len(member.unused_data)
                data = member.unused_data if member.eof else f.read(_CHUNK)
            yield offset, length, b"".join(parts)
            offset += length
            data = data or f.read(_CHUNK)
