# c:/Users/scray/OneDrive/Masaüstü/testtool/mdx2glb.py
"""
mdx2glb.py — Standalone Warcraft III (.mdx + .blp) to glTF 2.0 (.glb) converter for Blender 4/5+.
Zero external dependencies (Python 3.8+ stdlib only).

Exports:
  - All geosets (meshes, normals, UVs, materials, alpha modes, double-sided flags)
  - Embedded RGBA PNG textures decoded directly from BLP1 (JPEG & Palettized) / BLP2 (DXT1/3/5 & RAW)
  - Full skeleton hierarchy (BONE + HELP + ATCH + other parent nodes) with pivot-accurate Inverse Bind Matrices
  - Vertex skinning weights (JOINTS_0 / WEIGHTS_0)
  - All animation sequences (SEQS) as individual glTF animations (Blender NLA Actions)

Usage:
  python mdx2glb.py                                        # Launch GUI
  python mdx2glb.py --batch                                # Batch-convert all .mdx in ./input -> ./output
  python mdx2glb.py <input.mdx> [output.glb] [options]     # Convert a single file
  python mdx2glb.py <input_dir> [output_dir] [options]     # Batch-convert a folder
"""

from __future__ import annotations

import argparse
import bz2
import glob
import json
import math
import os
import shutil
import struct
import subprocess
import sys
import time
import zlib
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple


# =============================================================================
# Pure-Python Warcraft III MPQ Archive Reader (v1/v2, zlib/bz2/uncompressed)
# =============================================================================

def _build_mpq_crypt_table() -> List[int]:
    tbl = [0] * 0x500
    seed = 0x00100001
    for i in range(0x100):
        idx = i
        for _ in range(5):
            seed = (seed * 125 + 3) % 0x2AAAAB
            t1 = (seed & 0xFFFF) << 16
            seed = (seed * 125 + 3) % 0x2AAAAB
            t2 = seed & 0xFFFF
            tbl[idx] = t1 | t2
            idx += 0x100
    return tbl


_MPQ_CRYPT_TABLE = _build_mpq_crypt_table()


def _mpq_hash(text: str, hash_type: int) -> int:
    s1 = 0x7FED7FED
    s2 = 0xEEEEEEEE
    tbl = _MPQ_CRYPT_TABLE
    base = hash_type << 8
    for ch in text.upper().encode("ascii", errors="ignore"):
        s1 = (tbl[base + ch] ^ ((s1 + s2) & 0xFFFFFFFF)) & 0xFFFFFFFF
        s2 = (ch + s1 + s2 + (s2 << 5) + 3) & 0xFFFFFFFF
    return s1


def _mpq_decrypt_u32(words: List[int], key: int) -> List[int]:
    s1 = key & 0xFFFFFFFF
    s2 = 0xEEEEEEEE
    tbl = _MPQ_CRYPT_TABLE
    out = [0] * len(words)
    for i, w in enumerate(words):
        s2 = (s2 + tbl[0x400 + (s1 & 0xFF)]) & 0xFFFFFFFF
        ch = (w ^ ((s1 + s2) & 0xFFFFFFFF)) & 0xFFFFFFFF
        s1 = (((~s1 << 21) + 0x11111111) | (s1 >> 11)) & 0xFFFFFFFF
        s2 = (ch + s2 + (s2 << 5) + 3) & 0xFFFFFFFF
        out[i] = ch
    return out


def _mpq_decrypt_bytes(data: bytes, key: int) -> bytes:
    n = len(data) // 4
    if n == 0:
        return data
    words = list(struct.unpack_from(f"<{n}I", data, 0))
    dec = _mpq_decrypt_u32(words, key)
    out = bytearray(struct.pack(f"<{n}I", *dec))
    rem = len(data) & 3
    if rem:
        out.extend(data[n * 4 :])
    return bytes(out)


class MpqArchive:
    """Lightweight read-only Warcraft III MPQ archive reader."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.name = os.path.basename(path)
        self._fp = open(path, "rb")
        self.archive_offset = self._find_header()
        self._fp.seek(self.archive_offset)
        hdr = self._fp.read(32)
        (
            magic,
            _hdr_size,
            _arch_size,
            _fmt_ver,
            sector_shift,
            hash_off,
            block_off,
            hash_cnt,
            block_cnt,
        ) = struct.unpack("<4sIIHHIIII", hdr)
        if magic != b"MPQ\x1a":
            raise ValueError(f"Invalid MPQ header in {path}")

        self.sector_size = 512 << sector_shift
        self.hash_cnt = hash_cnt
        self.block_cnt = block_cnt

        # Read & decrypt hash table
        self._fp.seek(self.archive_offset + hash_off)
        ht_raw = self._fp.read(hash_cnt * 16)
        ht_words = _mpq_decrypt_u32(list(struct.unpack(f"<{hash_cnt * 4}I", ht_raw)), _mpq_hash("(hash table)", 3))
        self.hash_table: List[Tuple[int, int, int, int]] = [
            (ht_words[i], ht_words[i + 1], ht_words[i + 2], ht_words[i + 3])
            for i in range(0, len(ht_words), 4)
        ]

        # Read & decrypt block table
        self._fp.seek(self.archive_offset + block_off)
        bt_raw = self._fp.read(block_cnt * 16)
        bt_words = _mpq_decrypt_u32(list(struct.unpack(f"<{block_cnt * 4}I", bt_raw)), _mpq_hash("(block table)", 3))
        self.block_table: List[Tuple[int, int, int, int]] = [
            (bt_words[i], bt_words[i + 1], bt_words[i + 2], bt_words[i + 3])
            for i in range(0, len(bt_words), 4)
        ]

    def _find_header(self) -> int:
        self._fp.seek(0, os.SEEK_END)
        fsize = self._fp.tell()
        off = 0
        while off < fsize:
            self._fp.seek(off)
            if self._fp.read(4) == b"MPQ\x1a":
                return off
            off += 512
        raise ValueError(f"No MPQ header found in {self.path}")

    def close(self) -> None:
        if self._fp:
            self._fp.close()
            self._fp = None

    def _find_block_index(self, norm_path: str) -> Optional[int]:
        if self.hash_cnt == 0:
            return None
        mask = self.hash_cnt - 1
        start = _mpq_hash(norm_path, 0) & mask
        ha = _mpq_hash(norm_path, 1)
        hb = _mpq_hash(norm_path, 2)
        idx = start
        while True:
            entry_a, entry_b, _loc_plat, blk_idx = self.hash_table[idx]
            if blk_idx == 0xFFFFFFFF:
                return None
            if blk_idx != 0xFFFFFFFE and entry_a == ha and entry_b == hb:
                return blk_idx
            idx = (idx + 1) & mask
            if idx == start:
                return None

    @staticmethod
    def _decompress_sector(data: bytes, expected_size: int, is_implode: bool) -> bytes:
        if len(data) == expected_size:
            return data
        if is_implode:
            raise ValueError("Unsupported PKWARE implode sector")
        comp_type = data[0]
        payload = data[1:]
        if comp_type == 0x02:
            return zlib.decompress(payload)
        if comp_type == 0x10:
            return bz2.decompress(payload)
        if comp_type == 0x00:
            return payload
        raise ValueError(f"Unsupported MPQ compression mask: 0x{comp_type:02x}")

    def read_file(self, filename: str) -> Optional[bytes]:
        norm = filename.replace("/", "\\").lstrip("\\")
        blk_idx = self._find_block_index(norm)
        if blk_idx is None or blk_idx >= self.block_cnt:
            return None

        blk_off, comp_size, file_size, flags = self.block_table[blk_idx]
        if (flags & 0x80000000) == 0:  # MPQ_FILE_EXISTS
            return None
        if file_size == 0:
            return b""

        is_implode = bool(flags & 0x00000100)
        is_compress = bool(flags & 0x00000200)
        is_encrypted = bool(flags & 0x00010000)
        is_fix_key = bool(flags & 0x00020000)
        is_single_unit = bool(flags & 0x01000000)
        has_crc = bool(flags & 0x04000000)

        file_key = 0
        if is_encrypted:
            base_name = norm.rsplit("\\", 1)[-1]
            file_key = _mpq_hash(base_name, 3)
            if is_fix_key:
                file_key = ((file_key + blk_off) ^ file_size) & 0xFFFFFFFF

        self._fp.seek(self.archive_offset + blk_off)
        raw = self._fp.read(comp_size)

        if is_single_unit:
            if is_encrypted:
                raw = _mpq_decrypt_bytes(raw, file_key)
            if is_compress or is_implode:
                raw = self._decompress_sector(raw, file_size, is_implode)
            return raw[:file_size]

        if not (is_compress or is_implode):
            if is_encrypted:
                out = bytearray()
                num_s = (file_size + self.sector_size - 1) // self.sector_size
                for si in range(num_s):
                    chunk = raw[si * self.sector_size : (si + 1) * self.sector_size]
                    out.extend(_mpq_decrypt_bytes(chunk, (file_key + si) & 0xFFFFFFFF))
                return bytes(out[:file_size])
            return raw[:file_size]

        # Multi-sector compressed file: begins with sector offset table
        num_sectors = (file_size + self.sector_size - 1) // self.sector_size
        table_entries = num_sectors + 1 + (1 if has_crc else 0)
        table_bytes = table_entries * 4
        offsets = list(struct.unpack_from(f"<{table_entries}I", raw, 0))
        if is_encrypted:
            offsets = _mpq_decrypt_u32(offsets, (file_key - 1) & 0xFFFFFFFF)

        out = bytearray()
        for si in range(num_sectors):
            s_start = offsets[si]
            s_end = offsets[si + 1]
            s_data = raw[s_start:s_end]
            if is_encrypted:
                s_data = _mpq_decrypt_bytes(s_data, (file_key + si) & 0xFFFFFFFF)
            rem = file_size - len(out)
            exp = self.sector_size if rem > self.sector_size else rem
            out.extend(self._decompress_sector(s_data, exp, is_implode))
        return bytes(out[:file_size])


class MpqPool:
    """Ordered pool of Warcraft III MPQ archives (patch -> expansion -> base)."""

    _PRIORITY = ("war3patch.mpq", "war3xlocal.mpq", "war3x.mpq", "war3.mpq")

    def __init__(self, mpq_dirs: List[str]) -> None:
        self.archives: List[MpqArchive] = []
        seen: set = set()
        candidates: List[str] = []
        for d in mpq_dirs:
            if not d or not os.path.isdir(d):
                continue
            for fn in os.listdir(d):
                if fn.lower().endswith(".mpq"):
                    full = os.path.abspath(os.path.join(d, fn))
                    if full.lower() not in seen:
                        seen.add(full.lower())
                        candidates.append(full)

        def _sort_key(p: str) -> Tuple[int, str]:
            bn = os.path.basename(p).lower()
            if bn in self._PRIORITY:
                return (self._PRIORITY.index(bn), bn)
            return (len(self._PRIORITY), bn)

        candidates.sort(key=_sort_key)
        for p in candidates:
            try:
                self.archives.append(MpqArchive(p))
            except Exception:
                pass

    def read_file(self, filename: str) -> Optional[Tuple[bytes, str]]:
        for arch in self.archives:
            try:
                data = arch.read_file(filename)
            except Exception:
                data = None
            if data is not None:
                return data, arch.name
        return None

    def close(self) -> None:
        for arch in self.archives:
            arch.close()
        self.archives.clear()


# =============================================================================
# Pure-Python PNG Encoder (RGBA 8-bit)
# =============================================================================

def encode_png_rgba(width: int, height: int, rgba: bytes) -> bytes:
    """Encode raw RGBA8888 bytes into a valid PNG byte stream."""
    stride = width * 4
    raw = bytearray((stride + 1) * height)
    for y in range(height):
        dst = y * (stride + 1)
        src = y * stride
        raw[dst] = 0  # Filter type 0 (None)
        raw[dst + 1 : dst + 1 + stride] = rgba[src : src + stride]

    def _chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag)
        crc = zlib.crc32(payload, crc) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=3)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", idat)
        + _chunk(b"IEND", b"")
    )


# =============================================================================
# Pure-Python Baseline Sequential JPEG Decoder (supports 1/3/4-channel BLP1 JPEG)
# =============================================================================

_ZIGZAG = (
    0,  1,  8, 16,  9,  2,  3, 10,
    17, 24, 32, 25, 18, 11,  4,  5,
    12, 19, 26, 33, 40, 48, 41, 34,
    27, 20, 13,  6,  7, 14, 21, 28,
    35, 42, 49, 56, 57, 50, 43, 36,
    29, 22, 15, 23, 30, 37, 44, 51,
    58, 59, 52, 45, 38, 31, 39, 46,
    53, 60, 61, 54, 47, 55, 62, 63,
)

# Precompute 1D IDCT cosine basis table: _IDCT_COS[x][u] = alpha(u) * cos((2x+1)*u*pi/16)
# Fast unrolled even-odd butterfly 1D IDCT constants
_C0 = 0.35355339059327373  # 0.5 / sqrt(2)
_C1 = 0.49039264020161522  # 0.5 * cos(1*pi/16)
_C2 = 0.46193976625564337  # 0.5 * cos(2*pi/16)
_C3 = 0.41573480615127262  # 0.5 * cos(3*pi/16)
_C5 = 0.27778511650980114  # 0.5 * cos(5*pi/16)
_C6 = 0.19134171618254492  # 0.5 * cos(6*pi/16)
_C7 = 0.09754516100806417  # 0.5 * cos(7*pi/16)


def _idct_8x8(block: List[int]) -> List[int]:
    """Fast unrolled separable 2D 8x8 Inverse DCT returning 64 clamped uint8 samples (+128)."""
    c0, c1, c2, c3, c5, c6, c7 = _C0, _C1, _C2, _C3, _C5, _C6, _C7
    tmp = [0.0] * 64

    # 1D IDCT on rows
    for off in (0, 8, 16, 24, 32, 40, 48, 56):
        b0 = block[off]
        b1 = block[off + 1]
        b2 = block[off + 2]
        b3 = block[off + 3]
        b4 = block[off + 4]
        b5 = block[off + 5]
        b6 = block[off + 6]
        b7 = block[off + 7]
        if (b1 | b2 | b3 | b4 | b5 | b6 | b7) == 0:
            dc = b0 * c0
            tmp[off] = tmp[off + 1] = tmp[off + 2] = tmp[off + 3] = dc
            tmp[off + 4] = tmp[off + 5] = tmp[off + 6] = tmp[off + 7] = dc
            continue
        e0 = (b0 + b4) * c0
        e1 = (b0 - b4) * c0
        e2 = b2 * c2 + b6 * c6
        e3 = b2 * c6 - b6 * c2
        p0 = e0 + e2
        p3 = e0 - e2
        p1 = e1 + e3
        p2 = e1 - e3
        q0 = b1 * c1 + b3 * c3 + b5 * c5 + b7 * c7
        q1 = b1 * c3 - b3 * c7 - b5 * c1 - b7 * c5
        q2 = b1 * c5 - b3 * c1 + b5 * c7 + b7 * c3
        q3 = b1 * c7 - b3 * c5 + b5 * c3 - b7 * c1
        tmp[off] = p0 + q0
        tmp[off + 1] = p1 + q1
        tmp[off + 2] = p2 + q2
        tmp[off + 3] = p3 + q3
        tmp[off + 4] = p3 - q3
        tmp[off + 5] = p2 - q2
        tmp[off + 6] = p1 - q1
        tmp[off + 7] = p0 - q0

    # 1D IDCT on columns + clamp to [0, 255]
    out = [0] * 64
    for x in range(8):
        t0 = tmp[x]
        t1 = tmp[x + 8]
        t2 = tmp[x + 16]
        t3 = tmp[x + 24]
        t4 = tmp[x + 32]
        t5 = tmp[x + 40]
        t6 = tmp[x + 48]
        t7 = tmp[x + 56]
        e0 = (t0 + t4) * c0
        e1 = (t0 - t4) * c0
        e2 = t2 * c2 + t6 * c6
        e3 = t2 * c6 - t6 * c2
        p0 = e0 + e2 + 128.5
        p3 = e0 - e2 + 128.5
        p1 = e1 + e3 + 128.5
        p2 = e1 - e3 + 128.5
        q0 = t1 * c1 + t3 * c3 + t5 * c5 + t7 * c7
        q1 = t1 * c3 - t3 * c7 - t5 * c1 - t7 * c5
        q2 = t1 * c5 - t3 * c1 + t5 * c7 + t7 * c3
        q3 = t1 * c7 - t3 * c5 + t5 * c3 - t7 * c1

        v = int(p0 + q0); out[x] = 0 if v < 0 else (255 if v > 255 else v)
        v = int(p1 + q1); out[x + 8] = 0 if v < 0 else (255 if v > 255 else v)
        v = int(p2 + q2); out[x + 16] = 0 if v < 0 else (255 if v > 255 else v)
        v = int(p3 + q3); out[x + 24] = 0 if v < 0 else (255 if v > 255 else v)
        v = int(p3 - q3); out[x + 32] = 0 if v < 0 else (255 if v > 255 else v)
        v = int(p2 - q2); out[x + 40] = 0 if v < 0 else (255 if v > 255 else v)
        v = int(p1 - q1); out[x + 48] = 0 if v < 0 else (255 if v > 255 else v)
        v = int(p0 - q0); out[x + 56] = 0 if v < 0 else (255 if v > 255 else v)
    return out


class _JpegBitReader:
    __slots__ = ("data", "pos", "end", "buf", "bits")

    def __init__(self, data: bytes, pos: int) -> None:
        self.data = data
        self.pos = pos
        self.end = len(data)
        self.buf = 0
        self.bits = 0

    def _fill(self, n: int) -> None:
        data = self.data
        pos = self.pos
        end = self.end
        buf = self.buf
        bits = self.bits
        while bits < n:
            if pos >= end:
                buf = (buf << 8)
                bits += 8
                continue
            b = data[pos]
            pos += 1
            if b == 0xFF:
                if pos < end:
                    nxt = data[pos]
                    if nxt == 0x00:
                        pos += 1  # Stuffed 0xFF byte
                    elif 0xD0 <= nxt <= 0xD7:
                        pos += 1  # Restart marker inside stream
                        continue
                    else:
                        pos -= 1  # Hit next marker (e.g. EOI)
                        buf = (buf << 8)
                        bits += 8
                        continue
            buf = (buf << 8) | b
            bits += 8
        self.pos = pos
        self.buf = buf
        self.bits = bits

    def read_bits(self, n: int) -> int:
        if n == 0:
            return 0
        if self.bits < n:
            self._fill(n)
        self.bits -= n
        return (self.buf >> self.bits) & ((1 << n) - 1)

    def decode_huffman(self, table: Tuple[List[int], List[int], List[int]]) -> int:
        max_codes, val_offsets, symbols = table
        code = 0
        for length in range(1, 17):
            if self.bits < 1:
                self._fill(1)
            self.bits -= 1
            code = (code << 1) | ((self.buf >> self.bits) & 1)
            if code <= max_codes[length]:
                return symbols[code + val_offsets[length]]
        raise ValueError("Invalid JPEG Huffman code")

    def align_byte(self) -> None:
        drop = self.bits & 7
        self.bits -= drop

    def skip_restart_marker(self) -> None:
        self.buf = 0
        self.bits = 0
        while self.pos + 1 < self.end and self.data[self.pos] == 0xFF:
            nxt = self.data[self.pos + 1]
            if 0xD0 <= nxt <= 0xD7:
                self.pos += 2
                return
            elif nxt == 0xFF:
                self.pos += 1
            else:
                return


def _build_huffman_table(counts: List[int], symbols: List[int]) -> Tuple[List[int], List[int], List[int]]:
    max_codes = [-1] * 17
    val_offsets = [0] * 17
    code = 0
    idx = 0
    for length in range(1, 17):
        cnt = counts[length - 1]
        if cnt > 0:
            val_offsets[length] = idx - code
            idx += cnt
            code += cnt
            max_codes[length] = code - 1
        code <<= 1
    return (max_codes, val_offsets, symbols)


def _receive_extend(val: int, nbits: int) -> int:
    if nbits == 0:
        return 0
    if val < (1 << (nbits - 1)):
        return val - ((1 << nbits) - 1)
    return val


def decode_jpeg_raw_channels(data: bytes) -> Tuple[int, int, int, List[bytearray]]:
    """
    Decode baseline sequential JPEG into raw channel planes (no color-space conversion).
    Returns (width, height, num_components, [plane_0, plane_1, ...]).
    """
    pos = 0
    end = len(data)
    if end < 2 or data[0] != 0xFF or data[1] != 0xD8:
        raise ValueError("Not a JPEG stream (missing SOI)")
    pos = 2

    qtables: Dict[int, List[int]] = {}
    dc_tables: Dict[int, Tuple[List[int], List[int], List[int]]] = {}
    ac_tables: Dict[int, Tuple[List[int], List[int], List[int]]] = {}
    width = 0
    height = 0
    components: List[Tuple[int, int, int, int]] = []  # (id, h_samp, v_samp, qt_id)
    restart_interval = 0
    scan_comps: List[Tuple[int, int, int]] = []  # (comp_idx, dc_id, ac_id)
    sos_end = -1

    while pos + 1 < end:
        while pos < end and data[pos] == 0xFF:
            pos += 1
        if pos >= end:
            break
        marker = data[pos]
        pos += 1
        if marker == 0xD9:  # EOI
            break
        if marker in (0x00, 0x01) or (0xD0 <= marker <= 0xD8):
            continue
        if pos + 2 > end:
            break
        seg_len = struct.unpack_from(">H", data, pos)[0]
        seg_end = pos + seg_len
        p = pos + 2

        if marker == 0xDB:  # DQT
            while p < seg_end:
                pq_tq = data[p]
                p += 1
                pq = pq_tq >> 4
                tq = pq_tq & 0x0F
                if pq == 0:
                    vals = list(data[p : p + 64])
                    p += 64
                else:
                    vals = list(struct.unpack_from(">64H", data, p))
                    p += 128
                qt = [0] * 64
                for i in range(64):
                    qt[_ZIGZAG[i]] = vals[i]
                qtables[tq] = qt
        elif marker == 0xC0:  # SOF0 (Baseline DCT)
            precision = data[p]
            if precision != 8:
                raise ValueError(f"Unsupported JPEG precision: {precision}")
            height, width = struct.unpack_from(">HH", data, p + 1)
            ncomp = data[p + 5]
            p += 6
            components = []
            for _ in range(ncomp):
                cid = data[p]
                hv = data[p + 1]
                qtid = data[p + 2]
                p += 3
                components.append((cid, hv >> 4, hv & 0x0F, qtid))
        elif marker == 0xC4:  # DHT
            while p < seg_end:
                tc_th = data[p]
                p += 1
                tc = tc_th >> 4
                th = tc_th & 0x0F
                counts = list(data[p : p + 16])
                p += 16
                total = sum(counts)
                symbols = list(data[p : p + total])
                p += total
                tbl = _build_huffman_table(counts, symbols)
                if tc == 0:
                    dc_tables[th] = tbl
                else:
                    ac_tables[th] = tbl
        elif marker == 0xDD:  # DRI
            restart_interval = struct.unpack_from(">H", data, p)[0]
        elif marker == 0xDA:  # SOS
            ns = data[p]
            p += 1
            comp_id_to_idx = {c[0]: idx for idx, c in enumerate(components)}
            scan_comps = []
            for _ in range(ns):
                cs = data[p]
                td_ta = data[p + 1]
                p += 2
                scan_comps.append((comp_id_to_idx[cs], td_ta >> 4, td_ta & 0x0F))
            sos_end = seg_end
            break

        pos = seg_end

    if width == 0 or height == 0 or sos_end < 0:
        raise ValueError("Incomplete JPEG header")

    max_h = max(c[1] for c in components)
    max_v = max(c[2] for c in components)
    mcu_w = max_h * 8
    mcu_h = max_v * 8
    mcus_x = (width + mcu_w - 1) // mcu_w
    mcus_y = (height + mcu_h - 1) // mcu_h

    planes = [bytearray(width * height) for _ in range(len(components))]
    dc_pred = [0] * len(components)
    reader = _JpegBitReader(data, sos_end)
    zz = _ZIGZAG

    mcu_count = 0
    for my in range(mcus_y):
        for mx in range(mcus_x):
            if restart_interval > 0 and mcu_count > 0 and (mcu_count % restart_interval) == 0:
                reader.skip_restart_marker()
                dc_pred = [0] * len(components)
            mcu_count += 1

            for comp_idx, dc_id, ac_id in scan_comps:
                _, h_s, v_s, qt_id = components[comp_idx]
                qt = qtables[qt_id]
                dc_tbl = dc_tables[dc_id]
                ac_tbl = ac_tables[ac_id]
                plane = planes[comp_idx]
                scale_x = max_h // h_s
                scale_y = max_v // v_s

                for bv in range(v_s):
                    for bh in range(h_s):
                        block = [0] * 64
                        # DC
                        s = reader.decode_huffman(dc_tbl)
                        diff = _receive_extend(reader.read_bits(s), s) if s else 0
                        dc_pred[comp_idx] += diff
                        block[0] = dc_pred[comp_idx] * qt[0]

                        # AC
                        k = 1
                        while k < 64:
                            rs = reader.decode_huffman(ac_tbl)
                            if rs == 0:
                                break
                            r = rs >> 4
                            s = rs & 0x0F
                            if s == 0:
                                if r == 15:
                                    k += 16
                                    continue
                                break
                            k += r
                            if k >= 64:
                                break
                            ac_val = _receive_extend(reader.read_bits(s), s)
                            zpos = zz[k]
                            block[zpos] = ac_val * qt[zpos]
                            k += 1

                        pixels = _idct_8x8(block)
                        base_x = mx * mcu_w + bh * 8 * scale_x
                        base_y = my * mcu_h + bv * 8 * scale_y
                        if scale_x == 1 and scale_y == 1:
                            for py in range(8):
                                dy = base_y + py
                                if dy >= height:
                                    break
                                dst_row = dy * width + base_x
                                src_row = py * 8
                                copy_w = min(8, width - base_x)
                                if copy_w > 0:
                                    plane[dst_row : dst_row + copy_w] = pixels[src_row : src_row + copy_w]
                        else:
                            for py in range(8):
                                for sy in range(scale_y):
                                    dy = base_y + py * scale_y + sy
                                    if dy >= height:
                                        continue
                                    dst_row = dy * width
                                    for px in range(8):
                                        val = pixels[py * 8 + px]
                                        for sx in range(scale_x):
                                            dx = base_x + px * scale_x + sx
                                            if dx < width:
                                                plane[dst_row + dx] = val

    return width, height, len(components), planes


# =============================================================================
# BLP1 / BLP2 Texture Decoder -> (width, height, RGBA bytes)
# =============================================================================

def _decode_dxt_block_color(c0: int, c1: int, bits: int, is_dxt1: bool) -> List[Tuple[int, int, int, int]]:
    def _rgb565(c: int) -> Tuple[int, int, int]:
        r = ((c >> 11) & 31) * 255 // 31
        g = ((c >> 5) & 63) * 255 // 63
        b = (c & 31) * 255 // 31
        return (r, g, b)

    r0, g0, b0 = _rgb565(c0)
    r1, g1, b1 = _rgb565(c1)
    palette = [(r0, g0, b0, 255), (r1, g1, b1, 255)]
    if not is_dxt1 or c0 > c1:
        palette.append(((2 * r0 + r1) // 3, (2 * g0 + g1) // 3, (2 * b0 + b1) // 3, 255))
        palette.append(((r0 + 2 * r1) // 3, (g0 + 2 * g1) // 3, (b0 + 2 * b1) // 3, 255))
    else:
        palette.append(((r0 + r1) // 2, (g0 + g1) // 2, (b0 + b1) // 2, 255))
        palette.append((0, 0, 0, 0))
    return [palette[(bits >> (2 * i)) & 3] for i in range(16)]


def decode_blp(data: bytes) -> Tuple[int, int, bytes]:
    """Decode BLP1 or BLP2 binary data to (width, height, RGBA8888 bytes)."""
    magic = data[:4]
    if magic == b"BLP1":
        comp, flags, width, height, _ptype, _psub = struct.unpack_from("<IIIIII", data, 4)
        mip_offsets = struct.unpack_from("<16I", data, 28)
        mip_sizes = struct.unpack_from("<16I", data, 28 + 64)
        if comp == 0:
            # BLP1 JPEG: shared header + mip0 data; channels are stored directly as B, G, R, A
            jhdr_size = struct.unpack_from("<I", data, 156)[0]
            jhdr = data[160 : 160 + jhdr_size]
            mip0 = data[mip_offsets[0] : mip_offsets[0] + mip_sizes[0]]
            jw, jh, ncomp, planes = decode_jpeg_raw_channels(jhdr + mip0)
            rgba = bytearray(jw * jh * 4)
            npix = jw * jh
            if ncomp == 4:
                pb, pg, pr, pa = planes
                rgba[0::4] = pr
                rgba[1::4] = pg
                rgba[2::4] = pb
                if (flags & 0xFF) != 0:
                    rgba[3::4] = pa
                else:
                    rgba[3::4] = b"\xff" * npix
            elif ncomp == 3:
                pb, pg, pr = planes
                rgba[0::4] = pr
                rgba[1::4] = pg
                rgba[2::4] = pb
                rgba[3::4] = b"\xff" * npix
            else:
                p0 = planes[0]
                rgba[0::4] = p0
                rgba[1::4] = p0
                rgba[2::4] = p0
                rgba[3::4] = b"\xff" * npix
            return jw, jh, bytes(rgba)
        elif comp == 1:
            # BLP1 Palettized (256 BGRA entries at offset 156)
            palette = [struct.unpack_from("<BBBB", data, 156 + i * 4) for i in range(256)]
            off = mip_offsets[0]
            npix = width * height
            indices = data[off : off + npix]
            alpha_off = off + npix
            alpha_bits = flags & 0xFF
            rgba = bytearray(npix * 4)
            for i in range(npix):
                b, g, r, _ = palette[indices[i]]
                if alpha_bits == 8:
                    a = data[alpha_off + i]
                elif alpha_bits == 4:
                    ab = data[alpha_off + (i >> 1)]
                    a = ((ab >> 4) if (i & 1) else (ab & 0x0F)) * 17
                elif alpha_bits == 1:
                    ab = data[alpha_off + (i >> 3)]
                    a = 255 if ((ab >> (i & 7)) & 1) else 0
                else:
                    a = 255
                o = i * 4
                rgba[o] = r
                rgba[o + 1] = g
                rgba[o + 2] = b
                rgba[o + 3] = a
            return width, height, bytes(rgba)
        else:
            raise ValueError(f"Unsupported BLP1 compression: {comp}")

    elif magic == b"BLP2":
        _ver, enc, alpha_depth, alpha_enc, _has_mips, width, height = struct.unpack_from("<IBBBBII", data, 4)
        mip_offsets = struct.unpack_from("<16I", data, 20)
        mip_sizes = struct.unpack_from("<16I", data, 20 + 64)
        off = mip_offsets[0]
        npix = width * height
        if enc == 1:
            palette = [struct.unpack_from("<BBBB", data, 148 + i * 4) for i in range(256)]
            indices = data[off : off + npix]
            alpha_off = off + npix
            rgba = bytearray(npix * 4)
            for i in range(npix):
                b, g, r, _ = palette[indices[i]]
                if alpha_depth == 8:
                    a = data[alpha_off + i]
                elif alpha_depth == 4:
                    ab = data[alpha_off + (i >> 1)]
                    a = ((ab >> 4) if (i & 1) else (ab & 0x0F)) * 17
                elif alpha_depth == 1:
                    ab = data[alpha_off + (i >> 3)]
                    a = 255 if ((ab >> (i & 7)) & 1) else 0
                else:
                    a = 255
                o = i * 4
                rgba[o] = r
                rgba[o + 1] = g
                rgba[o + 2] = b
                rgba[o + 3] = a
            return width, height, bytes(rgba)
        elif enc == 2:
            # DXT1 (alpha_enc 0), DXT3 (alpha_enc 1), DXT5 (alpha_enc 7)
            rgba = bytearray(npix * 4)
            bw = max(1, (width + 3) // 4)
            bh = max(1, (height + 3) // 4)
            p = off
            for by in range(bh):
                for bx in range(bw):
                    alphas = None
                    if alpha_enc == 1:  # DXT3
                        abits = struct.unpack_from("<Q", data, p)[0]
                        p += 8
                        alphas = [((abits >> (4 * i)) & 0xF) * 17 for i in range(16)]
                    elif alpha_enc == 7:  # DXT5
                        a0, a1 = data[p], data[p + 1]
                        ap = [a0, a1]
                        if a0 > a1:
                            for k in range(1, 7):
                                ap.append(((7 - k) * a0 + k * a1) // 7)
                        else:
                            for k in range(1, 5):
                                ap.append(((5 - k) * a0 + k * a1) // 5)
                            ap.extend([0, 255])
                        abits = int.from_bytes(data[p + 2 : p + 8], "little")
                        p += 8
                        alphas = [ap[(abits >> (3 * i)) & 7] for i in range(16)]
                    c0, c1, cbits = struct.unpack_from("<HHI", data, p)
                    p += 8
                    colors = _decode_dxt_block_color(c0, c1, cbits, is_dxt1=(alpha_enc == 0))
                    for py in range(4):
                        dy = by * 4 + py
                        if dy >= height:
                            continue
                        for px in range(4):
                            dx = bx * 4 + px
                            if dx >= width:
                                continue
                            idx = py * 4 + px
                            r, g, b, a = colors[idx]
                            if alphas is not None:
                                a = alphas[idx]
                            elif alpha_depth == 0:
                                a = 255
                            o = (dy * width + dx) * 4
                            rgba[o] = r
                            rgba[o + 1] = g
                            rgba[o + 2] = b
                            rgba[o + 3] = a
            return width, height, bytes(rgba)
        elif enc == 3:
            rgba = bytearray(npix * 4)
            for i in range(npix):
                b, g, r, a = data[off + i * 4 : off + i * 4 + 4]
                rgba[i * 4 : i * 4 + 4] = bytes((r, g, b, a))
            return width, height, bytes(rgba)
        else:
            raise ValueError(f"Unsupported BLP2 encoding: {enc}")
    else:
        raise ValueError(f"Unknown BLP magic: {magic!r}")


# =============================================================================
# Warcraft III MDX Binary Parser (v800 / v900 / v1000)
# =============================================================================

@dataclass
class MdxSequence:
    name: str
    start: int
    end: int
    move_speed: float
    flags: int  # 1 = NonLooping


@dataclass
class MdxTexture:
    replaceable_id: int
    filename: str
    flags: int


@dataclass
class MdxLayer:
    filter_mode: int  # 0=None, 1=Transparent, 2=Blend, 3=Additive, 4=AddAlpha, 5=Modulate, 6=Modulate2x
    shading_flags: int  # 0x01=Unshaded, 0x10=TwoSided, ...
    texture_id: int
    alpha: float


@dataclass
class MdxMaterial:
    priority_plane: int
    flags: int
    layers: List[MdxLayer] = field(default_factory=list)


@dataclass
class MdxTrack:
    tag: str  # KGTR, KGRT, KGSC
    line_type: int  # 0=None, 1=Linear, 2=Hermite, 3=Bezier
    global_seq_id: int
    keyframes: List[Tuple[int, Tuple[float, ...]]]  # (time_ms, value_tuple)


@dataclass
class MdxNode:
    name: str
    object_id: int
    parent_id: int  # 0xFFFFFFFF = root
    flags: int
    kind: str  # BONE, HELP, ATCH, etc.
    tracks: Dict[str, MdxTrack] = field(default_factory=dict)


@dataclass
class MdxGeoset:
    vertices: List[Tuple[float, float, float]]
    normals: List[Tuple[float, float, float]]
    indices: List[int]
    vertex_groups: List[int]
    matrix_groups: List[List[int]]  # list of lists of bone object_ids
    material_id: int
    uv_sets: List[List[Tuple[float, float]]]
    skin_joints: Optional[List[Tuple[int, int, int, int]]] = None
    skin_weights: Optional[List[Tuple[float, float, float, float]]] = None


@dataclass
class MdxModel:
    version: int = 800
    name: str = ""
    sequences: List[MdxSequence] = field(default_factory=list)
    textures: List[MdxTexture] = field(default_factory=list)
    materials: List[MdxMaterial] = field(default_factory=list)
    geosets: List[MdxGeoset] = field(default_factory=list)
    nodes: Dict[int, MdxNode] = field(default_factory=dict)
    pivots: List[Tuple[float, float, float]] = field(default_factory=list)


def _read_cstr(data: bytes, offset: int, max_len: int) -> str:
    raw = data[offset : offset + max_len]
    nul = raw.find(b"\x00")
    if nul != -1:
        raw = raw[:nul]
    return raw.decode("utf-8", errors="replace")


def _parse_track(data: bytes, pos: int, tag: str) -> Tuple[MdxTrack, int]:
    """Parse a KGTR / KGRT / KGSC keyframe track starting right after the 4-byte tag."""
    num_tracks, line_type, global_seq_id = struct.unpack_from("<IIi", data, pos)
    pos += 12
    comp_count = 4 if tag == "KGRT" else 3
    fmt = "<4f" if comp_count == 4 else "<3f"
    val_size = comp_count * 4
    has_tangents = line_type > 1

    keyframes: List[Tuple[int, Tuple[float, ...]]] = []
    for _ in range(num_tracks):
        t = struct.unpack_from("<i", data, pos)[0]
        pos += 4
        val = struct.unpack_from(fmt, data, pos)
        pos += val_size
        if has_tangents:
            pos += val_size * 2  # skip inTan, outTan
        keyframes.append((t, val))

    return MdxTrack(tag=tag, line_type=line_type, global_seq_id=global_seq_id, keyframes=keyframes), pos


def _parse_node(data: bytes, pos: int, kind: str) -> Tuple[MdxNode, int]:
    """Parse a Warcraft III Node struct (inclusive size + header + optional KGTR/KGRT/KGSC)."""
    node_size = struct.unpack_from("<I", data, pos)[0]
    node_end = pos + node_size
    p = pos + 4
    name = _read_cstr(data, p, 80)
    p += 80
    object_id, parent_id, flags = struct.unpack_from("<III", data, p)
    p += 12

    tracks: Dict[str, MdxTrack] = {}
    while p + 4 <= node_end:
        sub_tag = data[p : p + 4].decode("ascii", errors="replace")
        if sub_tag in ("KGTR", "KGRT", "KGSC"):
            p += 4
            trk, p = _parse_track(data, p, sub_tag)
            tracks[sub_tag] = trk
        else:
            break

    return MdxNode(
        name=name,
        object_id=object_id,
        parent_id=parent_id,
        flags=flags,
        kind=kind,
        tracks=tracks,
    ), node_end


def parse_mdx(data: bytes) -> MdxModel:
    if data[:4] != b"MDLX":
        raise ValueError("Not an MDX file (missing MDLX header)")

    model = MdxModel()
    pos = 4
    total = len(data)

    while pos + 8 <= total:
        tag = data[pos : pos + 4].decode("ascii", errors="replace")
        size = struct.unpack_from("<I", data, pos + 4)[0]
        c_start = pos + 8
        c_end = c_start + size
        pos = c_end

        if tag == "VERS":
            model.version = struct.unpack_from("<I", data, c_start)[0]

        elif tag == "MODL":
            model.name = _read_cstr(data, c_start, 80)

        elif tag == "SEQS":
            p = c_start
            while p + 132 <= c_end:
                sname = _read_cstr(data, p, 80)
                s_start, s_end = struct.unpack_from("<II", data, p + 80)
                move_speed, flags = struct.unpack_from("<fI", data, p + 88)
                model.sequences.append(MdxSequence(sname, s_start, s_end, move_speed, flags))
                p += 132

        elif tag == "TEXS":
            p = c_start
            while p + 268 <= c_end:
                rep_id = struct.unpack_from("<I", data, p)[0]
                fname = _read_cstr(data, p + 4, 260)
                flags = struct.unpack_from("<I", data, p + 264)[0]
                model.textures.append(MdxTexture(rep_id, fname, flags))
                p += 268

        elif tag == "MTLS":
            p = c_start
            while p + 4 <= c_end:
                msz = struct.unpack_from("<I", data, p)[0]
                m_end = p + msz
                mp = p + 4
                prio, mflags = struct.unpack_from("<iI", data, mp)
                mp += 8
                if model.version >= 900:
                    # Reforged shader name (80 bytes)
                    mp += 80
                mat = MdxMaterial(priority_plane=prio, flags=mflags)
                if mp + 8 <= m_end and data[mp : mp + 4] == b"LAYS":
                    mp += 4
                    nlayers = struct.unpack_from("<I", data, mp)[0]
                    mp += 4
                    for _ in range(nlayers):
                        lsz = struct.unpack_from("<I", data, mp)[0]
                        l_end = mp + lsz
                        filter_mode, shading_flags, tex_id, _tanim_id, _coord_id, alpha = struct.unpack_from(
                            "<IIiii f", data, mp + 4
                        )
                        mat.layers.append(MdxLayer(filter_mode, shading_flags, tex_id, alpha))
                        mp = l_end
                model.materials.append(mat)
                p = m_end

        elif tag == "GEOS":
            p = c_start
            while p + 4 <= c_end:
                gsz = struct.unpack_from("<I", data, p)[0]
                g_end = p + gsz
                gp = p + 4

                # VRTX
                if data[gp : gp + 4] != b"VRTX":
                    raise ValueError(f"Expected VRTX at {gp}")
                gp += 4
                nvrtx = struct.unpack_from("<I", data, gp)[0]
                gp += 4
                verts = [struct.unpack_from("<3f", data, gp + i * 12) for i in range(nvrtx)]
                gp += nvrtx * 12

                # NRMS
                if data[gp : gp + 4] != b"NRMS":
                    raise ValueError(f"Expected NRMS at {gp}")
                gp += 4
                nnrms = struct.unpack_from("<I", data, gp)[0]
                gp += 4
                norms = [struct.unpack_from("<3f", data, gp + i * 12) for i in range(nnrms)]
                gp += nnrms * 12

                # PTYP
                gp += 4
                nptyp = struct.unpack_from("<I", data, gp)[0]
                gp += 4 + nptyp * 4

                # PCNT
                gp += 4
                npcnt = struct.unpack_from("<I", data, gp)[0]
                gp += 4 + npcnt * 4

                # PVTX
                if data[gp : gp + 4] != b"PVTX":
                    raise ValueError(f"Expected PVTX at {gp}")
                gp += 4
                npvtx = struct.unpack_from("<I", data, gp)[0]
                gp += 4
                indices = list(struct.unpack_from(f"<{npvtx}H", data, gp))
                gp += npvtx * 2

                # GNDX
                gp += 4
                ngndx = struct.unpack_from("<I", data, gp)[0]
                gp += 4
                vgroups = list(data[gp : gp + ngndx])
                gp += ngndx

                # MTGC
                gp += 4
                nmtgc = struct.unpack_from("<I", data, gp)[0]
                gp += 4
                mtgc = list(struct.unpack_from(f"<{nmtgc}I", data, gp))
                gp += nmtgc * 4

                # MATS
                gp += 4
                nmats = struct.unpack_from("<I", data, gp)[0]
                gp += 4
                mats_flat = list(struct.unpack_from(f"<{nmats}I", data, gp))
                gp += nmats * 4

                matrix_groups: List[List[int]] = []
                m_cursor = 0
                for cnt in mtgc:
                    matrix_groups.append(mats_flat[m_cursor : m_cursor + cnt])
                    m_cursor += cnt

                mat_id, _sel_grp, _sel_flags = struct.unpack_from("<III", data, gp)
                gp += 12

                if model.version >= 900:
                    # lod (4) + lod_name (80)
                    gp += 84

                # Bounds (28 bytes) + sequence extents
                gp += 28
                nextents = struct.unpack_from("<I", data, gp)[0]
                gp += 4 + nextents * 28

                skin_joints = None
                skin_weights = None
                uv_sets: List[List[Tuple[float, float]]] = []

                # Optional v900+ chunks (TANG, SKIN) before UVAS
                while gp + 4 <= g_end:
                    sub = data[gp : gp + 4]
                    if sub == b"TANG":
                        gp += 4
                        ntang = struct.unpack_from("<I", data, gp)[0]
                        gp += 4 + ntang * 16
                    elif sub == b"SKIN":
                        gp += 4
                        nskin = struct.unpack_from("<I", data, gp)[0]
                        gp += 4
                        n_v = nskin // 8
                        skin_joints = []
                        skin_weights = []
                        for vi in range(n_v):
                            b0, b1, b2, b3, w0, w1, w2, w3 = data[gp + vi * 8 : gp + vi * 8 + 8]
                            skin_joints.append((b0, b1, b2, b3))
                            s = w0 + w1 + w2 + w3
                            if s > 0:
                                skin_weights.append((w0 / s, w1 / s, w2 / s, w3 / s))
                            else:
                                skin_weights.append((1.0, 0.0, 0.0, 0.0))
                        gp += nskin
                    elif sub == b"UVAS":
                        gp += 4
                        nuvas = struct.unpack_from("<I", data, gp)[0]
                        gp += 4
                        for _ in range(nuvas):
                            if data[gp : gp + 4] != b"UVBS":
                                break
                            gp += 4
                            nuvs = struct.unpack_from("<I", data, gp)[0]
                            gp += 4
                            uvs = [struct.unpack_from("<2f", data, gp + i * 8) for i in range(nuvs)]
                            gp += nuvs * 8
                            uv_sets.append(uvs)
                        break
                    else:
                        break

                model.geosets.append(
                    MdxGeoset(
                        vertices=verts,
                        normals=norms,
                        indices=indices,
                        vertex_groups=vgroups,
                        matrix_groups=matrix_groups,
                        material_id=mat_id,
                        uv_sets=uv_sets,
                        skin_joints=skin_joints,
                        skin_weights=skin_weights,
                    )
                )
                p = g_end

        elif tag == "BONE":
            p = c_start
            while p < c_end:
                node, p = _parse_node(data, p, "BONE")
                p += 8  # geoset_id (4) + geoset_anim_id (4)
                model.nodes[node.object_id] = node

        elif tag == "HELP":
            p = c_start
            while p < c_end:
                node, p = _parse_node(data, p, "HELP")
                model.nodes[node.object_id] = node

        elif tag in ("ATCH", "LITE", "PREM", "PRE2", "RIBB"):
            p = c_start
            while p + 4 <= c_end:
                item_sz = struct.unpack_from("<I", data, p)[0]
                node, _ = _parse_node(data, p + 4, tag)
                model.nodes[node.object_id] = node
                p += item_sz

        elif tag == "EVTS":
            p = c_start
            while p < c_end:
                node, p = _parse_node(data, p, "EVTS")
                model.nodes[node.object_id] = node
                if p + 4 <= c_end and data[p : p + 4] == b"KEVT":
                    p += 4
                    cnt, _gs = struct.unpack_from("<Ii", data, p)
                    p += 8 + cnt * 4

        elif tag == "CLID":
            p = c_start
            while p < c_end:
                node, p = _parse_node(data, p, "CLID")
                model.nodes[node.object_id] = node
                shape_type = struct.unpack_from("<I", data, p)[0]
                p += 4
                if shape_type in (0, 1):  # Box / Plane (2 vec3)
                    p += 24
                elif shape_type == 2:  # Sphere (1 vec3 + radius)
                    p += 16
                elif shape_type == 3:  # Cylinder (2 vec3 + radius)
                    p += 28

        elif tag == "PIVT":
            count = size // 12
            model.pivots = [struct.unpack_from("<3f", data, c_start + i * 12) for i in range(count)]

    return model


# =============================================================================
# Coordinate Conversion (MDX right-handed Z-up -> glTF 2.0 right-handed Y-up)
# =============================================================================

def _mdx_vec_to_gltf(v: Tuple[float, float, float], scale: float = 1.0) -> Tuple[float, float, float]:
    """
    Right-handed rotation (det = +1):
      MDX (X=fwd, Y=left, Z=up) -> glTF (X=Y_mdx, Y=Z_mdx, Z=X_mdx)
    In Blender (glTF importer maps (gx, gy, gz) -> (gx, -gz, gy)):
      character stands upright (+Z up) and faces -Y (standard Blender Front View).
    """
    return (v[1] * scale, v[2] * scale, v[0] * scale)


def _mdx_norm_to_gltf(n: Tuple[float, float, float]) -> Tuple[float, float, float]:
    x, y, z = n[1], n[2], n[0]
    ln = math.sqrt(x * x + y * y + z * z)
    if ln < 1e-8:
        return (0.0, 1.0, 0.0)
    return (x / ln, y / ln, z / ln)


def _mdx_quat_to_gltf(q: Tuple[float, float, float, float]) -> Tuple[float, float, float, float]:
    qx, qy, qz, qw = q[1], q[2], q[0], q[3]
    ln = math.sqrt(qx * qx + qy * qy + qz * qz + qw * qw)
    if ln < 1e-8:
        return (0.0, 0.0, 0.0, 1.0)
    return (qx / ln, qy / ln, qz / ln, qw / ln)


def _mdx_scale_to_gltf(s: Tuple[float, float, float]) -> Tuple[float, float, float]:
    return (s[1], s[2], s[0])


# =============================================================================
# Texture Resolver
# =============================================================================

def _find_texture_file(tex_path: str, search_dirs: List[str]) -> Optional[str]:
    if not tex_path:
        return None
    norm = tex_path.replace("\\", "/")
    base = os.path.basename(norm)
    stem = os.path.splitext(base)[0].lower()
    candidates = [base.lower(), stem + ".blp", stem + ".png", stem + ".tga"]

    for d in search_dirs:
        if not d or not os.path.isdir(d):
            continue
        # Direct relative path match
        rel = os.path.join(d, *norm.split("/"))
        if os.path.isfile(rel):
            return rel
        # Case-insensitive basename match in directory
        try:
            entries = os.listdir(d)
        except OSError:
            continue
        lower_map = {e.lower(): os.path.join(d, e) for e in entries}
        for c in candidates:
            if c in lower_map and os.path.isfile(lower_map[c]):
                return lower_map[c]
    return None


# =============================================================================
# glTF 2.0 (.glb) Builder
# =============================================================================

class GlbBuilder:
    def __init__(self) -> None:
        self.bin = bytearray()
        self.buffer_views: List[dict] = []
        self.accessors: List[dict] = []
        self.images: List[dict] = []
        self.textures: List[dict] = []
        self.materials: List[dict] = []
        self.meshes: List[dict] = []
        self.nodes: List[dict] = []
        self.skins: List[dict] = []
        self.animations: List[dict] = []

    def _pad4(self) -> None:
        rem = len(self.bin) & 3
        if rem:
            self.bin.extend(b"\x00" * (4 - rem))

    def add_buffer_view(self, raw: bytes, target: Optional[int] = None) -> int:
        self._pad4()
        offset = len(self.bin)
        self.bin.extend(raw)
        bv: dict = {
            "buffer": 0,
            "byteOffset": offset,
            "byteLength": len(raw),
        }
        if target is not None:
            bv["target"] = target
        idx = len(self.buffer_views)
        self.buffer_views.append(bv)
        return idx

    def add_accessor(
        self,
        raw: bytes,
        component_type: int,
        count: int,
        acc_type: str,
        target: Optional[int] = None,
        min_vals: Optional[List[float]] = None,
        max_vals: Optional[List[float]] = None,
    ) -> int:
        bv_idx = self.add_buffer_view(raw, target=target)
        acc: dict = {
            "bufferView": bv_idx,
            "componentType": component_type,
            "count": count,
            "type": acc_type,
        }
        if min_vals is not None:
            acc["min"] = min_vals
        if max_vals is not None:
            acc["max"] = max_vals
        idx = len(self.accessors)
        self.accessors.append(acc)
        return idx

    def add_png_texture(self, png_bytes: bytes, name: str) -> int:
        bv_idx = self.add_buffer_view(png_bytes)
        img_idx = len(self.images)
        self.images.append({"bufferView": bv_idx, "mimeType": "image/png", "name": name})
        tex_idx = len(self.textures)
        self.textures.append({"source": img_idx, "name": name})
        return tex_idx

    def build_glb(self, scene_nodes: List[int], scene_name: str) -> bytes:
        self._pad4()
        gltf: dict = {
            "asset": {
                "version": "2.0",
                "generator": "mdx2glb.py (Warcraft III MDX/BLP -> glTF 2.0)",
            },
            "scene": 0,
            "scenes": [{"name": scene_name or "Scene", "nodes": scene_nodes}],
            "nodes": self.nodes,
            "meshes": self.meshes,
            "accessors": self.accessors,
            "bufferViews": self.buffer_views,
            "buffers": [{"byteLength": len(self.bin)}],
        }
        if self.materials:
            gltf["materials"] = self.materials
        if self.textures:
            gltf["textures"] = self.textures
        if self.images:
            gltf["images"] = self.images
        if self.skins:
            gltf["skins"] = self.skins
        if self.animations:
            gltf["animations"] = self.animations

        json_bytes = json.dumps(gltf, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        json_pad = (4 - (len(json_bytes) & 3)) & 3
        json_bytes += b" " * json_pad

        bin_bytes = bytes(self.bin)
        total_len = 12 + 8 + len(json_bytes) + 8 + len(bin_bytes)

        out = bytearray()
        out.extend(struct.pack("<III", 0x46546C67, 2, total_len))  # 'glTF', version 2
        out.extend(struct.pack("<II", len(json_bytes), 0x4E4F534A))  # 'JSON'
        out.extend(json_bytes)
        out.extend(struct.pack("<II", len(bin_bytes), 0x004E4942))   # 'BIN\0'
        out.extend(bin_bytes)
        return bytes(out)


def _sample_track_linear(
    keyframes: List[Tuple[int, Tuple[float, ...]]],
    t: int,
    is_quat: bool,
) -> Tuple[float, ...]:
    if not keyframes:
        return (0.0, 0.0, 0.0, 1.0) if is_quat else (0.0, 0.0, 0.0)
    if t <= keyframes[0][0]:
        return keyframes[0][1]
    if t >= keyframes[-1][0]:
        return keyframes[-1][1]
    # Binary search
    lo, hi = 0, len(keyframes) - 1
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        if keyframes[mid][0] <= t:
            lo = mid
        else:
            hi = mid
    t0, v0 = keyframes[lo]
    t1, v1 = keyframes[hi]
    if t1 == t0:
        return v0
    f = (t - t0) / (t1 - t0)
    if is_quat:
        dot = sum(a * b for a, b in zip(v0, v1))
        if dot < 0.0:
            v1 = tuple(-b for b in v1)
        res = tuple(a + (b - a) * f for a, b in zip(v0, v1))
        ln = math.sqrt(sum(c * c for c in res))
        return tuple(c / ln for c in res) if ln > 1e-8 else (0.0, 0.0, 0.0, 1.0)
    return tuple(a + (b - a) * f for a, b in zip(v0, v1))


# Warcraft III standard player team colors (RGB)
TEAM_COLORS: Dict[str, Tuple[int, int, int]] = {
    "red": (255, 3, 3),
    "blue": (0, 66, 255),
    "teal": (28, 230, 185),
    "purple": (84, 0, 129),
    "yellow": (255, 252, 1),
    "orange": (254, 138, 14),
    "green": (32, 192, 0),
    "pink": (229, 91, 176),
    "gray": (149, 150, 151),
    "lightblue": (126, 191, 241),
    "darkgreen": (16, 98, 70),
    "brown": (78, 42, 4),
}


def _parse_team_color(spec: str) -> Tuple[int, int, int]:
    s = (spec or "red").strip().lower()
    if s in TEAM_COLORS:
        return TEAM_COLORS[s]
    if s.startswith("#") and len(s) == 7:
        return (int(s[1:3], 16), int(s[3:5], 16), int(s[5:7], 16))
    return TEAM_COLORS["red"]


def _make_team_color_rgba(rgb: Tuple[int, int, int], size: int = 16) -> Tuple[int, int, bytes]:
    px = bytes((rgb[0], rgb[1], rgb[2], 255))
    return size, size, px * (size * size)


_TEAM_GLOW_CACHE: Dict[Tuple[Tuple[int, int, int], int], Tuple[int, int, bytes, bytes]] = {}
_BLP_DECODE_CACHE: Dict[str, Tuple[int, int, bytes, bytes]] = {}  # cache_key -> (w, h, rgba, png_bytes)


def _make_team_glow_rgba(rgb: Tuple[int, int, int], size: int = 256) -> Tuple[int, int, bytes, bytes]:
    """Generate (and cache) a Warcraft III radial TeamGlow (ReplaceableId 2) RGBA + PNG."""
    key = (rgb, size)
    cached = _TEAM_GLOW_CACHE.get(key)
    if cached is not None:
        return cached
    r_c, g_c, b_c = rgb
    half = (size - 1) * 0.5
    rgba = bytearray(size * size * 4)
    rgba[0::4] = bytes((r_c,)) * (size * size)
    rgba[1::4] = bytes((g_c,)) * (size * size)
    rgba[2::4] = bytes((b_c,)) * (size * size)
    alphas = bytearray(size * size)
    idx = 0
    for y in range(size):
        dy = (y - half) / half
        dy2 = dy * dy
        for x in range(size):
            dx = (x - half) / half
            d2 = dx * dx + dy2
            if d2 < 1.0:
                f = 1.0 - math.sqrt(d2)
                alphas[idx] = int((f * f) * 255.0 + 0.5)
            idx += 1
    rgba[3::4] = alphas
    rgba_b = bytes(rgba)
    png_b = encode_png_rgba(size, size, rgba_b)
    res = (size, size, rgba_b, png_b)
    _TEAM_GLOW_CACHE[key] = res
    return res


def _composite_over_team_color(
    width: int, height: int, rgba: bytes, tc_rgb: Tuple[int, int, int]
) -> bytes:
    """
    Composite a Warcraft III team-colored skin texture over a solid TeamColor layer:
      out_rgb = src_rgb * (src_a / 255) + tc_rgb * (1 - src_a / 255)
      out_a   = 255 (fully opaque, eliminating BLEND depth-sorting inside-out artifacts)
    """
    tr, tg, tb = tc_rgb
    out = bytearray(width * height * 4)
    for i in range(0, len(rgba), 4):
        sr = rgba[i]
        sg = rgba[i + 1]
        sb = rgba[i + 2]
        sa = rgba[i + 3]
        if sa == 255:
            out[i] = sr
            out[i + 1] = sg
            out[i + 2] = sb
            out[i + 3] = 255
        elif sa == 0:
            out[i] = tr
            out[i + 1] = tg
            out[i + 2] = tb
            out[i + 3] = 255
        else:
            inv = 255 - sa
            out[i] = (sr * sa + tr * inv + 127) // 255
            out[i + 1] = (sg * sa + tg * inv + 127) // 255
            out[i + 2] = (sb * sa + tb * inv + 127) // 255
            out[i + 3] = 255
    return bytes(out)


def _app_dir() -> str:
    """Return directory containing the script or frozen PyInstaller executable."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def convert_mdx_to_glb(
    mdx_path: str,
    glb_path: str,
    scale: float = 0.01,
    tex_dirs: Optional[List[str]] = None,
    include_anims: bool = True,
    dump_textures: bool = False,
    team_color: str = "red",
    mpq_pool: Optional[MpqPool] = None,
) -> dict:
    with open(mdx_path, "rb") as f:
        mdx_data = f.read()

    model = parse_mdx(mdx_data)
    builder = GlbBuilder()
    tc_rgb = _parse_team_color(team_color)

    search_dirs = [os.path.dirname(os.path.abspath(mdx_path)), os.getcwd()]
    if tex_dirs:
        search_dirs = list(tex_dirs) + search_dirs

    # Auto-open default ./w3files MPQ pool if caller did not pass one
    owned_pool: Optional[MpqPool] = None
    if mpq_pool is None:
        script_w3 = os.path.join(_app_dir(), "w3files")
        if os.path.isdir(script_w3):
            owned_pool = MpqPool([script_w3])
            mpq_pool = owned_pool

    # 1. Resolve & decode textures (keep raw RGBA for multi-layer team-color compositing)
    mdx_tex_to_gltf: Dict[int, int] = {}
    decoded_rgba: Dict[int, Tuple[int, int, bytes, str]] = {}  # tidx -> (w, h, rgba, name)
    composited_tc_cache: Dict[int, int] = {}  # tidx -> gltf texture index (composited over team color)
    resolved_textures: List[str] = []
    missing_textures: List[str] = []

    try:
        for tidx, tex in enumerate(model.textures):
            if tex.replaceable_id == 1:
                tw, th, rgba = _make_team_color_rgba(tc_rgb)
                png_bytes = encode_png_rgba(tw, th, rgba)
                mdx_tex_to_gltf[tidx] = builder.add_png_texture(png_bytes, "TeamColor")
                decoded_rgba[tidx] = (tw, th, rgba, "TeamColor")
                resolved_textures.append(f"ReplaceableId 1 (TeamColor) -> #{tc_rgb[0]:02x}{tc_rgb[1]:02x}{tc_rgb[2]:02x}")
                continue
            if tex.replaceable_id == 2:
                tw, th, rgba, png_bytes = _make_team_glow_rgba(tc_rgb)
                mdx_tex_to_gltf[tidx] = builder.add_png_texture(png_bytes, "TeamGlow")
                decoded_rgba[tidx] = (tw, th, rgba, "TeamGlow")
                resolved_textures.append(f"ReplaceableId 2 (TeamGlow) -> procedural radial #{tc_rgb[0]:02x}{tc_rgb[1]:02x}{tc_rgb[2]:02x}")
                continue
            if not tex.filename:
                continue

            found = _find_texture_file(tex.filename, search_dirs)
            raw_tex: Optional[bytes] = None
            src_label = ""
            ext = ""
            cache_key = ""
            tex_name = os.path.splitext(os.path.basename(tex.filename.replace("\\", "/")))[0]

            if found:
                ext = os.path.splitext(found)[1].lower()
                tex_name = os.path.splitext(os.path.basename(found))[0]
                src_label = os.path.basename(found)
                try:
                    st = os.stat(found)
                    cache_key = f"file:{os.path.abspath(found)}:{st.st_mtime_ns}:{st.st_size}"
                except OSError:
                    cache_key = ""
                if cache_key and cache_key in _BLP_DECODE_CACHE and ext == ".blp":
                    tw, th, rgba, png_bytes = _BLP_DECODE_CACHE[cache_key]
                    decoded_rgba[tidx] = (tw, th, rgba, tex_name)
                    if dump_textures:
                        out_png = os.path.join(os.path.dirname(os.path.abspath(glb_path)), tex_name + ".png")
                        with open(out_png, "wb") as pf:
                            pf.write(png_bytes)
                    mdx_tex_to_gltf[tidx] = builder.add_png_texture(png_bytes, tex_name)
                    resolved_textures.append(f"{tex.filename} -> {src_label}")
                    continue
                with open(found, "rb") as tf:
                    raw_tex = tf.read()
            elif mpq_pool is not None:
                norm_mpq = tex.filename.replace("/", "\\").lstrip("\\").lower()
                cache_key = f"mpq:{norm_mpq}"
                ext = os.path.splitext(tex.filename)[1].lower() or ".blp"
                if cache_key in _BLP_DECODE_CACHE and ext == ".blp":
                    tw, th, rgba, png_bytes = _BLP_DECODE_CACHE[cache_key]
                    decoded_rgba[tidx] = (tw, th, rgba, tex_name)
                    if dump_textures:
                        out_png = os.path.join(os.path.dirname(os.path.abspath(glb_path)), tex_name + ".png")
                        with open(out_png, "wb") as pf:
                            pf.write(png_bytes)
                    mdx_tex_to_gltf[tidx] = builder.add_png_texture(png_bytes, tex_name)
                    resolved_textures.append(f"{tex.filename} -> MPQ (cache)")
                    continue
                mpq_hit = mpq_pool.read_file(tex.filename)
                if mpq_hit is not None:
                    raw_tex, arch_name = mpq_hit
                    src_label = f"{arch_name}!{tex.filename}"

            if raw_tex is None:
                missing_textures.append(tex.filename)
                continue

            if ext == ".blp":
                tw, th, rgba = decode_blp(raw_tex)
                decoded_rgba[tidx] = (tw, th, rgba, tex_name)
                png_bytes = encode_png_rgba(tw, th, rgba)
                if cache_key:
                    _BLP_DECODE_CACHE[cache_key] = (tw, th, rgba, png_bytes)
                if dump_textures:
                    out_png = os.path.join(
                        os.path.dirname(os.path.abspath(glb_path)),
                        tex_name + ".png",
                    )
                    with open(out_png, "wb") as pf:
                        pf.write(png_bytes)
            elif ext == ".png":
                png_bytes = raw_tex
            else:
                missing_textures.append(f"{tex.filename} (unsupported ext {ext})")
                continue
            mdx_tex_to_gltf[tidx] = builder.add_png_texture(png_bytes, tex_name)
            resolved_textures.append(f"{tex.filename} -> {src_label}")
    finally:
        if owned_pool is not None:
            owned_pool.close()

    # 2. Build glTF materials (with proper Warcraft III TeamColor compositing & TeamGlow emission)
    for midx, mat in enumerate(model.materials):
        gmat: dict = {
            "name": f"Material_{midx}",
            "pbrMetallicRoughness": {
                "baseColorFactor": [1.0, 1.0, 1.0, 1.0],
                "metallicFactor": 0.0,
                "roughnessFactor": 0.85,
            },
        }

        # Detect classic Warcraft III 2-layer TeamColor material:
        #   Layer 0: ReplaceableId 1 (TeamColor, opaque)
        #   Layer 1: Skin texture with filter_mode 1 (Transparent) or 2 (Blend)
        is_tc_composite = (
            len(mat.layers) >= 2
            and 0 <= mat.layers[0].texture_id < len(model.textures)
            and model.textures[mat.layers[0].texture_id].replaceable_id == 1
            and mat.layers[1].texture_id in decoded_rgba
            and mat.layers[1].filter_mode in (1, 2)
        )

        if is_tc_composite:
            skin_layer = mat.layers[1]
            skin_tid = skin_layer.texture_id
            if skin_tid not in composited_tc_cache:
                tw, th, s_rgba, s_name = decoded_rgba[skin_tid]
                comp_rgba = _composite_over_team_color(tw, th, s_rgba, tc_rgb)
                comp_png = encode_png_rgba(tw, th, comp_rgba)
                if dump_textures:
                    out_png = os.path.join(
                        os.path.dirname(os.path.abspath(glb_path)),
                        s_name + "_teamcolor.png",
                    )
                    with open(out_png, "wb") as pf:
                        pf.write(comp_png)
                composited_tc_cache[skin_tid] = builder.add_png_texture(comp_png, s_name + "_TeamColor")

            gmat["pbrMetallicRoughness"]["baseColorTexture"] = {
                "index": composited_tc_cache[skin_tid]
            }
            # Fully opaque because Layer 0 is solid opaque TeamColor!
            gmat["alphaMode"] = "OPAQUE"
            if (mat.layers[0].shading_flags & 0x10) or (skin_layer.shading_flags & 0x10):
                gmat["doubleSided"] = True
            builder.materials.append(gmat)
            continue

        # Standard single-layer (or non-TC) material
        chosen_layer: Optional[MdxLayer] = None
        for layer in mat.layers:
            if layer.texture_id in mdx_tex_to_gltf:
                chosen_layer = layer
                break
        if chosen_layer is None and mat.layers:
            chosen_layer = mat.layers[-1]

        if chosen_layer is not None:
            tex_ref_idx = mdx_tex_to_gltf.get(chosen_layer.texture_id)
            is_glow = (
                0 <= chosen_layer.texture_id < len(model.textures)
                and model.textures[chosen_layer.texture_id].replaceable_id == 2
            )
            if tex_ref_idx is not None:
                gmat["pbrMetallicRoughness"]["baseColorTexture"] = {"index": tex_ref_idx}
            if chosen_layer.shading_flags & 0x10:
                gmat["doubleSided"] = True
            fm = chosen_layer.filter_mode
            if fm == 1:  # Transparent (alpha test / cutout)
                gmat["alphaMode"] = "MASK"
                gmat["alphaCutoff"] = 0.5
            elif fm in (2, 3, 4) or is_glow:  # Blend / Additive / AddAlpha / TeamGlow
                gmat["alphaMode"] = "BLEND"
                if fm in (3, 4) or is_glow:
                    gmat["doubleSided"] = True
                    if tex_ref_idx is not None:
                        gmat["emissiveTexture"] = {"index": tex_ref_idx}
                        gmat["emissiveFactor"] = [1.0, 1.0, 1.0]
            if chosen_layer.alpha < 1.0:
                gmat["pbrMetallicRoughness"]["baseColorFactor"][3] = max(0.0, min(1.0, chosen_layer.alpha))
        builder.materials.append(gmat)

    # 3. Build skeleton hierarchy from all MDX nodes + pivots
    # Collect all referenced object_ids so every parent/bone exists
    all_obj_ids = sorted(model.nodes.keys())
    obj_id_to_node_idx: Dict[int, int] = {}

    def _pivot_gltf(oid: int) -> Tuple[float, float, float]:
        if 0 <= oid < len(model.pivots):
            return _mdx_vec_to_gltf(model.pivots[oid], scale)
        return (0.0, 0.0, 0.0)

    # Create a root container node for the model
    root_node_idx = len(builder.nodes)
    builder.nodes.append({"name": model.name or os.path.splitext(os.path.basename(mdx_path))[0], "children": []})

    # Pre-create glTF nodes for every MDX node
    for oid in all_obj_ids:
        mnode = model.nodes[oid]
        nidx = len(builder.nodes)
        obj_id_to_node_idx[oid] = nidx
        p_world = _pivot_gltf(oid)
        if mnode.parent_id != 0xFFFFFFFF and mnode.parent_id in model.nodes:
            p_parent = _pivot_gltf(mnode.parent_id)
            local_t = (p_world[0] - p_parent[0], p_world[1] - p_parent[1], p_world[2] - p_parent[2])
        else:
            local_t = p_world
        gnode: dict = {
            "name": mnode.name or f"{mnode.kind}_{oid}",
            "translation": [local_t[0], local_t[1], local_t[2]],
        }
        builder.nodes.append(gnode)

    # Link parent -> children
    root_joint_nodes: List[int] = []
    for oid in all_obj_ids:
        mnode = model.nodes[oid]
        nidx = obj_id_to_node_idx[oid]
        if mnode.parent_id != 0xFFFFFFFF and mnode.parent_id in obj_id_to_node_idx:
            p_nidx = obj_id_to_node_idx[mnode.parent_id]
            builder.nodes[p_nidx].setdefault("children", []).append(nidx)
        else:
            builder.nodes[root_node_idx]["children"].append(nidx)
            root_joint_nodes.append(nidx)

    # Build Skin (all MDX nodes as joints so any BONE/HELP referenced by MATS resolves cleanly)
    joint_node_indices: List[int] = [obj_id_to_node_idx[oid] for oid in all_obj_ids]
    obj_id_to_joint_slot: Dict[int, int] = {oid: slot for slot, oid in enumerate(all_obj_ids)}

    skin_idx: Optional[int] = None
    if joint_node_indices:
        ibm_bytes = bytearray()
        for oid in all_obj_ids:
            px, py, pz = _pivot_gltf(oid)
            # Column-major 4x4 translation(-px, -py, -pz)
            ibm_bytes.extend(
                struct.pack(
                    "<16f",
                    1.0, 0.0, 0.0, 0.0,
                    0.0, 1.0, 0.0, 0.0,
                    0.0, 0.0, 1.0, 0.0,
                    -px, -py, -pz, 1.0,
                )
            )
        ibm_acc = builder.add_accessor(bytes(ibm_bytes), 5126, len(joint_node_indices), "MAT4")
        skin_idx = len(builder.skins)
        skin_def: dict = {
            "name": "Armature",
            "inverseBindMatrices": ibm_acc,
            "joints": joint_node_indices,
        }
        if len(root_joint_nodes) == 1:
            skin_def["skeleton"] = root_joint_nodes[0]
        else:
            skin_def["skeleton"] = root_node_idx
        builder.skins.append(skin_def)

    # 4. Build meshes (one mesh node per geoset for easy editing in Blender)
    total_verts = 0
    total_tris = 0

    for gidx, geo in enumerate(model.geosets):
        nvrtx = len(geo.vertices)
        if nvrtx == 0 or not geo.indices:
            continue
        total_verts += nvrtx
        total_tris += len(geo.indices) // 3

        # Positions
        pos_list = [_mdx_vec_to_gltf(v, scale) for v in geo.vertices]
        pos_raw = b"".join(struct.pack("<3f", *v) for v in pos_list)
        pmin = [min(v[c] for v in pos_list) for c in range(3)]
        pmax = [max(v[c] for v in pos_list) for c in range(3)]
        pos_acc = builder.add_accessor(pos_raw, 5126, nvrtx, "VEC3", target=34962, min_vals=pmin, max_vals=pmax)

        attrs: dict = {"POSITION": pos_acc}

        # Normals
        if len(geo.normals) == nvrtx:
            nrm_raw = b"".join(struct.pack("<3f", *_mdx_norm_to_gltf(n)) for n in geo.normals)
            attrs["NORMAL"] = builder.add_accessor(nrm_raw, 5126, nvrtx, "VEC3", target=34962)

        # UVs
        for uv_i, uvs in enumerate(geo.uv_sets):
            if len(uvs) == nvrtx:
                uv_raw = b"".join(struct.pack("<2f", u, v) for (u, v) in uvs)
                attrs[f"TEXCOORD_{uv_i}"] = builder.add_accessor(uv_raw, 5126, nvrtx, "VEC2", target=34962)

        # Skinning weights (JOINTS_0 / WEIGHTS_0)
        if skin_idx is not None:
            j_bytes = bytearray()
            w_bytes = bytearray()
            if geo.skin_joints is not None and geo.skin_weights is not None and len(geo.skin_joints) == nvrtx:
                for vi in range(nvrtx):
                    jb = geo.skin_joints[vi]
                    wb = geo.skin_weights[vi]
                    jslots = [obj_id_to_joint_slot.get(b, 0) for b in jb]
                    j_bytes.extend(struct.pack("<4H", *jslots))
                    w_bytes.extend(struct.pack("<4f", *wb))
            else:
                for vi in range(nvrtx):
                    vg = geo.vertex_groups[vi] if vi < len(geo.vertex_groups) else 0
                    bones = geo.matrix_groups[vg] if vg < len(geo.matrix_groups) else []
                    valid_slots = [obj_id_to_joint_slot[b] for b in bones if b in obj_id_to_joint_slot]
                    if not valid_slots:
                        j_bytes.extend(struct.pack("<4H", 0, 0, 0, 0))
                        w_bytes.extend(struct.pack("<4f", 1.0, 0.0, 0.0, 0.0))
                    else:
                        used = valid_slots[:4]
                        w_each = 1.0 / len(used)
                        js = used + [0] * (4 - len(used))
                        ws = [w_each] * len(used) + [0.0] * (4 - len(used))
                        j_bytes.extend(struct.pack("<4H", *js))
                        w_bytes.extend(struct.pack("<4f", *ws))
            attrs["JOINTS_0"] = builder.add_accessor(bytes(j_bytes), 5123, nvrtx, "VEC4", target=34962)
            attrs["WEIGHTS_0"] = builder.add_accessor(bytes(w_bytes), 5126, nvrtx, "VEC4", target=34962)

        # Indices
        max_idx = max(geo.indices)
        if max_idx < 65536:
            idx_raw = struct.pack(f"<{len(geo.indices)}H", *geo.indices)
            idx_acc = builder.add_accessor(idx_raw, 5123, len(geo.indices), "SCALAR", target=34963)
        else:
            idx_raw = struct.pack(f"<{len(geo.indices)}I", *geo.indices)
            idx_acc = builder.add_accessor(idx_raw, 5125, len(geo.indices), "SCALAR", target=34963)

        prim: dict = {"attributes": attrs, "indices": idx_acc}
        if 0 <= geo.material_id < len(builder.materials):
            prim["material"] = geo.material_id

        mesh_idx = len(builder.meshes)
        builder.meshes.append({"name": f"Geoset_{gidx}", "primitives": [prim]})

        mesh_node_idx = len(builder.nodes)
        mnode_def: dict = {"name": f"Geoset_{gidx}", "mesh": mesh_idx}
        if skin_idx is not None:
            mnode_def["skin"] = skin_idx
        builder.nodes.append(mnode_def)
        builder.nodes[root_node_idx]["children"].append(mesh_node_idx)

    # 5. Build animations from SEQS
    exported_anims = 0
    if include_anims and model.sequences:
        for seq in model.sequences:
            if seq.end <= seq.start:
                continue
            channels: List[dict] = []
            samplers: List[dict] = []

            for oid in all_obj_ids:
                mnode = model.nodes[oid]
                nidx = obj_id_to_node_idx[oid]
                p_world = _pivot_gltf(oid)
                if mnode.parent_id != 0xFFFFFFFF and mnode.parent_id in model.nodes:
                    p_parent = _pivot_gltf(mnode.parent_id)
                    rest_t = (p_world[0] - p_parent[0], p_world[1] - p_parent[1], p_world[2] - p_parent[2])
                else:
                    rest_t = p_world

                for tag, path_name, is_quat in (
                    ("KGTR", "translation", False),
                    ("KGRT", "rotation", True),
                    ("KGSC", "scale", False),
                ):
                    trk = mnode.tracks.get(tag)
                    if trk is None or not trk.keyframes:
                        continue
                    # Skip global-sequence tracks here (they run on their own independent timer)
                    if trk.global_seq_id != -1:
                        continue

                    # Slice keyframes inside [seq.start, seq.end]
                    kfs = [kf for kf in trk.keyframes if seq.start <= kf[0] <= seq.end]
                    if not kfs:
                        continue

                    # Ensure start & end boundary keys exist for clean looping/clipping
                    if kfs[0][0] > seq.start:
                        kfs.insert(0, (seq.start, _sample_track_linear(trk.keyframes, seq.start, is_quat)))
                    if kfs[-1][0] < seq.end:
                        kfs.append((seq.end, _sample_track_linear(trk.keyframes, seq.end, is_quat)))

                    # Deduplicate identical timestamps (strictly increasing required by glTF 2.0)
                    dedup: List[Tuple[int, Tuple[float, ...]]] = []
                    for kt, kv in kfs:
                        if dedup and dedup[-1][0] == kt:
                            dedup[-1] = (kt, kv)
                        else:
                            dedup.append((kt, kv))
                    if len(dedup) < 1:
                        continue

                    times = [(kt - seq.start) / 1000.0 for kt, _ in dedup]
                    t_raw = struct.pack(f"<{len(times)}f", *times)
                    t_acc = builder.add_accessor(
                        t_raw, 5126, len(times), "SCALAR",
                        min_vals=[times[0]], max_vals=[times[-1]],
                    )

                    if tag == "KGTR":
                        vals = []
                        for _, kv in dedup:
                            dt = _mdx_vec_to_gltf((kv[0], kv[1], kv[2]), scale)
                            vals.append((rest_t[0] + dt[0], rest_t[1] + dt[1], rest_t[2] + dt[2]))
                        v_raw = b"".join(struct.pack("<3f", *v) for v in vals)
                        v_acc = builder.add_accessor(v_raw, 5126, len(vals), "VEC3")
                    elif tag == "KGRT":
                        vals = []
                        prev_q = None
                        for _, kv in dedup:
                            q = _mdx_quat_to_gltf((kv[0], kv[1], kv[2], kv[3]))
                            if prev_q is not None:
                                dot = q[0] * prev_q[0] + q[1] * prev_q[1] + q[2] * prev_q[2] + q[3] * prev_q[3]
                                if dot < 0.0:
                                    q = (-q[0], -q[1], -q[2], -q[3])
                            prev_q = q
                            vals.append(q)
                        v_raw = b"".join(struct.pack("<4f", *v) for v in vals)
                        v_acc = builder.add_accessor(v_raw, 5126, len(vals), "VEC4")
                    else:  # KGSC
                        vals = [_mdx_scale_to_gltf((kv[0], kv[1], kv[2])) for _, kv in dedup]
                        v_raw = b"".join(struct.pack("<3f", *v) for v in vals)
                        v_acc = builder.add_accessor(v_raw, 5126, len(vals), "VEC3")

                    interp = "STEP" if trk.line_type == 0 else "LINEAR"
                    s_idx = len(samplers)
                    samplers.append({"input": t_acc, "interpolation": interp, "output": v_acc})
                    channels.append({"sampler": s_idx, "target": {"node": nidx, "path": path_name}})

            if channels:
                builder.animations.append({
                    "name": seq.name or f"Anim_{exported_anims}",
                    "channels": channels,
                    "samplers": samplers,
                })
                exported_anims += 1

    glb_bytes = builder.build_glb([root_node_idx], model.name or "MDX_Scene")
    with open(glb_path, "wb") as out_f:
        out_f.write(glb_bytes)

    return {
        "mdx_version": model.version,
        "model_name": model.name,
        "geosets": len(model.geosets),
        "vertices": total_verts,
        "triangles": total_tris,
        "nodes": len(all_obj_ids),
        "materials": len(builder.materials),
        "resolved_textures": resolved_textures,
        "missing_textures": missing_textures,
        "animations": exported_anims,
        "glb_size": len(glb_bytes),
    }


def _collect_tex_dirs(root_dir: str, extra: List[str]) -> List[str]:
    dirs: List[str] = list(extra)
    if os.path.isdir(root_dir):
        dirs.append(root_dir)
        for cur, subdirs, _files in os.walk(root_dir):
            for sd in subdirs:
                dirs.append(os.path.join(cur, sd))
    return dirs


def _print_result(out_path: str, stats: dict) -> None:
    print(f"OK: {out_path} ({stats['glb_size']:,} bytes)")
    print(
        f"  MDX v{stats['mdx_version']} | geosets={stats['geosets']} "
        f"verts={stats['vertices']} tris={stats['triangles']} "
        f"bones/nodes={stats['nodes']} anims={stats['animations']}"
    )
    for rt in stats["resolved_textures"]:
        print(f"  [tex] embedded: {rt}")
    for mt in stats["missing_textures"]:
        print(f"  [tex] missing (skipped): {mt}")


def find_blender_exe() -> Optional[str]:
    """Auto-detect installed Blender executable (newest version first)."""
    w = shutil.which("blender")
    if w and os.path.isfile(w):
        return w

    candidates: List[str] = []
    patterns = [
        r"C:\Program Files\Blender Foundation\Blender*\blender.exe",
        r"C:\Program Files (x86)\Blender Foundation\Blender*\blender.exe",
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "Blender Foundation", "Blender*", "blender.exe"),
        r"C:\Program Files (x86)\Steam\steamapps\common\Blender\blender.exe",
        r"D:\SteamLibrary\steamapps\common\Blender\blender.exe",
        r"E:\SteamLibrary\steamapps\common\Blender\blender.exe",
    ]
    for pat in patterns:
        if pat:
            candidates.extend(glob.glob(pat))

    valid = sorted({os.path.abspath(p) for p in candidates if os.path.isfile(p)}, reverse=True)
    return valid[0] if valid else None


def open_glb_in_blender(blender_exe: str, glb_paths: List[str]) -> None:
    """Launch Blender and immediately import the given .glb file(s) in Material Preview mode."""
    imports = "\n".join(
        f"bpy.ops.import_scene.gltf(filepath={os.path.abspath(p)!r})" for p in glb_paths
    )
    py_expr = (
        "import bpy\n"
        "for o in list(bpy.data.objects):\n"
        "    if o.name == 'Cube': bpy.data.objects.remove(o, do_unlink=True)\n"
        f"{imports}\n"
        "for area in bpy.context.screen.areas:\n"
        "    if area.type == 'VIEW_3D':\n"
        "        for sp in area.spaces:\n"
        "            if sp.type == 'VIEW_3D':\n"
        "                sp.shading.type = 'MATERIAL'\n"
    )
    subprocess.Popen([blender_exe, "--python-expr", py_expr])


LANG_OPTIONS: List[Tuple[str, str]] = [
    ("English", "en"),
    ("Türkçe", "tr"),
    ("Español", "es"),
    ("Deutsch", "de"),
    ("Français", "fr"),
    ("Русский", "ru"),
]

_TEAM_COLOR_ORDER = (
    "red", "blue", "teal", "purple", "yellow", "orange",
    "green", "pink", "gray", "lightblue", "darkgreen", "brown",
)

I18N: Dict[str, Dict[str, str]] = {
    "en": {
        "title": "MDX → Blender",
        "subtitle": "Convert Warcraft III / DotA models to Blender in one click",
        "mpq_ready": "●  {n} MPQ archives ready",
        "mpq_empty": "○  w3files/ empty",
        "step1": "1. Select models to convert",
        "add_files": "+ Add Files",
        "select_all": "Select All",
        "refresh": "Refresh",
        "open_input": "Open input/",
        "step2": "2. Settings",
        "language": "Language",
        "team_color": "Team Color",
        "scale": "Scale",
        "animations": "Animations",
        "save_png": "Save PNGs",
        "output_dir": "Output Folder",
        "change": "Change",
        "open": "Open",
        "send_blender": "Send to Blender",
        "convert_glb": "Convert to GLB",
        "ready": "Ready",
        "converting": "Converting...",
        "done_status": "Done · {ok}/{total} ({sec:.2f}s)",
        "sel_status": "{sel}/{total} selected",
        "no_mdx": "No .mdx files in input/",
        "blender_pick": "Select Blender...",
        "blender_label": "Blender: {name}",
        "dlg_pick_mdx": "Select .mdx files to convert",
        "dlg_pick_out": "Select Output Folder",
        "dlg_pick_blender": "Select blender.exe",
        "ft_mdx": "Warcraft III Model",
        "ft_all": "All Files",
        "ft_exe": "Executable",
        "warn_no_sel_t": "No Model Selected",
        "warn_no_sel_m": "Please check at least one model or click '+ Add Files'.",
        "err_scale_t": "Invalid Scale",
        "err_scale_m": "Scale must be a valid number (e.g. 0.01).",
        "log_parts": "{geosets} parts · {nodes} bones · {anims} anims",
        "log_bytes": "{n:,} bytes",
        "log_missing": "   ! missing texture: {tex}",
        "log_blender_open": "→  Opening Blender ({n} model(s) imported)",
        "log_blender_err": "✗  Failed to launch Blender: {err}",
        "tc_red": "Red", "tc_blue": "Blue", "tc_teal": "Teal", "tc_purple": "Purple",
        "tc_yellow": "Yellow", "tc_orange": "Orange", "tc_green": "Green", "tc_pink": "Pink",
        "tc_gray": "Gray", "tc_lightblue": "Light Blue", "tc_darkgreen": "Dark Green", "tc_brown": "Brown",
    },
    "tr": {
        "title": "MDX → Blender",
        "subtitle": "Warcraft III / DotA modellerini tek tıkla Blender'a aktar",
        "mpq_ready": "●  {n} MPQ arşivi hazır",
        "mpq_empty": "○  w3files/ boş",
        "step1": "1. Çevirmek istediğin modelleri seç",
        "add_files": "+ Dosya Ekle",
        "select_all": "Tümünü Seç",
        "refresh": "Yenile",
        "open_input": "input/ Aç",
        "step2": "2. Ayarlar",
        "language": "Dil",
        "team_color": "Takım Rengi",
        "scale": "Ölçek",
        "animations": "Animasyonlar",
        "save_png": "PNG kaydet",
        "output_dir": "Çıktı Klasörü",
        "change": "Değiştir",
        "open": "Aç",
        "send_blender": "Direkt Blender'a Aktar",
        "convert_glb": "GLB'ye Çevir",
        "ready": "Hazır",
        "converting": "Çevriliyor...",
        "done_status": "Tamamlandı · {ok}/{total} ({sec:.2f}s)",
        "sel_status": "{sel}/{total} model seçili",
        "no_mdx": "input/ klasöründe .mdx yok",
        "blender_pick": "Blender yolu seç...",
        "blender_label": "Blender: {name}",
        "dlg_pick_mdx": "Dönüştürülecek .mdx Dosyalarını Seç",
        "dlg_pick_out": "Çıktı Klasörü Seç",
        "dlg_pick_blender": "blender.exe dosyasını seçin",
        "ft_mdx": "Warcraft III Modeli",
        "ft_all": "Tüm Dosyalar",
        "ft_exe": "Çalıştırılabilir",
        "warn_no_sel_t": "Model Seçilmedi",
        "warn_no_sel_m": "Lütfen listeden en az bir model işaretle veya '+ Dosya Ekle' ile ekle.",
        "err_scale_t": "Hatalı Ölçek",
        "err_scale_m": "Ölçek geçerli bir sayı olmalı (ör. 0.01).",
        "log_parts": "{geosets} parça · {nodes} kemik · {anims} anim",
        "log_bytes": "{n:,} bayt",
        "log_missing": "   ! eksik doku: {tex}",
        "log_blender_open": "→  Blender açılıyor ({n} model aktarıldı)",
        "log_blender_err": "✗  Blender başlatılamadı: {err}",
        "tc_red": "Kırmızı", "tc_blue": "Mavi", "tc_teal": "Turkuaz", "tc_purple": "Mor",
        "tc_yellow": "Sarı", "tc_orange": "Turuncu", "tc_green": "Yeşil", "tc_pink": "Pembe",
        "tc_gray": "Gri", "tc_lightblue": "Açık Mavi", "tc_darkgreen": "Koyu Yeşil", "tc_brown": "Kahverengi",
    },
    "es": {
        "title": "MDX → Blender",
        "subtitle": "Convierte modelos de Warcraft III / DotA a Blender en un clic",
        "mpq_ready": "●  {n} archivos MPQ listos",
        "mpq_empty": "○  w3files/ vacío",
        "step1": "1. Selecciona los modelos a convertir",
        "add_files": "+ Añadir",
        "select_all": "Todo",
        "refresh": "Actualizar",
        "open_input": "Abrir input/",
        "step2": "2. Ajustes",
        "language": "Idioma",
        "team_color": "Color de equipo",
        "scale": "Escala",
        "animations": "Animaciones",
        "save_png": "Guardar PNG",
        "output_dir": "Carpeta de salida",
        "change": "Cambiar",
        "open": "Abrir",
        "send_blender": "Enviar a Blender",
        "convert_glb": "Convertir a GLB",
        "ready": "Listo",
        "converting": "Convirtiendo...",
        "done_status": "Completado · {ok}/{total} ({sec:.2f}s)",
        "sel_status": "{sel}/{total} seleccionados",
        "no_mdx": "Sin archivos .mdx en input/",
        "blender_pick": "Elegir Blender...",
        "blender_label": "Blender: {name}",
        "dlg_pick_mdx": "Seleccionar archivos .mdx",
        "dlg_pick_out": "Seleccionar carpeta de salida",
        "dlg_pick_blender": "Seleccionar blender.exe",
        "ft_mdx": "Modelo Warcraft III",
        "ft_all": "Todos los archivos",
        "ft_exe": "Ejecutable",
        "warn_no_sel_t": "Sin selección",
        "warn_no_sel_m": "Marca al menos un modelo o haz clic en '+ Añadir'.",
        "err_scale_t": "Escala inválida",
        "err_scale_m": "La escala debe ser un número válido (ej. 0.01).",
        "log_parts": "{geosets} partes · {nodes} huesos · {anims} anims",
        "log_bytes": "{n:,} bytes",
        "log_missing": "   ! textura faltante: {tex}",
        "log_blender_open": "→  Abriendo Blender ({n} modelo(s) importados)",
        "log_blender_err": "✗  No se pudo abrir Blender: {err}",
        "tc_red": "Rojo", "tc_blue": "Azul", "tc_teal": "Turquesa", "tc_purple": "Morado",
        "tc_yellow": "Amarillo", "tc_orange": "Naranja", "tc_green": "Verde", "tc_pink": "Rosa",
        "tc_gray": "Gris", "tc_lightblue": "Celeste", "tc_darkgreen": "Verde oscuro", "tc_brown": "Marrón",
    },
    "de": {
        "title": "MDX → Blender",
        "subtitle": "Warcraft III / DotA-Modelle mit einem Klick in Blender öffnen",
        "mpq_ready": "●  {n} MPQ-Archive bereit",
        "mpq_empty": "○  w3files/ leer",
        "step1": "1. Modelle zum Konvertieren wählen",
        "add_files": "+ Dateien",
        "select_all": "Alle wählen",
        "refresh": "Aktualisieren",
        "open_input": "input/ öffnen",
        "step2": "2. Einstellungen",
        "language": "Sprache",
        "team_color": "Teamfarbe",
        "scale": "Skala",
        "animations": "Animationen",
        "save_png": "PNG speichern",
        "output_dir": "Ausgabeordner",
        "change": "Ändern",
        "open": "Öffnen",
        "send_blender": "Direkt an Blender",
        "convert_glb": "Als GLB speichern",
        "ready": "Bereit",
        "converting": "Konvertiere...",
        "done_status": "Fertig · {ok}/{total} ({sec:.2f}s)",
        "sel_status": "{sel}/{total} gewählt",
        "no_mdx": "Keine .mdx-Dateien in input/",
        "blender_pick": "Blender wählen...",
        "blender_label": "Blender: {name}",
        "dlg_pick_mdx": ".mdx-Dateien auswählen",
        "dlg_pick_out": "Ausgabeordner wählen",
        "dlg_pick_blender": "blender.exe auswählen",
        "ft_mdx": "Warcraft III Modell",
        "ft_all": "Alle Dateien",
        "ft_exe": "Ausführbare Datei",
        "warn_no_sel_t": "Kein Modell gewählt",
        "warn_no_sel_m": "Bitte mindestens ein Modell ankreuzen oder '+ Dateien' klicken.",
        "err_scale_t": "Ungültige Skala",
        "err_scale_m": "Die Skala muss eine gültige Zahl sein (z. B. 0.01).",
        "log_parts": "{geosets} Teile · {nodes} Bones · {anims} Anims",
        "log_bytes": "{n:,} Bytes",
        "log_missing": "   ! fehlende Textur: {tex}",
        "log_blender_open": "→  Blender wird geöffnet ({n} Modell(e) importiert)",
        "log_blender_err": "✗  Blender konnte nicht gestartet werden: {err}",
        "tc_red": "Rot", "tc_blue": "Blau", "tc_teal": "Türkis", "tc_purple": "Lila",
        "tc_yellow": "Gelb", "tc_orange": "Orange", "tc_green": "Grün", "tc_pink": "Pink",
        "tc_gray": "Grau", "tc_lightblue": "Hellblau", "tc_darkgreen": "Dunkelgrün", "tc_brown": "Braun",
    },
    "fr": {
        "title": "MDX → Blender",
        "subtitle": "Convertissez vos modèles Warcraft III / DotA vers Blender en un clic",
        "mpq_ready": "●  {n} archives MPQ prêtes",
        "mpq_empty": "○  w3files/ vide",
        "step1": "1. Sélectionnez les modèles à convertir",
        "add_files": "+ Ajouter",
        "select_all": "Tout",
        "refresh": "Actualiser",
        "open_input": "Ouvrir input/",
        "step2": "2. Paramètres",
        "language": "Langue",
        "team_color": "Couleur d'équipe",
        "scale": "Échelle",
        "animations": "Animations",
        "save_png": "Sauver PNG",
        "output_dir": "Dossier de sortie",
        "change": "Modifier",
        "open": "Ouvrir",
        "send_blender": "Ouvrir dans Blender",
        "convert_glb": "Convertir en GLB",
        "ready": "Prêt",
        "converting": "Conversion...",
        "done_status": "Terminé · {ok}/{total} ({sec:.2f}s)",
        "sel_status": "{sel}/{total} sélectionné(s)",
        "no_mdx": "Aucun fichier .mdx dans input/",
        "blender_pick": "Choisir Blender...",
        "blender_label": "Blender : {name}",
        "dlg_pick_mdx": "Sélectionner des fichiers .mdx",
        "dlg_pick_out": "Sélectionner le dossier de sortie",
        "dlg_pick_blender": "Sélectionner blender.exe",
        "ft_mdx": "Modèle Warcraft III",
        "ft_all": "Tous les fichiers",
        "ft_exe": "Exécutable",
        "warn_no_sel_t": "Aucun modèle sélectionné",
        "warn_no_sel_m": "Veuillez cocher au moins un modèle ou cliquer sur '+ Ajouter'.",
        "err_scale_t": "Échelle invalide",
        "err_scale_m": "L'échelle doit être un nombre valide (ex. 0.01).",
        "log_parts": "{geosets} maillages · {nodes} os · {anims} anims",
        "log_bytes": "{n:,} octets",
        "log_missing": "   ! texture manquante : {tex}",
        "log_blender_open": "→  Ouverture de Blender ({n} modèle(s) importés)",
        "log_blender_err": "✗  Impossible de lancer Blender : {err}",
        "tc_red": "Rouge", "tc_blue": "Bleu", "tc_teal": "Turquoise", "tc_purple": "Violet",
        "tc_yellow": "Jaune", "tc_orange": "Orange", "tc_green": "Vert", "tc_pink": "Rose",
        "tc_gray": "Gris", "tc_lightblue": "Bleu clair", "tc_darkgreen": "Vert foncé", "tc_brown": "Marron",
    },
    "ru": {
        "title": "MDX → Blender",
        "subtitle": "Конвертация моделей Warcraft III / DotA в Blender в один клик",
        "mpq_ready": "●  {n} MPQ архивов готово",
        "mpq_empty": "○  w3files/ пуста",
        "step1": "1. Выберите модели для конвертации",
        "add_files": "+ Добавить",
        "select_all": "Выбрать все",
        "refresh": "Обновить",
        "open_input": "Открыть input/",
        "step2": "2. Настройки",
        "language": "Язык",
        "team_color": "Цвет команды",
        "scale": "Масштаб",
        "animations": "Анимации",
        "save_png": "Сохранить PNG",
        "output_dir": "Папка вывода",
        "change": "Изменить",
        "open": "Открыть",
        "send_blender": "Открыть в Blender",
        "convert_glb": "В GLB",
        "ready": "Готово",
        "converting": "Конвертация...",
        "done_status": "Готово · {ok}/{total} ({sec:.2f}с)",
        "sel_status": "Выбрано: {sel}/{total}",
        "no_mdx": "Нет .mdx файлов в input/",
        "blender_pick": "Указать Blender...",
        "blender_label": "Blender: {name}",
        "dlg_pick_mdx": "Выберите .mdx файлы",
        "dlg_pick_out": "Выберите папку вывода",
        "dlg_pick_blender": "Выберите blender.exe",
        "ft_mdx": "Модель Warcraft III",
        "ft_all": "Все файлы",
        "ft_exe": "Исполняемый файл",
        "warn_no_sel_t": "Модель не выбрана",
        "warn_no_sel_m": "Отметьте хотя бы одну модель или нажмите '+ Добавить'.",
        "err_scale_t": "Неверный масштаб",
        "err_scale_m": "Масштаб должен быть числом (например, 0.01).",
        "log_parts": "{geosets} частей · {nodes} костей · {anims} аним",
        "log_bytes": "{n:,} байт",
        "log_missing": "   ! нет текстуры: {tex}",
        "log_blender_open": "→  Запуск Blender (импортировано: {n})",
        "log_blender_err": "✗  Не удалось запустить Blender: {err}",
        "tc_red": "Красный", "tc_blue": "Синий", "tc_teal": "Бирюзовый", "tc_purple": "Фиолетовый",
        "tc_yellow": "Жёлтый", "tc_orange": "Оранжевый", "tc_green": "Зелёный", "tc_pink": "Розовый",
        "tc_gray": "Серый", "tc_lightblue": "Голубой", "tc_darkgreen": "Тёмно-зелёный", "tc_brown": "Коричневый",
    },
}


def detect_system_lang() -> str:
    """Detect OS UI language (Windows GetUserDefaultUILanguage + locale fallback)."""
    try:
        if sys.platform == "win32":
            import ctypes
            lang_id = ctypes.windll.kernel32.GetUserDefaultUILanguage() & 0x3FF
            win_map = {0x1F: "tr", 0x09: "en", 0x0A: "es", 0x07: "de", 0x0C: "fr", 0x19: "ru"}
            if lang_id in win_map:
                return win_map[lang_id]
    except Exception:
        pass
    try:
        import locale
        loc = (locale.getlocale()[0] or os.environ.get("LANG", "") or "").lower()
        for code in ("tr", "es", "de", "fr", "ru", "en"):
            if loc.startswith(code):
                return code
    except Exception:
        pass
    return "en"


def launch_gui(default_in: str, default_out: str, initial_lang: Optional[str] = None) -> int:
    import threading
    import tkinter as tk
    from tkinter import filedialog, messagebox
    import customtkinter as ctk

    os.makedirs(default_in, exist_ok=True)
    os.makedirs(default_out, exist_ok=True)

    w3_dir = os.path.join(_app_dir(), "w3files")
    shared_mpq = MpqPool([w3_dir]) if os.path.isdir(w3_dir) else None

    cur_lang = initial_lang if initial_lang in I18N else detect_system_lang()
    code_to_lang_name = {code: name for name, code in LANG_OPTIONS}
    lang_name_to_code = {name: code for name, code in LANG_OPTIONS}
    cur_tc_key = "red"

    def tr(key: str, **kw) -> str:
        text = I18N.get(cur_lang, I18N["en"]).get(key, I18N["en"].get(key, key))
        return text.format(**kw) if kw else text

    ctk.set_appearance_mode("dark")
    ctk.set_default_color_theme("dark-blue")

    # Linear.app monochrome black & white palette
    C_BG = "#08090a"
    C_CARD = "#111214"
    C_SURFACE = "#17181c"
    C_BORDER = "#24262b"
    C_FG = "#f7f8f8"
    C_MUTED = "#8a8f98"
    C_WHITE = "#ffffff"
    C_WHITE_HOVER = "#e2e4e8"
    C_BTN = "#1c1e23"
    C_BTN_HOVER = "#272a31"

    root = ctk.CTk(fg_color=C_BG)
    root.title(tr("title"))
    root.geometry("820x700")
    root.minsize(700, 600)

    model_rows: List[Tuple[str, tk.BooleanVar, ctk.CTkFrame]] = []
    blender_path_var = tk.StringVar(value=find_blender_exe() or "")
    is_busy = False

    # ------------------------------------------------------------------ Header
    hdr = ctk.CTkFrame(root, fg_color="transparent")
    hdr.pack(fill="x", padx=24, pady=(20, 14))

    hdr_left = ctk.CTkFrame(hdr, fg_color="transparent")
    hdr_left.pack(side="left")
    title_lbl = ctk.CTkLabel(
        hdr_left, text=tr("title"),
        font=ctk.CTkFont(family="Segoe UI", size=20, weight="bold"),
        text_color=C_FG,
    )
    title_lbl.pack(anchor="w")
    subtitle_lbl = ctk.CTkLabel(
        hdr_left, text=tr("subtitle"),
        font=ctk.CTkFont(family="Segoe UI", size=12),
        text_color=C_MUTED,
    )
    subtitle_lbl.pack(anchor="w", pady=(2, 0))

    mpq_count = len(shared_mpq.archives) if shared_mpq else 0
    mpq_badge = ctk.CTkLabel(
        hdr, text=tr("mpq_ready", n=mpq_count) if mpq_count else tr("mpq_empty"),
        font=ctk.CTkFont(family="Segoe UI", size=11),
        fg_color=C_CARD, text_color=C_FG if mpq_count else C_MUTED,
        corner_radius=20, padx=12, pady=5,
    )
    mpq_badge.pack(side="right", anchor="n", pady=(4, 0))

    # --------------------------------------------------------- Step 1: Models
    card1 = ctk.CTkFrame(
        root, fg_color=C_CARD, corner_radius=12,
        border_width=1, border_color=C_BORDER,
    )
    card1.pack(fill="both", expand=True, padx=24, pady=(0, 12))

    c1_top = ctk.CTkFrame(card1, fg_color="transparent")
    c1_top.pack(fill="x", padx=16, pady=(14, 8))
    step1_lbl = ctk.CTkLabel(
        c1_top, text=tr("step1"),
        font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
        text_color=C_FG,
    )
    step1_lbl.pack(side="left")

    c1_btns = ctk.CTkFrame(c1_top, fg_color="transparent")
    c1_btns.pack(side="right")

    scroll_list = ctk.CTkScrollableFrame(
        card1, fg_color=C_SURFACE, corner_radius=8,
        border_width=1, border_color=C_BORDER,
        scrollbar_button_color="#2a2d34", scrollbar_button_hover_color="#3f434e",
    )
    scroll_list.pack(fill="both", expand=True, padx=16, pady=(0, 14))

    def _selected_paths() -> List[str]:
        return [p for p, v, _ in model_rows if v.get()]

    def _update_sel_status() -> None:
        n_sel = len(_selected_paths())
        n_all = len(model_rows)
        status_var.set(tr("sel_status", sel=n_sel, total=n_all) if n_all else tr("no_mdx"))

    def _add_row_widget(full_path: str, display: str, checked: bool = False) -> None:
        var = tk.BooleanVar(value=checked)
        row = ctk.CTkFrame(scroll_list, fg_color="transparent", corner_radius=6)
        row.pack(fill="x", padx=4, pady=2)
        cb = ctk.CTkCheckBox(
            row, text=display, variable=var, command=_update_sel_status,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color=C_FG,
            fg_color=C_WHITE, hover_color=C_WHITE_HOVER, checkmark_color=C_BG,
            border_color="#434752", corner_radius=5, checkbox_width=18, checkbox_height=18,
        )
        cb.pack(side="left", fill="x", expand=True, padx=6, pady=5)
        model_rows.append((full_path, var, row))

    def _refresh_list() -> None:
        for _, _, r in model_rows:
            r.destroy()
        model_rows.clear()
        found_files: List[str] = []
        if os.path.isdir(default_in):
            for cur, _subdirs, files in os.walk(default_in):
                for fn in sorted(files):
                    if fn.lower().endswith(".mdx"):
                        found_files.append(os.path.join(cur, fn))
        for idx, full in enumerate(found_files):
            rel = os.path.relpath(full, default_in)
            _add_row_widget(full, rel, checked=(idx == 0))
        _update_sel_status()

    def _toggle_all() -> None:
        if not model_rows:
            return
        any_unchecked = any(not v.get() for _, v, _ in model_rows)
        for _, v, _ in model_rows:
            v.set(any_unchecked)
        _update_sel_status()

    def _add_files() -> None:
        picked = filedialog.askopenfilenames(
            title=tr("dlg_pick_mdx"),
            initialdir=default_in,
            filetypes=[(tr("ft_mdx"), "*.mdx"), (tr("ft_all"), "*.*")],
        )
        if not picked:
            return
        existing = {p.lower(): v for p, v, _ in model_rows}
        for p in picked:
            p_abs = os.path.abspath(p)
            if p_abs.lower() in existing:
                existing[p_abs.lower()].set(True)
            else:
                _add_row_widget(p_abs, f"{os.path.basename(p_abs)}   ({os.path.dirname(p_abs)})", checked=True)
        _update_sel_status()

    def _open_in_dir() -> None:
        os.makedirs(default_in, exist_ok=True)
        if hasattr(os, "startfile"):
            os.startfile(default_in)

    def _mini_btn(parent: tk.Widget, text: str, cmd) -> ctk.CTkButton:
        return ctk.CTkButton(
            parent, text=text, command=cmd, height=28, corner_radius=6,
            fg_color=C_BTN, hover_color=C_BTN_HOVER, text_color=C_FG,
            border_width=1, border_color=C_BORDER,
            font=ctk.CTkFont(family="Segoe UI", size=11), width=10,
        )

    btn_add = _mini_btn(c1_btns, tr("add_files"), _add_files)
    btn_add.pack(side="left", padx=(0, 6))
    btn_sel_all = _mini_btn(c1_btns, tr("select_all"), _toggle_all)
    btn_sel_all.pack(side="left", padx=(0, 6))
    btn_refresh = _mini_btn(c1_btns, tr("refresh"), _refresh_list)
    btn_refresh.pack(side="left", padx=(0, 6))
    btn_open_in = _mini_btn(c1_btns, tr("open_input"), _open_in_dir)
    btn_open_in.pack(side="left")

    # ------------------------------------------------------- Step 2: Settings
    card2 = ctk.CTkFrame(
        root, fg_color=C_CARD, corner_radius=12,
        border_width=1, border_color=C_BORDER,
    )
    card2.pack(fill="x", padx=24, pady=(0, 12))

    c2_hdr = ctk.CTkFrame(card2, fg_color="transparent")
    c2_hdr.pack(fill="x", padx=16, pady=(12, 8))
    step2_lbl = ctk.CTkLabel(
        c2_hdr, text=tr("step2"),
        font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
        text_color=C_FG,
    )
    step2_lbl.pack(side="left")

    # Language selector right in Settings header
    lang_wrap = ctk.CTkFrame(c2_hdr, fg_color="transparent")
    lang_wrap.pack(side="right")
    lang_lbl = ctk.CTkLabel(lang_wrap, text=tr("language"), font=ctk.CTkFont(size=11), text_color=C_MUTED)
    lang_lbl.pack(side="left", padx=(0, 8))
    lang_var = tk.StringVar(value=code_to_lang_name.get(cur_lang, "English"))
    lang_menu = ctk.CTkOptionMenu(
        lang_wrap, variable=lang_var, values=[name for name, _ in LANG_OPTIONS],
        width=110, height=26, corner_radius=6,
        fg_color=C_SURFACE, button_color=C_BTN, button_hover_color=C_BTN_HOVER,
        dropdown_fg_color=C_SURFACE, dropdown_hover_color=C_BTN_HOVER,
        dropdown_text_color=C_FG, text_color=C_FG,
        font=ctk.CTkFont(family="Segoe UI", size=11),
    )
    lang_menu.pack(side="left")

    c2_row1 = ctk.CTkFrame(card2, fg_color="transparent")
    c2_row1.pack(fill="x", padx=16, pady=(0, 10))

    tc_lbl = ctk.CTkLabel(c2_row1, text=tr("team_color"), font=ctk.CTkFont(size=12), text_color=C_MUTED)
    tc_lbl.pack(side="left")
    tc_label_var = tk.StringVar(value=tr(f"tc_{cur_tc_key}"))

    def _on_tc_change(selected_label: str) -> None:
        nonlocal cur_tc_key
        for k in _TEAM_COLOR_ORDER:
            if tr(f"tc_{k}") == selected_label:
                cur_tc_key = k
                break

    tc_menu = ctk.CTkOptionMenu(
        c2_row1, variable=tc_label_var,
        values=[tr(f"tc_{k}") for k in _TEAM_COLOR_ORDER],
        command=_on_tc_change,
        width=124, height=30, corner_radius=7,
        fg_color=C_SURFACE, button_color=C_BTN, button_hover_color=C_BTN_HOVER,
        dropdown_fg_color=C_SURFACE, dropdown_hover_color=C_BTN_HOVER,
        dropdown_text_color=C_FG, text_color=C_FG,
        font=ctk.CTkFont(family="Segoe UI", size=12),
    )
    tc_menu.pack(side="left", padx=(8, 18))

    scale_lbl = ctk.CTkLabel(c2_row1, text=tr("scale"), font=ctk.CTkFont(size=12), text_color=C_MUTED)
    scale_lbl.pack(side="left")
    scale_var = tk.StringVar(value="0.01")
    ctk.CTkEntry(
        c2_row1, textvariable=scale_var, width=64, height=30, corner_radius=7,
        fg_color=C_SURFACE, border_color=C_BORDER, text_color=C_FG,
        font=ctk.CTkFont(family="Consolas", size=12),
    ).pack(side="left", padx=(8, 18))

    anims_var = tk.BooleanVar(value=True)
    anims_sw = ctk.CTkSwitch(
        c2_row1, text=tr("animations"), variable=anims_var,
        font=ctk.CTkFont(family="Segoe UI", size=12), text_color=C_FG,
        progress_color=C_WHITE, button_color=C_BG, button_hover_color="#2a2d34",
        fg_color="#2b2e36",
    )
    anims_sw.pack(side="left", padx=(0, 16))

    dump_tex_var = tk.BooleanVar(value=False)
    dump_sw = ctk.CTkSwitch(
        c2_row1, text=tr("save_png"), variable=dump_tex_var,
        font=ctk.CTkFont(family="Segoe UI", size=12), text_color=C_FG,
        progress_color=C_WHITE, button_color=C_BG, button_hover_color="#2a2d34",
        fg_color="#2b2e36",
    )
    dump_sw.pack(side="left")

    c2_row2 = ctk.CTkFrame(card2, fg_color="transparent")
    c2_row2.pack(fill="x", padx=16, pady=(0, 14))
    out_lbl = ctk.CTkLabel(c2_row2, text=tr("output_dir"), font=ctk.CTkFont(size=12), text_color=C_MUTED)
    out_lbl.pack(side="left")
    out_var = tk.StringVar(value=default_out)
    ctk.CTkEntry(
        c2_row2, textvariable=out_var, height=30, corner_radius=7,
        fg_color=C_SURFACE, border_color=C_BORDER, text_color=C_FG,
        font=ctk.CTkFont(family="Consolas", size=11),
    ).pack(side="left", fill="x", expand=True, padx=10)

    def _pick_out_dir() -> None:
        chosen = filedialog.askdirectory(title=tr("dlg_pick_out"), initialdir=out_var.get() or default_out)
        if chosen:
            out_var.set(chosen)

    def _open_out_dir() -> None:
        d = out_var.get() or default_out
        os.makedirs(d, exist_ok=True)
        if hasattr(os, "startfile"):
            os.startfile(d)

    def _update_blender_label() -> None:
        bp = blender_path_var.get().strip()
        if bp:
            blender_lbl_var.set(tr("blender_label", name=os.path.basename(os.path.dirname(bp))))
        else:
            blender_lbl_var.set(tr("blender_pick"))

    def _pick_blender() -> Optional[str]:
        chosen = filedialog.askopenfilename(
            title=tr("dlg_pick_blender"),
            filetypes=[("Blender", "blender.exe"), (tr("ft_exe"), "*.exe")],
        )
        if chosen:
            blender_path_var.set(chosen)
            _update_blender_label()
            return chosen
        return None

    btn_out_change = _mini_btn(c2_row2, tr("change"), _pick_out_dir)
    btn_out_change.pack(side="left", padx=(0, 6))
    btn_out_open = _mini_btn(c2_row2, tr("open"), _open_out_dir)
    btn_out_open.pack(side="left")

    # -------------------------------------------------------- Step 3: Actions
    act_row = ctk.CTkFrame(root, fg_color="transparent")
    act_row.pack(fill="x", padx=24, pady=(2, 8))

    blender_btn = ctk.CTkButton(
        act_row, text=tr("send_blender"), height=40, corner_radius=9,
        fg_color=C_WHITE, hover_color=C_WHITE_HOVER, text_color=C_BG,
        font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
        width=195,
    )
    blender_btn.pack(side="left", padx=(0, 10))

    convert_sel_btn = ctk.CTkButton(
        act_row, text=tr("convert_glb"), height=40, corner_radius=9,
        fg_color=C_BTN, hover_color=C_BTN_HOVER, text_color=C_FG,
        border_width=1, border_color=C_BORDER,
        font=ctk.CTkFont(family="Segoe UI", size=13),
        width=145,
    )
    convert_sel_btn.pack(side="left")

    right_meta = ctk.CTkFrame(act_row, fg_color="transparent")
    right_meta.pack(side="right")

    status_var = tk.StringVar(value=tr("ready"))
    ctk.CTkLabel(
        right_meta, textvariable=status_var,
        font=ctk.CTkFont(family="Segoe UI", size=12), text_color=C_FG,
    ).pack(anchor="e")

    blender_lbl_var = tk.StringVar()
    _update_blender_label()
    b_link = ctk.CTkLabel(
        right_meta, textvariable=blender_lbl_var,
        font=ctk.CTkFont(family="Segoe UI", size=11, underline=True),
        text_color=C_MUTED, cursor="hand2",
    )
    b_link.pack(anchor="e")
    b_link.bind("<Button-1>", lambda _e: _pick_blender())

    progress = ctk.CTkProgressBar(
        root, height=3, corner_radius=2,
        fg_color=C_BORDER, progress_color=C_WHITE,
    )
    progress.pack(fill="x", padx=24, pady=(0, 8))
    progress.set(0.0)

    # ------------------------------------------------------------ Activity Log
    log_box = ctk.CTkTextbox(
        root, height=115, corner_radius=10,
        fg_color=C_CARD, text_color=C_MUTED,
        border_width=1, border_color=C_BORDER,
        font=ctk.CTkFont(family="Consolas", size=11),
        state="disabled",
    )
    log_box.pack(fill="x", padx=24, pady=(0, 18))

    def _apply_language(selected_lang_name: str) -> None:
        nonlocal cur_lang
        cur_lang = lang_name_to_code.get(selected_lang_name, "en")
        root.title(tr("title"))
        title_lbl.configure(text=tr("title"))
        subtitle_lbl.configure(text=tr("subtitle"))
        mpq_badge.configure(text=tr("mpq_ready", n=mpq_count) if mpq_count else tr("mpq_empty"))
        step1_lbl.configure(text=tr("step1"))
        btn_add.configure(text=tr("add_files"))
        btn_sel_all.configure(text=tr("select_all"))
        btn_refresh.configure(text=tr("refresh"))
        btn_open_in.configure(text=tr("open_input"))
        step2_lbl.configure(text=tr("step2"))
        lang_lbl.configure(text=tr("language"))
        tc_lbl.configure(text=tr("team_color"))
        tc_values = [tr(f"tc_{k}") for k in _TEAM_COLOR_ORDER]
        tc_menu.configure(values=tc_values)
        tc_label_var.set(tr(f"tc_{cur_tc_key}"))
        scale_lbl.configure(text=tr("scale"))
        anims_sw.configure(text=tr("animations"))
        dump_sw.configure(text=tr("save_png"))
        out_lbl.configure(text=tr("output_dir"))
        btn_out_change.configure(text=tr("change"))
        btn_out_open.configure(text=tr("open"))
        blender_btn.configure(text=tr("send_blender"))
        convert_sel_btn.configure(text=tr("convert_glb"))
        _update_blender_label()
        if not is_busy:
            _update_sel_status()

    lang_menu.configure(command=_apply_language)

    def _log(msg: str) -> None:
        def _append() -> None:
            log_box.configure(state="normal")
            log_box.insert("end", msg + "\n")
            log_box.see("end")
            log_box.configure(state="disabled")
        root.after(0, _append)

    def _set_busy(flag: bool) -> None:
        nonlocal is_busy
        is_busy = flag
        st = "disabled" if flag else "normal"
        blender_btn.configure(state=st)
        convert_sel_btn.configure(state=st)

    def _run_conversion(send_to_blender: bool = False) -> None:
        if is_busy:
            return
        targets = _selected_paths()
        if not targets:
            messagebox.showwarning(tr("warn_no_sel_t"), tr("warn_no_sel_m"))
            return
        try:
            scale_val = float(scale_var.get().strip())
        except ValueError:
            messagebox.showerror(tr("err_scale_t"), tr("err_scale_m"))
            return

        b_exe = blender_path_var.get().strip()
        if send_to_blender and (not b_exe or not os.path.isfile(b_exe)):
            b_exe = _pick_blender() or ""
            if not b_exe:
                return

        out_dir = out_var.get().strip() or default_out
        os.makedirs(out_dir, exist_ok=True)
        inc_anims = anims_var.get()
        dump_tex = dump_tex_var.get()
        tc_choice = cur_tc_key

        _set_busy(True)
        progress.set(0.05)
        status_var.set(tr("converting"))

        def _worker() -> None:
            t0 = time.perf_counter()
            created_glbs: List[str] = []
            tex_dirs = _collect_tex_dirs(default_in, [])
            total = len(targets)
            for idx, src in enumerate(targets, 1):
                stem = os.path.splitext(os.path.basename(src))[0]
                dst = os.path.join(out_dir, stem + ".glb")
                local_tex_dirs = [os.path.dirname(os.path.abspath(src))] + tex_dirs
                try:
                    ts = time.perf_counter()
                    stats = convert_mdx_to_glb(
                        src, dst,
                        scale=scale_val,
                        tex_dirs=local_tex_dirs,
                        include_anims=inc_anims,
                        dump_textures=dump_tex,
                        team_color=tc_choice,
                        mpq_pool=shared_mpq,
                    )
                    dt = time.perf_counter() - ts
                    created_glbs.append(dst)
                    parts = tr("log_parts", geosets=stats["geosets"], nodes=stats["nodes"], anims=stats["animations"])
                    sz_str = tr("log_bytes", n=stats["glb_size"])
                    _log(f"✓  {os.path.basename(dst)}  ({sz_str}, {dt:.2f}s)  [{parts}]")
                    if stats["missing_textures"]:
                        _log(tr("log_missing", tex=", ".join(stats["missing_textures"])))
                except Exception as exc:
                    _log(f"✗  {os.path.basename(src)} -> {exc}")
                root.after(0, lambda v=idx / total: progress.set(v))

            elapsed = time.perf_counter() - t0
            if send_to_blender and created_glbs:
                try:
                    open_glb_in_blender(b_exe, created_glbs)
                    _log(tr("log_blender_open", n=len(created_glbs)))
                except Exception as exc:
                    _log(tr("log_blender_err", err=exc))

            def _done() -> None:
                _set_busy(False)
                status_var.set(tr("done_status", ok=len(created_glbs), total=total, sec=elapsed))

            root.after(0, _done)

        threading.Thread(target=_worker, daemon=True).start()

    blender_btn.configure(command=lambda: _run_conversion(send_to_blender=True))
    convert_sel_btn.configure(command=lambda: _run_conversion(send_to_blender=False))

    def _on_close() -> None:
        if shared_mpq is not None:
            shared_mpq.close()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", _on_close)
    _refresh_list()
    root.mainloop()
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    script_dir = _app_dir()
    default_in = os.path.join(script_dir, "input")
    default_out = os.path.join(script_dir, "output")
    default_w3 = os.path.join(script_dir, "w3files")

    ap = argparse.ArgumentParser(
        description="Convert Warcraft III .mdx (+ .blp textures) to glTF 2.0 (.glb) for Blender 4/5+."
    )
    ap.add_argument(
        "input",
        nargs="?",
        default=None,
        help="Input .mdx file or directory (omit to launch GUI, or pass --batch for ./input -> ./output)",
    )
    ap.add_argument(
        "output",
        nargs="?",
        default=None,
        help="Output .glb file or directory (default: ./output)",
    )
    ap.add_argument("--gui", action="store_true", help="Launch graphical interface")
    ap.add_argument("--batch", action="store_true", help="Batch-convert all .mdx in ./input -> ./output without GUI")
    ap.add_argument("--scale", type=float, default=0.01, help="Coordinate scale factor (default: 0.01)")
    ap.add_argument("--team-color", default="red", help="Team color preset (red/blue/teal/purple/...) or #RRGGBB (default: red)")
    ap.add_argument("--tex-dir", action="append", default=[], help="Extra directory to search for .blp/.png textures")
    ap.add_argument("--no-anims", action="store_true", help="Skip animation export")
    ap.add_argument("--dump-textures", action="store_true", help="Also write decoded .png textures next to the .glb")
    args = ap.parse_args(argv)

    os.makedirs(default_in, exist_ok=True)
    os.makedirs(default_out, exist_ok=True)

    # Default with no arguments (or --gui): open GUI
    if args.gui or (args.input is None and not args.batch):
        return launch_gui(default_in, default_out)

    in_target = args.input if args.input is not None else default_in
    shared_mpq = MpqPool([default_w3]) if os.path.isdir(default_w3) else None

    try:
        # Directory / batch mode
        if os.path.isdir(in_target):
            out_root = args.output if args.output is not None else default_out
            os.makedirs(out_root, exist_ok=True)
            tex_dirs = _collect_tex_dirs(in_target, args.tex_dir)

            mdx_files: List[str] = []
            for cur, _subdirs, files in os.walk(in_target):
                for fn in sorted(files):
                    if fn.lower().endswith(".mdx"):
                        mdx_files.append(os.path.join(cur, fn))

            if not mdx_files:
                print(f"No .mdx files found in: {in_target}")
                return 0

            t_all = time.perf_counter()
            failures = 0
            for mdx_file in mdx_files:
                rel = os.path.relpath(mdx_file, in_target)
                out_path = os.path.join(out_root, os.path.splitext(rel)[0] + ".glb")
                os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
                try:
                    stats = convert_mdx_to_glb(
                        mdx_file,
                        out_path,
                        scale=args.scale,
                        tex_dirs=tex_dirs,
                        include_anims=not args.no_anims,
                        dump_textures=args.dump_textures,
                        team_color=args.team_color,
                        mpq_pool=shared_mpq,
                    )
                    _print_result(out_path, stats)
                except Exception as exc:
                    failures += 1
                    print(f"FAIL: {mdx_file} -> {exc}", file=sys.stderr)

            elapsed = time.perf_counter() - t_all
            print(f"\nDone: {len(mdx_files) - failures}/{len(mdx_files)} converted in {elapsed:.2f}s -> {out_root}")
            return 1 if failures else 0

        # Single-file mode
        if not os.path.isfile(in_target):
            print(f"error: input path not found: {in_target}", file=sys.stderr)
            return 1

        if args.output:
            if os.path.isdir(args.output):
                out_path = os.path.join(args.output, os.path.splitext(os.path.basename(in_target))[0] + ".glb")
            else:
                out_path = args.output
        else:
            out_path = os.path.join(default_out, os.path.splitext(os.path.basename(in_target))[0] + ".glb")

        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
        tex_dirs = _collect_tex_dirs(default_in, args.tex_dir)
        stats = convert_mdx_to_glb(
            in_target,
            out_path,
            scale=args.scale,
            tex_dirs=tex_dirs,
            include_anims=not args.no_anims,
            dump_textures=args.dump_textures,
            team_color=args.team_color,
            mpq_pool=shared_mpq,
        )
        _print_result(out_path, stats)
        return 0
    finally:
        if shared_mpq is not None:
            shared_mpq.close()


if __name__ == "__main__":
    raise SystemExit(main())
