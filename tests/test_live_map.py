"""Tests for TES3 map data and the localhost live-map contract."""

import base64
import gzip
import json
import os
import struct
from http.client import HTTPConnection

import main as daemon
import mw_ipc
from sentient_core import live_map as lm
from sentient_core.web_panel import WebControlPanelServer


def _sub(tag, data):
    return struct.pack("<4sI", tag.encode(), len(data)) + data


def _record(tag, *subs):
    return struct.pack("<4sIII", tag.encode(), sum(map(len, subs)), 0, 0) + b"".join(subs)


def _cell(name, x, y, *refs, interior=False):
    return _record(
        "CELL", _sub("NAME", name.encode() + b"\0"),
        _sub("DATA", struct.pack("<Iii", int(interior), x, y)), *refs,
    )


def _ref(number, base="wall", x=0, y=0, z=0):
    return (
        _sub("FRMR", struct.pack("<I", number)), _sub("NAME", base.encode() + b"\0"),
        _sub("DATA", struct.pack("<6f", x, y, z, 0, 0, 0)),
    )


def _game(tmp_path):
    game = tmp_path / "Morrowind"
    data = game / "Data Files"
    data.mkdir(parents=True)
    return game, data


def _atlas(game, tmp_path):
    atlas = lm.LiveMap(game, tmp_path / "cache")
    atlas.start()
    atlas._thread.join(timeout=10)
    assert atlas.ready(), atlas.status()
    return atlas


def test_tes3_load_order_and_loose_priority(tmp_path, monkeypatch):
    game, data = _game(tmp_path)
    local = tmp_path / "local"
    instance = local / "ModOrganizer" / "Morrowind"
    profile = instance / "profiles" / "Default"
    mod = instance / "mods" / "Mesh Fixes"
    overwrite = instance / "overwrite"
    for directory in (profile, mod, overwrite):
        directory.mkdir(parents=True)
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    (instance / "ModOrganizer.ini").write_text(
        f"[General]\ngamePath=@ByteArray({game.as_posix()})\nselected_profile=@ByteArray(Default)\n",
    )
    (profile / "settings.ini").write_text("[General]\nLocalSettings=false\n")
    (profile / "plugins.txt").write_text("")
    (profile / "modlist.txt").write_text("+Mesh Fixes\n")
    (profile / "loadorder.txt").write_text("# MO2\nMorrowind.esm\nPatch.esp\nInactive.esp\n")
    (profile / "Morrowind.ini").write_text("[Game Files]\nGameFile0=Inactive.esp\n")
    (game / "Morrowind.ini").write_text(
        "[Game Files]\nGameFile0=Patch.esp\nGameFile1=Morrowind.esm\n"
        "[Archives]\nArchive 0=Tribunal.bsa\nArchive 1=Bloodmoon.bsa\n",
    )
    for name in ("Morrowind.esm", "Inactive.esp", "Morrowind.bsa", "Tribunal.bsa", "Bloodmoon.bsa"):
        (data / name).touch()
    (mod / "Patch.esp").touch()
    (overwrite / "Patch.esp").touch()

    files = lm._load_files(game)
    assert files.source.startswith("MO2")
    assert files.plugins == [("Morrowind.esm", data / "Morrowind.esm"), ("Patch.esp", overwrite / "Patch.esp")]
    assert [archive.name for archive in files.archives] == ["Morrowind.bsa", "Tribunal.bsa", "Bloodmoon.bsa"]
    assert files.folders == [overwrite, mod, data]

    (profile / "settings.ini").write_text("[General]\nLocalSettings=true\n")
    assert [name for name, _ in lm.resolve_load_order(game)[0]] == ["Inactive.esp"]
    (profile / "settings.ini").write_text("[General]\nLocalSettings=false\n")
    (profile / "loadorder.txt").unlink()
    os.utime(data / "Morrowind.esm", (20, 20))
    os.utime(overwrite / "Patch.esp", (10, 10))
    assert [name for name, _ in lm.resolve_load_order(game)[0]] == ["Morrowind.esm", "Patch.esp"]


def test_tes3_reference_merging_and_teleport_labels(tmp_path):
    game, data = _game(tmp_path)
    (game / "Morrowind.ini").write_text("[Game Files]\nGameFile0=Morrowind.esm\nGameFile1=Patch.esp\n")
    (data / "Morrowind.esm").write_bytes(b"".join((
        _record("TES3"), _record("STAT", _sub("NAME", b"wall"), _sub("MODL", b"i/wall.nif")),
        _record("DOOR", _sub("NAME", b"door"), _sub("MODL", b"i/door.nif")),
        _cell("Seyda Neen", 0, 0, *_ref(1, x=90), *_ref(2, x=110)),
        _cell("Seyda Neen", 1, 1),
        _cell("Seyda Neen", 3, 3),
        _cell("Arrille's Tradehouse", 0, 0, *_ref(3, "door", 35, 40),
              _sub("DODT", struct.pack("<6f", 90, 0, 0, 0, 0, 0)), interior=True),
    )))
    (data / "Patch.esp").write_bytes(b"".join((
        _record("TES3", _sub("MAST", b"Morrowind.esm\0")),
        _cell("Seyda Neen", 0, 0,
              _sub("FRMR", struct.pack("<I", 0x01000001)), _sub("DELE", b""),
              *_ref(0x01000002, x=210)),
    )))
    atlas = _atlas(game, tmp_path)
    view = atlas.local_view({"x": 0, "y": 0})
    assert [obj[0] for obj in view["objects"]] == [210]
    assert len([marker for marker in atlas.markers() if marker["name"] == "Seyda Neen"]) == 2
    inside = atlas.local_view({"x": 0, "y": 0, "interior": True, "cell_name": "ARRILLE'S TRADEHOUSE"})
    assert inside["mode"] == "interior" and len(inside["cell"]) == 8
    assert inside["doors"] == [{"x": 35, "y": 40, "z": 0, "to": "Seyda Neen"}]


def test_marker_kinds_ignore_incidental_architecture_in_settlements():
    # Pelagiad: fort walls beside a larger town; Gnisis: one Imperial piece in a Redoran town.
    assert lm._marker_kind("Pelagiad", {"ex_imp_wall": 54, "ex_nord_house": 48, "ex_common_x": 51}, 3, 27) == "city"
    assert lm._marker_kind("Gnisis", {"ex_imp_tower": 1, "ex_redoran_hut": 36}, 2, 19) == "city"
    assert lm._marker_kind("Wolverine Hall", {"ex_imp_wall": 80, "ex_t_pod": 61}, 2, 20) == "fort"
    # Small sites take their most common style, not the first prefix that appears once.
    assert lm._marker_kind("Valenvaryon", {"ex_stronghold_a": 62, "ex_dae_statue": 1}, 1, 6) == "fort"
    assert lm._marker_kind("Kogoruhn", {"ex_strongholdruin_a": 27, "ex_stronghold_b": 15}, 1, 5) == "fort"
    assert lm._marker_kind("Hla Oad", {"ex_de_shack": 38}, 2, 7) == "town"
    assert lm._marker_kind("Mzahnch Ruin", {"ex_t_rock": 49, "ex_dwrv_wall": 37}, 1, 1) == "ruin"


def test_land_delta_decode_and_terrain_wire_order(tmp_path):
    game, data = _game(tmp_path)
    source = struct.pack("<f", 1) + bytes([1] * (65 * 65)) + b"\0\0\0"
    heights = lm._decode_vhgt(source)
    assert heights[0][0] == 16 and heights[64][64] == (1 + 65 + 64) * 8
    (game / "Morrowind.ini").write_text("[Game Files]\nGameFile0=Morrowind.esm\n")
    (data / "Morrowind.esm").write_bytes(
        _record("TES3") + _record("LAND", _sub("INTV", struct.pack("<ii", -2, 4)), _sub("VHGT", source)),
    )
    atlas = _atlas(game, tmp_path)
    blob = atlas.terrain(lm.WORLD_ID)
    size = struct.unpack_from("<I", blob)[0]
    header = json.loads(blob[4:4 + size])
    raster = struct.unpack_from("<1024h", blob, 4 + size)
    assert header["bounds"] == [-2, 4, -2, 4]
    assert header["width"] == header["height"] == 32
    assert header["roads"] == [] and header["water"] == [0]
    assert raster[0] == heights[62][0] // 4 and raster[-32] == heights[0][0] // 4
    local = atlas.local_view({"x": -8193, "y": 32768})
    assert local["grid"] == 33 and local["radius"] == 1 and local["lands"][0]["h"][32][32] == heights[64][64]


def test_outline_keeps_overlapping_room_floors():
    def level(z):
        return [(0, 0, z, 512, 0, z, 512, 512, z), (0, 0, z, 512, 512, z, 0, 512, z)]

    triangles = level(0) + level(320)
    outline = lm._outline(triangles)
    floors = lm._floor_layers(triangles, outline["b"])
    assert [height for height, _ in floors] == [0, 320]
    assert base64.b64decode(floors[0][1]) == base64.b64decode(floors[1][1])
    assert any(base64.b64decode(floors[0][1]))


def test_floor_layers_strip_narrow_ceiling_rafters():
    floor = [(0, 0, 0, 512, 0, 0, 512, 512, 0), (0, 0, 0, 512, 512, 0, 0, 512, 0)]
    rafter = [(0, 0, 240, 24, 0, 240, 24, 512, 240), (0, 0, 240, 24, 512, 240, 0, 512, 240)]
    triangles = floor + rafter
    outline = lm._outline(triangles)
    floors = lm._floor_layers(triangles, outline["b"])
    assert [height for height, _ in floors] == [0]


def test_marker_meshes_skipped_and_furniture_classified_as_prop(tmp_path):
    game, data = _game(tmp_path)
    (game / "Morrowind.ini").write_text("[Game Files]\nGameFile0=Morrowind.esm\n")
    (data / "Morrowind.esm").write_bytes(b"".join((
        _record("TES3"),
        _record("STAT", _sub("NAME", b"northmarker"), _sub("MODL", b"marker_north.nif")),
        _record("STAT", _sub("NAME", b"furn_de_table_01"), _sub("MODL", b"f/furn_de_table_01.nif")),
        _record("STAT", _sub("NAME", b"furn_de_tapestry_13"), _sub("MODL", b"f/furn_de_tapestry_13.nif")),
        _record("STAT", _sub("NAME", b"in_hlaalu_room_center_01"), _sub("MODL", b"i/in_hlaalu_room_center_01.nif")),
        _cell("Balmora, Council Club", 0, 0,
              *_ref(1, "northmarker", 10, 10),
              *_ref(2, "furn_de_table_01", 20, 20),
              *_ref(3, "furn_de_tapestry_13", 30, 30),
              *_ref(4, "in_hlaalu_room_center_01", 0, 0),
              interior=True),
    )))
    atlas = _atlas(game, tmp_path)
    inside = atlas.local_view({"x": 0, "y": 0, "interior": True, "cell_name": "Balmora, Council Club"})
    kinds = [(obj[0], obj[11]) for obj in inside["objects"]]
    assert kinds == [(20, "prop"), (30, "prop"), (0, "build")]


def test_pose_command_and_http_routes_use_the_fixed_worlds_dir(tmp_path, monkeypatch):
    game, data = _game(tmp_path)
    (game / "Morrowind.ini").write_text("[Game Files]\nGameFile0=Morrowind.esm\n")
    (data / "Morrowind.esm").write_bytes(_record("TES3") + _cell("Seyda Neen", 0, 0))
    atlas = _atlas(game, tmp_path)
    monkeypatch.setattr(lm, "_SERVICE", atlas)
    monkeypatch.setattr(daemon, "_LIVE_MAP_DATA", data / "scripts" / "sentient_morrowind")
    monkeypatch.setattr(daemon, "get_world_dir", lambda *_: (_ for _ in ()).throw(AssertionError("legacy world path")))
    world_id = "world_Nerevar_Test_1796320800_1_session_1796320801_2"
    payload = {"command": "player_pose", "world_id": world_id,
               "pose": {"x": 4096, "y": 4096, "world_id": lm.WORLD_ID}, "actors": [{"name": "Fargoth"}]}
    assert daemon.ingest_live_payload(payload, "openmw") is None
    assert json.loads(daemon.process_request("", "", payload)) == {"status": "ok"}

    server = WebControlPanelServer(root=game, port=0)
    world_dir = server.backend.worlds_dir
    assert lm.read_pose(world_dir / ".live_pose.json")["who"] == "Nerevar_Test"
    assert json.loads((world_dir / ".map_seen.json").read_text())["Nerevar_Test"][lm.WORLD_ID]
    server.start()
    connection = HTTPConnection("127.0.0.1", server.port, timeout=5)

    def get(path, *, compressed=False):
        headers = {"Accept-Encoding": "gzip"} if compressed else {}
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        content = response.read()
        assert (response.getheader("Content-Encoding") == "gzip") == compressed
        return response.status, gzip.decompress(content) if compressed else content

    try:
        status, body = get("/api/map")
        assert status == 200
        result = json.loads(body)
        assert result["pose"] == payload["pose"] and result["actors"] == payload["actors"]
        assert result["place"] == "Seyda Neen" and result["world"]["markers"][0]["seen"]
        assert atlas.world_view({}, "Other")["markers"][0]["seen"] is False
        assert json.loads(get("/api/map/local", compressed=True)[1])["mode"] == "exterior"
        assert json.loads(get("/api/map/shapes?ids=0,nan,-1", compressed=True)[1]) == {"shapes": {}, "pending": 0}
        assert get("/api/map/terrain?w=unknown")[0] == 404
        assert get(f"/api/map/terrain?w={lm.WORLD_ID}") == (200, atlas.terrain(lm.WORLD_ID))
    finally:
        connection.close()
        server.close()


def test_both_ipc_paths_receive_pose_without_reply(monkeypatch):
    calls, replies = [], []
    payload = json.dumps({"command": "player_pose"})
    monkeypatch.setattr(mw_ipc, "_request_handler", lambda _key, _model, body: calls.append(body))
    monkeypatch.setattr(mw_ipc, "_ingest_payload", None)
    monkeypatch.setattr(mw_ipc, "read_payload_from_socket", lambda _: payload)
    monkeypatch.setattr(mw_ipc, "send_response_to_socket", lambda *_: replies.append("TCP"))
    monkeypatch.setattr(mw_ipc, "_atomic_write", lambda *_a, **_kw: replies.append("log IPC"))

    class Connection:
        def settimeout(self, _):
            pass

        def close(self):
            pass

    mw_ipc.handle_socket_connection(Connection(), ("127.0.0.1", 1), "", "")
    mw_ipc._dispatch_openmw_payload(payload, "", "", "", "")
    assert calls == [payload, payload]
    assert not replies
