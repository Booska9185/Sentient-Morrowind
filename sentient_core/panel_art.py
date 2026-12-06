"""Artwork for the Web Control Panel, read live from the player's own game archives.

One module for Sentient's Morrowind, Oblivion, Fallout 3 and New Vegas ports. The game is detected from its
master file (``Morrowind.esm`` / ``Oblivion.esm`` / ``FalloutNV.esm`` / ``Fallout3.esm``). Loose files win over
archives, as in game; then the TES3 BSA (Morrowind, version 0x100) or TES4 BSA (version 103/104, zlib,
embedded names) archives are searched. ``.dds`` (DXT1/3/5 and uncompressed, mipmap-aware) and ``.tga``
(uncompressed and RLE) are decoded to PNG with the Python standard library only.

Every picture the panel shows has a named route here (``/asset/<route>``), each checked by rendering it.
Nothing is extracted to disk and no Bethesda artwork ships with Sentient.
"""
from __future__ import annotations

import os
import struct
import threading
import zlib
from pathlib import Path
from typing import Optional


class Tes3Bsa:
    """Morrowind BSA (version 0x100): flat file table, no compression."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.index: dict[str, tuple[int, int]] = {}
        with open(path, "rb") as fh:
            version, hash_offset, count = struct.unpack("<III", fh.read(12))
            if version != 0x100:
                raise ValueError(f"{path.name}: not a TES3 BSA")
            records = fh.read(8 * count)
            name_offsets = struct.unpack(f"<{count}I", fh.read(4 * count))
            names = fh.read(hash_offset - 12 * count)
        data_start = 12 + hash_offset + 8 * count
        for i in range(count):
            size, offset = struct.unpack_from("<II", records, 8 * i)
            start = name_offsets[i]
            end = names.find(b"\x00", start)
            name = names[start:end if end >= 0 else None].decode("cp1252", "replace").lower().replace("/", "\\")
            self.index[name] = (data_start + offset, size)

    def names(self):
        return self.index.keys()

    def read(self, name: str, max_dim: int = 0) -> Optional[bytes]:
        hit = self.index.get(name.lower())
        if not hit:
            return None
        with open(self.path, "rb") as fh:
            fh.seek(hit[0])
            return fh.read(hit[1])


class Tes4Bsa:
    """Oblivion / Fallout 3 / New Vegas BSA (version 103/104, zlib; embedded names when flags & 0x100)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.index: dict[str, tuple[int, int, bool]] = {}
        with open(path, "rb") as fh:
            head = fh.read(36)
            magic, version, folder_offset, flags, folders, files, folder_names, file_names, _ff = struct.unpack(
                "<4sIIIIIIII", head)
            if magic != b"BSA\x00" or version not in (103, 104):
                raise ValueError(f"{path.name}: unsupported BSA version")
            self.compressed_default = bool(flags & 0x4)
            self.embedded_names = version >= 104 and bool(flags & 0x100)
            fh.seek(folder_offset)
            folder_recs = [struct.unpack("<QII", fh.read(16))[1] for _ in range(folders)]
            block = fh.read(folders + folder_names + 16 * files)
            names = fh.read(file_names).split(b"\x00")
        pos = n = 0
        for count in folder_recs:
            nlen = block[pos]
            folder = block[pos + 1:pos + nlen].rstrip(b"\x00").decode("cp1252", "replace").lower()
            pos += 1 + nlen
            for _ in range(count):
                size, offset = struct.unpack_from("<II", block, pos + 8)
                pos += 16
                name = names[n].decode("cp1252", "replace").lower() if n < len(names) else ""
                n += 1
                compressed = self.compressed_default != bool(size & 0x40000000)
                self.index[f"{folder}\\{name}"] = (offset, size & 0x3FFFFFFF, compressed)

    def names(self):
        return self.index.keys()

    def read(self, name: str, max_dim: int = 0) -> Optional[bytes]:
        hit = self.index.get(name.lower())
        if not hit:
            return None
        offset, size, compressed = hit
        with open(self.path, "rb") as fh:
            fh.seek(offset)
            data = fh.read(size)
        if self.embedded_names and data:
            data = data[1 + data[0]:]
        if compressed and len(data) > 4:
            return zlib.decompress(data[4:])
        return data


def _rgb565(c: int) -> tuple[int, int, int]:
    r = (c >> 11) & 0x1F
    g = (c >> 5) & 0x3F
    b = c & 0x1F
    return (r << 3) | (r >> 2), (g << 2) | (g >> 4), (b << 3) | (b >> 2)


def _palette(block: bytes, dxt1: bool) -> list[bytes]:
    c0, c1 = struct.unpack_from("<HH", block)
    p0, p1 = _rgb565(c0), _rgb565(c1)
    if c0 > c1 or not dxt1:
        p2 = tuple((2 * a + b) // 3 for a, b in zip(p0, p1))
        p3 = tuple((a + 2 * b) // 3 for a, b in zip(p0, p1))
        return [bytes(p0 + (255,)), bytes(p1 + (255,)), bytes(p2 + (255,)), bytes(p3 + (255,))]
    p2 = tuple((a + b) // 2 for a, b in zip(p0, p1))
    return [bytes(p0 + (255,)), bytes(p1 + (255,)), bytes(p2 + (255,)), b"\x00\x00\x00\x00"]


def _decode_dds(data: bytes, *, max_dim: int = 768, opaque: bool = False) -> tuple[int, int, bytearray]:
    if data[:4] != b"DDS ":
        raise ValueError("not a DDS file")
    flags, height, width, _pitch, _depth, mip_count = struct.unpack_from("<IIIIII", data, 8)
    pf_flags, fourcc, bitcount, rmask, gmask, bmask, amask = struct.unpack_from("<I4sIIIII", data, 80)
    pos = 128
    mips = mip_count if (flags & 0x20000) and mip_count > 1 else 1
    if (pf_flags & 0x4) and fourcc == b"DX10":
        dxgi = struct.unpack_from("<I", data, 128)[0]
        pos = 148
        if dxgi in (70, 71, 72):
            fourcc = b"DXT1"
        elif dxgi in (73, 74, 75):
            fourcc = b"DXT3"
        elif dxgi in (76, 77, 78):
            fourcc = b"DXT5"
        elif dxgi in (28, 29, 87, 88, 91):
            pf_flags, bitcount = (0x40 if dxgi == 88 else 0x41), 32
            if dxgi in (28, 29):
                rmask, gmask, bmask, amask = 0xFF, 0xFF00, 0xFF0000, 0xFF000000
            else:
                rmask, gmask, bmask, amask = 0xFF0000, 0xFF00, 0xFF, 0xFF000000
        else:
            raise ValueError(f"unsupported DXGI format {dxgi}")

    if pf_flags & 0x4:
        kind = fourcc.decode("ascii", "replace")
        if kind not in ("DXT1", "DXT3", "DXT5"):
            raise ValueError(f"unsupported DDS format {kind}")
        block_size = 8 if kind == "DXT1" else 16
        # Jump straight to the first mipmap <= max_dim for instant UI decoding (<20ms)
        lvl = 0
        while lvl + 1 < mips and max(width, height) > max_dim and width >= 8 and height >= 8:
            bw = max(1, (width + 3) // 4)
            bh = max(1, (height + 3) // 4)
            next_pos = pos + bw * bh * block_size
            next_bw = max(1, ((width // 2) + 3) // 4)
            next_bh = max(1, ((height // 2) + 3) // 4)
            if next_pos + next_bw * next_bh * block_size > len(data):
                break
            pos = next_pos
            width = max(1, width // 2)
            height = max(1, height // 2)
            lvl += 1

        out = bytearray(width * height * 4)
        stride = width * 4
        for by in range(0, height, 4):
            rows = min(4, height - by)
            for bx in range(0, width, 4):
                block = data[pos : pos + block_size]
                pos += block_size
                if len(block) < block_size:
                    return width, height, out
                cols = min(4, width - bx)
                if kind == "DXT1":
                    pal = _palette(block, not opaque)
                    bits = int.from_bytes(block[4:8], "little")
                    alphas = None
                else:
                    pal = _palette(block[8:], False)
                    bits = int.from_bytes(block[12:16], "little")
                    if opaque:
                        alphas = None
                    elif kind == "DXT3":
                        raw = int.from_bytes(block[:8], "little")
                        alphas = [((raw >> (4 * i)) & 0xF) * 17 for i in range(16)]
                    else:
                        a0, a1 = block[0], block[1]
                        raw = int.from_bytes(block[2:8], "little")
                        if a0 > a1:
                            apal = [a0, a1] + [((7 - i) * a0 + i * a1) // 7 for i in range(1, 7)]
                        else:
                            apal = [a0, a1] + [((5 - i) * a0 + i * a1) // 5 for i in range(1, 5)] + [0, 255]
                        alphas = [apal[(raw >> (3 * i)) & 7] for i in range(16)]
                for y in range(rows):
                    o = (by + y) * stride + bx * 4
                    for x in range(cols):
                        i = y * 4 + x
                        px = pal[(bits >> (2 * i)) & 3]
                        if alphas is not None:
                            px = px[:3] + bytes((alphas[i],))
                        elif opaque:
                            px = px[:3] + b"\xff"
                        out[o : o + 4] = px
                        o += 4
        return width, height, out

    if not (pf_flags & 0x40) or bitcount not in (24, 32):
        raise ValueError("unsupported uncompressed DDS")
    if bitcount == 32 and (rmask, gmask, bmask, amask) in ((0xFF0000, 0xFF00, 0xFF, 0xFF000000), (0xFF, 0xFF00, 0xFF0000, 0xFF000000)):
        # Byte-aligned 32-bit pixels: reorder channels with slices instead of a per-pixel loop.
        src_px = bytes(data[pos:pos + width * height * 4])
        if len(src_px) < width * height * 4:
            raise ValueError("truncated DDS")
        out = bytearray(src_px)
        if rmask == 0xFF0000:
            out[0::4], out[2::4] = src_px[2::4], src_px[0::4]
        if opaque or not (pf_flags & 0x1):
            out[3::4] = b"\xff" * (width * height)
        return width, height, out

    def channel(px: int, mask: int) -> int:
        if not mask:
            return 255
        shift = (mask & -mask).bit_length() - 1
        top = mask >> shift
        return ((px & mask) >> shift) * 255 // top

    step = bitcount // 8
    out = bytearray(width * height * 4)
    for i in range(width * height):
        px = int.from_bytes(data[pos : pos + step], "little")
        pos += step
        a_val = 255 if (opaque or not (pf_flags & 0x1)) else channel(px, amask)
        out[i * 4 : i * 4 + 4] = bytes((channel(px, rmask), channel(px, gmask), channel(px, bmask), a_val))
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
            pixels.append(data[pos : pos + step])
            pos += step
    else:
        while len(pixels) < total:
            head = data[pos]
            pos += 1
            run = (head & 0x7F) + 1
            if head & 0x80:
                px = data[pos : pos + step]
                pos += step
                pixels.extend([px] * run)
            else:
                for _ in range(run):
                    pixels.append(data[pos : pos + step])
                    pos += step
    out = bytearray(total * 4)
    top_down = bool(desc & 0x20)
    for i, px in enumerate(pixels[:total]):
        x, y = i % width, i // width
        if not top_down:
            y = height - 1 - y
        o = (y * width + x) * 4
        if step == 1:
            out[o : o + 4] = bytes((px[0], px[0], px[0], 255))
        else:
            out[o : o + 4] = bytes((px[2], px[1], px[0], px[3] if step == 4 else 255))
    return width, height, out


def _encode_png(width: int, height: int, rgba: bytearray) -> bytes:
    def chunk(tag: bytes, payload: bytes) -> bytes:
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)

    stride = width * 4
    color_type = 6
    if bytes(rgba[3::4]).count(255) == width * height:
        # Fully opaque art (paintings, maps, loading screens) is stored as RGB: a quarter smaller.
        rgb = bytearray(width * height * 3)
        rgb[0::3], rgb[1::3], rgb[2::3] = rgba[0::4], rgba[1::4], rgba[2::4]
        rgba, stride, color_type = rgb, width * 3, 2
    raw = b"".join(b"\x00" + bytes(rgba[y * stride : (y + 1) * stride]) for y in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw, 6))
        + chunk(b"IEND", b"")
    )


def _downscale(width: int, height: int, rgba: bytearray, max_dim: int) -> tuple[int, int, bytearray]:
    """Halve until the image fits max_dim (nearest sample per channel slice; used when a texture has no mips)."""
    f = 1
    while max(width, height) // f > max_dim and min(width, height) // f > 1:
        f *= 2
    if f == 1:
        return width, height, rgba
    nw, nh = max(1, width // f), max(1, height // f)
    out = bytearray(nw * nh * 4)
    stride = width * 4
    for y in range(nh):
        row = rgba[y * f * stride:(y * f + 1) * stride]
        o = y * nw * 4
        for c in range(4):
            out[o + c:o + nw * 4:4] = row[c::4 * f][:nw]
    return nw, nh, out


def _apply_fx(width: int, height: int, rgba: bytearray, fx: dict[str, object]) -> tuple[int, int, bytearray]:
    crop = fx.get("crop")
    if isinstance(crop, tuple) and len(crop) == 4:
        x0 = max(0, min(width - 1, int(round(float(crop[0]) * width))))
        y0 = max(0, min(height - 1, int(round(float(crop[1]) * height))))
        x1 = max(x0 + 1, min(width, int(round(float(crop[2]) * width))))
        y1 = max(y0 + 1, min(height, int(round(float(crop[3]) * height))))
        stride = width * 4
        out = bytearray()
        for y in range(y0, y1):
            out += rgba[y * stride + x0 * 4 : y * stride + x1 * 4]
        width, height, rgba = x1 - x0, y1 - y0, out
    if fx.get("opaque"):
        rgba[3::4] = b"\xff" * (width * height)
    else:
        threshold = fx.get("alpha_test")
        if isinstance(threshold, int):
            table = bytes(255 if v >= threshold else 0 for v in range(256))
            rgba[3::4] = bytes(rgba[3::4]).translate(table)
    if fx.get("key_black"):
        # Interface line art drawn on black with no alpha: let the dark ground fall away.
        lum = bytes(min(255, (r * 3 + g * 6 + b) // 10 * 2) for r, g, b in zip(rgba[0::4], rgba[1::4], rgba[2::4]))
        rgba[3::4] = bytes(min(a, l) for a, l in zip(rgba[3::4], lum))
    if fx.get("flip"):
        stride = width * 4
        rgba = bytearray(b"".join(rgba[y * stride:(y + 1) * stride] for y in range(height - 1, -1, -1)))
    if fx.get("even"):
        # Even the picture out first so the borders being blended in carry no light or dark bands.
        rgba = _flatten(width, height, rgba, 6)
        rgba = _level(width, height, rgba)
    if fx.get("seamless"):
        rgba = _seamless(width, height, rgba)
    radius = fx.get("flatten")
    if isinstance(radius, int) and radius > 0:
        rgba = _flatten(width, height, rgba, radius)
    return width, height, rgba


def _level(width: int, height: int, rgba: bytearray) -> bytearray:
    """Bring every row and column to the picture's average colour, removing gradients toward its edges."""
    out = bytearray(rgba)
    for ch in range(3):
        chan = [float(v) for v in rgba[ch::4]]
        mean = sum(chan) / len(chan)
        for y in range(height):
            row = chan[y * width:(y + 1) * width]
            shift = mean - sum(row) / width
            chan[y * width:(y + 1) * width] = [v + shift for v in row]
        for x in range(width):
            shift = mean - sum(chan[x::width]) / height
            for y in range(height):
                chan[y * width + x] += shift
        out[ch::4] = bytes(max(0, min(255, int(v + 0.5))) for v in chan)
    return out


def _seamless(width: int, height: int, rgba: bytearray) -> bytearray:
    """Make a picture repeat without a seam: blend it with a copy rolled by half its size, weighting the
    rolled copy fully at the borders (where its pixels wrap continuously) and the original in the middle."""
    hw, hh = width // 2, height // 2
    wx = [min(x, width - 1 - x) / max(1, hw) for x in range(width)]
    wy = [min(y, height - 1 - y) / max(1, hh) for y in range(height)]
    out = bytearray(len(rgba))
    for y in range(height):
        sy = (y + hh) % height
        for x in range(width):
            sx = (x + hw) % width
            w = wx[x] * wy[y]
            i = (y * width + x) * 4
            j = (sy * width + sx) * 4
            for c in range(4):
                out[i + c] = int(rgba[i + c] * w + rgba[j + c] * (1.0 - w) + 0.5)
    return out


def _flatten(width: int, height: int, rgba: bytearray, radius: int) -> bytearray:
    """Keep a texture's grain but even out its broad light and dark patches (wrapping box blur), so a
    repeated tile reads as one sheet instead of a grid of stains."""
    def blur_1d(values: list[int], n: int, step: int, count: int) -> list[float]:
        out = [0.0] * len(values)
        span = 2 * radius + 1
        for line in range(count):
            base = line * (1 if step != 1 else n)
            stride = step if step != 1 else 1
            seq = [values[base + i * stride] for i in range(n)]
            total = sum(seq[(i) % n] for i in range(-radius, radius + 1))
            for i in range(n):
                out[base + i * stride] = total / span
                total += seq[(i + radius + 1) % n] - seq[(i - radius) % n]
        return out

    out = bytearray(rgba)
    pixels = width * height
    for ch in range(3):
        chan = list(rgba[ch::4])
        mean = sum(chan) / pixels
        rows = blur_1d(chan, width, 1, height)
        both = blur_1d(rows, height, width, width)
        out[ch::4] = bytes(max(0, min(255, int(v * mean / max(b, 1.0) + 0.5))) for v, b in zip(chan, both))
    return out


# ── Morrowind ─────────────────────────────────────────────────────────────────────────────────────────
# Read from Morrowind.bsa / Tribunal.bsa / Bloodmoon.bsa and the loose Data Files\Splash concept art.
# Every path below was rendered and checked on 2026-12-03.
_MW_T = "textures\\"
_MW_B = "bookart\\"
_MW_ROUTES: dict[str, str] = {
    # Concept-art splash screens (loose Data Files\Splash, shipped with every copy of the game)
    "splash/bonelord": "splash\\splash_bonelord.tga",
    "splash/clanndaddy": "splash\\splash_clanndaddy.tga",
    "splash/clannfear": "splash\\splash_clannfear.tga",
    "splash/daedroth": "splash\\splash_daedroth.tga",
    "splash/hunger": "splash\\splash_hunger.tga",
    "splash/kwama": "splash\\splash_kwamawarrior.tga",
    "splash/netch": "splash\\splash_netch.tga",
    "splash/nixhound": "splash\\splash_nixhound.tga",
    "splash/siltstrider": "splash\\splash_siltstriker.tga",
    "splash/skeleton": "splash\\splash_skeleton.tga",
    "splash/centurion": "splash\\splash_spherecenturion.tga",
    # The same paintings at plate size
    "creature/bonelord": "splash\\splash_bonelord.tga",
    "creature/clannfear": "splash\\splash_clannfear.tga",
    "creature/daedroth": "splash\\splash_daedroth.tga",
    "creature/netch": "splash\\splash_netch.tga",
    "creature/nixhound": "splash\\splash_nixhound.tga",
    "creature/kwama": "splash\\splash_kwamawarrior.tga",
    "creature/hunger": "splash\\splash_hunger.tga",
    "creature/siltstrider": "splash\\splash_siltstriker.tga",
    # Logo, parchment, book and scroll surfaces
    "brand/logo": _MW_T + "menu_morrowind.dds",
    "surface/parchment": _MW_T + "tx_menubook.dds",
    "surface/scroll": _MW_T + "scroll.dds",
    # Paper is the inside of the journal page (tx_menubook), mirrored into a seamless tile. It used to be the
    # 32px tx_parchment_01 inventory icon, which tiled as a grid of blurry little parchment sheets.
    "surface/paper": _MW_T + "tx_menubook.dds",
    "surface/rope": _MW_T + "menu_head_block_middle.dds",
    "surface/tapestry": _MW_T + "tx_de_tapestry_04.dds",
    "surface/tapestry_red": _MW_T + "tx_de_tapestry_12.dds",
    "surface/tapestry_blue": _MW_T + "tx_de_tapestry_10.dds",
    "surface/ashlander": _MW_T + "tx_ashl_banner_06.dds",
    "surface/daedric_script": _MW_T + "tx_banner_gnisis_01.dds",
    "surface/dwemer_paint": _MW_T + "tx_dwe_paint00.dds",
    # Maps (book art, ink on transparency)
    "map/vvardenfell": _MW_B + "morrowind_377_253.dds",
    "map/balmora": _MW_B + "balmoraregion_377_253.dds",
    "map/vivec": _MW_B + "vivecregion_377_253.dds",
    "map/aldruhn": _MW_B + "aldruhnregion_377_253.dds",
    "map/sadrith_mora": _MW_B + "sadrithmoraregion_377_253.dds",
    "map/red_mountain": _MW_B + "redmountain_377_253.dds",
    "map/solstheim": _MW_B + "magicstonemap4.dds",
    "map/empire": _MW_B + "theempire_377_253.dds",
    "map/empire_plate": _MW_B + "empire small 512x368.dds",
    "map/skyrim": _MW_B + "skyrim_377_253.dds",
    "map/cyrodiil": _MW_B + "cyrodiil_377_253.dds",
    "map/hammerfell": _MW_B + "hammerfell_377_253.dds",
    "map/high_rock": _MW_B + "highrock_377_253.dds",
    "map/elsweyr": _MW_B + "elsweyr_377_253.dds",
    "map/valenwood": _MW_B + "valenwood_377_253.dds",
    # Book illustrations (ink)
    "ink/firmament_warrior": _MW_B + "efoulkefirmament_warrior.dds",
    "ink/firmament_mage": _MW_B + "efoulkefirmament_wizard.dds",
    "ink/firmament_thief": _MW_B + "efoulkefirmament_thief.dds",
    "ink/dwemer_1": _MW_B + "secret_of_dwemer1.dds",
    "ink/dwemer_2": _MW_B + "secret_of_dwemer2.dds",
    "ink/dwemer_3": _MW_B + "secret_of_dwemer3.dds",
    "ink/egg_of_time_1": _MW_B + "eggoftime_illust1.dds",
    "ink/egg_of_time_2": _MW_B + "eggoftime_illust2.dds",
    "ink/egg_of_time_4": _MW_B + "eggoftime_illust4.dds",
    "ink/divine_metaphysics": _MW_B + "divinemetaphysics.dds",
    "ink/boethiah": _MW_B + "boethiah_256.dds",
    "ink/atronach_storm": _MW_B + "barbarian_a_atronachstorm.dds",
    "ink/comberry": _MW_B + "barbarian_c_comberry.dds",
    "ink/bunglers_bane": _MW_B + "barbarian_b_bunglerbane.dds",
    "seal/morag_tong": _MW_B + "moragtong.dds",
    # Birthsigns
    "sign/warrior": _MW_T + "birthsigns\\tx_birth_warrior.dds",
    "sign/mage": _MW_T + "birthsigns\\tx_birth_mage.dds",
    "sign/thief": _MW_T + "birthsigns\\tx_birth_thief.dds",
    "sign/serpent": _MW_T + "birthsigns\\tx_birth_serpent.dds",
    "sign/lady": _MW_T + "birthsigns\\tx_birth_lady.dds",
    "sign/steed": _MW_T + "birthsigns\\tx_birth_steed.dds",
    "sign/lord": _MW_T + "birthsigns\\tx_birth_lord.dds",
    "sign/apprentice": _MW_T + "birthsigns\\tx_birth_apprent.dds",
    "sign/atronach": _MW_T + "birthsigns\\tx_birth_atron.dds",
    "sign/ritual": _MW_T + "birthsigns\\tx_birth_ritual.dds",
    "sign/lover": _MW_T + "birthsigns\\tx_birth_lover.dds",
    "sign/shadow": _MW_T + "birthsigns\\tx_birth_shadow.dds",
    "sign/tower": _MW_T + "birthsigns\\tx_birth_tower.dds",
    # Banners of the Great Houses, the Temple, the Empire and the Ashlanders
    "banner/hlaalu": _MW_T + "tx_banner_hlaalu_01.dds",
    "banner/redoran": _MW_T + "tx_banner_redoran_01.dds",
    "banner/telvanni": _MW_T + "tx_de_banner_telvani_01.dds",
    "banner/dagoth": _MW_T + "tx_banner_dagoth_01.dds",
    "banner/sixth_house": _MW_T + "tx_banner_6th.dds",
    "banner/temple": _MW_T + "tx_banner_temple_01.dds",
    "banner/temple_2": _MW_T + "tx_banner_temple_02.dds",
    "banner/temple_3": _MW_T + "tx_banner_temple_03.dds",
    "banner/imperial": _MW_T + "tx_banner_imp_01.dds",
    "banner/imperial_flag": _MW_T + "tx_flag_imp_01.dds",
    "banner/helseth": _MW_T + "tx_banner_helseth_02.dds",
    "banner/ashlander": _MW_T + "tx_ashl_banner_04.dds",
    "banner/urshilaku": _MW_T + "tx_ashl_u_banner.dds",
    "banner/zainab": _MW_T + "tx_ashl_z_banner.dds",
    "banner/ahemmusa": _MW_T + "tx_ashl_a_banner.dds",
    "banner/erabenimsun": _MW_T + "tx_ashl_e_banner.dds",
    "banner/tavern": _MW_T + "tx_bannerd_tavern_01.dds",
    "banner/welcome": _MW_T + "tx_bannerd_welcome_01.dds",
    "banner/danger": _MW_T + "tx_bannerd_danger_01.dds",
    "banner/goods": _MW_T + "tx_bannerd_goods_01.dds",
    "banner/clothing": _MW_T + "tx_bannerd_clothing_01.dds",
    "banner/alchemy": _MW_T + "tx_bannerd_alchemy_01.dds",
    "banner/smith": _MW_T + "tx_bannerd_w_a_shop_01.dds",
    "banner/book": _MW_T + "tx_de_banner_book_01.dds",
    "banner/pawn": _MW_T + "tx_de_banner_pawn_01.dds",
    "banner/sadrith_mora": _MW_T + "tx_de_banner_sadrith_mora.dds",
    "banner/hla_oad": _MW_T + "tx_de_banner_hla_oad.dds",
    "banner/vos": _MW_T + "tx_de_banner_vos.dds",
    "banner/gnaar_mok": _MW_T + "tx_de_banner_gnaar_mok.dds",
    "banner/khuul": _MW_T + "tx_de_banner_khull.dds",
    "banner/ald_velothi": _MW_T + "tx_de_banner_ald_velothi.dds",
    "banner/tel_mora": _MW_T + "tx_de_banner_tel_mora.dds",
    "banner/tel_aruhn": _MW_T + "tx_de_banner_tel_aruhn.dds",
    "banner/tel_branora": _MW_T + "tx_de_banner_tel_branora.dds",
    "banner/tel_fyr": _MW_T + "tx_de_banner_tel_fyr.dds",
    "banner/tel_vos": _MW_T + "tx_de_banner_tel_vos.dds",
    "banner/stage": _MW_T + "tx_banner_stage_01.dds",
    # Shop and guild signs
    "shop/arms": _MW_T + "tx_sign_arms_01.dds",
    "shop/clothing": _MW_T + "tx_sign_clothing_01.dds",
    "shop/alchemy": _MW_T + "tx_sign_alchemy_01.dds",
    "shop/goods": _MW_T + "tx_sign_goods_01.dds",
    "shop/pawn": _MW_T + "tx_sign_pawn_01.dds",
    "shop/inn": _MW_T + "tx_sign_inn_01.dds",
    "guild/fighters": _MW_T + "tx_sign_guild_fight_01.dds",
    "guild/mages": _MW_T + "tx_sign_guild_mage_01.dds",
    "scene/tapestry": _MW_T + "tx_tapestry00.dds",
    "scene/mural": _MW_T + "tx_mural1_00.dds",
    "scene/sotha_sil": _MW_T + "tx_sothasilgod.dds",
    # Class paintings (level-up art)
    **{f"class/{c}": _MW_T + f"levelup\\{c}.dds" for c in (
        "acrobat", "agent", "archer", "assassin", "barbarian", "bard", "battlemage", "crusader", "healer", "knight",
        "mage", "monk", "nightblade", "pilgrim", "rogue", "scout", "sorcerer", "spellsword", "thief", "warrior",
        "witchhunter")},
    # Menu icons used for navigation
    "nav/overview": "icons\\k\\attribute_luck.dds",
    "nav/character": "icons\\k\\attribute_strength.dds",
    "nav/magic": "icons\\k\\magic_mysticism.dds",
    "nav/inventory": "icons\\k\\stealth_mercantile.dds",
    "nav/quests": "icons\\m\\tx_scroll_open_01.dds",
    "nav/map": _MW_T + "compass.dds",
    "mapicon/door": _MW_T + "door_icon.dds",
    "nav/legend": "icons\\k\\combat_heavyarmor.dds",
    "nav/chronicle": "icons\\m\\tx_book_open_02.dds",
    "nav/people": "icons\\k\\stealth_speechcraft.dds",
    "nav/saves": "icons\\m\\tx_soulgem_grand.dds",
    "nav/settings": "icons\\k\\stealth_security.dds",
    "nav/system": "icons\\k\\magic_restoration.dds",
    "icon/gold": "icons\\m\\tx_gold_001.dds",
    "icon/key": "icons\\m\\tx_key_standard_01.dds",
    "icon/book": "icons\\m\\tx_book_02.dds",
    "icon/potion": "icons\\m\\tx_potion_quality_01.dds",
    "icon/soulgem": "icons\\m\\tx_soulgem_common.dds",
    "icon/scroll": "icons\\m\\tx_scroll_02.dds",
    "icon/ok": "icons\\k\\magic_restoration.dds",
    "icon/bad": "icons\\k\\magic_destruction.dds",
}
_MW_FX: dict[str, dict[str, object]] = {
    # Splash screens: the Morrowind title sits top-left; heroes keep the painting.
    **{k: {"opaque": True} for k in (
        "splash/bonelord", "splash/clanndaddy", "splash/clannfear", "splash/daedroth", "splash/hunger", "splash/kwama",
        "splash/netch", "splash/nixhound", "splash/siltstrider", "splash/skeleton", "splash/centurion")},
    **{k: {"opaque": True, "crop": (0.0, 0.18, 1.0, 1.0)} for k in (
        "creature/bonelord", "creature/clannfear", "creature/daedroth", "creature/netch", "creature/nixhound",
        "creature/kwama", "creature/hunger", "creature/siltstrider")},
    "surface/parchment": {"opaque": True, "crop": (0.03, 0.04, 0.48, 0.96)},
    "surface/scroll": {"alpha_test": 16},
    "surface/paper": {"opaque": True, "crop": (0.18, 0.12, 0.42, 0.88), "even": True, "seamless": True, "flatten": 14},
    "surface/tapestry": {"opaque": True, "crop": (0.12, 0.06, 0.88, 0.94), "seamless": True},
    "surface/tapestry_red": {"opaque": True, "crop": (0.12, 0.06, 0.88, 0.94), "seamless": True},
    "surface/tapestry_blue": {"opaque": True, "crop": (0.12, 0.06, 0.88, 0.94), "seamless": True},
    "surface/daedric_script": {"opaque": True, "crop": (0.04, 0.10, 0.96, 0.90)},
    "map/empire_plate": {"opaque": True},
    "mapicon/door": {"crop": (0.0, 0.0, 0.5, 0.5)},
    "scene/sotha_sil": {"opaque": True, "crop": (0.0, 0.0, 0.5, 0.5)},
}
_MW_WIDE = frozenset({
    "splash/bonelord", "splash/clanndaddy", "splash/clannfear", "splash/daedroth", "splash/hunger", "splash/kwama",
    "splash/netch", "splash/nixhound", "splash/siltstrider", "splash/skeleton", "splash/centurion",
})

_OB_ROUTES: dict[str, str] = {}
_OB_FX: dict[str, dict[str, object]] = {}
_OB_WIDE: frozenset[str] = frozenset()

_FO3_ROUTES: dict[str, str] = {}
_FO3_FX: dict[str, dict[str, object]] = {}
_FO3_WIDE: frozenset[str] = frozenset()

_FNV_ROUTES: dict[str, str] = {}
_FNV_FX: dict[str, dict[str, object]] = {}
_FNV_WIDE: frozenset[str] = frozenset()


_GAMES = {
    "morrowind": (_MW_ROUTES, _MW_FX, _MW_WIDE),
    "oblivion": (_OB_ROUTES, _OB_FX, _OB_WIDE),
    "fallout3": (_FO3_ROUTES, _FO3_FX, _FO3_WIDE),
    "falloutnv": (_FNV_ROUTES, _FNV_FX, _FNV_WIDE),
}
_SKIP_ARCHIVES = ("voices", "sound", "meshes", "invalidation", "menuvoices")


def detect_game(root: str | Path) -> str:
    """Name the game installed at root from its master file ("" when none is found)."""
    root = Path(root)
    if (root / "Data Files" / "Morrowind.esm").is_file():
        return "morrowind"
    data = root / "Data"
    for master, game in (("Oblivion.esm", "oblivion"), ("FalloutNV.esm", "falloutnv"), ("Fallout3.esm", "fallout3")):
        if (data / master).is_file():
            return game
    return ""


class PanelArt:
    """Resolve a panel art route to PNG bytes read from the player's own installation."""

    MAX_CACHE = 600

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.game = detect_game(self.root)
        self.data_dir = self.root / ("Data Files" if self.game == "morrowind" else "Data")
        self.routes, self.fx, self.wide = _GAMES.get(self.game, ({}, {}, frozenset()))
        self._archives: Optional[list] = None
        self._extra: Optional[list] = None
        self._cache: dict[str, Optional[bytes]] = {}
        self._lock = threading.Lock()
        self._load_lock = threading.Lock()

    # ── archives ──────────────────────────────────────────────────────────────────────────────────────
    def _rank(self, name: str) -> tuple[int, str]:
        n = name.lower()
        if self.game == "morrowind":
            order = ("bloodmoon", "tribunal", "morrowind")
        elif self.game == "oblivion":
            order = ("oblivion - textures", "dlcshiveringisles - textures", "knights", "dlc", "oblivion - misc")
        elif self.game == "falloutnv":
            order = ("update", "fallout - textures2", "fallout - textures", "fallout - misc")
        else:
            order = ("fallout - textures", "fallout - misc")
        for i, prefix in enumerate(order):
            if n.startswith(prefix):
                return i, n
        return len(order), n

    def _open(self, paths: list[Path]) -> list:
        reader = Tes3Bsa if self.game == "morrowind" else Tes4Bsa
        out: list = []
        for path in sorted(paths, key=lambda p: self._rank(p.name)):
            try:
                out.append(reader(path))
            except Exception:
                continue
        return out

    def _load_archives(self) -> list:
        with self._load_lock:
            if self._archives is None:
                found = []
                if self.game and self.data_dir.is_dir():
                    for p in self.data_dir.glob("*.bsa"):
                        n = p.name.lower()
                        if any(s in n for s in _SKIP_ARCHIVES):
                            continue
                        # Tale of Two Wastelands carries the Capital Wasteland's archives; they are read only
                        # for the ttw/ routes, so New Vegas never shows Fallout 3's green Pip-Boy art by mistake.
                        if self.game == "falloutnv" and n.startswith(("fallout3 - ", "taleoftwowastelands")):
                            continue
                        found.append(p)
                self._archives = self._open(found)
            return self._archives

    def _load_extra(self) -> list:
        with self._load_lock:
            if self._extra is None:
                found = []
                if self.game == "falloutnv" and self.data_dir.is_dir():
                    found = [p for p in self.data_dir.glob("*.bsa")
                             if p.name.lower().startswith(("fallout3 - textures", "taleoftwowastelands - textures"))]
                self._extra = self._open(found)
            return self._extra

    def archive_names(self) -> list[str]:
        return [a.path.name for a in self._load_archives()]

    def has_ttw(self) -> bool:
        return bool(self._load_extra())

    # ── lookup ────────────────────────────────────────────────────────────────────────────────────────
    def resolve(self, key: str) -> Optional[str]:
        clean = str(key or "").strip().lower().strip("/")
        if not clean or ".." in clean or ":" in clean:
            return None
        return self.routes.get(clean)

    def _read(self, game_path: str, extra: bool, max_dim: int) -> Optional[bytes]:
        loose = self.data_dir / game_path.replace("\\", os.sep)
        if loose.is_file():
            try:
                return loose.read_bytes()
            except OSError:
                pass
        for archive in (self._load_extra() if extra else self._load_archives()):
            data = archive.read(game_path, max_dim)
            if data:
                return data
        return None

    def png(self, key: str) -> Optional[bytes]:
        key = str(key or "").strip().lower().strip("/")
        resolved = self.resolve(key)
        if not resolved:
            return None
        fx = self.fx.get(key, {})
        max_dim = 1024 if (key in self.wide or fx.get("wide")) else 512
        with self._lock:
            if key in self._cache:
                return self._cache[key]
        result: Optional[bytes] = None
        try:
            data = self._read(resolved, key.startswith("ttw/"), max_dim)
            if data:
                if data[:8] == b"\x89PNG\r\n\x1a\n":
                    result = data
                else:
                    if resolved.endswith(".tga"):
                        w, h, rgba = _decode_tga(data)
                    else:
                        w, h, rgba = _decode_dds(data, max_dim=max_dim, opaque=bool(fx.get("opaque")))
                    if w and h:
                        w, h, rgba = _downscale(w, h, rgba, max_dim)
                        w, h, rgba = _apply_fx(w, h, rgba, fx)
                        result = _encode_png(w, h, rgba)
        except Exception:
            result = None
        with self._lock:
            if len(self._cache) >= self.MAX_CACHE:
                self._cache.clear()
            self._cache[key] = result
        return result

    def list_routes(self) -> list[str]:
        routes = sorted(self.routes.keys())
        if self.game == "falloutnv" and not self.has_ttw():
            routes = [r for r in routes if not r.startswith("ttw/")]
        return routes

    def prewarm(self, keys: Optional[list[str]] = None) -> int:
        """Decode the panel's artwork once in the background so the first page view is instant."""
        done = 0
        for key in keys or self.list_routes():
            if self.png(key):
                done += 1
        return done
