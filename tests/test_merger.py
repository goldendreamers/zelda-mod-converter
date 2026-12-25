"""Tests for Switch BotW multi-mod merger (SARC, ActorInfo, RSTB, Base + DLC, CLI)."""

from __future__ import annotations

import io
import json
import zipfile
import zlib
from pathlib import Path

import oead
import rstb

from zelda_mod_converter.cli import main as cli_main
from zelda_mod_converter.merger import merge_switch_mods


def _make_sarc(files: dict[str, bytes]) -> bytes:
    w = oead.SarcWriter(endian=oead.Endianness.Little)
    for k, v in files.items():
        w.files[k] = v
    _, data = w.write()
    return bytes(data)


def _make_actorinfo(actors: list[tuple[str, int]]) -> bytes:
    entries = sorted(
        ((zlib.crc32(name.encode("utf-8")) & 0xFFFFFFFF, name, sz) for name, sz in actors),
        key=lambda x: x[0],
    )
    doc = oead.byml.Hash(
        {
            "Actors": oead.byml.Array(
                [oead.byml.Hash({"name": name, "instSize": oead.S32(sz)}) for _, name, sz in entries]
            ),
            "Hashes": oead.byml.Array([oead.U32(h) for h, _, _ in entries]),
        }
    )
    return bytes(oead.yaz0.compress(bytes(oead.byml.to_binary(doc, False, 2))))


def _make_rstb(entries: dict[str, int]) -> bytes:
    t = rstb.ResourceSizeTable(b"", be=False)
    for k, v in entries.items():
        t.set_size(k, v)
    buf = io.BytesIO()
    t.write(buf, be=False)
    return bytes(oead.yaz0.compress(buf.getvalue()))


def test_merge_switch_mods_combines_actorinfo_sarcs_rstb_and_dlc(tmp_path: Path) -> None:
    # Minimal Switch vanilla dump
    van = tmp_path / "van_romfs"
    (van / "Actor").mkdir(parents=True)
    (van / "Pack").mkdir(parents=True)
    (van / "System" / "Resource").mkdir(parents=True)
    (van / "Actor" / "ActorInfo.product.sbyml").write_bytes(
        _make_actorinfo([("VanillaActor", 100_000)])
    )
    (van / "Pack" / "TitleBG.pack").write_bytes(
        _make_sarc({"Keep/Vanilla.bin": b"VAN", "Voice/Player.bars": b"OLD_VOICE", "Model/Link.bin": b"OLD_LINK"})
    )
    (van / "System" / "Resource" / "ResourceSizeTable.product.srsizetable").write_bytes(
        _make_rstb({"Actor/Pack/A.bactorpack": 1000, "Actor/Pack/B.bactorpack": 2000})
    )

    cfg = tmp_path / "dumps.toml"
    cfg.write_text(f'[botw.switch."1.5.0"]\nromfs = "{van.as_posix()}"\n', encoding="utf-8")

    # Mod A: adds ActorA, edits Voice/Player.bars in TitleBG.pack, bumps RSTB for A, adds DLC map
    mod_a = tmp_path / "mod_a.zip"
    with zipfile.ZipFile(mod_a, "w") as zf:
        zf.writestr("romfs/Actor/ActorInfo.product.sbyml", _make_actorinfo([("VanillaActor", 100_000), ("ActorA", 200_000)]))
        zf.writestr("romfs/Pack/TitleBG.pack", _make_sarc({"Keep/Vanilla.bin": b"VAN", "Voice/Player.bars": b"OOT_VOICE", "Model/Link.bin": b"OLD_LINK"}))
        zf.writestr("romfs/System/Resource/ResourceSizeTable.product.srsizetable", _make_rstb({"Actor/Pack/A.bactorpack": 9000}))
        zf.writestr("dlc/01007EF00011F001/romfs/Map/MainField/E-6/E-6_Dynamic.smubin", b"ANVIL_E6")

    # Mod B: adds ActorB, edits Model/Link.bin in TitleBG.pack, bumps RSTB for B
    mod_b = tmp_path / "mod_b.zip"
    with zipfile.ZipFile(mod_b, "w") as zf:
        zf.writestr("romfs/Actor/ActorInfo.product.sbyml", _make_actorinfo([("VanillaActor", 100_000), ("ActorB", 300_000)]))
        zf.writestr("romfs/Pack/TitleBG.pack", _make_sarc({"Keep/Vanilla.bin": b"VAN", "Voice/Player.bars": b"OLD_VOICE", "Model/Link.bin": b"LINKLE_MODEL"}))
        zf.writestr("romfs/System/Resource/ResourceSizeTable.product.srsizetable", _make_rstb({"Actor/Pack/B.bactorpack": 8000}))

    res = merge_switch_mods(
        [mod_a, mod_b],
        output_dir=tmp_path / "out",
        merged_name="combo_pack",
        dumps_config_path=cfg,
    )
    assert res.validation_passed, res.validation_issues
    assert res.merged_sarcs == 1
    assert res.has_dlc is True
    assert res.output_zip_path.is_file()

    with zipfile.ZipFile(res.output_zip_path, "r") as zf:
        # Both ActorA and ActorB present, Hashes sorted U32
        ai = oead.byml.from_binary(bytes(oead.yaz0.decompress(zf.read("romfs/Actor/ActorInfo.product.sbyml"))))
        names = {str(a["name"]) for a in ai["Actors"]}
        assert names == {"VanillaActor", "ActorA", "ActorB"}
        hashes = [int(h) for h in ai["Hashes"]]
        assert hashes == sorted(hashes)

        # TitleBG.pack has BOTH Mod A's Voice/Player.bars AND Mod B's Model/Link.bin!
        tbg = oead.Sarc(zf.read("romfs/Pack/TitleBG.pack"))
        assert bytes(tbg.get_file("Keep/Vanilla.bin").data) == b"VAN"
        assert bytes(tbg.get_file("Voice/Player.bars").data) == b"OOT_VOICE"
        assert bytes(tbg.get_file("Model/Link.bin").data) == b"LINKLE_MODEL"

        # RSTB has max 32-byte-aligned sizes for BOTH A and B
        rt = rstb.ResourceSizeTable(bytes(oead.yaz0.decompress(zf.read("romfs/System/Resource/ResourceSizeTable.product.srsizetable"))), be=False)
        assert rt.get_size("Actor/Pack/A.bactorpack") >= 9000
        assert rt.get_size("Actor/Pack/A.bactorpack") % 32 == 0
        assert rt.get_size("Actor/Pack/B.bactorpack") >= 8000
        assert rt.get_size("Actor/Pack/B.bactorpack") % 32 == 0

        # DLC preserved
        assert zf.read("dlc/01007EF00011F001/romfs/Map/MainField/E-6/E-6_Dynamic.smubin") == b"ANVIL_E6"


def test_cli_merge_command(tmp_path: Path, capsys) -> None:
    mod1 = tmp_path / "m1.zip"
    mod2 = tmp_path / "m2.zip"
    with zipfile.ZipFile(mod1, "w") as zf:
        zf.writestr("romfs/Model/A.bin", b"A")
    with zipfile.ZipFile(mod2, "w") as zf:
        zf.writestr("romfs/Model/B.bin", b"B")

    out_dir = tmp_path / "merged_out"
    rc = cli_main(["merge", str(mod1), str(mod2), "--name", "cli_combo", "--out-dir", str(out_dir), "--json"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["validation_passed"] is True
    assert data["total_files"] >= 2
    assert Path(data["output_zip_path"]).exists()


def test_merge_nested_bootup_gamedata_and_eventinfo(tmp_path: Path) -> None:
    from zelda_mod_converter.merger import _merge_sarc_bytes

    def _bgdata(flags: list[tuple[int, str]]) -> bytes:
        doc = oead.byml.Hash(
            {
                "bool_data": oead.byml.Array(
                    [oead.byml.Hash({"HashValue": oead.S32(h), "DataName": n}) for h, n in flags]
                )
            }
        )
        return bytes(oead.byml.to_binary(doc, False, 2))

    def _evinfo(events: dict[str, int]) -> bytes:
        doc = oead.byml.Hash({k: oead.S32(v) for k, v in events.items()})
        return bytes(oead.yaz0.compress(bytes(oead.byml.to_binary(doc, False, 2))))

    van_bootup = _make_sarc(
        {
            "GameData/gamedata.ssarc": bytes(oead.yaz0.compress(_make_sarc({"bool_data_0.bgdata": _bgdata([(1, "VanFlag")])}))),
            "Event/EventInfo.product.sbyml": _evinfo({"VanEvent": 1}),
        }
    )
    mod_a_bootup = _make_sarc(
        {
            "GameData/gamedata.ssarc": bytes(oead.yaz0.compress(_make_sarc({"bool_data_0.bgdata": _bgdata([(1, "VanFlag"), (2, "ModAFlag")])}))),
            "Event/EventInfo.product.sbyml": _evinfo({"VanEvent": 1, "ModAEvent": 10}),
        }
    )
    mod_b_bootup = _make_sarc(
        {
            "GameData/gamedata.ssarc": bytes(oead.yaz0.compress(_make_sarc({"bool_data_0.bgdata": _bgdata([(1, "VanFlag"), (3, "ModBFlag")])}))),
            "Event/EventInfo.product.sbyml": _evinfo({"VanEvent": 1, "ModBEvent": 20}),
        }
    )

    merged_bootup = _merge_sarc_bytes([mod_a_bootup, mod_b_bootup], van_bootup)
    ms = oead.Sarc(merged_bootup)

    # Both ModAFlag and ModBFlag survived inside nested gamedata.ssarc!
    gd_sarc = oead.Sarc(bytes(oead.yaz0.decompress(bytes(ms.get_file("GameData/gamedata.ssarc").data))))
    gd_file = gd_sarc.get_file("/bool_data_0.bgdata") or gd_sarc.get_file("bool_data_0.bgdata")
    assert gd_file is not None
    gd_doc = oead.byml.from_binary(bytes(gd_file.data))
    flag_names = {str(x["DataName"]) for x in gd_doc["bool_data"]}
    assert flag_names == {"VanFlag", "ModAFlag", "ModBFlag"}

    # Both ModAEvent and ModBEvent survived inside EventInfo.product.sbyml!
    ev_doc = oead.byml.from_binary(bytes(oead.yaz0.decompress(bytes(ms.get_file("Event/EventInfo.product.sbyml").data))))
    assert set(ev_doc.keys()) == {"VanEvent", "ModAEvent", "ModBEvent"}


def test_gamedata_cross_shard_dedup_and_4096_cap_plus_savedataformat_sync() -> None:
    from zelda_mod_converter.merger import _merge_gamedata_sarc, _merge_savedataformat_sarc

    def _bgdata_flags(start: int, count: int, prefix: str = "Flag") -> bytes:
        arr = [
            oead.byml.Hash(
                {"DataName": f"{prefix}_{i}", "HashValue": oead.S32(i - 2500), "IsSave": True}
            )
            for i in range(start, start + count)
        ]
        return bytes(oead.byml.to_binary(oead.byml.Hash({"bool_data": oead.byml.Array(arr)}), False, 2))

    # Vanilla has 4096 flags in shard 0 + 100 in shard 1 = 4196 total
    van_gd = bytes(
        oead.yaz0.compress(
            _make_sarc({"/bool_data_0.bgdata": _bgdata_flags(0, 4096), "/bool_data_1.bgdata": _bgdata_flags(4096, 100)})
        )
    )
    # Mod A re-sharded vanilla + added 50 flags (different shard split!)
    mod_a_gd = bytes(
        oead.yaz0.compress(
            _make_sarc(
                {
                    "/bool_data_0.bgdata": _bgdata_flags(100, 4096),
                    "/bool_data_1.bgdata": _bgdata_flags(0, 100),
                    "/bool_data_2.bgdata": _bgdata_flags(5000, 50, prefix="ModA"),
                }
            )
        )
    )
    # Mod B (BCML 3.x style): combines revival_bool_data into bool_data + adds 30 flags
    mod_b_gd = bytes(
        oead.yaz0.compress(
            _make_sarc(
                {
                    "/bool_data_0.bgdata": _bgdata_flags(0, 4096),
                    "/bool_data_1.bgdata": _bgdata_flags(4096, 100),
                    "/revival_bool_data_0.bgdata": _bgdata_flags(0, 100),  # same flags under revival_ prefix!
                    "/bool_data_2.bgdata": _bgdata_flags(6000, 30, prefix="ModB"),
                }
            )
        )
    )

    merged_gd, save_flags = _merge_gamedata_sarc([mod_a_gd, mod_b_gd], van_gd)
    s = oead.Sarc(bytes(oead.yaz0.decompress(merged_gd)))
    shards = {f.name: oead.byml.from_binary(bytes(f.data))["bool_data"] for f in s.get_files()}
    assert set(shards.keys()) == {"/bool_data_0.bgdata", "/bool_data_1.bgdata"}
    assert len(shards["/bool_data_0.bgdata"]) == 4096
    assert len(shards["/bool_data_1.bgdata"]) == 180  # 100 + 50 + 30, ZERO duplicates across revival_bool_data!
    assert len(save_flags) == 4276

    # Verify savedataformat.ssarc sync + ascending S32 HashValue sort
    def _saveformat(entries: list[tuple[str, int]], fname: str = "game_data.sav") -> bytes:
        doc = oead.byml.Hash(
            {
                "file_list": oead.byml.Array(
                    [
                        oead.byml.Hash({"file_name": fname}),
                        oead.byml.Array(
                            [oead.byml.Hash({"DataName": n, "HashValue": oead.S32(h)}) for n, h in entries]
                        ),
                    ]
                ),
                "save_info": oead.byml.Array([oead.byml.Hash({"revision": oead.S32(18203)})]),
            }
        )
        return bytes(oead.byml.to_binary(doc, False, 2))

    van_sd = bytes(
        oead.yaz0.compress(
            _make_sarc(
                {
                    "/saveformat_0.bgsvdata": _saveformat([("Flag_0", -2500), ("Flag_1", -2499)], "game_data.sav"),
                    "/saveformat_1.bgsvdata": _saveformat([("GyroOnOff", -100)], "option.sav"),
                }
            )
        )
    )
    merged_sd = _merge_savedataformat_sarc([], van_sd, extra_save_flags=save_flags)
    sds = oead.Sarc(bytes(oead.yaz0.decompress(merged_sd)))
    sd0 = oead.byml.from_binary(bytes(sds.get_file("/saveformat_0.bgsvdata").data))
    sd1 = oead.byml.from_binary(bytes(sds.get_file("/saveformat_1.bgsvdata").data))
    assert sd0["file_list"][0]["file_name"] == "game_data.sav"
    assert sd1["file_list"][0]["file_name"] == "option.sav"
    hashes0 = [int(x["HashValue"]) for x in sd0["file_list"][1]]
    assert len(hashes0) == 4276
    assert hashes0 == sorted(hashes0)


def test_merge_map_smubin_by_hashid() -> None:
    from zelda_mod_converter.merger import _merge_byml_bytes

    def _mubin(objs: list[tuple[int, str]]) -> bytes:
        doc = oead.byml.Hash(
            {
                "Objs": oead.byml.Array(
                    [oead.byml.Hash({"HashId": oead.U32(h), "UnitConfigName": n}) for h, n in objs]
                ),
                "Rails": oead.byml.Array([]),
            }
        )
        return bytes(oead.yaz0.compress(bytes(oead.byml.to_binary(doc, False, 2))))

    van = _mubin([(100, "Tree_A"), (200, "Rock_B")])
    mod_a = _mubin([(100, "Tree_A"), (200, "Rock_B"), (300, "Anvil_Crafting")])
    mod_b = _mubin([(100, "Tree_A"), (200, "Rock_B"), (400, "NPC_SecondWind")])
    out = _merge_byml_bytes([mod_a, mod_b], van, inner_name="Map/MainField/E-6/E-6_Dynamic.smubin")
    doc = oead.byml.from_binary(bytes(oead.yaz0.decompress(out)))
    names = {str(o["UnitConfigName"]) for o in doc["Objs"]}
    assert names == {"Tree_A", "Rock_B", "Anvil_Crafting", "NPC_SecondWind"}


def test_order_mods_by_dependencies_and_missing_warning(tmp_path: Path) -> None:
    from zelda_mod_converter.merger import order_mods_by_dependencies

    # Patch mod listed BEFORE its base mod + explicit info.json depends + missing dep
    patch_mod = tmp_path / "cool_unofficial_patch.zip"
    with zipfile.ZipFile(patch_mod, "w") as zf:
        zf.writestr("info.json", json.dumps({"name": "Cool Patch", "depends": ["Base Overhaul", "Missing Mod"]}))
    base_mod = tmp_path / "base_overhaul.zip"
    with zipfile.ZipFile(base_mod, "w") as zf:
        zf.writestr("info.json", json.dumps({"name": "Base Overhaul", "depends": []}))
    fix_mod = tmp_path / "some_fix_v2.zip"
    with zipfile.ZipFile(fix_mod, "w") as zf:
        zf.writestr("romfs/test.bin", b"x")

    ordered, warnings = order_mods_by_dependencies([patch_mod, fix_mod, base_mod])
    assert ordered[0] == base_mod
    assert set(ordered[1:]) == {patch_mod, fix_mod}
    assert any("Missing Mod" in w for w in warnings)


def test_merge_aamp_3way_preserves_both_mods_edits() -> None:
    from zelda_mod_converter.merger import _merge_aamp_bytes

    def _pio(val_a: int, val_b: int) -> bytes:
        pio = oead.aamp.ParameterIO()
        obj = oead.aamp.ParameterObject()
        obj.params[oead.aamp.Name("ParamA")] = oead.aamp.Parameter(oead.S32(val_a))
        obj.params[oead.aamp.Name("ParamB")] = oead.aamp.Parameter(oead.S32(val_b))
        pio.objects[oead.aamp.Name("RootObj")] = obj
        return bytes(pio.to_binary())

    van = _pio(1, 1)
    mod1 = _pio(10, 1)   # edits ParamA
    mod2 = _pio(1, 20)   # edits ParamB
    merged = _merge_aamp_bytes([mod1, mod2], van)
    out = oead.aamp.ParameterIO.from_binary(merged)
    obj = out.objects[oead.aamp.Name("RootObj")]
    assert int(obj.params[oead.aamp.Name("ParamA")].v) == 10
    assert int(obj.params[oead.aamp.Name("ParamB")].v) == 20


def test_partial_sblarc_never_overwrites_complete_sblarc() -> None:
    from zelda_mod_converter.merger import _merge_sarc_bytes

    van_sblarc = bytes(oead.yaz0.compress(_make_sarc({f"blyt/L{i}.bflyt": b"VAN" for i in range(20)})))
    good_sblarc = bytes(oead.yaz0.compress(_make_sarc({f"blyt/L{i}.bflyt": b"MOD1" for i in range(20)})))
    broken_partial = bytes(oead.yaz0.compress(_make_sarc({"timg/__Combined.bntx": b"TRUNC"})))

    van_pack = _make_sarc({"Layout/Common.sblarc": van_sblarc})
    mod1_pack = _make_sarc({"Layout/Common.sblarc": good_sblarc})
    mod2_pack = _make_sarc({"Layout/Common.sblarc": broken_partial})

    merged = _merge_sarc_bytes([mod1_pack, mod2_pack], van_pack, sarc_rel_path="Pack/Bootup.pack")
    out_sblarc = bytes(oead.Sarc(merged).get_file("Layout/Common.sblarc").data)
    out_files = {f.name: bytes(f.data) for f in oead.Sarc(bytes(oead.yaz0.decompress(out_sblarc))).get_files()}
    assert len(out_files) == 20
    assert out_files["blyt/L0.bflyt"] == b"MOD1"


def test_merge_rstb_bytes_skips_foreign_wiiu_big_endian_table() -> None:
    import io
    import zlib
    import rstb
    from zelda_mod_converter.merger import _merge_rstb_bytes

    sw_t = rstb.ResourceSizeTable(b"", be=False)
    sw_t.set_size("Model/Link.bfres", 800_000)
    sw_buf = io.BytesIO()
    sw_t.write(sw_buf, be=False)

    wiiu_t = rstb.ResourceSizeTable(b"", be=True)
    wiiu_t.set_size("Model/WiiUOnly.bfres", 999_000)
    wiiu_buf = io.BytesIO()
    wiiu_t.write(wiiu_buf, be=True)

    merged_bytes, count = _merge_rstb_bytes(
        [bytes(oead.yaz0.compress(sw_buf.getvalue())), bytes(oead.yaz0.compress(wiiu_buf.getvalue()))],
        vanilla_blob=None,
    )
    out_t = rstb.ResourceSizeTable(bytes(oead.yaz0.decompress(merged_bytes)), be=False)
    assert count == 1
    assert out_t.crc32_map[zlib.crc32(b"Model/Link.bfres") & 0xFFFFFFFF] == 800_000
    assert (zlib.crc32(b"Model/WiiUOnly.bfres") & 0xFFFFFFFF) not in out_t.crc32_map


def test_merge_aamp_bas_prevents_cycles_across_mismatched_node_graphs() -> None:
    from zelda_mod_converter.converter import _bas_find_graph_issues
    from zelda_mod_converter.merger import _merge_aamp_bytes

    def _bas(edges: dict[int, list[int]], n: int) -> bytes:
        pio = oead.aamp.ParameterIO()
        elems = oead.aamp.ParameterList()
        for i in range(n):
            el = oead.aamp.ParameterList()
            p = oead.aamp.ParameterObject()
            p.params["TypeIndex"] = oead.aamp.Parameter(oead.S32(97 if i in edges else 67))
            el.objects["Parameters"] = p
            if i in edges:
                ch = oead.aamp.ParameterObject()
                for ci, dst in enumerate(edges[i]):
                    ch.params[f"Child{ci}"] = oead.aamp.Parameter(oead.S32(dst))
                el.objects["Children"] = ch
            elems.lists[f"Element{i}"] = el
        pio.lists["Elements"] = elems
        return bytes(pio.to_binary())

    # Vanilla has 5 nodes; Mod A rewrites to 3 compact nodes (0->1, 1->2); Mod B expands to 6 nodes (0->3, 3->1, 1->4, 4->5)
    # Naive key-merge would mix Mod A's 1->2 and Mod B's 2->1/3->1 causing cycles or dangling nodes.
    van = _bas({0: [1, 2], 1: [3], 2: [4]}, n=5)
    mod_a = _bas({0: [1], 1: [2]}, n=3)
    mod_b = _bas({0: [2, 3], 2: [1], 1: [4, 5]}, n=6)

    merged = _merge_aamp_bytes([mod_a, mod_b], van, inner_name="Actor/AS/Player_WaitUpper.bas")
    out_pio = oead.aamp.ParameterIO.from_binary(merged)
    assert not _bas_find_graph_issues(out_pio)
    assert len(out_pio.lists["Elements"].lists) == 6

    # Single-mod rewrite (Mod A only, plus unmodified vanilla Mod C) preserves Mod A's compact 3-node graph verbatim
    merged_single = _merge_aamp_bytes([mod_a, van], van, inner_name="Actor/AS/Player_WaitUpper.bas")
    out_single = oead.aamp.ParameterIO.from_binary(merged_single)
    assert not _bas_find_graph_issues(out_single)
    assert len(out_single.lists["Elements"].lists) == 3


def test_merge_eventinfo_unions_subfiles_and_children_across_mods() -> None:
    from zelda_mod_converter.merger import _merge_byml_bytes

    def _ei(subfiles: list[str], children: list[str]) -> bytes:
        doc = oead.byml.Hash(
            {
                "Demo025_0<Demo025_0>": oead.byml.Hash(
                    {
                        "subfile": oead.byml.Array([oead.byml.Hash({"file": s}) for s in subfiles]),
                        "child": oead.byml.Array([oead.byml.Hash({"entry": c, "file": c}) for c in children]),
                    }
                )
            }
        )
        return bytes(oead.yaz0.compress(bytes(oead.byml.to_binary(doc, False, 2))))

    van = _ei(["AocResident.bfevfl", "Aoc2Resident.bfevfl"], ["Demo200_0"])
    mod_a = _ei(["AocResident.bfevfl", "Aoc2Resident.bfevfl", "Aoc3Resident.bfevfl"], ["Demo200_0", "Demo820_0"])
    mod_b = _ei(["AocResident.bfevfl", "Aoc2Resident.bfevfl", "PhantomGanonWhisper.bfevfl"], ["Demo200_0"])

    out = _merge_byml_bytes([mod_a, mod_b], van, inner_name="Event/EventInfo.product.sbyml")
    doc = oead.byml.from_binary(bytes(oead.yaz0.decompress(out)))
    ev = doc["Demo025_0<Demo025_0>"]
    subs = [str(x["file"]) for x in ev["subfile"]]
    kids = [str(x["file"]) for x in ev["child"]]
    assert subs == ["AocResident.bfevfl", "Aoc2Resident.bfevfl", "Aoc3Resident.bfevfl", "PhantomGanonWhisper.bfevfl"]
    assert kids == ["Demo200_0", "Demo820_0"]


def test_merge_byml_static_smubin_preserves_startpos_and_dlcrestartpos() -> None:
    from zelda_mod_converter.merger import _merge_byml_bytes

    def _pack_static(start_pos: list[tuple[str, str]], markers: list[str], has_dlc: bool) -> bytes:
        doc = oead.byml.Hash(
            {
                "StartPos": oead.byml.Array(
                    [oead.byml.Hash({"Map": m, "PosName": p, "Translate": oead.byml.Array([oead.F32(1.0), oead.F32(2.0), oead.F32(3.0)])}) for m, p in start_pos]
                ),
                "LocationMarker": oead.byml.Array(
                    [oead.byml.Hash({"MessageID": mid, "SaveFlag": f"Loc_{mid}"}) for mid in markers]
                ),
            }
        )
        if has_dlc:
            doc["DLCRestartPos"] = oead.byml.Array([oead.byml.Hash({"PosName": "DLC_1"})])
        return bytes(oead.yaz0.compress(bytes(oead.byml.to_binary(doc, False, 2))))

    van = _pack_static([("A-1", "VanillaPos")], ["Shrine1"], has_dlc=True)
    mod_a = _pack_static([("A-1", "VanillaPos"), ("E-4", "SecondWindPos")], ["Shrine1", "SW_Village"], has_dlc=True)
    mod_b = _pack_static([("A-1", "VanillaPos"), ("C-2", "PhantomPos")], ["Shrine1", "PhantomRuins"], has_dlc=True)

    out = _merge_byml_bytes([mod_a, mod_b], van, inner_name="Map/MainField/Static.smubin")
    doc = oead.byml.from_binary(bytes(oead.yaz0.decompress(out)))
    pos_names = {str(x["PosName"]) for x in doc["StartPos"]}
    marker_ids = {str(x["MessageID"]) for x in doc["LocationMarker"]}
    assert pos_names == {"VanillaPos", "SecondWindPos", "PhantomPos"}
    assert marker_ids == {"Shrine1", "SW_Village", "PhantomRuins"}
    assert "DLCRestartPos" in doc and len(doc["DLCRestartPos"]) == 1


def test_merge_byml_questproduct_and_resident_actors_keyed_arrays() -> None:
    from zelda_mod_converter.merger import _merge_byml_bytes

    def _pack_quests(quests: list[tuple[str, str]]) -> bytes:
        arr = oead.byml.Array([oead.byml.Hash({"Name": n, "Location": loc}) for n, loc in quests])
        return bytes(oead.yaz0.compress(bytes(oead.byml.to_binary(arr, False, 2))))

    van = _pack_quests([("MainQuest1", "Hyrule")])
    mod_a = _pack_quests([("MainQuest1", "Hyrule"), ("LaboursHero", "Ordon")])
    mod_b = _pack_quests([("MainQuest1", "Hyrule"), ("TheRiseOfThePhantoms", "Ruins")])

    out = _merge_byml_bytes([mod_a, mod_b], van, inner_name="Quest/QuestProduct.sbquestpack")
    doc = oead.byml.from_binary(bytes(oead.yaz0.decompress(out)))
    names = [str(x["Name"]) for x in doc]
    assert names == ["MainQuest1", "LaboursHero", "TheRiseOfThePhantoms"]


def test_merge_sarc_ignores_yaz0_recompressed_vanilla_copies() -> None:
    from zelda_mod_converter.merger import _merge_sarc_bytes

    def _make_pack(inner_bytes: bytes) -> bytes:
        w = oead.SarcWriter(endian=oead.Endianness.Little)
        w.files["Bin/Custom.bin"] = inner_bytes
        _, raw = w.write()
        return bytes(raw)

    van_payload = b"VANILLA_DATA" * 64
    mod_payload = b"MODIFIED_BY_MOD_A" * 64
    van_yaz_fast = bytes(oead.yaz0.compress(van_payload, level=1))
    van_yaz_best = bytes(oead.yaz0.compress(van_payload, level=9))
    # Even if compressed bytes differ, decompressed content is identical to vanilla
    van_pack = _make_pack(van_yaz_best)
    mod_a_pack = _make_pack(bytes(oead.yaz0.compress(mod_payload)))
    mod_b_pack = _make_pack(van_yaz_fast)

    merged_pack = _merge_sarc_bytes([mod_a_pack, mod_b_pack], van_pack, sarc_rel_path="Pack/Bootup.pack")
    s = oead.Sarc(merged_pack)
    out_dec = bytes(oead.yaz0.decompress(bytes(s.get_file("Bin/Custom.bin").data)))
    assert out_dec == mod_payload


def test_merge_msbt_preserves_labels_utf16_and_atr1_string_pool() -> None:
    from zelda_mod_converter.msbt_merge import MsbtEntry, MsbtFile, merge_msbt_bytes, parse_msbt, serialize_msbt

    def _mk(entries: list[tuple[str, bytes, bytes]]) -> bytes:
        return serialize_msbt(
            MsbtFile(
                encoding=1,
                version=3,
                num_buckets=13,
                has_atr1=True,
                atr_size=4,
                atr_is_str_pool=True,
                entries=[MsbtEntry(lbl, txt, atr) for lbl, txt, atr in entries],
            )
        )

    ctrl = b"\x0e\x00\x00\x00\x03\x00\x02\x00\x00\x00"  # BotW control tag preserved verbatim
    van = _mk([("VanillaLbl", "Hello".encode("utf-16le") + b"\x00\x00", "Self".encode("utf-16le"))])
    mod_a = _mk(
        [
            ("VanillaLbl", "Hello".encode("utf-16le") + b"\x00\x00", "Self".encode("utf-16le")),
            ("SW_Armor", ctrl + "Ordon Tunic".encode("utf-16le") + b"\x00\x00", "Npc_SW".encode("utf-16le")),
        ]
    )
    mod_b = _mk(
        [
            ("VanillaLbl", "Hello".encode("utf-16le") + b"\x00\x00", "Self".encode("utf-16le")),
            ("RP_Armor", "Phantom Cap".encode("utf-16le") + b"\x00\x00", "Npc_RP".encode("utf-16le")),
        ]
    )

    out = parse_msbt(merge_msbt_bytes([mod_a, mod_b], van))
    by_lbl = {e.label: (e.text_raw, e.attr_val) for e in out.entries}
    assert set(by_lbl.keys()) == {"VanillaLbl", "SW_Armor", "RP_Armor"}
    assert by_lbl["SW_Armor"][0] == ctrl + "Ordon Tunic".encode("utf-16le") + b"\x00\x00"
    assert by_lbl["SW_Armor"][1] == "Npc_SW".encode("utf-16le")
    assert by_lbl["RP_Armor"][1] == "Npc_RP".encode("utf-16le")


def test_merge_bfevfl_chains_resident_subflows_and_preserves_entry_points() -> None:
    import io
    import evfl
    from evfl.common import make_index
    from zelda_mod_converter.bfevfl_merge import merge_bfevfl_bytes

    def _make_demo(extra_subflow: tuple[str, str, str] | None = None, extra_ep: str | None = None) -> bytes:
        ef = evfl.EventFlow()
        ef.name = "Demo025_0"
        fc = evfl.Flowchart()
        fc.name = "Demo025_0"
        e8 = evfl.Event()
        e8.name = "Event8"
        d8 = evfl.event.SubFlowEvent()
        d8.res_flowchart_name = "AocResident"
        d8.entry_point_name = "Run"
        e9 = evfl.Event()
        e9.name = "Event9"
        d9 = evfl.event.SubFlowEvent()
        d9.res_flowchart_name = "Aoc2Resident"
        d9.entry_point_name = "Run"
        d8.nxt = make_index(e9)
        e8.data = d8
        e9.data = d9
        fc.events.extend([e8, e9])
        if extra_subflow is not None:
            ename, fname, epname = extra_subflow
            ex = evfl.Event()
            ex.name = ename
            dx = evfl.event.SubFlowEvent()
            dx.res_flowchart_name = fname
            dx.entry_point_name = epname
            ex.data = dx
            d9.nxt = make_index(ex)
            fc.events.append(ex)
        ep = evfl.EntryPoint("Demo025_0")
        ep.main_event = make_index(e8)
        fc.entry_points.append(ep)
        if extra_ep is not None:
            ep2 = evfl.EntryPoint(extra_ep)
            ep2.main_event = make_index(fc.events[-1])
            fc.entry_points.append(ep2)
        ef.flowchart = fc
        buf = io.BytesIO()
        ef.write(buf)
        return buf.getvalue()

    van = _make_demo()
    mod_a = _make_demo(("Event10", "Aoc3Resident", "CheckLabourHeroRun"), extra_ep="SecondWindInit")
    mod_b = _make_demo(("PhantomGanonWhisper_Run", "PhantomGanonWhisper", "Run"))

    merged = merge_bfevfl_bytes([mod_a, mod_b], van)
    out_ef = evfl.EventFlow()
    out_ef.read(merged)
    fc = out_ef.flowchart
    assert fc is not None
    assert {ep.name for ep in fc.entry_points} == {"Demo025_0", "SecondWindInit"}
    emap = {e.name: e for e in fc.events}
    chain = []
    cur = emap["Event8"]
    while cur is not None:
        chain.append((cur.name, cur.data.res_flowchart_name))
        cur = cur.data.nxt.v
    assert chain == [
        ("Event8", "AocResident"),
        ("Event9", "Aoc2Resident"),
        ("Event10", "Aoc3Resident"),
        ("PhantomGanonWhisper_Run", "PhantomGanonWhisper"),
    ]


def test_merge_blal_unions_sorted_hashes() -> None:
    import struct
    from zelda_mod_converter.merger import _merge_blal_bytes, _parse_blal

    def _blal(vals: list[int]) -> bytes:
        s = sorted(vals)
        return struct.pack("<4sHHI", b"BLAL", 0xFEFF, 1, len(s)) + struct.pack(f"<{len(s)}I", *s)

    van = _blal([100, 200, 300])
    mod_a = _blal([100, 200, 300, 500])
    mod_b = _blal([100, 200, 300, 150, 900])
    out = _merge_blal_bytes([mod_a, mod_b], van)
    assert _parse_blal(out) == {100, 150, 200, 300, 500, 900}


def test_three_way_merge_preserves_positional_schema_and_level_tables() -> None:
    from zelda_mod_converter.merge import three_way_merge

    base = [{"AttackUp": [{"special": False}, {"values": [{"val": 1.2}, {"val": 1.3}, {"val": 1.5}]}]}]
    mod_a = [{"AttackUp": [{"special": True}, {"values": [{"val": 1.25}, {"val": 1.3}, {"val": 1.5}]}]}]
    mod_b = [{"AttackUp": [{"special": False}, {"values": [{"val": 1.2}, {"val": 1.3}, {"val": 1.75}]}]}]

    m1, _ = three_way_merge(base, mod_a, base)
    m2, _ = three_way_merge(base, mod_b, m1)
    assert len(m2) == 1
    atk = m2[0]["AttackUp"]
    assert len(atk) == 2
    assert atk[0] == {"special": True}
    assert atk[1]["values"] == [{"val": 1.25}, {"val": 1.3}, {"val": 1.75}]


def test_merge_switch_mods_preserves_exefs_files(tmp_path: Path) -> None:
    mod_a = tmp_path / "mod_a"
    (mod_a / "romfs" / "Model").mkdir(parents=True)
    (mod_a / "romfs" / "Model" / "A.bin").write_bytes(b"A")
    (mod_a / "exefs").mkdir(parents=True)
    (mod_a / "exefs" / "subsdk9").write_bytes(b"NSO0_SUBSDK9_A")
    (mod_a / "exefs" / "main.npdm").write_bytes(b"META_A")

    mod_b = tmp_path / "mod_b.zip"
    with zipfile.ZipFile(mod_b, "w") as zf:
        zf.writestr("romfs/Model/B.bin", b"B")
        zf.writestr("exefs/main.npdm", b"META_B")
        zf.writestr("exefs/1.5.0.pchtxt", "@nsobid-1234\n")

    res = merge_switch_mods(
        [mod_a, mod_b],
        output_dir=tmp_path / "out",
        merged_name="exefs_merge",
        dumps_config_path=tmp_path / "missing.toml",
    )
    assert res.validation_passed, res.validation_issues
    assert any("Multiple mods supply exefs/main.npdm" in w for w in res.warnings)
    with zipfile.ZipFile(res.output_zip_path, "r") as zf:
        assert zf.read("exefs/subsdk9") == b"NSO0_SUBSDK9_A"
        assert zf.read("exefs/main.npdm") == b"META_B"
        assert zf.read("exefs/1.5.0.pchtxt") == b"@nsobid-1234\n"


def test_merge_msbt_never_deletes_vanilla_dlc_labels_from_old_mod() -> None:
    from zelda_mod_converter.msbt_merge import MsbtEntry, MsbtFile, merge_msbt_bytes, parse_msbt, serialize_msbt

    def _mk(items: list[tuple[str, str]]) -> bytes:
        return serialize_msbt(
            MsbtFile(
                encoding=1,
                version=3,
                num_buckets=7,
                has_atr1=False,
                atr_size=0,
                atr_is_str_pool=False,
                entries=[MsbtEntry(lbl, txt.encode("utf-16le") + b"\x00\x00", None) for lbl, txt in items],
            )
        )

    # Vanilla 1.5.0 Title_00.msbt has Master Mode labels (0009, 0010, T_DummyText_00)
    van = _mk([("0000", "Continue"), ("0009", "Play in Master Mode"), ("0010", "Play in Normal Mode"), ("T_DummyText_00", "Master Mode")])
    # Old 1.0.0 mod only has 0000 (omits all DLC/Master Mode labels)
    old_mod = _mk([("0000", "Continue (Mod)"), ("ModCustom", "Custom")])

    # Single-mod merge AND multi-mod merge must BOTH preserve vanilla Master Mode labels!
    out1 = parse_msbt(merge_msbt_bytes([old_mod], van))
    lbls1 = {e.label: e.text_raw.decode("utf-16le").rstrip("\x00") for e in out1.entries}
    assert lbls1["0000"] == "Continue (Mod)"
    assert lbls1["0009"] == "Play in Master Mode"
    assert lbls1["0010"] == "Play in Normal Mode"
    assert lbls1["T_DummyText_00"] == "Master Mode"
    assert lbls1["ModCustom"] == "Custom"

    mod2 = _mk([("0000", "Continue"), ("0009", "Play in Master Mode"), ("0010", "Play in Normal Mode"), ("T_DummyText_00", "Master Mode"), ("OtherMod", "Other")])
    out2 = parse_msbt(merge_msbt_bytes([old_mod, mod2], van))
    lbls2 = {e.label for e in out2.entries}
    assert {"0000", "0009", "0010", "T_DummyText_00", "ModCustom", "OtherMod"} == lbls2


def test_rebuild_rstb_strips_stale_leaked_pack_entries_and_validator_catches_undersized(tmp_path: Path) -> None:
    from zelda_mod_converter.converter import _rebuild_botw_rstb
    from zelda_mod_converter.models import Game, Platform
    from zelda_mod_converter.validator import validate_output_tree

    van_rstb = tmp_path / "van.srsizetable"
    van_rstb.write_bytes(_make_rstb({"Actor/Pack/Link.bactorpack": 4096}))

    out_root = tmp_path / "out_mod"
    romfs = out_root / "romfs"
    dlc_romfs = out_root / "dlc" / "01007EF00011F001" / "romfs"
    (romfs / "Pack").mkdir(parents=True)
    (dlc_romfs / "Pack").mkdir(parents=True)
    (romfs / "System" / "Resource").mkdir(parents=True)

    # Create oversized Pack/Dungeon030.pack & DLC Pack/AocMainField.pack on disk
    (romfs / "Pack" / "Dungeon030.pack").write_bytes(_make_sarc({"Map/Test.bin": b"X" * 20_000}))
    (dlc_romfs / "Pack" / "AocMainField.pack").write_bytes(_make_sarc({"Map/MainField/A-1.bin": b"Y" * 10_000}))

    # Seed an existing mod RSTB containing stale undersized .pack entries
    out_rstb = romfs / "System" / "Resource" / "ResourceSizeTable.product.srsizetable"
    out_rstb.write_bytes(
        _make_rstb(
            {
                "Pack/Dungeon030.pack": 512,
                "Aoc/0010/Pack/AocMainField.pack": 512,
                "Actor/Pack/Link.bactorpack": 4096,
            }
        )
    )
    # Validator MUST catch those undersized .pack RSTB entries before rebuild!
    bad_rep = validate_output_tree(out_root, Game.BOTW, Platform.SWITCH)
    assert not bad_rep.passed
    assert any("Dungeon030.pack" in i for i in bad_rep.issues)
    assert any("AocMainField.pack" in i for i in bad_rep.issues)

    # Rebuild MUST strip leaked .pack entries (matching vanilla) and pass validation!
    _rebuild_botw_rstb(romfs, van_rstb, out_rstb, big_endian=False, dlc_romfs_dir=dlc_romfs, merge_existing_rstb=True)
    rt = rstb.ResourceSizeTable(bytes(oead.yaz0.decompress(out_rstb.read_bytes())), be=False)
    assert not rt.is_in_table("Pack/Dungeon030.pack")
    assert not rt.is_in_table("Aoc/0010/Pack/AocMainField.pack")
    good_rep = validate_output_tree(out_root, Game.BOTW, Platform.SWITCH)
    assert good_rep.passed, good_rep.issues


def test_canonicalize_botw_switch_romfs_dir_case() -> None:
    from zelda_mod_converter.converter import _remap_rel_path, canonicalize_botw_switch_romfs_rel
    from zelda_mod_converter.models import Platform

    assert canonicalize_botw_switch_romfs_rel("model/Armor_021.Tex.sbfres") == "Model/Armor_021.Tex.sbfres"
    assert canonicalize_botw_switch_romfs_rel("actor/pack/Link.sbactorpack") == "Actor/Pack/Link.sbactorpack"
    assert canonicalize_botw_switch_romfs_rel("ui/stockitem/Test.sbitemico") == "UI/StockItem/Test.sbitemico"
    assert (
        _remap_rel_path("01007EF00011E000/romfs/model/Armor_021.Tex.sbfres", Platform.SWITCH, Platform.SWITCH)
        == "romfs/Model/Armor_021.Tex.sbfres"
    )


def test_merge_map_smubin_remaps_colliding_custom_hashids_preserving_links() -> None:
    from zelda_mod_converter.merger import _merge_byml_bytes

    def _mubin(objs: list[dict]) -> bytes:
        doc = oead.byml.Hash({"Objs": oead.byml.Array([oead.byml.Hash(o) for o in objs]), "Rails": oead.byml.Array([])})
        return bytes(oead.yaz0.compress(bytes(oead.byml.to_binary(doc, False, 2))))

    def _vec(x: float, y: float, z: float) -> oead.byml.Array:
        return oead.byml.Array([oead.F32(x), oead.F32(y), oead.F32(z)])

    van = _mubin([{"HashId": oead.U32(100), "UnitConfigName": "Tree_A", "Translate": _vec(0.0, 0.0, 0.0)}])
    # Mod A (Relics) adds custom EventTag at colliding HashId 0xfffd4954
    mod_a = _mubin([
        {"HashId": oead.U32(100), "UnitConfigName": "Tree_A", "Translate": _vec(0.0, 0.0, 0.0)},
        {"HashId": oead.U32(0xFFFD4954), "UnitConfigName": "EventTag", "Translate": _vec(10.0, 0.0, 0.0)},
    ])
    # Mod B (Rebuild Hyrule) independently adds LinkTagAnd at the SAME HashId 0xfffd4954 + another obj linking to it
    mod_b = _mubin([
        {"HashId": oead.U32(100), "UnitConfigName": "Tree_A", "Translate": _vec(0.0, 0.0, 0.0)},
        {"HashId": oead.U32(0xFFFD4954), "UnitConfigName": "LinkTagAnd", "Translate": _vec(99.0, 0.0, 0.0)},
        {
            "HashId": oead.U32(0xFFFD4955),
            "UnitConfigName": "Area",
            "Translate": _vec(99.0, 0.0, 0.0),
            "LinksToObj": oead.byml.Array([oead.byml.Hash({"DefinitionName": "BasicSig", "DestUnitHashId": oead.U32(0xFFFD4954)})]),
        },
    ])

    out = _merge_byml_bytes([mod_a, mod_b], van, inner_name="Map/MainField/E-6/E-6_Static.smubin")
    doc = oead.byml.from_binary(bytes(oead.yaz0.decompress(out)))
    by_unit = {str(o["UnitConfigName"]): o for o in doc["Objs"]}
    assert set(by_unit.keys()) == {"Tree_A", "EventTag", "LinkTagAnd", "Area"}
    # Relics' EventTag keeps 0xfffd4954; Rebuild Hyrule's LinkTagAnd was remapped AND Area's link updated to match!
    assert int(by_unit["EventTag"]["HashId"]) == 0xFFFD4954
    remapped_id = int(by_unit["LinkTagAnd"]["HashId"])
    assert remapped_id != 0xFFFD4954
    assert int(by_unit["Area"]["LinksToObj"][0]["DestUnitHashId"]) == remapped_id


def test_merge_switch_mods_folds_loose_dlc_statics_into_aocmainfield_pack(tmp_path: Path) -> None:
    def _mubin(objs: list[tuple[int, str]]) -> bytes:
        doc = oead.byml.Hash(
            {
                "Objs": oead.byml.Array([oead.byml.Hash({"HashId": oead.U32(h), "UnitConfigName": n}) for h, n in objs]),
                "Rails": oead.byml.Array([]),
            }
        )
        return bytes(oead.yaz0.compress(bytes(oead.byml.to_binary(doc, False, 2))))

    van_base = tmp_path / "van_base" / "romfs"
    van_dlc = tmp_path / "van_dlc" / "01007EF00011F001" / "romfs"
    (van_base / "System" / "Resource").mkdir(parents=True)
    (van_dlc / "Pack").mkdir(parents=True)
    (van_base / "System" / "Resource" / "ResourceSizeTable.product.srsizetable").write_bytes(_make_rstb({}))
    van_d6 = _mubin([(100, "VanillaObj")])
    (van_dlc / "Pack" / "AocMainField.pack").write_bytes(_make_sarc({"Map/MainField/D-6/D-6_Static.smubin": van_d6}))

    cfg = tmp_path / "dumps.toml"
    cfg.write_text(
        f'[botw.switch."1.5.0"]\nromfs = "{van_base.as_posix()}"\ndlc_romfs = "{van_dlc.as_posix()}"\n',
        encoding="utf-8",
    )

    # Mod A ships AocMainField.pack with SecondWindObj
    mod_a = tmp_path / "mod_a.zip"
    with zipfile.ZipFile(mod_a, "w") as zf:
        zf.writestr(
            "dlc/01007EF00011F001/romfs/Pack/AocMainField.pack",
            _make_sarc({"Map/MainField/D-6/D-6_Static.smubin": _mubin([(100, "VanillaObj"), (200, "SecondWindObj")])}),
        )

    # Mod B (like Relics) ships ONLY a loose DLC D-6_Static.smubin with DecideNewGamePlus
    mod_b = tmp_path / "mod_b.zip"
    with zipfile.ZipFile(mod_b, "w") as zf:
        zf.writestr(
            "dlc/01007EF00011F001/romfs/Map/MainField/D-6/D-6_Static.smubin",
            _mubin([(100, "VanillaObj"), (300, "DecideNewGamePlus")]),
        )

    res = merge_switch_mods([mod_a, mod_b], output_dir=tmp_path / "out", merged_name="fold_test", dumps_config_path=cfg)
    assert res.validation_passed, res.validation_issues
    with zipfile.ZipFile(res.output_zip_path, "r") as zf:
        amf = oead.Sarc(zf.read("dlc/01007EF00011F001/romfs/Pack/AocMainField.pack"))
        d6_in_pack = oead.byml.from_binary(bytes(oead.yaz0.decompress(bytes(amf.get_file("Map/MainField/D-6/D-6_Static.smubin").data))))
        names = {str(o["UnitConfigName"]) for o in d6_in_pack["Objs"]}
        assert names == {"VanillaObj", "SecondWindObj", "DecideNewGamePlus"}













