"""Read icons and textures from the player's own Morrowind data for the Control Panel.

The panel shows real game icons (skills, attributes, magic effects, items, birthsigns)
by reading them at runtime from the player's installation: loose files in Data Files
first, then the TES3 .bsa archives. DDS (DXT1/DXT3/DXT5 and uncompressed) and TGA
(uncompressed and RLE) are decoded and served as PNG. Nothing is extracted to disk and
no game asset ships with the mod.

Standard library only.
"""
from __future__ import annotations

import os
import struct
import threading
import zlib
from pathlib import Path
from typing import Callable, Optional


# ── TES3 BSA ─────────────────────────────────────────────────────────────────

class Tes3Bsa:
    """Minimal reader for Morrowind (version 0x100) BSA archives."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.index: dict[str, tuple[int, int]] = {}
        with open(path, "rb") as fh:
            version, hash_offset, count = struct.unpack("<III", fh.read(12))
            if version != 0x100:
                raise ValueError(f"{path.name} is not a Morrowind BSA")
            records = [struct.unpack("<II", fh.read(8)) for _ in range(count)]
            name_offsets = struct.unpack(f"<{count}I", fh.read(4 * count))
            names_start = 12 + 12 * count
            names_size = (12 + hash_offset) - names_start
            fh.seek(names_start)
            names_blob = fh.read(names_size)
            data_start = 12 + hash_offset + 8 * count
            for (size, offset), name_off in zip(records, name_offsets):
                end = names_blob.find(b"\x00", name_off)
                name = names_blob[name_off:end].decode("cp1252", "replace").lower().replace("/", "\\")
                self.index[name] = (data_start + offset, size)

    def read(self, name: str) -> Optional[bytes]:
        hit = self.index.get(name)
        if not hit:
            return None
        offset, size = hit
        with open(self.path, "rb") as fh:
            fh.seek(offset)
            return fh.read(size)


# ── Image decoders ───────────────────────────────────────────────────────────

def _rgb565(c: int) -> tuple[int, int, int]:
    r = (c >> 11) & 0x1F
    g = (c >> 5) & 0x3F
    b = c & 0x1F
    return (r << 3) | (r >> 2), (g << 2) | (g >> 4), (b << 3) | (b >> 2)


def _dxt_color_block(block: bytes, dxt1: bool) -> list[tuple[int, int, int, int]]:
    c0, c1, bits = struct.unpack("<HHI", block)
    p0, p1 = _rgb565(c0), _rgb565(c1)
    if c0 > c1 or not dxt1:
        p2 = tuple((2 * a + b) // 3 for a, b in zip(p0, p1))
        p3 = tuple((a + 2 * b) // 3 for a, b in zip(p0, p1))
        palette = [p0 + (255,), p1 + (255,), p2 + (255,), p3 + (255,)]
    else:
        p2 = tuple((a + b) // 2 for a, b in zip(p0, p1))
        palette = [p0 + (255,), p1 + (255,), p2 + (255,), (0, 0, 0, 0)]
    return [palette[(bits >> (2 * i)) & 3] for i in range(16)]


def _decode_dds(data: bytes) -> tuple[int, int, bytearray]:
    if data[:4] != b"DDS ":
        raise ValueError("not a DDS file")
    height, width = struct.unpack_from("<II", data, 12)
    pf_flags, fourcc, bitcount, rmask, gmask, bmask, amask = struct.unpack_from("<I4sIIIII", data, 80)
    pos = 128
    out = bytearray(width * height * 4)
    if pf_flags & 0x4:  # compressed
        kind = fourcc.decode("ascii", "replace")
        if kind not in ("DXT1", "DXT3", "DXT5"):
            raise ValueError(f"unsupported DDS format {kind}")
        block_size = 8 if kind == "DXT1" else 16
        for by in range(0, height, 4):
            for bx in range(0, width, 4):
                block = data[pos:pos + block_size]
                pos += block_size
                if len(block) < block_size:
                    break
                alphas = None
                if kind == "DXT3":
                    raw = int.from_bytes(block[:8], "little")
                    alphas = [((raw >> (4 * i)) & 0xF) * 17 for i in range(16)]
                    colors = _dxt_color_block(block[8:], False)
                elif kind == "DXT5":
                    a0, a1 = block[0], block[1]
                    raw = int.from_bytes(block[2:8], "little")
                    if a0 > a1:
                        apal = [a0, a1] + [((7 - i) * a0 + i * a1) // 7 for i in range(1, 7)]
                    else:
                        apal = [a0, a1] + [((5 - i) * a0 + i * a1) // 5 for i in range(1, 5)] + [0, 255]
                    alphas = [apal[(raw >> (3 * i)) & 7] for i in range(16)]
                    colors = _dxt_color_block(block[8:], False)
                else:
                    colors = _dxt_color_block(block, True)
                for i in range(16):
                    x, y = bx + (i & 3), by + (i >> 2)
                    if x < width and y < height:
                        r, g, b, a = colors[i]
                        if alphas is not None:
                            a = alphas[i]
                        o = (y * width + x) * 4
                        out[o:o + 4] = bytes((r, g, b, a))
        return width, height, out
    if not (pf_flags & 0x40) or bitcount not in (24, 32):
        raise ValueError("unsupported uncompressed DDS")

    def channel(px: int, mask: int) -> int:
        if not mask:
            return 255
        shift = (mask & -mask).bit_length() - 1
        top = mask >> shift
        return ((px & mask) >> shift) * 255 // top

    step = bitcount // 8
    for i in range(width * height):
        px = int.from_bytes(data[pos:pos + step], "little")
        pos += step
        out[i * 4:i * 4 + 4] = bytes((channel(px, rmask), channel(px, gmask), channel(px, bmask),
                                      channel(px, amask) if (pf_flags & 0x1) else 255))
    return width, height, out


def _decode_tga(data: bytes) -> tuple[int, int, bytearray]:
    id_len, cmap_type, img_type = data[0], data[1], data[2]
    width, height, bpp, desc = struct.unpack_from("<HHBB", data, 12)
    if cmap_type != 0 or img_type not in (2, 3, 10, 11) or bpp not in (8, 24, 32):
        raise ValueError("unsupported TGA")
    pos = 18 + id_len
    step = bpp // 8
    pixels: list[bytes] = []
    total = width * height
    if img_type in (2, 3):
        for _ in range(total):
            pixels.append(data[pos:pos + step])
            pos += step
    else:
        while len(pixels) < total:
            head = data[pos]
            pos += 1
            run = (head & 0x7F) + 1
            if head & 0x80:
                px = data[pos:pos + step]
                pos += step
                pixels.extend([px] * run)
            else:
                for _ in range(run):
                    pixels.append(data[pos:pos + step])
                    pos += step
    out = bytearray(total * 4)
    top_down = bool(desc & 0x20)
    for i, px in enumerate(pixels[:total]):
        x, y = i % width, i // width
        if not top_down:
            y = height - 1 - y
        o = (y * width + x) * 4
        if step == 1:
            out[o:o + 4] = bytes((px[0], px[0], px[0], 255))
        else:
            out[o:o + 4] = bytes((px[2], px[1], px[0], px[3] if step == 4 else 255))
    return width, height, out


def _encode_png(width: int, height: int, rgba: bytearray) -> bytes:
    def chunk(tag: bytes, payload: bytes) -> bytes:
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)

    stride = width * 4
    raw = b"".join(b"\x00" + bytes(rgba[y * stride:(y + 1) * stride]) for y in range(height))
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6))
            + chunk(b"IEND", b""))


# ── Asset lookup ─────────────────────────────────────────────────────────────

class GameAssets:
    """Finds a game file by its in-game path and returns it as PNG bytes."""

    MAX_CACHE = 600

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.data_dir = self.root / "Data Files"
        self._archives: Optional[list[Tes3Bsa]] = None
        self._cache: dict[str, Optional[bytes]] = {}
        self._lock = threading.Lock()

    def _load_archives(self) -> list[Tes3Bsa]:
        if self._archives is not None:
            return self._archives
        archives: list[Tes3Bsa] = []
        if self.data_dir.is_dir():
            # Morrowind.bsa first, then the expansions and any mod archives.
            preferred = ["morrowind.bsa", "tribunal.bsa", "bloodmoon.bsa"]
            found = sorted(self.data_dir.glob("*.bsa"), key=lambda p: (
                preferred.index(p.name.lower()) if p.name.lower() in preferred else 99, p.name.lower()))
            for bsa in found:
                try:
                    archives.append(Tes3Bsa(bsa))
                except Exception:
                    continue
        self._archives = archives
        return archives

    @staticmethod
    def candidates(game_path: str) -> list[str]:
        """In-game paths are loose: "s\\tx_s_heal.tga", "Icons\\k\\combat_axe.dds", "birthsigns\\x.tga"."""
        p = str(game_path or "").strip().lower().replace("/", "\\").lstrip("\\")
        if not p or ".." in p or ":" in p:
            return []
        stem, ext = os.path.splitext(p)
        exts = [ext] if ext else []
        exts += [e for e in (".dds", ".tga", ".bmp") if e not in exts]
        bases = [stem]
        if not stem.startswith(("icons\\", "textures\\", "bookart\\", "splash\\")):
            bases = ["icons\\" + stem, "textures\\" + stem, stem]
        return [b + e for b in bases for e in exts]

    def _read_raw(self, game_path: str) -> Optional[tuple[str, bytes]]:
        for cand in self.candidates(game_path):
            loose = self.data_dir / cand.replace("\\", os.sep)
            if loose.is_file():
                try:
                    return cand, loose.read_bytes()
                except OSError:
                    pass
            for archive in self._load_archives():
                data = archive.read(cand)
                if data:
                    return cand, data
        return None

    def png(self, game_path: str, *, read_texture: Optional[Callable[[str], Optional[bytes]]] = None) -> Optional[bytes]:
        key = str(game_path or "").strip().lower()
        if key.startswith("raw/"):
            key = key[4:]
        key = key.replace("/", "\\")
        cache_key = f"map/{key}" if read_texture else key
        with self._lock:
            if cache_key in self._cache:
                return self._cache[cache_key]
        result: Optional[bytes] = None
        try:
            if read_texture:
                raw = next(((name, data) for name in self.candidates(key) if (data := read_texture(name))), None)
            else:
                raw = self._read_raw(key)
            if raw:
                name, data = raw
                if name.endswith(".dds"):
                    w, h, rgba = _decode_dds(data)
                elif name.endswith(".tga"):
                    w, h, rgba = _decode_tga(data)
                else:
                    w = h = 0
                    rgba = bytearray()
                if w and h and w * h <= 4096 * 4096:
                    result = _encode_png(w, h, rgba)
        except Exception:
            result = None
        with self._lock:
            if len(self._cache) >= self.MAX_CACHE:
                self._cache.clear()
            self._cache[cache_key] = result
        return result

    def find(self, prefix: str, contains: str = "") -> list[str]:
        """Archive and loose paths under `prefix` (e.g. "icons\\k\\"), for picking theme art."""
        prefix = prefix.lower()
        contains = contains.lower()
        names = set()
        for archive in self._load_archives():
            names.update(n for n in archive.index if n.startswith(prefix) and contains in n)
        base = self.data_dir / prefix.replace("\\", os.sep)
        if base.is_dir():
            for f in base.rglob("*"):
                if f.is_file():
                    rel = str(f.relative_to(self.data_dir)).lower().replace(os.sep, "\\")
                    if contains in rel:
                        names.add(rel)
        return sorted(names)
