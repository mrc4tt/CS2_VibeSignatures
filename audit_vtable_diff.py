#!/usr/bin/env python3
"""Diff every class's vtables between two builds, straight from the binaries.

audit_vtable_slots judges the slots we hold a record for, and sdk_abi_check the
classes a cpp test names. Neither sees a class nobody recorded, and both run after
the analysis. This reads every vtable both builds carry (RTTI: Itanium typeinfo on
ELF, complete object locators on PE), fingerprints each slot's function and aligns
the two tables, so it can say before any IDA work:

  CNetworkMessages [40 -> 37]  removed 8, 9, 14; shifted 10..13 -1, 15..39 -3

and, for every virtual record of the previous build, the slot it has now - or that
its slot is gone, which is the case relocation gets wrong: the old name stays on
whatever sits in the slot (14197, INetworkMessages, three failed runs).

How a slot is matched, strongest first:
  exact     same instructions with rip-relative operands, branch targets and image
            addresses masked
  shape     same mnemonic sequence (a struct layout change moves displacements)
  position  what is left between two matched runs of equal length

How far an answer goes:
  proven    the slot is an exact match unique in both tables, or the nearest such
            matches below and above it moved by the same amount (the start of a
            table counts as unmoved, its end as moved by the change in length)
  likely    the alignment paired it by exact or shape, without that bracket
  guess     paired by position only, or inside a rewritten region

Two functions of one shape that differ only in the targets they call hash equal;
"proven" is structural, like everything read from a table.

With the new build's artifacts present it is also an audit: a record whose
vfunc_index disagrees with a PROVEN slot is CONTRADICTED. That evidence does not
come from the record's own signature.

  uv run audit_vtable_diff.py -gamever 14201                 # previous = the one before
  uv run audit_vtable_diff.py -gamever 14201 -old 14196 -module engine
  uv run audit_vtable_diff.py -gamever 14201 -class CNetworkMessages   # slot by slot
  uv run audit_vtable_diff.py -gamever 14201 -check          # exit 1 on CONTRADICTED
  uv run audit_vtable_diff.py -gamever 14201 -sdk layouts.json   # SDK header classes against the tables
                                                             # (sdk_abi_check.sh does this; see sdk_check)

The per-binary facts are cached in vtable_facts/<gamever>/ (gitignored), keyed by
the binary's size and mtime, so the previous build is read once.

Exit status: 0; with -check 1 when a record is contradicted; 2 on usage errors.
A build with nothing to compare against, or an unreadable binary, is not a failure.
"""

from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import re
import struct
import sys
from array import array
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from difflib import SequenceMatcher

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
FACTS_VERSION = 8
MAX_SLOTS = 4096
MAX_INSNS = 600
MAX_BYTES = 0x3000
PURE = "pure"
MIN_ANCHOR_INSNS = 5      # shorter bodies are look-alikes (getters, stubs): never proof


# ---------------------------------------------------------------------------
# images
# ---------------------------------------------------------------------------

class Image:
    def __init__(self, path):
        from auto_hunt_headless import load_binary
        self.blob, self.info = load_binary(path)
        if self.info is None:
            raise ValueError(f"{path}: neither ELF nor PE")
        self.elf = self.info["type"] == "elf"
        self.segs = sorted(self.info["segs"], key=lambda s: s[1])
        self.exec = [(v, v + fs) for _fo, v, fs, fl in self.segs if fl & 1]
        self.lo = min(v for _fo, v, _fs, _fl in self.segs)
        self.hi = max(v + fs for _fo, v, fs, _fl in self.segs)

    def off(self, va):
        for fo, v, fs, _fl in self.segs:
            if v <= va < v + fs:
                return fo + (va - v)
        return None

    def va(self, off):
        for fo, v, fs, _fl in self.segs:
            if fo <= off < fo + fs:
                return v + (off - fo)
        return None

    def is_exec(self, va):
        return any(lo <= va < hi for lo, hi in self.exec)

    def cstr(self, off, limit=4096):
        end = self.blob.find(b"\0", off, off + limit)
        return None if end < 0 else self.blob[off:end].decode("latin-1")


def elf_relocs(blob):
    """({site: target} for R_X86_64_RELATIVE, {sites bound to a symbol})."""
    e_shoff = struct.unpack_from("<Q", blob, 40)[0]
    e_shentsize, e_shnum, _ = struct.unpack_from("<HHH", blob, 58)
    relative, symbolic = {}, set()
    for i in range(e_shnum):
        _nm, typ, _flags, _addr, off, size = struct.unpack_from("<IIQQQQ", blob, e_shoff + i * e_shentsize)
        if typ != 4:                                    # SHT_RELA
            continue
        for r_offset, r_info, r_addend in struct.iter_unpack("<QQq", blob[off:off + size - size % 24]):
            if r_info & 0xFFFFFFFF == 8:
                relative[r_offset] = r_addend
            else:
                symbolic.add(r_offset)
    return relative, symbolic


# ---------------------------------------------------------------------------
# class names
# ---------------------------------------------------------------------------

_NUM = re.compile(r"\d+")


def pretty_itanium(raw):
    """'14CEngineServer' -> CEngineServer, 'N5Outer5InnerE' -> Outer::Inner; a template
    or anything else stays as the binary spells it."""
    s = raw.lstrip("*")

    def component(i):
        m = _NUM.match(s, i)
        if not m:
            return None
        j = m.end() + int(m.group())
        return (s[m.end():j], j) if j <= len(s) else None

    if s[:1] == "N":
        i, parts = 1, []
        while i < len(s) and s[i] != "E":
            c = component(i)
            if not c:
                return raw
            parts.append(c[0])
            i = c[1]
        return "::".join(parts) if parts and i == len(s) - 1 else raw
    c = component(0)
    return c[0] if c and c[1] == len(s) else raw


def pretty_msvc(raw):
    """'.?AVCEngineServer@@' -> CEngineServer, '.?AVInner@Outer@@' -> Outer::Inner."""
    m = re.fullmatch(r"\.\?A[A-Z]([A-Za-z_][\w@]*?)@@", raw)
    if not m or "?" in m.group(1):
        return raw
    return "::".join(reversed(m.group(1).split("@")))


# ---------------------------------------------------------------------------
# vtables
# ---------------------------------------------------------------------------

def elf_tables(img):
    """([(raw_name, offset, vtable_va, [slot target | None], end known)], bases) from Itanium RTTI.

    A vtable is: offset-to-top (no relocation, <= 0), a pointer to a typeinfo (an
    object whose second word points at a mangled name), then slots. A slot is a
    relative relocation into code, or a symbol binding (pure / imported)."""
    blob = img.blob
    relative, symbolic = elf_relocs(blob)
    names = {}

    def type_name(tinfo):
        if tinfo in names:
            return names[tinfo]
        name = None
        name_va = relative.get(tinfo + 8)
        off = img.off(name_va) if name_va is not None else None
        if off is not None and not img.is_exec(name_va):
            text = img.cstr(off, 2048)
            if text and re.match(r"\*?(\d|N\d|St)", text) and text.isprintable():
                name = text
        names[tinfo] = name
        return name

    def read_q(va):
        off = img.off(va)
        return None if off is None or off + 8 > len(blob) else struct.unpack_from("<Q", blob, off)[0]

    based = {}

    def bases_of(tinfo, depth=0):
        """[(base raw name, offset)] through non-virtual bases: a __si_class_type_info
        holds one base pointer, a __vmi_class_type_info flags, a count and
        (base, offset << 8 | flags) pairs."""
        if tinfo in based:
            return based[tinfo]
        based[tinfo] = found = []
        if depth > 32:
            return found
        direct = []
        single = relative.get(tinfo + 16)
        if single is not None and type_name(single):
            direct.append((single, 0))
        elif tinfo + 16 not in symbolic:
            word = read_q(tinfo + 16)
            count = (word >> 32) if word is not None else 0
            if word is not None and (word & 0xFFFFFFFF) < 4 and 0 < count <= 64:
                entries = []
                for k in range(count):
                    base = relative.get(tinfo + 24 + 16 * k)
                    flags = read_q(tinfo + 32 + 16 * k)
                    if base is None or flags is None or not type_name(base):
                        entries = []
                        break
                    if not flags & 1:                       # a virtual base has no fixed offset
                        entries.append((base, (flags & 0xFFFFFFFFFFFFFFFF) >> 8))
                direct = entries
        for base, offset in direct:
            found.append((type_name(base), offset))
            found.extend((name, offset + inner) for name, inner in bases_of(base, depth + 1))
        return found

    def code_or_bound(slot):
        target = relative.get(slot)
        return (target is not None and img.is_exec(target)) or (target is None and slot in symbolic)

    # A pure virtual is a zero word with no relocation in these binaries, so a table
    # cannot simply end at the first slot that is not code. Pass one finds where every
    # table starts; a table then runs to the word before the next start (that word is
    # the next table's offset-to-top), and without a next start loses its zero tail.
    starts = {}
    for site, tinfo in relative.items():
        first = site + 8
        if not code_or_bound(first):
            if first in relative or read_q(first) != 0 or not any(code_or_bound(first + 8 * k) for k in range(1, 9)):
                continue
        top = site - 8
        if top in relative or top in symbolic:
            continue
        name = type_name(tinfo)
        offset = read_q(top) if name is not None else None
        if offset is None:
            continue
        offset = offset - (1 << 64) if offset >> 63 else offset
        if -0x1000000 < offset <= 0:
            starts[site] = (name, -offset, tinfo)

    out, bases = [], {}
    for site, (name, offset, tinfo) in starts.items():
        first = site + 8
        slots, bounded = [], False
        for k in range(MAX_SLOTS):
            slot = first + 8 * k
            if slot in starts:
                bounded = True
                break
            target = relative.get(slot)
            if target is not None:
                if not img.is_exec(target):
                    break
                slots.append(target)
            elif slot in symbolic or read_q(slot) == 0:
                slots.append(None)
            else:
                break
            if len(slots) > 1024 and all(t is None for t in slots[-1024:]):
                break                                   # zeros with no table behind them
        reliable = True
        if bounded and slots and slots[-1] is None:
            slots.pop()                                 # the next table's offset-to-top
        else:
            while slots and slots[-1] is None:
                slots.pop()
                reliable = False                        # pure slots at the end are lost with the zeros
        if not slots:
            continue
        out.append((name, offset, first, slots, reliable))
        if name not in bases:
            bases[name] = bases_of(tinfo)
    return out, bases


_LEA_RIP = re.compile(rb"[\x48\x4c]\x8d[\x05\x0d\x15\x1d\x25\x2d\x35\x3d]", re.DOTALL)


def pe_tables(img):
    """The same from MSVC RTTI: a complete object locator names itself (pSelf), its
    type descriptor carries the name, and the vtable is the word after each pointer
    to the locator."""
    blob, base = img.blob, img.info["base"]
    locators, bases = {}, {}

    def type_name(td_rva):
        name_off = img.off(base + td_rva + 0x10)
        name = img.cstr(name_off, 2048) if name_off is not None else None
        return name if name and name.startswith(".?A") else None

    def hierarchy(chd_rva):
        """[(base raw name, offset)] from the class hierarchy descriptor: its base class
        array is already flat, each entry a type and a displacement (pdisp -1 = not
        through a virtual base). The first entry is the class itself."""
        off = img.off(base + chd_rva)
        if off is None or off + 16 > len(blob):
            return []
        _sig, _attrs, count, array_rva = struct.unpack_from("<IIII", blob, off)
        array = img.off(base + array_rva)
        if array is None or not 0 < count <= 256:
            return []
        found = []
        for k in range(1, count):
            entry = img.off(base + struct.unpack_from("<I", blob, array + 4 * k)[0])
            if entry is None or entry + 24 > len(blob):
                continue
            td_rva, _contained, mdisp, pdisp = struct.unpack_from("<IIii", blob, entry)
            name = type_name(td_rva)
            if name and pdisp == -1:
                found.append((name, mdisp))
        return found

    for fo, v, fs, fl in img.segs:
        if fl & 1:
            continue
        end = fo + fs
        pos = blob.find(b"\x01\x00\x00\x00", fo, end)
        while pos != -1:
            if (pos - fo) % 4 == 0 and pos + 24 <= end:
                offset, _cd, td_rva, _chd, self_rva = struct.unpack_from("<IIIII", blob, pos + 4)
                if self_rva == v + (pos - fo) - base:
                    name = type_name(td_rva)
                    if name:
                        locators[base + self_rva] = (name, offset)
                        if name not in bases:
                            bases[name] = hierarchy(_chd)
            pos = blob.find(b"\x01\x00\x00\x00", pos + 1, end)
    sites = {}
    for fo, v, fs, fl in img.segs:
        if fl & 1:
            continue
        start = fo + (-v % 8)
        words = array("Q")
        words.frombytes(blob[start:start + (fo + fs - start) // 8 * 8])
        for i, word in enumerate(words):
            if word in locators:
                sites[v + (start - fo) + 8 * i] = word
    # A table with no locator of its own (no RTTI) can follow directly, and its slots
    # are code pointers too. Code takes such an object's address with a rip-relative
    # lea, so a slot address that is a lea target starts something else.
    taken = set()
    for fo, v, fs, fl in img.segs:
        if not fl & 1:
            continue
        for m in _LEA_RIP.finditer(blob, fo, fo + fs):
            taken.add(v + (m.start() - fo) + 7 + struct.unpack_from("<i", blob, m.start() + 3)[0])
    out = []
    for site, locator in sites.items():
        name, offset = locators[locator]
        slots = []
        for k in range(1, MAX_SLOTS + 1):
            slot = site + 8 * k
            off = img.off(slot)
            if slot in sites or (k > 1 and slot in taken) or off is None or off + 8 > len(blob):
                break
            target = struct.unpack_from("<Q", blob, off)[0]
            if not img.is_exec(target):
                break
            slots.append(target)
        if slots:
            out.append((name, offset, site + 8, slots, False))
    return out, bases


# ---------------------------------------------------------------------------
# fingerprints
# ---------------------------------------------------------------------------

_RIP = re.compile(r"rip [+-] 0x[0-9a-f]+")
_HEX = re.compile(r"0x[0-9a-f]+")
_ENDS = {"ret", "retf", "jmp", "ud2", "hlt", "int3"}


def _digest(text):
    return hashlib.blake2b(text.encode(), digest_size=8).hexdigest()


class Fingerprinter:
    """(exact, shape, instructions) per function start. The body is decoded linearly up to the first
    ret / jmp / trap that no earlier forward branch jumps past, or to the next known
    function start. A switch's indirect jmp ends it early - on both builds alike."""

    def __init__(self, img, starts):
        import capstone
        self.img = img
        self.md = capstone.Cs(capstone.CS_ARCH_X86, capstone.CS_MODE_64)
        self.starts = starts
        self.memo = {}

    def _mask_image(self, match):
        return "@" if self.img.lo <= int(match.group(), 16) < self.img.hi else match.group()

    def __call__(self, va):
        if va is None:
            return (PURE, PURE, 0)
        hit = self.memo.get(va)
        if hit is None:
            hit = self.memo[va] = self._decode(va)
        return hit

    def _decode(self, va):
        img = self.img
        off = img.off(va)
        if off is None:
            return ("?", "?", 0)
        exact, shape, furthest = [], [], va
        pe = not img.elf
        for addr, size, mnemonic, ops in self.md.disasm_lite(img.blob[off:off + MAX_BYTES], va):
            if addr != va and addr in self.starts and addr > furthest:
                break
            if ops.startswith("0x") and (mnemonic[0] == "j" or mnemonic == "call" or mnemonic.startswith("loop")):
                target = int(ops, 16)
                if mnemonic != "call" and addr < target < va + MAX_BYTES and target not in self.starts:
                    furthest = max(furthest, target)
                ops = "@"
            else:
                ops = _RIP.sub("rip @", ops)
                if pe:
                    ops = _HEX.sub(self._mask_image, ops)
            shape.append(mnemonic)
            exact.append(mnemonic + " " + ops)
            if (mnemonic in _ENDS and addr + size > furthest) or len(shape) >= MAX_INSNS:
                break
        if not shape:
            return ("?", "?", 0)
        return (_digest("\n".join(exact)), _digest(" ".join(shape)), len(shape))


# ---------------------------------------------------------------------------
# facts: every vtable of one binary
# ---------------------------------------------------------------------------

def build_facts(path):
    img = Image(path)
    tables, bases = elf_tables(img) if img.elf else pe_tables(img)
    pretty = pretty_itanium if img.elf else pretty_msvc
    starts = {t for _n, _o, _va, slots, _r in tables for t in slots if t is not None}
    fingerprint = Fingerprinter(img, starts)
    ordinal = Counter()
    out = []
    for raw, offset, va, slots, reliable in sorted(tables, key=lambda t: (t[0], t[1], t[2])):
        key = (raw, offset)
        out.append({
            "class": pretty(raw), "raw": raw, "offset": offset, "ordinal": ordinal[key], "va": va,
            "slots": [list(fingerprint(t)) for t in slots],
            "targets": slots, "end_reliable": reliable,
        })
        ordinal[key] += 1
    return {"version": FACTS_VERSION, "tables": out,
            "bases": {pretty(raw): sorted({(pretty(n), o) for n, o in found}) for raw, found in bases.items() if found}}


def load_facts(path, cache_path=None):
    stat = os.stat(path)
    stamp = [stat.st_size, int(stat.st_mtime)]
    if cache_path and os.path.exists(cache_path):
        try:
            with open(cache_path, encoding="utf-8") as fh:
                doc = json.load(fh)
            if doc.get("version") == FACTS_VERSION and doc.get("stamp") == stamp:
                return doc
        except (OSError, ValueError):
            pass
    doc = build_facts(path)
    doc["stamp"] = stamp
    if cache_path:
        os.makedirs(os.path.dirname(cache_path), exist_ok=True)
        tmp = f"{cache_path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, separators=(",", ":"))
        os.replace(tmp, cache_path)
    return doc


# ---------------------------------------------------------------------------
# alignment
# ---------------------------------------------------------------------------

def _increasing(candidates):
    """The longest run of (old, new) pairs that rises in both: slots never swap order."""
    import bisect
    tails, links, back = [], [], []
    for n, (_i, j) in enumerate(candidates):
        k = bisect.bisect_left([candidates[t][1] for t in tails], j)
        back.append(tails[k - 1] if k else None)
        if k == len(tails):
            tails.append(n)
        else:
            tails[k] = n
        links.append(k)
    out, n = [], tails[-1] if tails else None
    while n is not None:
        out.append(candidates[n])
        n = back[n]
    return out[::-1]


def _unique_matches(a, b, a0, a1, b0, b1, key):
    """Increasing (old, new) pairs whose fingerprint occurs once on each side of the
    range and whose body is long enough to mean something."""
    count_a, count_b = Counter(x[key] for x in a[a0:a1]), Counter(x[key] for x in b[b0:b1])
    where = {b[j][key]: j for j in range(b0, b1) if count_b[b[j][key]] == 1}
    found = [(i, where[a[i][key]]) for i in range(a0, a1)
             if count_a[a[i][key]] == 1 and a[i][key] in where and a[i][2] >= MIN_ANCHOR_INSNS
             and a[i][0] not in (PURE, "?")]
    return _increasing(found)


class Alignment:
    """old slots A against new slots B, each a list of (exact, shape, instructions).

    Anchors first: exact fingerprints unique in both tables, in rising order. Between
    two anchors a run of equal length is paired slot for slot (nothing was added or
    removed there that the lengths show); an unequal one is cut again by shapes unique
    inside it, and only what is still unequal goes to a sequence alignment."""

    def __init__(self, a, b, end_reliable=True):
        self.len_a, self.len_b = len(a), len(b)
        self.end_reliable = end_reliable
        self.pairs = {}                 # old index -> (new index, level)
        self.removed, self.inserted = [], []
        self.rewritten = []             # (a0, a1, b0, b1): unequal runs nothing matched
        self.anchors = []
        self.moved = {}                 # old index -> new index, for a slot that changed place
        if a == b:
            self.pairs = {i: (i, "exact") for i in range(len(a))}
            self.anchors = [(i, i) for i in range(len(a)) if a[i][2] >= MIN_ANCHOR_INSNS]
        else:
            self.anchors = _unique_matches(a, b, 0, len(a), 0, len(b), 0)
            self._between(a, b, 0, len(a), 0, len(b), self.anchors, "exact", 0)
        self.removed.sort()
        self.inserted.sort()
        # a virtual declared somewhere else now: the body that left one slot is the one
        # that appeared in another
        self.moved = {}
        free = {}
        for j in self.inserted:
            free.setdefault(b[j][0], []).append(j)
        for i in self.removed:
            hits = free.get(a[i][0], [])
            if len(hits) == 1 and a[i][2] >= MIN_ANCHOR_INSNS:
                self.moved[i] = hits.pop()
        self._anchor_old = [i for i, _ in self.anchors]

    def _between(self, a, b, a0, a1, b0, b1, anchors, level, depth):
        edges = [(a0 - 1, b0 - 1)] + list(anchors) + [(a1, b1)]
        for (i_lo, j_lo), (i_hi, j_hi) in zip(edges, edges[1:]):
            if i_lo >= a0:
                self.pairs[i_lo] = (j_lo, level)
            self._gap(a, b, i_lo + 1, i_hi, j_lo + 1, j_hi, depth)

    def _gap(self, a, b, a0, a1, b0, b1, depth):
        if a1 - a0 == b1 - b0:
            for k in range(a1 - a0):
                x, y = a[a0 + k], b[b0 + k]
                self.pairs[a0 + k] = (b0 + k, "exact" if x[0] == y[0] else "shape" if x[1] == y[1] else "position")
        elif a0 == a1:
            self.inserted.extend(range(b0, b1))
        elif b0 == b1:
            self.removed.extend(range(a0, a1))
        else:
            inner = _unique_matches(a, b, a0, a1, b0, b1, 1) if depth == 0 else []
            if inner:
                self._between(a, b, a0, a1, b0, b1, inner, "shape", 1)
            else:
                self._run(a, b, a0, a1, b0, b1, 0)

    def _run(self, a, b, a0, a1, b0, b1, key):
        matcher = SequenceMatcher(None, [x[key] for x in a[a0:a1]], [x[key] for x in b[b0:b1]], autojunk=False)
        for tag, i0, i1, j0, j1 in matcher.get_opcodes():
            i0, i1, j0, j1 = i0 + a0, i1 + a0, j0 + b0, j1 + b0
            if tag == "equal":
                for k in range(i1 - i0):
                    self.pairs[i0 + k] = (j0 + k, "shape" if key else "exact")
            elif tag == "delete":
                self.removed.extend(range(i0, i1))
            elif tag == "insert":
                self.inserted.extend(range(j0, j1))
            elif key == 0:
                self._run(a, b, i0, i1, j0, j1, 1)
            elif i1 - i0 == j1 - j0:
                for k in range(i1 - i0):
                    self.pairs[i0 + k] = (j0 + k, "position")
            else:
                self.rewritten.append((i0, i1, j0, j1))

    def _bracket(self, i):
        """The proven anchors around old slot i: ((old, new) below, (old, new) above).
        The table's start and end stand in where there is none."""
        import bisect
        k = bisect.bisect_left(self._anchor_old, i)
        below = self.anchors[k - 1] if k else (-1, -1)
        above = self.anchors[k] if k < len(self.anchors) else (self.len_a, self.len_b)
        return below, above

    def predict(self, i):
        """(new index | None when the slot is gone, 'proven' | 'likely' | 'guess'), or
        (None, 'unresolved') for a slot inside a rewritten run."""
        if not 0 <= i < self.len_a:
            return None, "guess"
        below, above = self._bracket(i)
        if above[0] == i:
            return above[1], "proven"
        gap_old, gap_new = above[0] - below[0] - 1, above[1] - below[1] - 1
        tail = above[0] == self.len_a and not self.end_reliable
        if gap_old == gap_new:
            # same length between two proven neighbours: slot for slot, and proven for
            # a slot whose own body agrees; a body that changed too is only likely
            level = self.pairs.get(i, (None, "position"))[1]
            return i + (below[1] - below[0]), "likely" if level == "position" or tail else "proven"
        if i in self.moved:
            return self.moved[i], "likely"
        if gap_new == 0:
            return None, "likely" if tail else "proven"
        if i in self.pairs:
            j, level = self.pairs[i]
            return j, "guess" if level == "position" else "likely"
        if i in self.removed:
            return None, "likely"
        return None, "unresolved"       # inside a rewritten run: no slot can be named

    def structural(self):
        return bool(self.removed or self.inserted or self.rewritten or self.len_a != self.len_b)

    def proven_removed(self, i):
        return self.predict(i) == (None, "proven")

    def proven_inserted(self, j):
        import bisect
        k = bisect.bisect_left([n for _o, n in self.anchors], j)
        below = self.anchors[k - 1] if k else (-1, -1)
        above = self.anchors[k] if k < len(self.anchors) else (self.len_a, self.len_b)
        if above[0] == self.len_a and not self.end_reliable:
            return False                # past the last anchor of a PE table: its end is read, not known
        return above[0] - below[0] - 1 == 0

    def shifts(self):
        """[(first old, last old, shift)] for runs of paired slots that moved."""
        runs = []
        for i in sorted(self.pairs):
            shift = self.pairs[i][0] - i
            if shift == 0:
                continue
            if runs and runs[-1][2] == shift and runs[-1][1] == i - 1:
                runs[-1][1] = i
            else:
                runs.append([i, i, shift])
        return [tuple(r) for r in runs]

    def changed_bodies(self):
        return sum(1 for _j, level in self.pairs.values() if level != "exact")

    def summary(self):
        def marks(items, proven):
            return ", ".join(f"{x}" if proven(x) else f"{x}?" for x in items)
        parts = []
        removed = [i for i in self.removed if i not in self.moved]
        inserted = [j for j in self.inserted if j not in self.moved.values()]
        if self.moved:
            parts.append("moved " + ", ".join(f"{i} -> {j}" for i, j in sorted(self.moved.items())))
        if removed:
            parts.append("removed " + marks(removed, self.proven_removed))
        if inserted:
            parts.append("inserted " + marks(inserted, self.proven_inserted))
        for a0, a1, b0, b1 in self.rewritten:
            parts.append(f"rewritten {a0}..{a1 - 1} -> {b0}..{b1 - 1}")
        runs = self.shifts()
        if runs:
            parts.append("shifted " + ", ".join(
                (f"{a}" if a == b else f"{a}..{b}") + f" {s:+d}" for a, b, s in runs))
        return "; ".join(parts) or "same slots"


# ---------------------------------------------------------------------------
# records
# ---------------------------------------------------------------------------

def _yaml_scalar_fields(path):
    """Top-level scalars only: a *_vtable artifact's entry list is not needed here."""
    out = {}
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                m = re.match(r"(\w+):\s*'?([^'\n#]*?)'?\s*$", line)
                if m and not line.startswith(" "):
                    out[m.group(1)] = m.group(2)
    except OSError:
        pass
    return out


def _int(text):
    try:
        return int(str(text), 0)
    except (TypeError, ValueError):
        return None


_VTABLE_SUFFIX = re.compile(r"_vtable(\d*)$")


def record_class(vtable_name):
    """('CSource2Server', 1) for 'CSource2Server_vtable2': records name the class, or
    the class's vtable artifact, whose number counts the class's tables from 1."""
    m = _VTABLE_SUFFIX.search(vtable_name or "")
    if not m:
        return vtable_name, 0
    return vtable_name[: m.start()], max(int(m.group(1) or 1) - 1, 0)


def slot_records(directory, platform):
    """{symbol: (class, index, func_va | None, table number)} for every virtual record."""
    out = {}
    for path in sorted(glob.glob(os.path.join(directory, f"*.{platform}.yaml"))):
        symbol = os.path.basename(path)[: -len(f".{platform}.yaml")]
        if symbol.endswith("_vtable"):
            continue
        doc = _yaml_scalar_fields(path)
        index = _int(doc.get("vfunc_index"))
        if doc.get("vtable_name") and index is not None:
            cls, nth = record_class(doc["vtable_name"])
            out[symbol] = (cls, index, _int(doc.get("func_va")), nth)
    return out


def table_for_record(tables, index, func_va, nth=0):
    """The class's table the record's index counts in: the one holding func_va at that
    slot, else the nth by offset (0 = the primary)."""
    if func_va is not None:
        for table in tables:
            if index < len(table["targets"]) and table["targets"][index] == func_va:
                return table
    ordered = sorted((t for t in tables if t["ordinal"] == 0), key=lambda t: t["offset"])
    if nth:
        return ordered[nth] if nth < len(ordered) else None
    return ordered[0] if ordered and ordered[0]["offset"] == 0 else None


def tables_for_record(facts_list, cls, index, func_va, nth=0):
    """[(facts position, old table)] a record of class cls counts its index in.

    The class's own table when a binary has one - this module's first, then the others
    of the platform (engine's CNetworkMessages records live in networksystem). An
    interface has none: then the tables of every class that has it as a non-virtual
    base, each at that base's offset; the caller answers only when they all agree."""
    for n, facts in enumerate(facts_list):
        own = [t for t in facts["tables"] if t["class"] == cls]
        if own:
            table = table_for_record(own, index, func_va, nth)
            return [(n, table)] if table is not None and index < len(table["slots"]) else []
    for n, facts in enumerate(facts_list):
        bases = facts.get("bases", {})
        via = [t for t in facts["tables"] if t["ordinal"] == 0 and index < len(t["slots"])
               and any(name == cls and offset == t["offset"] for name, offset in bases.get(t["class"], ()))]
        if via:
            via.sort(key=lambda t: (len(t["slots"]), t["class"]))
            return [(n, t) for t in via[:SDK_IMPLEMENTERS]]
    return []


_ORDER = {"proven": 0, "likely": 1, "guess": 2, "unresolved": 3}


def follow_record(pairs, cls, index, func_va, nth, cache):
    """(new index | None, confidence, class gone?) for one record over [(old, new)]
    facts pairs, own module first; None when no table can be named."""
    found = tables_for_record([old for old, _new in pairs], cls, index, func_va, nth)
    if not found:
        return None
    answers = []
    for n, table in found:
        key = table_key(table)
        memo = (id(pairs[n][1]), key)
        if memo not in cache:
            twin = next((t for t in pairs[n][1]["tables"] if table_key(t) == key), None)
            cache[memo] = align_table(table, twin) if twin is not None else None
        if cache[memo] is not None:
            answers.append(cache[memo].predict(index))
    if not answers:
        return None, "proven", True
    if len({a[0] for a in answers}) > 1:
        return None, "unresolved", False             # the implementers disagree
    return answers[0][0], max((a[1] for a in answers), key=_ORDER.get), False


# ---------------------------------------------------------------------------
# one binary pair
# ---------------------------------------------------------------------------

def table_key(table):
    return (table["raw"], table["offset"], table["ordinal"])


def diff_pair(old_facts, new_facts):
    """{key: (old table | None, new table | None, Alignment | None)} for every table
    that differs structurally or exists on one side only."""
    old = {table_key(t): t for t in old_facts["tables"]}
    new = {table_key(t): t for t in new_facts["tables"]}
    out = {}
    for key in sorted(set(old) | set(new)):
        a, b = old.get(key), new.get(key)
        if a is None or b is None:
            out[key] = (a, b, None)
            continue
        slots_a = [tuple(s) for s in a["slots"]]
        slots_b = [tuple(s) for s in b["slots"]]
        if slots_a == slots_b:
            continue
        alignment = Alignment(slots_a, slots_b, a.get("end_reliable", True))
        if alignment.structural():
            out[key] = (a, b, alignment)
    return out


def align_table(old_table, new_table):
    return Alignment([tuple(s) for s in old_table["slots"]], [tuple(s) for s in new_table["slots"]],
                     old_table.get("end_reliable", True))


def audit_records(old_facts, new_facts, old_records, new_records, others=()):
    """One finding per previous-build virtual record whose slot moved, vanished or is
    contradicted by the new record. others: [(old, new)] facts of the platform's other
    modules, for a class this module only calls into."""
    pairs = [(old_facts, new_facts), *others]
    cache, findings, checked = {}, [], 0
    for symbol, (cls, index, func_va, nth) in sorted(old_records.items()):
        answer = follow_record(pairs, cls, index, func_va, nth, cache)
        if answer is None:
            continue
        predicted, confidence, class_gone = answer
        have = new_records.get(symbol)
        have_index = have[1] if have and have[0] == cls else None
        if class_gone:
            findings.append({"symbol": symbol, "class": cls, "old": index, "new": None, "confidence": "proven",
                             "record": have_index, "verdict": "CLASS-GONE"})
            continue
        checked += 1
        if confidence == "unresolved":
            if have_index is not None:
                continue                # the record was found another way; nothing here can judge it
            findings.append({"symbol": symbol, "class": cls, "old": index, "new": None, "confidence": confidence,
                             "record": None, "verdict": "UNRESOLVED"})
            continue
        if have_index is not None:
            if confidence == "proven" and predicted != have_index:
                verdict = "CONTRADICTED"
            elif predicted == have_index:
                continue
            else:
                verdict = "differs"
        elif predicted is None:
            verdict = "GONE"
        elif predicted != index:
            verdict = "MOVES"
        else:
            continue
        findings.append({"symbol": symbol, "class": cls, "old": index, "new": predicted,
                         "confidence": confidence, "record": have_index, "verdict": verdict})
    return findings, checked


# ---------------------------------------------------------------------------
# SDK headers against the tables
# ---------------------------------------------------------------------------

SDK_IMPLEMENTERS = 40


def tables_for_header(facts, names):
    """(kind, tables) the header class describes a prefix of: its own primary table
    ('own'), else the tables of classes that have it as a non-virtual base, each at
    that base's offset ('via')."""
    own = [t for t in facts["tables"] if t["class"] == names[0] and t["offset"] == 0 and t["ordinal"] == 0]
    if own:
        return "own", own
    bases = facts.get("bases", {})
    wanted = set(names)
    via = [t for t in facts["tables"] if t["ordinal"] == 0 and (
        (t["class"] in wanted and t["offset"] == 0)
        or any(n in wanted and o == t["offset"] for n, o in bases.get(t["class"], ())))]
    via.sort(key=lambda t: (len(t["slots"]), t["class"]))
    return "via", via[:SDK_IMPLEMENTERS]


def sdk_check(layout, pairs, records):
    """One header class against every module pair of its platform.

    pairs: {module: (old facts, new facts)}; records: {module: {symbol: (class, index, va)}}
    of the new build. Verdicts:
      BROKEN     the header declares more slots than a table it must be a prefix of
                 has (or, for the class's own ELF table, another number)
      UNCHECKED  slots inside the header's range were added, removed or rewritten
                 since the previous build and no record sits behind the change, so
                 the cpp test cannot notice a header that was not updated
      changed    the same with records behind it: the cpp test is the judge
      ok / no-table
    """
    slots = {int(k): v for k, v in layout["slots"].items()}
    declared = max(slots) + 1 if slots else 0
    names = [n for n in dict.fromkeys([layout["class"], *layout.get("names", [])]) if n]
    out = {"test": layout["test"], "class": layout["class"], "platform": layout["platform"],
           "declared": declared, "verdict": "no-table", "notes": []}
    rank = {"no-table": 0, "ok": 1, "changed": 2, "UNCHECKED": 3, "BROKEN": 4}

    def note(verdict, text):
        if text not in out["notes"]:
            out["notes"].append(text)
        if rank[verdict] > rank[out["verdict"]]:
            out["verdict"] = verdict

    for module in layout.get("modules") or sorted(pairs):
        if module not in pairs:
            continue
        old, new = pairs[module]
        kind, tables = tables_for_header(new, names)
        old_by_key = {table_key(t): t for t in old["tables"]}
        indices = sorted(r[1] for r in records.get(module, {}).values() if r[0] in names)
        for table in tables:
            size = len(table["slots"])
            if rank[out["verdict"]] < rank["ok"]:
                out["verdict"] = "ok"
            out.setdefault("table", f"{module}: {_label(table)} [{size}]")
            pe = table["raw"].startswith(".?A")
            exact = kind == "own" and table.get("end_reliable", True) and not pe
            # a PE table can only be read too long, an ELF one that lost a zero tail
            # only too short: "more than the table has" needs a table that is not short
            # and one that ends on a function: where an abstract class's table stops among
            # its pure (zero) slots is the weakest thing read here
            solid = pe or (table.get("end_reliable", True) and table["targets"][-1] is not None)
            if (declared > size and solid) or (exact and solid and declared != size):
                note("BROKEN", f"header declares {declared} slot(s), {module} {_label(table)} has {size}")
            before = old_by_key.get(table_key(table))
            if before is None:
                continue
            alignment = align_table(before, table)
            if not alignment.structural():
                continue
            firsts = []
            for j in alignment.inserted:
                if j < declared and j not in alignment.moved.values():
                    mark = "" if alignment.proven_inserted(j) else "?"
                    firsts.append((j, f"inserted {j}{mark} (header: {slots.get(j, '?')})"))
            for i in alignment.removed:
                if i < declared and i not in alignment.moved:
                    firsts.append((i, f"removed old {i}" + ("" if alignment.proven_removed(i) else "?")))
            for i, j in alignment.moved.items():
                if min(i, j) < declared:
                    firsts.append((min(i, j), f"moved {i} -> {j}"))
            for a0, a1, b0, b1 in alignment.rewritten:
                if b0 < declared:
                    firsts.append((b0, f"rewritten {a0}..{a1 - 1} -> {b0}..{b1 - 1}"))
            if not firsts:
                continue
            first = min(k for k, _text in firsts)
            behind = sum(1 for i in indices if first <= i < declared)
            text = f"{module} {_label(table)}: " + ", ".join(t for _k, t in sorted(firsts))
            if behind:
                note("changed", f"{text}; {behind} record(s) at or behind slot {first} check the header")
            else:
                note("UNCHECKED", f"{text}; no record at or behind slot {first}")
    return out


def run_sdk(layouts_path, pairs_by_platform, records_by_platform, as_json, verbose):
    with open(layouts_path, encoding="utf-8") as fh:
        layouts = json.load(fh)
    results = [sdk_check(layout, pairs_by_platform.get(layout["platform"], {}),
                         records_by_platform.get(layout["platform"], {})) for layout in layouts]
    counts = Counter(r["verdict"] for r in results)
    if as_json:
        json.dump({"counts": counts, "headers": results}, sys.stdout, indent=1)
        print()
        return results
    for r in results:
        if r["verdict"] in ("ok", "no-table") and not verbose:
            continue
        print(f"  {r['verdict']:<9} {r['test']} ({r['class']}, {r['declared']} header slot(s)"
              + (f"; {r['table']}" if r.get("table") and not r["notes"] else "") + ")")
        for text in r["notes"][:6]:
            print(f"              {text}")
        if len(r["notes"]) > 6:
            print(f"              ... {len(r['notes']) - 6} more")
    print("sdk headers vs vtables: " + ", ".join(f"{counts[k]} {k}" for k in
                                                  ("BROKEN", "UNCHECKED", "changed", "ok", "no-table") if counts[k]))
    return results


# ---------------------------------------------------------------------------
# inside a run: judge one relocation from the cached facts
# ---------------------------------------------------------------------------

_FACTS_MEMO = {}
_ALIGN_MEMO = {}


def _cached_facts(path):
    """Facts a run script built before the analysis; never built here (this is called
    for every relocation inside an IDA process)."""
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None
    hit = _FACTS_MEMO.get(path)
    if hit is None or hit[0] != mtime:
        try:
            with open(path, encoding="utf-8") as fh:
                doc = json.load(fh)
        except (OSError, ValueError):
            return None
        hit = _FACTS_MEMO[path] = (mtime, doc if doc.get("version") == FACTS_VERSION else None)
    return hit[1]


def relocation_table_verdict(platform, vtable_name, old_index, new_index, old_func_va,
                             module, old_gamever, new_gamever, factsdir=None):
    """'shifted' | 'ok' | None for a relocated virtual, from the two builds' tables.

    Only a PROVEN slot decides: 'shifted' when the table says the old slot is now
    another index (or gone), 'ok' when it says exactly this one. None = no facts, no
    such class in this module, or nothing proven."""
    factsdir = factsdir or os.path.join(SCRIPT_DIR, "vtable_facts")
    old = _cached_facts(os.path.join(factsdir, str(old_gamever), f"{module}.{platform}.json"))
    new = _cached_facts(os.path.join(factsdir, str(new_gamever), f"{module}.{platform}.json"))
    if not old or not new or old_index is None or new_index is None:
        return None
    cls, nth = record_class(vtable_name)
    cache = _ALIGN_MEMO.setdefault((factsdir, str(old_gamever), str(new_gamever), module, platform), {})
    if cache.get("new") is not new:                 # the facts were rebuilt under us
        cache.clear()
        cache["new"] = new
    answer = follow_record([(old, new)], cls, old_index, old_func_va, nth, cache)
    if answer is None or answer[2] or answer[1] != "proven":
        return None
    return "ok" if answer[0] == new_index else "shifted"


# ---------------------------------------------------------------------------
# report
# ---------------------------------------------------------------------------

def _binary(bindir, gamever, module, platform):
    from auto_hunt_headless import BIN_LINUX, BIN_WIN
    name = (BIN_LINUX if platform == "linux" else BIN_WIN).get(module)
    path = os.path.join(bindir, gamever, module, name) if name else None
    return path if path and os.path.isfile(path) else None


def _facts_job(job):
    """None for a binary that cannot be read: a gate must not fail on that."""
    path, cache = job
    try:
        return load_facts(path, cache)
    except Exception as exc:                # noqa: BLE001 - reported, the pair is skipped
        print(f"audit_vtable_diff: {path}: {type(exc).__name__}: {exc}", file=sys.stderr)
        return None


def _label(table):
    name = table["class"]
    if table["offset"] or table["ordinal"]:
        name += f" (+0x{table['offset']:x}" + (f" #{table['ordinal']}" if table["ordinal"] else "") + ")"
    return name


def report_pair(module, platform, old_facts, new_facts, old_records, new_records, args, out, others=()):
    changes = diff_pair(old_facts, new_facts)
    recorded = {r[0] for r in old_records.values()}
    groups = {}
    gone, added = [], []
    for key, (a, b, alignment) in changes.items():
        if alignment is None:
            (gone if b is None else added).append(_label(a or b))
            continue
        signature = (tuple(alignment.removed), tuple(alignment.inserted), tuple(alignment.rewritten))
        groups.setdefault(signature, []).append((a, b, alignment))
    findings, checked = audit_records(old_facts, new_facts, old_records, new_records, others)
    result = {
        "module": module, "platform": platform,
        "tables": [len(old_facts["tables"]), len(new_facts["tables"])],
        "changed_tables": sum(len(g) for g in groups.values()),
        "classes_gone": sorted(set(gone)), "classes_new": sorted(set(added)),
        "records_checked": checked, "findings": findings, "groups": [],
    }
    for members in groups.values():
        members.sort(key=lambda m: (m[0]["class"] not in recorded, len(m[0]["slots"]), m[0]["class"]))
        a, b, alignment = members[0]
        result["groups"].append({
            "tables": [_label(m[0]) for m in members],
            "recorded": sorted({m[0]["class"] for m in members if m[0]["class"] in recorded}),
            "lengths": [len(a["slots"]), len(b["slots"])], "summary": alignment.summary(),
        })
    result["groups"].sort(key=lambda g: (not g["recorded"], g["tables"][0]))
    out.append(result)
    if args.json:
        return result
    head = f"{module}/{platform}"
    print(f"{head}: {result['tables'][0]} -> {result['tables'][1]} vtables, {result['changed_tables']} changed "
          f"in {len(result['groups'])} way(s), {len(result['classes_gone'])} class(es) gone, "
          f"{len(result['classes_new'])} new; {checked} record slot(s) followed")
    recorded_gone = [c for c in result["classes_gone"] if c.split(" (")[0] in recorded]
    for name in recorded_gone:
        print(f"  CLASS-GONE {name}")
    limit = None if args.all else 12
    shown = 0
    for group in result["groups"]:
        if limit is not None and shown >= limit and not group["recorded"]:
            continue
        shown += 1
        names = group["recorded"] or group["tables"][:1]
        more = len(group["tables"]) - len(names)
        tail = f" (+{more} table(s) alike)" if more > 0 else ""
        print(f"  {', '.join(names[:4])} [{group['lengths'][0]} -> {group['lengths'][1]}]{tail}: {group['summary']}")
    hidden = len(result["groups"]) - shown
    if hidden > 0:
        print(f"  ... {hidden} more change(s) on classes without a record (-all)")
    if args.all:
        for label, names in (("gone", result["classes_gone"]), ("new", result["classes_new"])):
            for name in names:
                print(f"  {label:<4} {name}")
    for f in findings:
        where = "?" if f["verdict"] == "UNRESOLVED" else "gone" if f["new"] is None else str(f["new"])
        note = f", record says {f['record']}" if f["record"] is not None else ""
        print(f"  {f['verdict']:<12} {f['symbol']}.{platform} {f['class']}: {f['old']} -> {where} "
              f"({f['confidence']}{note})")
    return result


def print_class(name, old_facts, new_facts):
    old = {table_key(t): t for t in old_facts["tables"] if t["class"] == name}
    new = {table_key(t): t for t in new_facts["tables"] if t["class"] == name}
    for key in sorted(set(old) | set(new)):
        a, b = old.get(key), new.get(key)
        if a is None or b is None:
            print(f"  {_label(a or b)}: only in the {'old' if a else 'new'} build")
            continue
        alignment = align_table(a, b)
        print(f"  {_label(a)} [{len(a['slots'])} -> {len(b['slots'])}]: {alignment.summary()}; "
              f"{alignment.changed_bodies()} body change(s), {len(alignment.anchors)} anchor(s)")
        for i in range(len(a["slots"])):
            predicted, confidence = alignment.predict(i)
            level = alignment.pairs.get(i, (None, "-"))[1]
            target = a["targets"][i]
            new_target = b["targets"][predicted] if predicted is not None else None
            where = "?" if confidence == "unresolved" else "gone" if predicted is None else predicted
            print(f"    {i:>4} -> {where:<5} {confidence:<10} {level:<8} "
                  f"{'pure' if target is None else hex(target)} -> "
                  f"{'-' if predicted is None else 'pure' if new_target is None else hex(new_target)}")
        for j in alignment.inserted:
            target = b["targets"][j]
            print(f"     new -> {j:<5} {'proven' if alignment.proven_inserted(j) else 'likely':<7} inserted "
                  f"{'pure' if target is None else hex(target)}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("-gamever", required=True)
    parser.add_argument("-old", help="gamever to compare against (default: the one before -gamever)")
    parser.add_argument("-platform", default="linux,windows")
    parser.add_argument("-module", help="comma separated; default: every module both builds have")
    parser.add_argument("-bindir", default="bin")
    parser.add_argument("-artifactdir", default="bin_artifacts")
    parser.add_argument("-factsdir", default="vtable_facts")
    parser.add_argument("-class", dest="cls", help="print this class slot by slot")
    parser.add_argument("-all", action="store_true", help="every changed class, and the classes gone / new")
    parser.add_argument("-json", action="store_true")
    parser.add_argument("-check", action="store_true", help="exit 1 when a record is CONTRADICTED")
    parser.add_argument("-sdk", metavar="LAYOUTS", help="header layouts from run_cpp_tests.py -layouts: check "
                        "every SDK header class against the tables instead of printing the diff")
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("-jobs", type=int, default=min(8, os.cpu_count() or 1))
    args = parser.parse_args(argv)
    os.chdir(SCRIPT_DIR)
    old = args.old
    if not old:
        from audit_identity_drift import gamever_key
        versions = sorted((d for d in os.listdir(args.bindir) if os.path.isdir(os.path.join(args.bindir, d))
                           and not d.startswith(".")), key=gamever_key)
        earlier = versions[: versions.index(args.gamever)] if args.gamever in versions else []
        old = earlier[-1] if earlier else None
    if not old:
        print(f"audit_vtable_diff: no build before {args.gamever!r} under {args.bindir}/", file=sys.stderr)
        return 2
    platforms = [p.strip() for p in args.platform.split(",") if p.strip() in ("linux", "windows")]
    new_root = os.path.join(args.bindir, args.gamever)
    modules = [m.strip() for m in args.module.split(",")] if args.module else sorted(
        d for d in (os.listdir(new_root) if os.path.isdir(new_root) else []) if not d.startswith("."))
    pairs, jobs = [], {}
    for module in modules:
        for platform in platforms:
            a = _binary(args.bindir, old, module, platform)
            b = _binary(args.bindir, args.gamever, module, platform)
            if not a or not b:
                continue
            pairs.append((module, platform, a, b))
            for gamever, path in ((old, a), (args.gamever, b)):
                jobs[path] = os.path.join(args.factsdir, gamever, f"{module}.{platform}.json")
    if not pairs:
        print(f"audit_vtable_diff: no binary present in both {old} and {args.gamever}: nothing to compare")
        return 0
    items = sorted(jobs.items(), key=lambda kv: -os.path.getsize(kv[0]))
    if args.jobs > 1 and len(items) > 1:
        with ProcessPoolExecutor(max_workers=args.jobs) as pool:
            facts = dict(zip((p for p, _c in items), pool.map(_facts_job, items)))
    else:
        facts = {p: _facts_job((p, c)) for p, c in items}
    if args.sdk:
        by_platform, records = {}, {}
        for module, platform, a, b in pairs:
            if facts[a] is None or facts[b] is None:
                continue
            by_platform.setdefault(platform, {})[module] = (facts[a], facts[b])
            records.setdefault(platform, {})[module] = slot_records(
                os.path.join(args.artifactdir, args.gamever, module), platform)
        if not args.json:
            print(f"audit_vtable_diff {args.gamever} vs {old}: SDK headers ({args.sdk})")
        run_sdk(args.sdk, by_platform, records, args.json, args.verbose)
        return 0
    results, bad = [], 0
    if not args.json:
        print(f"audit_vtable_diff {args.gamever} vs {old}")
    for module, platform, a, b in pairs:
        if facts[a] is None or facts[b] is None:
            continue
        if args.cls:
            print(f"{module}/{platform}")
            print_class(args.cls, facts[a], facts[b])
            continue
        old_records = slot_records(os.path.join(args.artifactdir, old, module), platform)
        new_records = slot_records(os.path.join(args.artifactdir, args.gamever, module), platform)
        others = [(facts[x], facts[y]) for m, p, x, y in pairs
                  if p == platform and m != module and facts[x] is not None and facts[y] is not None]
        result = report_pair(module, platform, facts[a], facts[b], old_records, new_records, args, results, others)
        bad += sum(1 for f in result["findings"] if f["verdict"] == "CONTRADICTED")
    if args.cls:
        return 0
    if args.json:
        json.dump({"gamever": args.gamever, "old": old, "contradicted": bad, "pairs": results}, sys.stdout, indent=1)
        print()
    else:
        moved = sum(len(r["findings"]) for r in results)
        print(f"audit_vtable_diff {args.gamever} vs {old}: {sum(r['changed_tables'] for r in results)} vtable(s) "
              f"changed shape, {moved} record finding(s), {bad} contradicted")
    return 1 if args.check and bad else 0


if __name__ == "__main__":
    sys.exit(main())
