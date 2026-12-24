"""Live maps from Morrowind's active TES3 plugins and the game's own meshes."""

from __future__ import annotations

from array import array
from collections import deque
from dataclasses import dataclass, field
import base64
import hashlib
import json
import math
import os
from pathlib import Path
import re
import struct
import sys
from tempfile import NamedTemporaryFile
import threading
import time
from typing import Any, Iterable, Mapping
import zlib

from .panel_art import Tes3Bsa
from .map_colors import (MAP_COLORS_VERSION, Tes3LandColors, TextureColors, model_colors,  # map-engine: meshes
                         nif_block_texture, nif_mesh)


WORLD_ID = "00000001"
WORLD_NAME = "Vvardenfell"
CELL = 8192
GRID = 65
LOCAL_GRID = 33
LOCAL_R = 1
GROUND_DETAIL_SIZE = 256
TERRAIN_COLOR_VERSION = 3
SEEN_REACH = 9000
BASE_TYPES = (b"STAT", b"DOOR", b"ACTI", b"CONT")
DEFAULT_BOUNDS = (-64, -64, 0, 64, 64, 128)
RECORD = struct.Struct("<4sIII")
SUBRECORD = struct.Struct("<4sI")
U32 = struct.Struct("<I")
PAIR = struct.Struct("<2i")
F6 = struct.Struct("<6f")
CellKey = str | tuple[int, int]
RefKey = tuple[str, int]


def _cstr(data: bytes) -> str:
    return data.split(b"\0", 1)[0].decode("cp1252", "replace")


def _norm_path(path: str | Path) -> str:
    return os.path.normcase(os.path.normpath(path))


def _read_ini(path: Path) -> dict[str, dict[str, str]]:
    """Game and MO2 INIs are case-insensitive and may contain unrelated duplicate options."""
    try:
        text = path.read_bytes()
    except OSError:
        return {}
    try:
        lines = text.decode("utf-8-sig").splitlines()
    except UnicodeDecodeError:
        lines = text.decode("cp1252", "replace").splitlines()
    sections: dict[str, dict[str, str]] = {}
    section = sections.setdefault("", {})
    for line in lines:
        line = line.strip()
        if line.startswith("[") and line.endswith("]"):
            section = sections.setdefault(line[1:-1].strip().lower(), {})
        elif "=" in line and not line.startswith((";", "#")):
            key, value = line.split("=", 1)
            section[key.strip().lower()] = value.strip()
    return sections


def _mo2_value(value: str) -> str:
    if value.startswith("@ByteArray(") and value.endswith(")"):
        value = value[11:-1]
    return value.replace("\\\\", "\\")


def find_mo2_instance(game_root: Path) -> dict[str, Path] | None:
    """Find the MO2 instance whose gamePath matches this installation."""
    candidates = [game_root / "ModOrganizer.ini"]
    locations = [Path.home() / "AppData" / "Local" / "ModOrganizer"]
    if local := os.environ.get("LOCALAPPDATA"):
        locations.insert(0, Path(local) / "ModOrganizer")
    for base in dict.fromkeys(locations):
        candidates.extend(sorted(base.glob("*/ModOrganizer.ini")))
    for ini in candidates:
        options = {key: _mo2_value(value) for section in _read_ini(ini).values() for key, value in section.items()}
        path = options.get("gamepath", "")
        if not path or _norm_path(path) != _norm_path(game_root):
            continue
        base = Path(options.get("base_directory") or ini.parent)
        directories = {
            name: Path((options.get(option) or str(base / name)).replace("%BASE_DIR%", str(base)))
            for name, option in (("profiles", "profiles_directory"), ("mods", "mod_directory"),
                                 ("overwrite", "overwrite_directory"))
        }
        profile = directories["profiles"] / (options.get("selected_profile") or "Default")
        if profile.is_dir():
            return {"profile": profile, "mods": directories["mods"], "overwrite": directories["overwrite"]}
    return None


def _lines(path: Path) -> list[str]:
    try:
        return path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    except OSError:
        return []


def _ini_values(section: dict[str, str], pattern: str) -> list[str]:
    numbered = []
    for key, value in section.items():
        if value and (match := re.fullmatch(pattern, key)):
            numbered.append((int(match[1]), value))
    return [value for _, value in sorted(numbered)]


def _find_file(folders: Iterable[Path], name: str) -> Path | None:
    return next((path for folder in folders if (path := folder / name).is_file()), None)


@dataclass(frozen=True)
class _LoadFiles:
    folders: list[Path]
    plugins: list[tuple[str, Path]]
    archives: list[Path]
    source: str


@dataclass(frozen=True)
class OpenMWManifest:
    """Read-only, explicitly selected two-config OpenMW 0.52 manifest.

    This is staging infrastructure, not a replacement for _load_files.
    It must not select the live index until the launcher, transport and all
    index consumers share the same verified runtime identity.
    """
    files: _LoadFiles
    scripts: tuple[tuple[str, Path], ...]
    content_names: tuple[str, ...]
    config_paths: tuple[Path, Path]


def resolve_openmw_manifest(local_cfg: Path, user_cfg: Path, *, user_data: Path,
                            virtual_data: tuple[Path, list[Path]] | None = None) -> OpenMWManifest:
    """Resolve installed Windows 0.52 layout; reject unverified config layouts.

    The normal launcher has a local openmw.cfg which selects ?userconfig?,
    then a user openmw.cfg. Relative paths resolve beside their owning config.
    The local data directory is highest priority, preserving OpenMW's VFS order.
    """
    local_cfg, user_cfg, user_data = (Path(p).resolve() for p in (local_cfg, user_cfg, user_data))
    folders: list[Path] = []
    content: list[str] = []
    archives: list[str] = []
    data_local = None
    resources = None
    config_directives = []
    unsupported = {"replace"}

    def path_value(value: str, owner: Path) -> Path:
        token, suffix = next(((t, value[len(t):]) for t in ("?userdata?", "?userconfig?")
                              if value.startswith(t)), ("", value))
        if "?" in suffix or "%" in suffix or "&" in suffix:
            raise ValueError(f"Unsupported OpenMW path syntax: {value!r}")
        if token:
            base = user_data if token == "?userdata?" else user_cfg.parent
            if Path(suffix).is_absolute():
                raise ValueError(f"Unsupported absolute token suffix: {value!r}")
            return (base / suffix).resolve()
        path = Path(value)
        return (owner.parent / path).resolve()

    def bare_filename(value: str) -> str:
        if not value or Path(value).name != value or "/" in value or "\\" in value or ":" in value:
            raise ValueError(f"Unexpected OpenMW content path: {value!r}")
        return value

    for owner in (local_cfg, user_cfg):
        for lineno, raw in enumerate(owner.read_text(encoding="utf-8-sig").splitlines(), 1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            key, sep, value = line.partition("=")
            if not sep:
                continue
            key, value = key.strip().casefold(), value.strip()
            if key not in {"data", "data-local", "content", "fallback-archive", "config", "resources"} | unsupported:
                continue
            if value.startswith('"'):
                if not value.endswith('"') or len(value) < 2 or '"' in value[1:-1]:
                    raise ValueError(f"Unverified OpenMW quoted value at {owner}:{lineno}")
                value = value[1:-1]
            if not value or key in unsupported:
                raise ValueError(f"Unverified OpenMW {key} at {owner}:{lineno}")
            if key == "config":
                config_directives.append((owner, path_value(value, owner)))
            elif key == "resources":
                resources = path_value(value, owner)
            elif key == "data":
                folders.append(path_value(value, owner))
            elif key == "data-local":
                data_local = path_value(value, owner)
            elif key == "content":
                content.append(bare_filename(value))
            elif key == "fallback-archive":
                archives.append(bare_filename(value))
    if config_directives != [(local_cfg, user_cfg.parent)]:
        raise ValueError("Unsupported OpenMW config chain (expected local -> selected user config only)")
    if resources is None or data_local is None:
        raise ValueError("OpenMW resources or data-local absent")
    folders = [resources / "vfs", *folders, data_local]
    if any(not p.is_dir() for p in folders):
        raise ValueError("Missing OpenMW VFS directory: " + ", ".join(str(p) for p in folders if not p.is_dir()))
    # Highest priority first, consistent with the existing _LoadFiles contract.
    folders = list(dict.fromkeys(reversed(folders)))
    if virtual_data is not None:
        # A caller must explicitly attest which configured data folder is virtualized.
        # The supplied overlay is already in descending priority; never infer it merely
        # from the existence of an MO2 installation or inject it into unrelated folders.
        physical_root, overlay = virtual_data
        physical_root = Path(physical_root).resolve()
        overlay = [Path(path).resolve() for path in overlay]
        if (physical_root not in folders or not overlay or overlay[-1] != physical_root
                or len(set(overlay)) != len(overlay) or any(not p.is_dir() for p in overlay)):
            raise ValueError("Invalid explicit MO2 virtual data overlay")
        at = folders.index(physical_root)
        folders[at:at+1] = overlay

    def required(name: str) -> Path:
        for folder in folders:
            direct = folder / name
            if direct.is_file():
                return direct
            # OpenMW is case-insensitive even when the filesystem isn't.
            matches = [p for p in folder.iterdir() if p.is_file() and p.name.casefold() == name.casefold()]
            if len(matches) > 1:
                raise ValueError(f"Ambiguous OpenMW content at {folder}: {name}")
            if matches:
                return matches[0]
        raise FileNotFoundError(f"OpenMW content not found in VFS: {name}")

    plugins, scripts = [], []
    names = ["builtin.omwscripts", *content]
    if len({name.casefold() for name in names}) != len(names):
        raise ValueError("Duplicate OpenMW content name; runtime semantics unverified")
    for name in names:
        path = required(name)
        suffix = path.suffix.casefold()
        if suffix in {".esm", ".esp", ".omwgame", ".omwaddon"}:
            plugins.append((name, path))
        elif suffix == ".omwscripts":
            scripts.append((name, path))
        else:
            raise ValueError(f"Unsupported OpenMW content format: {name}")
    if not any(name.casefold() == "morrowind.esm" for name, _ in plugins):
        raise ValueError("OpenMW manifest has no Morrowind.esm")
    if len({name.casefold() for name in archives}) != len(archives):
        raise ValueError("Duplicate OpenMW fallback archive name")
    files = _LoadFiles(folders, plugins, [required(name) for name in archives],
                      f"OpenMW explicit configs: {local_cfg} -> {user_cfg}")
    return OpenMWManifest(files, tuple(scripts), tuple(names), (local_cfg, user_cfg))


def _load_files(game_root: Path) -> _LoadFiles:
    root = Path(game_root).resolve()
    ini = root / "Morrowind.ini"
    folders = []
    ordered_names = []
    source = ini.name
    if mo2 := find_mo2_instance(root):
        profile = mo2["profile"]
        settings = _read_ini(profile / "settings.ini").get("general", {})
        if settings.get("localsettings", "").lower() in ("true", "1"):
            ini = profile / ini.name
        folders.append(mo2["overwrite"])
        folders.extend(mo2["mods"] / line[1:].strip()
                       for line in _lines(profile / "modlist.txt") if line.startswith("+"))
        ordered_names = [line.strip() for line in _lines(profile / "loadorder.txt")
                         if line.strip() and not line.lstrip().startswith("#")]
        source = f"MO2 profile {profile.name} / {ini.name}"
    folders.append(root / "Data Files")
    config = _read_ini(ini)
    enabled = _ini_values(config.get("game files", {}), r"gamefile\s*(\d+)")
    plugins = {name.lower(): (name, path) for name in enabled if (path := _find_file(folders, name))}
    order = []
    for name in ordered_names:
        if entry := plugins.pop(name.lower(), None):
            order.append(entry)
    order.extend(sorted(plugins.values(), key=lambda entry: (
        entry[1].suffix.lower() != ".esm", entry[1].stat().st_mtime_ns, entry[0].lower()
    )))
    archive_names = ["Morrowind.bsa", *_ini_values(config.get("archives", {}), r"archive\s*(\d+)")]
    archives = {}
    for name in archive_names:
        if path := _find_file(folders, name):
            archives.pop(name.lower(), None)
            archives[name.lower()] = path
    return _LoadFiles(folders, order, list(archives.values()), source)


@dataclass(frozen=True)
class GroundingSelection:
    """Explicit immutable runtime identity and shared grounding input for all readers."""
    runtime: str
    root: Path
    lore_path: Path
    files: _LoadFiles
    openmw_manifest: OpenMWManifest | None = None

    def resolve(self, game_root: Path) -> tuple[list[tuple[str, Path]], str]:
        if Path(game_root).resolve() != self.root:
            raise ValueError("Grounding selection belongs to a different game directory")
        return list(self.files.plugins), self.files.source


def select_grounding(runtime: str, game_root: Path, index_dir: Path, *,
                     openmw_manifest: OpenMWManifest | None = None) -> GroundingSelection:
    """Build an explicit runtime contract; no launcher variable auto-activates it."""
    root, index_dir = Path(game_root).resolve(), Path(index_dir).resolve()
    if runtime == "mwse":
        if openmw_manifest is not None:
            raise ValueError("MWSE cannot use an OpenMW manifest")
        return GroundingSelection(runtime, root, index_dir / "lore_morrowind.sqlite", _load_files(root))
    if runtime == "openmw" and openmw_manifest is not None:
        return GroundingSelection(runtime, root, index_dir / "lore_morrowind_openmw.sqlite", openmw_manifest.files, openmw_manifest)
    raise ValueError("Unverified Morrowind runtime or missing OpenMW manifest")


def select_launched_grounding(game_root: Path, index_dir: Path, env: Mapping[str, str]) -> GroundingSelection | None:
    """Select only from an explicit launcher runtime and an attested read-only manifest.

    OpenMW and MWSE must not share guessed load orders. The MO2 overlay is accepted
    only when the launcher explicitly identifies its actual selected profile.
    """
    runtime = str(env.get("SENTIENT_MORROWIND_RUNTIME") or "").strip().casefold()
    if not runtime:
        return None  # legacy manual launch has not attested a runtime
    if runtime == "mwse":
        return select_grounding("mwse", game_root, index_dir)
    if runtime != "openmw":
        raise ValueError(f"Unsupported Morrowind runtime: {runtime}")
    exe = Path(str(env.get("SENTIENT_MORROWIND_OPENMW_EXECUTABLE") or "")).expanduser()
    if exe.name.casefold() != "openmw.exe" or not exe.is_file():
        raise ValueError("Explicit OpenMW launcher executable is missing or invalid")
    local_cfg = Path(str(env.get("SENTIENT_MORROWIND_OPENMW_LOCAL_CONFIG") or exe.parent / "openmw.cfg"))
    user_cfg_value = env.get("SENTIENT_MORROWIND_OPENMW_USER_CONFIG")
    if user_cfg_value:
        user_cfg = Path(user_cfg_value)
    else:
        # Windows default local configuration layout only; redirected/alternate paths
        # can be supplied by the launcher and must pass the resolver's config-chain check.
        user_cfg = Path.home() / "Documents" / "My Games" / "OpenMW" / "openmw.cfg"
    user_data = Path(str(env.get("SENTIENT_MORROWIND_OPENMW_USER_DATA") or user_cfg.parent))
    profile_value = env.get("SENTIENT_MORROWIND_OPENMW_MO2_PROFILE")
    virtual = None
    if profile_value:
        mo = find_mo2_instance(Path(game_root).resolve())
        profile = Path(profile_value).resolve()
        if not mo or mo["profile"].resolve() != profile:
            raise ValueError("Explicit MO2 OpenMW profile does not match the actual selected instance")
        overlay = [mo["overwrite"], *(mo["mods"] / line[1:].strip()
                   for line in _lines(profile / "modlist.txt") if line.startswith("+")),
                   Path(game_root) / "Data Files"]
        physical = (Path(game_root) / "Data Files").resolve()
        virtual = (physical, [Path(x).resolve() for x in overlay])
    manifest = resolve_openmw_manifest(local_cfg, user_cfg, user_data=user_data, virtual_data=virtual)
    return select_grounding("openmw", game_root, index_dir, openmw_manifest=manifest)


def resolve_load_order(game_root: Path) -> tuple[list[tuple[str, Path]], str]:
    files = _load_files(game_root)
    return files.plugins, files.source


def _subrecords(data: bytes) -> Iterable[tuple[bytes, bytes]]:
    pos = 0
    while pos + SUBRECORD.size <= len(data):
        kind, size = SUBRECORD.unpack_from(data, pos)
        pos += SUBRECORD.size
        end = pos + size
        if end > len(data):
            raise ValueError(f"truncated TES3 {kind!r} subrecord")
        yield kind, data[pos:end]
        pos = end
    if pos != len(data):
        raise ValueError("truncated TES3 subrecord header")


class Plugin:
    def __init__(self, name: str, path: Path) -> None:
        self.name = name.lower()
        self.path = path
        self.masters: list[str] = []

    def records(self) -> Iterable[tuple[bytes, bytes]]:
        with self.path.open("rb") as fh:
            header = fh.read(RECORD.size)
            if len(header) != RECORD.size or header[:4] != b"TES3":
                raise ValueError("not a TES3 plugin")
            while header:
                kind, size, _, _ = RECORD.unpack(header)
                if kind in (*BASE_TYPES, b"TES3", b"CELL", b"LAND", b"LTEX"):
                    data = fh.read(size)
                    if len(data) != size:
                        raise ValueError(f"truncated TES3 {kind!r} record")
                    if kind == b"TES3":
                        self.masters = [_cstr(value).lower() for sub, value in _subrecords(data) if sub == b"MAST"]
                    else:
                        yield kind, data
                else:
                    fh.seek(size, os.SEEK_CUR)
                header = fh.read(RECORD.size)

    def ref_key(self, ref: int) -> RefKey | None:
        owner = ref >> 24
        if owner > len(self.masters):
            return None
        return (self.masters[owner - 1] if owner else self.name, ref & 0xFFFFFF)


def _decode_vhgt(data: bytes) -> list[list[float]] | None:
    if len(data) < 4 + GRID * GRID:
        return None
    offset = struct.unpack_from("<f", data)[0]
    if not math.isfinite(offset):
        return None
    deltas = memoryview(data)[4:4 + GRID * GRID].cast("b")
    rows = []
    for i in range(0, len(deltas), GRID):
        offset += deltas[i]
        height = offset
        row = [height * 8]
        for delta in deltas[i + 1:i + GRID]:
            height += delta
            row.append(height * 8)
        rows.append(row)
    return rows


class LandPalette:
    """Morrowind's side of the shared colour core: LTEX lookups per plugin and this load order's files."""

    def __init__(self, files: _LoadFiles, ltex: dict[tuple[str, int], str]) -> None:
        self.folders = files.folders
        self.ltex = ltex
        self.by_index: dict[int, list[str]] = {}
        for (_plugin, intv), name in ltex.items():
            self.by_index.setdefault(intv, []).append(name)
        self.archives = []
        for path in reversed(files.archives):
            try:
                self.archives.append(Tes3Bsa(path))
            except (OSError, ValueError, struct.error):
                continue
        self.textures = TextureColors(self._read)

    def _read(self, rel: str) -> bytes | None:
        path = _find_file(self.folders, rel.replace("\\", os.sep))
        if path is not None:
            try:
                return path.read_bytes()
            except OSError:
                return None
        for archive in self.archives:
            if rel in archive.index:
                return archive.read(rel)
        return None

    def texture(self, name: str) -> tuple[int, int, int]:
        return self.textures.color(name)

    def tile_path(self, plugin: str, raw: int) -> str:
        if raw:
            name = self.ltex.get((plugin, raw - 1))
            if not name:
                names = self.by_index.get(raw - 1)
                name = names[-1] if names else ""
            if name:
                return name
        return "_land_default.dds"

    def tile(self, plugin: str, raw: int) -> tuple[int, int, int]:
        return self.texture(self.tile_path(plugin, raw))

    def cell(self, index: "MapIndex", grid: tuple[int, int]) -> Tes3LandColors | None:
        vclr = index.land_color.get(grid)
        vtex = index.land_tex.get(grid)
        if vclr is None and vtex is None:
            return None
        plugin, raw = vtex if vtex is not None else ("", None)
        return Tes3LandColors.from_land(raw, vclr, lambda value: self.tile(plugin, value))


def model_path(raw: str) -> str:
    path = raw.strip().replace("/", "\\").lstrip("\\").lower()
    if not path or ":" in path or ".." in path.split("\\"):
        return ""
    return path if path.startswith("meshes\\") else "meshes\\" + path


@dataclass
class Reference:
    key: RefKey | None
    target: CellKey
    base: str = ""
    scale: float = 1.0
    transform: tuple[float, ...] | None = None
    destination: tuple[float, ...] | None = None
    destination_cell: str = ""
    deleted: bool = False


@dataclass
class Cell:
    name: str = ""
    region: str = ""
    flags: int = 0
    water: float | None = None
    refs: dict[RefKey, Reference] = field(default_factory=dict)


class MapIndex:
    def __init__(self) -> None:
        self.bases: dict[str, tuple[str, str]] = {}
        self.cells: dict[CellKey, Cell] = {}
        self.land: dict[tuple[int, int], bytes] = {}
        self.land_color: dict[tuple[int, int], bytes] = {}
        self.land_tex: dict[tuple[int, int], tuple[str, bytes]] = {}
        self.ltex: dict[tuple[str, int], str] = {}
        self.ref_cells: dict[RefKey, CellKey] = {}
        self.markers: list[dict[str, Any]] = []
        self.source = ""
        self.signature = ""
        self.build_seconds = 0.0
        self.plugins: list[str] = []
        self.unreadable: list[str] = []

    def scan(self, plugin: Plugin) -> None:
        for kind, data in plugin.records():
            if kind == b"CELL":
                self._cell(plugin, data)
            else:
                fields = dict(_subrecords(data))
                if kind == b"LAND":
                    coord = fields.get(b"INTV", b"")
                    if len(coord) == PAIR.size:
                        grid = PAIR.unpack(coord)
                        if b"DELE" in fields:
                            self.land.pop(grid, None)
                            self.land_color.pop(grid, None)
                            self.land_tex.pop(grid, None)
                        elif b"VHGT" in fields:
                            self.land[grid] = fields[b"VHGT"]
                            vclr, vtex = fields.get(b"VCLR", b""), fields.get(b"VTEX", b"")
                            if len(vclr) >= GRID * GRID * 3:
                                self.land_color[grid] = vclr
                            else:
                                self.land_color.pop(grid, None)
                            if len(vtex) >= 512:
                                self.land_tex[grid] = (plugin.name, vtex)
                            else:
                                self.land_tex.pop(grid, None)
                elif kind == b"LTEX":
                    intv, data = fields.get(b"INTV", b""), _cstr(fields.get(b"DATA", b""))
                    if len(intv) >= 4 and data and b"DELE" not in fields:
                        self.ltex[(plugin.name, struct.unpack_from("<I", intv)[0])] = data
                elif base := _cstr(fields.get(b"NAME", b"")).lower():
                    if b"DELE" in fields:
                        self.bases.pop(base, None)
                    else:
                        self.bases[base] = (kind.decode("ascii"), model_path(_cstr(fields.get(b"MODL", b""))))

    def _cell(self, plugin: Plugin, data: bytes) -> None:
        subs = list(_subrecords(data))
        first_ref = next((i for i, (tag, _) in enumerate(subs) if tag in (b"MVRF", b"FRMR")), len(subs))
        info = dict(subs[:first_ref])
        header = info.get(b"DATA", b"")
        if len(header) != 12:
            return
        flags, gx, gy = struct.unpack("<Iii", header)
        name = _cstr(info.get(b"NAME", b""))
        key = name.lower() if flags & 1 else (gx, gy)
        cell = self.cells.get(key)
        if b"DELE" in info:
            if cell:
                for ref_key in cell.refs:
                    self.ref_cells.pop(ref_key, None)
                del self.cells[key]
            return
        if cell is None:
            cell = self.cells[key] = Cell()
        cell.name = name
        cell.flags = flags
        if b"RGNN" in info:
            cell.region = _cstr(info[b"RGNN"])
        if len(info.get(b"WHGT", b"")) == 4:
            water = struct.unpack("<f", info[b"WHGT"])[0]
            cell.water = water if math.isfinite(water) else None
        if not flags & 1:
            cell.water = 0
        ref = None
        move = None
        for tag, value in subs[first_ref:]:
            if tag in (b"MVRF", b"FRMR"):
                if ref is not None:
                    self._place_ref(ref)
                    ref = None
                if tag == b"MVRF":
                    move = key
                elif len(value) == U32.size:
                    ref = Reference(plugin.ref_key(U32.unpack(value)[0]), move if move is not None else key)
                    move = None
            elif tag == b"CNDT" and move is not None and len(value) == PAIR.size:
                move = PAIR.unpack(value)
            elif ref is not None:
                if tag == b"NAME":
                    ref.base = _cstr(value).lower()
                elif tag == b"XSCL" and len(value) == 4:
                    scale = struct.unpack("<f", value)[0]
                    if math.isfinite(scale) and scale > 0:
                        ref.scale = scale
                elif tag in (b"DATA", b"DODT") and len(value) == F6.size:
                    transform = F6.unpack(value)
                    if all(math.isfinite(n) for n in transform):
                        if tag == b"DATA":
                            ref.transform = transform
                        else:
                            ref.destination = transform
                elif tag == b"DNAM":
                    ref.destination_cell = _cstr(value)
                elif tag == b"DELE":
                    ref.deleted = True
        if ref is not None:
            self._place_ref(ref)

    def _place_ref(self, ref: Reference) -> None:
        if ref.key is None:
            return
        old_cell = self.ref_cells.pop(ref.key, None)
        if old_cell is not None:
            self.cells[old_cell].refs.pop(ref.key, None)
        if not ref.deleted and ref.transform is not None:
            cell = self.cells.get(ref.target)
            if cell is None:
                cell = self.cells[ref.target] = Cell(water=0 if isinstance(ref.target, tuple) else None)
            cell.refs[ref.key] = ref
            self.ref_cells[ref.key] = ref.target

    def build_markers(self) -> None:
        named = {grid: cell.name for grid, cell in self.cells.items() if isinstance(grid, tuple) and cell.name}
        remaining = set(named)
        markers = []
        for origin in sorted(named):
            if origin not in remaining:
                continue
            name = named[origin]
            group = [origin]
            remaining.remove(origin)
            for gx, gy in group:
                for dx in (-1, 0, 1):
                    for dy in (-1, 0, 1):
                        neighbor = (gx + dx, gy + dy)
                        if neighbor in remaining and named[neighbor].lower() == name.lower():
                            group.append(neighbor)
                            remaining.remove(neighbor)
            doors = []
            statics: dict[str, int] = {}
            for grid in group:
                for ref in self.cells[grid].refs.values():
                    kind = self.bases.get(ref.base, ("", ""))[0]
                    if kind == "DOOR" and ref.transform is not None:
                        doors.append(ref.transform[:2])
                    if kind == "STAT":
                        statics[ref.base] = statics.get(ref.base, 0) + 1
            points = doors or [((gx + .5) * CELL, (gy + .5) * CELL) for gx, gy in group]
            x, y = (round(sum(axis) / len(points)) for axis in zip(*points))
            kind = _marker_kind(name, statics, len(group), len(doors))
            ident = zlib.crc32(f"{name.lower()}:{origin[0]},{origin[1]}".encode("utf-8"))
            display_name = "Ald'ruhn" if name.lower() == "ald-ruhn" else name
            markers.append({"id": f"{ident:08X}", "name": display_name, "type": kind, "x": x, "y": y,
                            "visible": kind == "city"})
        self.markers = markers


_MARKER_NAMES = (
    (r"\btomb\b", "tomb"), (r"\bmine\b", "mine"), (r"\b(?:cave|grotto)\b", "cave"),
    (r"\bshrine\b", "shrine"), (r"\b(?:stronghold|fort)\b", "fort"),
    (r"\bplantation\b", "landmark"), (r"\bcamp\b", "camp"), (r"\btower\b", "landmark"),
    (r"\blighthouse\b", "landmark"), (r"wreck", "wreck"), (r"\bruins?\b", "ruin"),
)
_MARKER_PREFIXES = (("ex_dae_", "shrine"), ("ex_dwrv_", "ruin"), ("ex_stronghold", "fort"),
                    ("ex_imp_", "fort"), ("ex_ashl_", "camp"))


def _marker_kind(name: str, statics: dict[str, int], cells: int, doors: int) -> str:
    """Classify a named exterior group; `statics` counts its STAT refs by base id."""
    for pattern, kind in _MARKER_NAMES:
        if re.search(pattern, name, re.I):
            return kind
    settlement = cells >= 4 or doors >= 15
    architecture = sum(n for base, n in statics.items() if base.startswith("ex_"))
    uses = [(sum(n for base, n in statics.items() if base.startswith(prefix)), kind)
            for prefix, kind in _MARKER_PREFIXES]
    used, kind = max(uses, key=lambda item: item[0])
    # A settlement keeps its size class unless one site style is most of its buildings (Pelagiad's
    # fort walls or Gnisis's single Imperial piece must not turn the town into a fort).
    if used and (not settlement or used * 2 >= architecture):
        return kind
    if settlement:
        return "city"
    if cells >= 2 or doors >= 5:
        return "town"
    return "mark"


def _signature(order: list[tuple[str, Path]]) -> str:
    digest = hashlib.sha256()
    for name, path in order:
        stat = path.stat()
        digest.update(f"{name.lower()}|{path}|{stat.st_size}|{stat.st_mtime_ns};".encode())
    return digest.hexdigest()[:16]


SHAPE_RES = 112
SHAPE_MIN_CELL = 8.0
SHAPE_MAX_TRIS = 120000
SHAPE_CACHE_VERSION = 5  # Keep the material and UV set referenced by each shape.
NIF_NODES = {"NiNode", "NiBillboardNode", "NiSwitchNode", "NiLODNode", "NiSortAdjustNode",
             "NiBSAnimationNode", "AvoidNode"}
NIF_SHAPES = {"NiTriShape", "NiTriStrips"}
NIF_SKIP_NAME = re.compile(r"editormarker|collision|shadow|(?:^|[\\/])marker_", re.I)
_NIF_CANDIDATE = re.compile(rb"[\x03-\x40]\x00\x00\x00(?:Ni[A-Z]|RootCollisionNode|AvoidNode)")
_NIF_TYPE = re.compile(rb"Ni[A-Za-z0-9_]+|RootCollisionNode|AvoidNode")
_BOUND_SIZE = {0: 16, 1: 60, 2: 32, 3: 48, 5: 28, 0xFFFFFFFF: 0}


class _Nif:
    """NetImmerse 4.0.0.2 with inline, length-prefixed block type names."""

    def __init__(self, data: bytes) -> None:
        self.d = data
        self.blocks: list[tuple[str, int, int]] = []
        self._shape_textures: dict[int, int] = {}
        header_end = data.find(b"\n", 0, 128)
        if header_end < 0 or header_end + 9 > len(data):
            return
        if not data.startswith(b"NetImmerse File Format"):
            return
        version, count = struct.unpack_from("<II", data, header_end + 1)
        if version != 0x04000002 or not count:
            return
        starts = []
        prev_end = -1
        for match in _NIF_CANDIDATE.finditer(data, header_end + 9):
            start = match.start()
            body = start + 4 + data[start]
            if start == prev_end:
                continue   # an object's own name can be identical to a block type
            name = data[start + 4:body]
            if _NIF_TYPE.fullmatch(name):
                starts.append((start, body, name.decode("ascii")))
                prev_end = body
        if len(starts) == count and starts[0][0] == header_end + 9:
            ends = [start for start, _, _ in starts[1:]] + [len(data)]
            self.blocks = [(name, body, end) for (_, body, name), end in zip(starts, ends)]

    def _av(self, p: int, end: int, properties: list[int]) -> tuple[str, int, tuple[float, ...], int] | None:
        size = U32.unpack_from(self.d, p)[0]
        q = p + 4 + size
        if q + 78 > end:
            return None
        name = _cstr(self.d[p + 4:q])
        flags, *transform = struct.unpack_from("<H13f", self.d, q + 8)
        if not all(math.isfinite(n) for n in transform):
            return None
        nprops = U32.unpack_from(self.d, q + 74)[0]
        props_start = q + 78
        q += 78 + 4 * nprops
        if q + 4 > end:
            return None
        properties.extend(struct.unpack_from(f"<{nprops}i", self.d, props_start))
        has_bound = U32.unpack_from(self.d, q)[0]
        q += 4
        if has_bound:
            if q + 4 > end:
                return None
            size = _BOUND_SIZE.get(U32.unpack_from(self.d, q)[0])
            if size is None:
                return None
            q += 4 + size
        return (name, flags, tuple(transform), q) if q <= end else None

    def block_types(self) -> list[str]:
        return [b[0] for b in self.blocks]

    def texture_block_of(self, i: int) -> int | None:
        return self._shape_textures.get(i)

    def _texture_property(self, i: int) -> tuple[int, int] | None:
        if not 0 <= i < len(self.blocks):
            return None
        typ, p, end = self.blocks[i]
        if typ != "NiTexturingProperty" or p + 4 > end:
            return None
        payload = p + 12 + U32.unpack_from(self.d, p)[0]  # Name, extra-data reference, controller.
        q = payload + 10  # Flags, apply mode, texture count.
        if q + 4 > end:
            return None
        if not U32.unpack_from(self.d, q)[0]:
            return (-1, 0)
        if q + 20 > end:
            return None
        source, clamp, filter_mode, uv_set = struct.unpack_from("<iIII", self.d, q + 4)
        if source == -1:
            return (-1, 0)
        if (0 <= source < len(self.blocks) and self.blocks[source][0] == "NiSourceTexture"
                and clamp <= 3 and filter_mode <= 7 and uv_set <= 63):
            return (source, uv_set)
        return None

    def texture_of(self, i: int):
        """The texture a block names (the map colours each part by it)."""
        typ, p, end = self.blocks[i]
        if typ == "NiSourceTexture" and p + 4 <= end:
            payload = p + 12 + U32.unpack_from(self.d, p)[0]
            if payload + 5 <= end and self.d[payload] == 1:
                length = U32.unpack_from(self.d, payload + 1)[0]
                start = payload + 5
                if 0 < length <= end - start:
                    return _cstr(self.d[start:start + length])
        return nif_block_texture(self.d, typ, p, end, [])

    def _geometry(self, i: int, uv_set: int = 0) -> tuple[tuple[float, ...], tuple[int, ...], tuple[float, ...] | None] | None:
        if not 0 <= i < len(self.blocks):
            return None
        kind, start, end = self.blocks[i]
        if kind not in ("NiTriShapeData", "NiTriStripsData") or start + 6 > end:
            return None
        data = memoryview(self.d)[start:end]
        nv, has_vertices = struct.unpack_from("<HI", data)
        if not nv or not has_vertices:
            return None
        vertices = struct.unpack_from(f"<{nv * 3}f", data, 6)
        if not all(math.isfinite(n) for n in vertices):
            return None
        p = 6 + 12 * nv
        if U32.unpack_from(data, p)[0]:
            p += 12 * nv
        p += 20   # normals flag, center and radius
        if U32.unpack_from(data, p)[0]:
            p += 16 * nv
        p += 4
        uv_sets, has_uv = struct.unpack_from("<HI", data, p)
        p += 6
        uv = None
        if has_uv:
            uv_start = p + 8 * nv * uv_set
            if uv_set < (uv_sets & 63) and uv_start + 8 * nv <= len(data):
                uv = struct.unpack_from(f"<{nv * 2}f", data, uv_start)
            p += 8 * nv * (uv_sets & 63)
        ntri = struct.unpack_from("<H", data, p)[0]
        p += 2
        if not ntri:
            return None
        if kind == "NiTriShapeData":
            npts = U32.unpack_from(data, p)[0]
            if npts != ntri * 3:
                return None
            return vertices, struct.unpack_from(f"<{npts}H", data, p + 4), uv
        strips = struct.unpack_from("<H", data, p)[0]
        lengths = struct.unpack_from(f"<{strips}H", data, p + 2)
        p += 2 + 2 * strips
        triangles = []
        for length in lengths:
            indices = struct.unpack_from(f"<{length}H", data, p)
            for k in range(2, length):
                a, b, c = indices[k - 2:k + 1]
                triangles.extend((a, b, c) if k % 2 == 0 else (b, a, c))
            p += 2 * length
        return vertices, tuple(triangles), uv

    def triangles(self, spans=None) -> list[tuple[float, ...]]:
        """Every visible triangle as (x1, y1, z1, x2, y2, z2, x3, y3, z3) in model space."""
        out: list[tuple[float, ...]] = []
        self._corner_uv = []
        if not self.blocks:
            return out
        ident = ((1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0), (0.0, 0.0, 0.0), 1.0)
        self._shape_textures.clear()
        stack = [(0, ident, True, None)]
        seen: set[int] = set()
        while stack:
            i, (R, T, S), root, inherited = stack.pop()
            if i in seen or not 0 <= i < len(self.blocks):
                continue
            seen.add(i)
            typ, p, end = self.blocks[i]
            if typ not in NIF_NODES and typ not in NIF_SHAPES:
                continue
            properties: list[int] = []
            av = self._av(p, end, properties)
            if not av:
                continue
            name, flags, t, q = av
            if flags & 1 or NIF_SKIP_NAME.search(name):   # hidden, or editor/collision helpers
                continue
            texture = next((ref for prop in properties if (ref := self._texture_property(prop)) is not None), inherited)
            if root:   # the root's own placement is replaced by the reference's
                R2, T2, S2 = R, T, S
            else:
                lr, lt, ls = t[3:12], t[0:3], t[12]
                R2 = tuple(sum(lr[3 * a + m] * R[3 * m + b] for m in range(3)) for a in range(3) for b in range(3))
                T2 = tuple(S * (lt[0] * R[b] + lt[1] * R[3 + b] + lt[2] * R[6 + b]) + T[b] for b in range(3))
                S2 = S * ls
            if typ in NIF_NODES:
                (nc,) = struct.unpack_from("<I", self.d, q)
                if q + 4 + 4 * nc > end:
                    continue
                for c in struct.unpack_from("<%di" % nc, self.d, q + 4):
                    if c >= 0:
                        stack.append((c, (R2, T2, S2), False, texture))
                continue
            (data_ref,) = struct.unpack_from("<i", self.d, q)
            source, uv_set = texture if texture is not None else (None, 0)
            geo = self._geometry(data_ref, uv_set)
            if not geo:
                continue
            if source is not None:
                self._shape_textures[i] = source
            verts, tris = geo[0], geo[1]
            uv = geo[2] if len(geo) > 2 else None
            r = R2
            pts = []
            for k in range(0, len(verts), 3):
                x, y, z = verts[k], verts[k + 1], verts[k + 2]
                pts.append((S2 * (x * r[0] + y * r[3] + z * r[6]) + T2[0],
                            S2 * (x * r[1] + y * r[4] + z * r[7]) + T2[1],
                            S2 * (x * r[2] + y * r[5] + z * r[8]) + T2[2]))
            n = len(pts)
            first = len(out)
            for k in range(0, len(tris) - 2, 3):
                a, b, c = tris[k], tris[k + 1], tris[k + 2]
                if a < n and b < n and c < n and a != b and b != c and a != c:
                    out.append(pts[a] + pts[b] + pts[c])
                    if uv and 2 * c + 1 < len(uv):
                        self._corner_uv.append((uv[2 * a], uv[2 * a + 1], uv[2 * b], uv[2 * b + 1], uv[2 * c], uv[2 * c + 1]))
                    else:
                        self._corner_uv.append(None)
            if spans is not None and len(out) > first:
                spans.append((i, first, len(out)))  # which shape block made these triangles
            if len(out) > SHAPE_MAX_TRIS:
                break
        return out

def _outline(tris: list[tuple[float, ...]]) -> Optional[dict[str, Any]]:
    """Two top-down layers on one grid: 'f' = flat surfaces (floors, roofs, roads), 'w' = steep ones (walls).
    Each set cell also keeps the height range it covers (4 bits low, 4 bits high, over the mesh's height), so an
    interior can be cut like a floor plan: the walls at waist height and the floor under the player's feet."""
    if not tris:
        return None
    xs = [t[k] for t in tris for k in (0, 3, 6)]
    ys = [t[k] for t in tris for k in (1, 4, 7)]
    zs_ = [t[k] for t in tris for k in (2, 5, 8)]
    x0, y0, x1, y1 = min(xs), min(ys), max(xs), max(ys)
    z0, z1 = min(zs_), max(zs_)
    zq = max(1.0, (z1 - z0) / 15.0)
    cs = max(SHAPE_MIN_CELL, max(x1 - x0, y1 - y0) / SHAPE_RES)
    gw, gh = int((x1 - x0) / cs) + 1, int((y1 - y0) / cs) + 1
    if gw * gh > (SHAPE_RES + 2) ** 2:
        return None
    n = gw * gh
    layers = {"f": ([16] * n, [-1] * n), "w": ([16] * n, [-1] * n)}

    def mark(layer: str, x: float, y: float, z: float) -> None:
        c, r = int((x - x0) / cs), int((y - y0) / cs)
        if 0 <= c < gw and 0 <= r < gh:
            k = r * gw + c
            q = min(15, max(0, int((z - z0) / zq + 0.5)))
            lo, hi = layers[layer]
            if q < lo[k]:
                lo[k] = q
            if q > hi[k]:
                hi[k] = q

    def line(layer: str, ax: float, ay: float, az: float, bx: float, by: float, bz: float) -> None:
        steps = int(max(abs(bx - ax), abs(by - ay)) / (cs * 0.5)) + 1
        for s in range(steps + 1):
            f = s / steps
            mark(layer, ax + (bx - ax) * f, ay + (by - ay) * f, az + (bz - az) * f)

    for ax, ay, az, bx, by, bz, cx, cy, cz in tris:
        ux, uy, uz, vx, vy, vz = bx - ax, by - ay, bz - az, cx - ax, cy - ay, cz - az
        nx, ny, nz = uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx
        ln = math.sqrt(nx * nx + ny * ny + nz * nz)
        if ln <= 1e-9:
            continue
        if abs(nz) / ln < 0.5:                        # steeper than 60 degrees: a wall seen from above is its edges
            line("w", ax, ay, az, bx, by, bz)
            line("w", bx, by, bz, cx, cy, cz)
            line("w", cx, cy, cz, ax, ay, az)
            continue
        c0, c1 = max(0, int((min(ax, bx, cx) - x0) / cs)), min(gw - 1, int((max(ax, bx, cx) - x0) / cs))
        r0, r1 = max(0, int((min(ay, by, cy) - y0) / cs)), min(gh - 1, int((max(ay, by, cy) - y0) / cs))
        den = (by - cy) * (ax - cx) + (cx - bx) * (ay - cy)
        if abs(den) < 1e-9:
            continue
        for r in range(r0, r1 + 1):
            py = y0 + (r + 0.5) * cs
            for c in range(c0, c1 + 1):
                px = x0 + (c + 0.5) * cs
                l1 = ((by - cy) * (px - cx) + (cx - bx) * (py - cy)) / den
                l2 = ((cy - ay) * (px - cx) + (ax - cx) * (py - cy)) / den
                if l1 >= -0.02 and l2 >= -0.02 and l1 + l2 <= 1.02:
                    mark("f", px, py, l1 * az + l2 * bz + (1 - l1 - l2) * cz)
        mark("f", ax, ay, az)
        mark("f", bx, by, bz)
        mark("f", cx, cy, cz)
    out: dict[str, Any] = {"b": [round(x0, 1), round(y0, 1), round(cs, 3), gw, gh, round(z0, 1), round(zq, 3)]}
    for name, (lo, hi) in layers.items():
        bits = bytearray((n + 7) // 8)
        zb = bytearray()
        for k in range(n):
            if hi[k] >= 0:
                bits[k >> 3] |= 1 << (k & 7)
                zb.append((lo[k] << 4) | hi[k])
        out[name] = base64.b64encode(bytes(bits)).decode("ascii")
        out[name + "z"] = base64.b64encode(bytes(zb)).decode("ascii")
    if not out["fz"] and not out["wz"]:
        return None
    return out


def _floor_layers(tris: list[tuple[float, ...]], bounds: list[float]) -> list[list[Any]]:
    """Retain separate floor elevations where horizontal geometry overlaps in plan."""
    if not tris:
        return []
    z_vals = [t[k] for t in tris for k in (2, 5, 8)]
    z_min, z_max = min(z_vals), max(z_vals)
    span_z = z_max - z_min
    x0, y0, step, width, height, _, _ = bounds
    groups: dict[int, list[Any]] = {}
    for triangle in tris:
        ax, ay, az, bx, by, bz, cx, cy, cz = triangle
        if max(az, bz, cz) - min(az, bz, cz) > 16:
            continue
        # TES3 room meshes face inward: walkable faces point up and ceilings point down.
        area = ((bx - ax) * (cy - ay) - (by - ay) * (cx - ax)) / 2
        if area < 8:
            continue
        z = (az + bz + cz) / 3
        group = groups.setdefault(round(z / 32), [0.0, 0.0, []])
        group[0] += area
        group[1] += z * area
        group[2].append(triangle)

    if span_z >= 160 and groups:
        lower = [g[0] for g in groups.values() if (g[1] / g[0]) <= z_min + span_z * 0.45 and g[0] >= 2000]
        if lower:
            max_lower = max(lower)
            cutoff = z_min + span_z * 0.68
            groups = {
                k: g for k, g in groups.items()
                if (g[1] / g[0]) <= cutoff or (span_z >= 260 and g[0] >= max_lower * 0.55)
            }

    layers = []
    for area, sum_z, group in sorted(groups.values(), key=lambda floor: floor[0], reverse=True)[:8]:
        mask = bytearray((width * height + 7) // 8)
        for ax, ay, _, bx, by, _, cx, cy, _ in group:
            den = (by - cy) * (ax - cx) + (cx - bx) * (ay - cy)
            col0 = max(0, int((min(ax, bx, cx) - x0) / step))
            col1 = min(width - 1, int((max(ax, bx, cx) - x0) / step))
            row0 = max(0, int((min(ay, by, cy) - y0) / step))
            row1 = min(height - 1, int((max(ay, by, cy) - y0) / step))
            for row in range(row0, row1 + 1):
                dy = y0 + (row + .5) * step - cy
                for col in range(col0, col1 + 1):
                    dx = x0 + (col + .5) * step - cx
                    a = ((by - cy) * dx + (cx - bx) * dy) / den
                    b = ((cy - ay) * dx + (ax - cx) * dy) / den
                    if a >= -.02 and b >= -.02 and a + b <= 1.02:
                        cell = row * width + col
                        mask[cell >> 3] |= 1 << (cell & 7)
        if any(mask):
            layers.append([round(sum_z / area, 1), base64.b64encode(mask).decode("ascii")])
    return sorted(layers, key=lambda floor: floor[0])


class MeshLibrary:
    def __init__(self, files: _LoadFiles) -> None:
        self.folders = files.folders
        self.archives = []
        for path in reversed(files.archives):
            try:
                self.archives.append(Tes3Bsa(path))
            except (OSError, ValueError, struct.error):
                continue

    def locate(self, model: str) -> tuple[str, Any]:
        path = _find_file(self.folders, model.replace("\\", os.sep))
        if path is not None:
            return "loose", path
        for archive in self.archives:
            if model in archive.index:
                return "bsa", archive
        return "", None

    @staticmethod
    def stamp(where: str, source: Any) -> str:
        path = source if where == "loose" else source.path
        stat = path.stat()
        return f"{where}|{path}|{stat.st_size}|{stat.st_mtime_ns}"

    @staticmethod
    def read(where: str, source: Any, model: str) -> bytes | None:
        if where == "loose":
            return source.read_bytes()
        return source.read(model)

    @staticmethod
    def outline(data: bytes | None) -> dict[str, Any] | None:
        if not data:
            return None
        tris = _Nif(data).triangles()
        shape = _outline(tris)
        if shape is not None:
            shape["floors"] = _floor_layers(tris, shape["b"])
        return shape


def _atomic_write(path: Path, data: bytes) -> None:
    temp = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=path.parent, prefix=path.name + ".", suffix=".tmp", delete=False) as fh:
            temp = Path(fh.name)
            fh.write(data)
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def _json(data: Any) -> bytes:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _xy(pose: dict[str, Any]) -> tuple[float, float] | None:
    try:
        x, y = float(pose["x"]), float(pose["y"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    return (x, y) if math.isfinite(x) and math.isfinite(y) else None


def _finite_number(value: Any, fallback: float) -> float:
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return fallback
    return value if math.isfinite(value) else fallback


class LiveMap:
    def __init__(self, game_root: str | Path, cache_dir: str | Path | None = None, *,
                 grounding: GroundingSelection | None = None) -> None:
        self.root = Path(game_root)
        if grounding is not None:
            grounding.resolve(self.root)
        self.grounding = grounding
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self._index: MapIndex | None = None
        self._files: _LoadFiles | None = None
        self._lock = threading.RLock()
        self._terrain_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self.error = ""
        self.state = "idle"
        self._terrain_cache: bytes | None = None
        self._ground_cache: dict[tuple[int, int], bytes] = {}
        self._ground_lock = threading.Lock()
        self._local_cache: dict[tuple, dict[str, Any]] = {}
        self._last_exterior: dict[str, dict[str, Any]] = {}
        self._seen: dict[str, dict[str, list[str]]] = {}
        self._seen_path: Path | None = None
        self._shape_lock = threading.Lock()
        self._model_ids: dict[str, int] = {}
        self._id_models: list[str] = []
        self._shapes: dict[str, dict[str, Any] | None] = {}
        self._shape_todo: deque[str] = deque()
        self._shape_queued: set[str] = set()
        self._shape_thread: threading.Thread | None = None
        self._shape_disk: dict[str, Any] = {}
        self._meshes: MeshLibrary | None = None
        self._palette: LandPalette | None = None
        self._palette_lock = threading.Lock()

    def _land_palette(self) -> LandPalette | None:
        index, files = self._index, self._files
        if index is None or files is None:
            return None
        with self._palette_lock:
            if self._palette is None or self._palette.ltex is not index.ltex:
                self._palette = LandPalette(files, index.ltex)
            return self._palette

    def start(self) -> None:
        with self._lock:
            if self._thread is not None:
                return
            self.state = "building"
            self._thread = threading.Thread(target=self._build, name="live-map-index", daemon=True)
            self._thread.start()

    def _build(self) -> None:
        started = time.monotonic()
        try:
            files = self.grounding.files if self.grounding is not None else _load_files(self.root)
            index = MapIndex()
            index.source = files.source
            for name, path in files.plugins:
                try:
                    index.scan(Plugin(name, path))
                    index.plugins.append(name)
                except (OSError, ValueError, struct.error):
                    index.unreadable.append(name)
            if not index.plugins:
                raise ValueError("No enabled TES3 plugins could be read")
            index.build_markers()
            index.signature = _signature(files.plugins)
            index.build_seconds = round(time.monotonic() - started, 2)
            with self._lock:
                self._files = files
                self._index = index
                self.state = "ready"
        except Exception as exc:
            self.error = f"{type(exc).__name__}: {exc}"
            self.state = "error"

    def ready(self) -> bool:
        return self._index is not None

    def status(self) -> dict[str, Any]:
        index = self._index
        return {"state": self.state, "error": self.error, "plugins": len(index.plugins) if index else 0,
                "load_order_source": index.source if index else "",
                "build_seconds": index.build_seconds if index else 0,
                "unreadable_plugins": index.unreadable if index else []}

    def markers(self, wid: int | str = WORLD_ID, who: str = "") -> list[dict[str, Any]]:
        index = self._index
        if index is None or wid not in (1, WORLD_ID):
            return []
        with self._lock:
            seen = set(self._seen.get(who, {}).get(WORLD_ID, []))
        return [dict(marker, seen=marker["id"] in seen) for marker in index.markers]

    def nearby_named_places(self, cell: str, limit: int = 3) -> tuple[str, ...]:
        """Resolve a known building to its real exits, then use existing map markers."""
        index = self._index
        if not index or not cell:
            return ()
        estate = cell.split(",", 1)[0].strip().casefold()
        starts = [k for k in (cell.casefold(), estate) if k in index.cells]
        if not starts:
            starts = [k for k,c in index.cells.items() if isinstance(k,tuple) and c.name.casefold() == cell.casefold()][:4]
        frontier, seen_keys, exits = list(dict.fromkeys(starts)), set(), []
        for _ in range(8):
            nxt = []
            for key in frontier[:16]:
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                here = index.cells.get(key)
                if not here:
                    continue
                if isinstance(key, tuple):
                    exits.append(((key[0]+0.5)*CELL, (key[1]+0.5)*CELL))
                    continue
                for ref in here.refs.values():
                    if ref.destination is None:
                        continue
                    dest = ref.destination_cell.casefold()
                    if dest:
                        if dest.split(",",1)[0].strip().casefold() == estate and dest not in seen_keys:
                            nxt.append(dest)
                    else:
                        exits.append(ref.destination[:2])
            frontier = list(dict.fromkeys(nxt))
            if not frontier:
                break
        if not exits:
            # Some plugins make an entrance one way. A placed exterior door is still an actual map anchor.
            for key, ext in index.cells.items():
                if not isinstance(key,tuple):
                    continue
                for ref in ext.refs.values():
                    if ref.transform and ref.destination and ref.destination_cell.casefold() in seen_keys:
                        exits.append(ref.transform[:2])
        if not exits:
            return ()
        ranked = []
        for marker in index.markers:
            name = str(marker.get("name") or "")
            if not name or name.casefold() == estate:
                continue
            distance = min(math.hypot(marker["x"]-x,marker["y"]-y) for x,y in exits)
            if distance <= CELL*4:
                ranked.append((distance,name))
        return tuple(dict.fromkeys(name for _,name in sorted(ranked)))[:limit]

    def load_seen(self, path: Path) -> None:
        with self._lock:
            if self._seen_path == path:
                return
            self._seen_path = path
            self._seen = {
                key: {WORLD_ID: [ident for ident in worlds[WORLD_ID] if isinstance(ident, str)]}
                for key, worlds in _read_json(path).items()
                if isinstance(worlds, dict) and isinstance(worlds.get(WORLD_ID), list)
            }

    def note_pose(self, pose: dict[str, Any], who: str, path: Path) -> None:
        index = self._index
        if index is None or not isinstance(pose, dict) or pose.get("interior") or (pos := _xy(pose)) is None:
            return
        x, y = pos
        with self._lock:
            self._last_exterior[who] = dict(pose)
            self.load_seen(path)
            known = self._seen.setdefault(who, {}).setdefault(WORLD_ID, [])
            have = set(known)
            added = [marker["id"] for marker in index.markers if marker["id"] not in have
                     and math.hypot(marker["x"] - x, marker["y"] - y) <= SEEN_REACH]
            if added:
                known.extend(added)
                try:
                    _atomic_write(path, _json(self._seen))
                except OSError:
                    del known[-len(added):]  # a later pose can retry a failed write

    def place_name(self, pose: dict[str, Any]) -> str | None:
        index = self._index
        if index is None or not pose or pose.get("interior"):
            return None
        if (pos := _xy(pose)) is None:
            return None
        x, y = pos
        grid = (math.floor(x / CELL), math.floor(y / CELL))
        cell = index.cells.get(grid)
        name = pose.get("cell_name") or (cell.name if cell else "")
        if name:
            return str(name)
        region = (cell.region if cell else "") or str(pose.get("world_name") or WORLD_NAME)
        nearest = min(index.markers, key=lambda m: math.hypot(m["x"] - x, m["y"] - y), default=None)
        if nearest:
            distance = math.hypot(nearest["x"] - x, nearest["y"] - y)
            if distance <= 6000:
                return nearest["name"]
            if distance <= 20000:
                return f"{region}, near {nearest['name']}"
        return region

    def _bounds(self) -> list[int]:
        index = self._index
        assert index is not None
        coords = set(index.land)
        coords.update(key for key in index.cells if isinstance(key, tuple))
        if not coords:
            return [-8, -8, 8, 8]
        xs, ys = zip(*coords)
        return [min(xs), min(ys), max(xs), max(ys)]

    def world_view(self, pose: dict[str, Any], who: str = "") -> dict[str, Any] | None:
        index = self._index
        if index is None:
            return None
        with self._lock:
            if pose and not pose.get("interior") and _xy(pose) is not None:
                self._last_exterior[who] = dict(pose)
            exterior = self._last_exterior.get(who, {})
        pin = None
        if (pos := _xy(exterior)) is not None:
            x, y = pos
            pin = {"x": x, "y": y, "heading": _finite_number(exterior.get("heading"), 0),
                   "stale": not pose or bool(pose.get("interior"))}
        return {"world": WORLD_ID, "name": WORLD_NAME, "edid": WORLD_NAME.lower(),
                "in_world": WORLD_ID, "in_name": exterior.get("world_name") or WORLD_NAME,
                "bounds": self._bounds(), "cell": CELL, "markers": self.markers(WORLD_ID, who), "pin": pin,
                "terrain": f"/api/map/terrain?w={WORLD_ID}&v={index.signature}&c={TERRAIN_COLOR_VERSION}"}

    def terrain(self, wid_hex: str) -> bytes | None:
        index = self._index
        if index is None or wid_hex != WORLD_ID:
            return None
        with self._terrain_lock:
            if self._terrain_cache is None:
                cache = self.cache_dir / f"terrain_rgb{TERRAIN_COLOR_VERSION}_{WORLD_ID}_{index.signature}.bin" if self.cache_dir else None
                if cache is not None:
                    try:
                        self._terrain_cache = cache.read_bytes()
                    except OSError:
                        pass
                if not self._terrain_cache:
                    self._terrain_cache = self._build_terrain()
                    if cache is not None:
                        try:
                            _atomic_write(cache, self._terrain_cache)
                        except OSError:
                            pass
            return self._terrain_cache

    def _build_terrain(self) -> bytes:
        index = self._index
        assert index is not None
        min_x, min_y, max_x, max_y = self._bounds()
        cols, rows = max_x - min_x + 1, max_y - min_y + 1
        per_cell = GRID - 1
        while per_cell > 1 and max(cols, rows) * per_cell > 2200:
            per_cell //= 2
        width, height = cols * per_cell, rows * per_cell
        step = (GRID - 1) // per_cell
        grid = array("h", [-512]) * (width * height)  # absent LAND is below the sea
        color_per = GRID - 1
        while color_per > 4 and max(cols, rows) * color_per > 4200:
            color_per //= 2
        color_w, color_h = cols * color_per, rows * color_per
        colors = bytearray(color_w * color_h * 3)
        palette = self._land_palette()
        for (gx, gy), raw in index.land.items():
            land = _decode_vhgt(raw)
            if land is None:
                continue
            x0 = (gx - min_x) * per_cell
            y0 = (max_y - gy) * per_cell
            for row in range(per_cell):
                lat = land[(per_cell - 1 - row) * step]
                samples = array("h", (max(-32767, min(32767, round(lat[col * step] / 4)))
                                      for col in range(per_cell)))
                offset = (y0 + row) * width + x0
                grid[offset:offset + per_cell] = samples
            if palette is None:
                continue
            plugin, vtex = index.land_tex.get((gx, gy), ("", None))
            shades = Tes3LandColors.from_land(vtex, index.land_color.get((gx, gy)),
                                             lambda raw: palette.tile(plugin, raw))
            detail = shades.paint(lambda raw: palette.textures.image(palette.tile_path(plugin, raw)),
                                  color_per, gx, gy)
            cx0 = (gx - min_x) * color_per
            cy0 = (max_y - gy) * color_per
            row_bytes = color_per * 3
            for row in range(color_per):
                offset = ((cy0 + row) * color_w + cx0) * 3
                source = (color_per - 1 - row) * row_bytes
                colors[offset:offset + row_bytes] = detail[source:source + row_bytes]
        if sys.byteorder != "little":
            grid.byteswap()
        header = _json({"world": WORLD_ID, "bounds": [min_x, min_y, max_x, max_y], "per_cell": per_cell,
                        "width": width, "height": height, "scale": 4, "cell": CELL, "water": [0] * (cols * rows),
                        "water_cols": cols, "roads": [], "default_water": 0,
                        "color": {"per_cell": color_per, "width": color_w, "height": color_h}})
        if len(header) % 2:
            header += b" "
        return U32.pack(len(header)) + header + grid.tobytes() + bytes(colors)

    def ground(self, wid_hex: str, gx: int, gy: int) -> bytes | None:
        index = self._index
        grid = (gx, gy)
        if index is None or wid_hex not in ("", WORLD_ID) or grid not in index.land:
            return None
        with self._ground_lock:
            hit = self._ground_cache.get(grid)
            if hit is not None:
                return hit
            palette = self._land_palette()
            if palette is None:
                return None
            plugin, vtex = index.land_tex.get(grid, ("", None))
            shades = Tes3LandColors.from_land(vtex, index.land_color.get(grid), lambda raw: palette.tile(plugin, raw))
            hit = shades.paint(lambda raw: palette.textures.image(palette.tile_path(plugin, raw)),
                               GROUND_DETAIL_SIZE, gx, gy)
            if len(self._ground_cache) >= 64:
                self._ground_cache.pop(next(iter(self._ground_cache)))
            self._ground_cache[grid] = hit
            return hit

    def local_view(self, pose: dict[str, Any]) -> dict[str, Any] | None:
        index = self._index
        if index is None or not pose or (pos := _xy(pose)) is None:
            return None
        x, y = pos
        with self._lock:
            if pose.get("interior"):
                name = str(pose.get("cell_name") or "")
                ident = name.lower()
                cell = index.cells.get(ident)
                if cell is None and ident:
                    matches = [key for key in index.cells if isinstance(key, str) and key.endswith(", " + ident)]
                    if len(matches) == 1:
                        ident = matches[0]
                        cell = index.cells[ident]
                if cell is None:
                    return {"mode": "interior", "name": name or "Interior", "objects": [], "doors": [], "known": False}
                key = ("i", ident)
                if key not in self._local_cache:
                    bounds = self._objects(cell.refs.values())
                    bounds.update(mode="interior", known=True, no_bounds=True, name=cell.name,
                                  cell=f"{zlib.crc32(ident.encode('utf-8')):08X}", water=cell.water)
                    self._remember(key, bounds)
                return self._local_cache[key]
            gx, gy = math.floor(x / CELL), math.floor(y / CELL)
            key = ("e", gx, gy)
            if key not in self._local_cache:
                self._remember(key, self._exterior_local(index, gx, gy))
            return self._local_cache[key]

    def _exterior_local(self, index: MapIndex, gx: int, gy: int) -> dict[str, Any]:
        refs = []
        lands = []
        step = (GRID - 1) // (LOCAL_GRID - 1)
        palette = self._land_palette()
        for cy in range(gy - LOCAL_R, gy + LOCAL_R + 1):
            for cx in range(gx - LOCAL_R, gx + LOCAL_R + 1):
                coord = (cx, cy)
                cell = index.cells.get(coord)
                if cell is not None:
                    refs.extend(cell.refs.values())
                if coord in index.land and (land := _decode_vhgt(index.land[coord])) is not None:
                    entry = {"gx": cx, "gy": cy, "h": [[round(v) for v in row[::step]] for row in land[::step]],
                             "water": 0}
                    shades = palette.cell(index, coord) if palette is not None else None
                    if shades is not None:
                        rgb = bytearray()
                        for row in range(0, GRID, step):
                            for col in range(0, GRID, step):
                                rgb.extend(shades.at(row, col))
                        entry["rgb"] = base64.b64encode(bytes(rgb)).decode("ascii")
                    lands.append(entry)
        view = self._objects(refs)
        margin = LOCAL_R + 1
        markers = [m for m in index.markers
                   if (gx - margin) * CELL <= m["x"] < (gx + margin + 1) * CELL
                   and (gy - margin) * CELL <= m["y"] < (gy + margin + 1) * CELL]
        view.update(mode="exterior", known=True, no_bounds=True, world=WORLD_ID, cell=[gx, gy], radius=LOCAL_R,
                    lands=lands, grid=LOCAL_GRID, cell_size=CELL, markers=markers,
                    ground_detail_n=GROUND_DETAIL_SIZE)
        return view

    def _remember(self, key: tuple, value: dict[str, Any]) -> None:
        if len(self._local_cache) >= 24:
            self._local_cache.pop(next(iter(self._local_cache)))
        self._local_cache[key] = value

    def _objects(self, refs: Iterable[Reference]) -> dict[str, Any]:
        index = self._index
        assert index is not None
        objects = []
        doors = []
        for ref in refs:
            base = index.bases.get(ref.base)
            if base is None or ref.transform is None:
                continue
            kind, model = base
            if NIF_SKIP_NAME.search(ref.base) or NIF_SKIP_NAME.search(model):
                continue
            x, y, z, _, _, rz = ref.transform
            if kind == "DOOR":
                label = self._door_label(ref)
                if label:
                    doors.append({"x": round(x), "y": round(y), "z": round(z), "to": label})
                draw = "door"
            elif kind in ("CONT", "ACTI") or re.search(
                r"(?:^|_)(?:furn|light|lantern|candle|torch|chandelier|banner|sign|rug|carpet|tapestry|hook|rope)(?:_|$)",
                ref.base,
            ) or (ref.base.startswith("flora_") and not re.search(r"tree|parasol|mushroom", ref.base)):
                draw = "prop"
            elif re.search(r"(?:^|_)tree|mushroom", ref.base):
                draw = "tree"
            elif re.search(r"rock|boulder|cliff", ref.base):
                draw = "rock"
            else:
                draw = "build"
            model_id = self._model_id(model)
            objects.append([round(x), round(y), round(z), round(rz, 3), round(ref.scale, 3),
                            *DEFAULT_BOUNDS, draw, model_id])
        return {"objects": objects, "doors": doors}

    def _door_label(self, ref: Reference) -> str:
        if ref.destination_cell:
            return ref.destination_cell
        if ref.destination is None:
            return ""
        x, y = ref.destination[:2]
        return self.place_name({"x": x, "y": y}) or WORLD_NAME

    def _model_id(self, model: str) -> int:
        if not model:
            return -1
        with self._shape_lock:
            ident = self._model_ids.get(model)
            if ident is None:
                ident = self._model_ids[model] = len(self._id_models)
                self._id_models.append(model)
            return ident

    def shapes(self, ids: Iterable[int]) -> dict[str, Any]:
        out = {}
        pending = 0
        with self._shape_lock:
            for ident in dict.fromkeys(ids):
                if not 0 <= ident < len(self._id_models):
                    continue
                model = self._id_models[ident]
                if model in self._shapes:
                    out[str(ident)] = self._shapes[model]
                else:
                    pending += 1
                    if model not in self._shape_queued:
                        self._shape_queued.add(model)
                        self._shape_todo.append(model)
            if self._shape_todo and self._shape_thread is None:
                self._shape_thread = threading.Thread(target=self._shape_worker, name="live-map-meshes", daemon=True)
                self._shape_thread.start()
        return {"shapes": out, "pending": pending}

    def _shape_cache_file(self) -> Path | None:
        return self.cache_dir / f"outlines_v{SHAPE_CACHE_VERSION}.json" if self.cache_dir else None

    def _shape_worker(self) -> None:
        files = self._files
        assert files is not None
        cache = self._shape_cache_file()
        if self._meshes is None:
            self._meshes = MeshLibrary(files)
            if cache is not None:
                self._shape_disk = _read_json(cache)
        lib = self._meshes
        dirty = False
        last_save = time.monotonic()
        while True:
            with self._shape_lock:
                if not self._shape_todo:
                    if dirty:
                        self._save_shapes(cache)
                    self._shape_thread = None
                    return
                model = self._shape_todo.popleft()
            try:
                where, src = lib.locate(model)
                stamp = lib.stamp(where, src) if where else ""
                hit = self._shape_disk.get(model)
                data = None
                if isinstance(hit, list) and len(hit) == 2 and hit[0] == stamp:
                    shape = hit[1]
                else:
                    data = lib.read(where, src, model) if where else None
                    shape = lib.outline(data)
                    self._shape_disk[model] = [stamp, shape]
                    dirty = True
                if isinstance(shape, dict) and shape.get("rgbv") != MAP_COLORS_VERSION and (palette := self._land_palette()) is not None:
                    if data is None and where:
                        data = lib.read(where, src, model)
                    shape["rgb"], shape["roof"] = model_colors(data, palette.textures)
                    try:
                        shape["m"] = nif_mesh(_Nif(data), palette.textures, None, shape["rgb"]) if data else None
                    except Exception:
                        shape["m"] = None
                    shape["rgbv"] = MAP_COLORS_VERSION
                    dirty = True
            except (OSError, ValueError, OverflowError, struct.error):
                shape = None
            with self._shape_lock:
                self._shapes[model] = shape
                self._shape_queued.discard(model)
            if dirty and time.monotonic() - last_save > 5:
                self._save_shapes(cache)
                dirty = False
                last_save = time.monotonic()

    def _save_shapes(self, path: Path | None) -> None:
        if path is not None:
            try:
                _atomic_write(path, _json(self._shape_disk))
            except OSError:
                pass


_SERVICE: LiveMap | None = None
_SERVICE_LOCK = threading.Lock()


def service(game_root: str | Path, cache_dir: str | Path | None = None, *,
            grounding: GroundingSelection | None = None) -> LiveMap:
    global _SERVICE
    with _SERVICE_LOCK:
        if _SERVICE is None:
            _SERVICE = LiveMap(game_root, cache_dir, grounding=grounding)
            _SERVICE.start()
        elif _SERVICE.grounding != grounding:
            raise ValueError("Live map already bound to a different runtime selection")
        return _SERVICE


def character_key(world_id: Any) -> str:
    """Morrowind world IDs contain a character, an epoch or legacy date, and save/session suffixes."""
    ident = str(world_id or "")
    name = re.match(r"^world_(.+?)_\d{4}_\d{2}_\d{2}(?:_|$)", ident)
    if name is None:
        name = re.fullmatch(r"world_(.+?)_\d{9,12}(?:_\d{1,6})?(?:_session_\d{9,12}(?:_\d{1,6})?)?", ident)
    return re.sub(r"[^A-Za-z0-9_-]", "_", name[1]) if name else "default"


def read_pose(path: Path) -> dict[str, Any]:
    return _read_json(path)


def write_pose(path: Path, pose: Any, actors: Any, *, who: str | None = None) -> None:
    payload = {"pose": pose if isinstance(pose, dict) else None, "actors": actors if isinstance(actors, list) else [],
               "at": time.time()}
    if who is not None:
        payload["who"] = who
    try:
        _atomic_write(path, _json(payload))
    except OSError:
        pass


