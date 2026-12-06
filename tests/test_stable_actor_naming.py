import contextlib
import os
import re
import tempfile
import unittest

import create_release_zip
import mw_memory
from sentient_core import name_generator


_NUMERIC_FALLBACK_RE = re.compile(r"\s+\d+(?:\s*\([^()]+\))?$")


@contextlib.contextmanager
def _in_temp_dir():
    previous = os.getcwd()
    with tempfile.TemporaryDirectory() as tmp:
        os.chdir(tmp)
        try:
            yield tmp
        finally:
            os.chdir(previous)


class StableActorNamingTests(unittest.TestCase):
    def test_generic_actor_names_are_persistent_cultural_and_unique(self):
        with _in_temp_dir():
            first = mw_memory.get_clean_name_for_display(
                "world_seyda_neen", "guard_01", "Guard", race="dunmer", role="guard"
            )
            same = mw_memory.get_clean_name_for_display(
                "world_seyda_neen", "guard_01", "Guard", race="nord", role="soldier"
            )
            second = mw_memory.get_clean_name_for_display(
                "world_seyda_neen", "guard_02", "Guard", race="dunmer", role="guard"
            )
            self.assertEqual(first, same)
            self.assertNotEqual(first.casefold(), second.casefold())
            self.assertNotEqual(first.casefold(), "guard")
            self.assertTrue(first.endswith(" (Guard)"), f"Expected '(Guard)' suffix, got: {first}")
            self.assertTrue(second.endswith(" (Guard)"), f"Expected '(Guard)' suffix, got: {second}")

            # MWSE instance-number cleanup ("Guard 3" -> "<Name> (Guard)")
            mwse_guard = mw_memory.get_clean_name_for_display(
                "world_seyda_neen", "guard_03", "Guard 3", race="imperial", role="citizen"
            )
            mwse_ord = mw_memory.get_clean_name_for_display(
                "world_seyda_neen", "ord_02", "Ordinator 2", race="dunmer", role="citizen"
            )
            mwse_imp = mw_memory.get_clean_name_for_display(
                "world_seyda_neen", "imp_01", "Imperial Guard 1", race="imperial", role="guard"
            )
            self.assertTrue(mwse_guard.endswith(" (Guard)"), mwse_guard)
            self.assertNotIn("Guard 3", mwse_guard)
            self.assertTrue(mwse_ord.endswith(" (Ordinator)"), mwse_ord)
            self.assertNotIn("Ordinator 2", mwse_ord)
            self.assertTrue(mwse_imp.endswith(" (Imperial Guard)"), mwse_imp)
            self.assertNotIn("Imperial Guard 1", mwse_imp)

            # Never double-append role parentheses
            self.assertEqual(
                name_generator.format_generic_display_name(mwse_guard, "Guard 3", "guard"),
                mwse_guard,
            )

    def test_openmw_instance_id_separation_and_persistence(self):
        with _in_temp_dir():
            self.assertEqual(
                name_generator.canonical_generic_entity_key(
                    "imperial guard", "1_101", is_generic=True
                ),
                "imperial guard#1_101",
            )
            self.assertEqual(
                name_generator.canonical_generic_entity_key(
                    "imperial guard#1_101", "1_101", is_generic=True
                ),
                "imperial guard#1_101",
            )
            self.assertEqual(
                name_generator.canonical_generic_entity_key(
                    "fargoth", "1_55", is_generic=False
                ),
                "fargoth",
            )

            guard_a = mw_memory.get_clean_name_for_display(
                "world_openmw_seyda",
                "imperial guard",
                "Imperial Guard",
                race="Imperial",
                role="guard",
                gender="male",
                instance_id="1_101",
            )
            guard_b = mw_memory.get_clean_name_for_display(
                "world_openmw_seyda",
                "imperial guard",
                "Imperial Guard",
                race="Imperial",
                role="guard",
                gender="male",
                instance_id="1_102",
            )
            guard_a_again = mw_memory.get_clean_name_for_display(
                "world_openmw_seyda",
                "imperial guard",
                "Imperial Guard",
                race="Dunmer",
                role="soldier",
                gender="female",
                instance_id="1_101",
            )
            self.assertEqual(guard_a, guard_a_again)
            self.assertNotEqual(guard_a.casefold(), guard_b.casefold())
            self.assertTrue(guard_a.endswith(" (Imperial Guard)"), guard_a)
            self.assertTrue(guard_b.endswith(" (Imperial Guard)"), guard_b)

    def test_inherited_parent_save_names_do_not_vanish(self):
        with _in_temp_dir():
            child_world = "world_player_day2"
            db = mw_memory.open_db(child_world)
            self.assertIsNotNone(db)
            try:
                db.execute(
                    "INSERT INTO character_names(world_id, id, name) VALUES (?,?,?)",
                    ("world_player_day1", "imperial guard#1_205", "Cassian Valerius (Imperial Guard)"),
                )
                db.commit()
            finally:
                db.close()

            inherited = mw_memory.get_clean_name_for_display(
                child_world,
                "imperial guard",
                "Imperial Guard",
                race="Imperial",
                role="guard",
                instance_id="1_205",
            )
            self.assertEqual(inherited, "Cassian Valerius (Imperial Guard)")

            # When the child world has its own override row, current world_id wins.
            db = mw_memory.open_db(child_world)
            try:
                db.execute(
                    "INSERT INTO character_names(world_id, id, name) VALUES (?,?,?)",
                    (child_world, "imperial guard#1_205", "Marcellus Corvus (Imperial Guard)"),
                )
                db.commit()
            finally:
                db.close()

            current = mw_memory.get_clean_name_for_display(
                child_world,
                "imperial guard",
                "Imperial Guard",
                race="Imperial",
                role="guard",
                instance_id="1_205",
            )
            self.assertEqual(current, "Marcellus Corvus (Imperial Guard)")

    def test_all_ten_playable_races_gender_routing_and_non_humanoid_isolation(self):
        non_humanoid_names = {
            name.casefold()
            for pool in name_generator.NON_HUMANOID_POOLS.values()
            for name in pool
        }

        race_variants = [
            ("Dark Elf", "dunmer"),
            ("Imperial", "imperial"),
            ("Nord", "nord"),
            ("High Elf", "altmer"),
            ("Wood Elf", "bosmer"),
            ("Breton", "breton"),
            ("Redguard", "redguard"),
            ("Orc", "orc"),
            ("Argonian", "argonian"),
            ("Khajiit", "khajiit"),
        ]

        for raw_race, canonical in race_variants:
            self.assertEqual(name_generator.normalize_race(raw_race), canonical)
            for gender in ("male", "female"):
                generated = name_generator.generate_lore_name(
                    f"race_test|{canonical}|{gender}|1",
                    race=raw_race,
                    gender=gender,
                    role="guard",
                    base_name="Guard",
                    append_role=True,
                )
                self.assertTrue(generated.endswith(" (Guard)"), generated)
                base_only = generated[: -len(" (Guard)")]
                self.assertNotIn(base_only.casefold(), non_humanoid_names)
                self.assertIsNone(_NUMERIC_FALLBACK_RE.search(base_only), generated)

        # Orc strict male gro- vs female gra- routing
        for i in range(40):
            male_orc = name_generator.generate_lore_name(
                f"orc_m_{i}", race="Orc", gender="male", append_role=False
            )
            female_orc = name_generator.generate_lore_name(
                f"orc_f_{i}", race="Orsimer", gender="female", append_role=False
            )
            self.assertIn(" gro-", male_orc)
            self.assertNotIn(" gra-", male_orc)
            self.assertIn(" gra-", female_orc)
            self.assertNotIn(" gro-", female_orc)

        # Khajiit Ta'agra apostrophe prefixes
        for i in range(40):
            for gender in ("male", "female"):
                khajiit = name_generator.generate_lore_name(
                    f"khajiit_{gender}_{i}", race="Khajiit", gender=gender, append_role=False
                )
                self.assertIn("'", khajiit)
                self.assertTrue(
                    any(khajiit.startswith(prefix) for prefix in name_generator.KHAJIIT_PREFIXES),
                    khajiit,
                )

        # Imperial guard must NEVER receive creature/non-humanoid names like "Duskmaw"
        for i in range(100):
            imp = name_generator.generate_lore_name(
                f"imp_guard_{i}",
                race="Imperial",
                gender="male" if i % 2 == 0 else "female",
                base_name="Imperial Guard",
                append_role=True,
            )
            personal = imp.rsplit(" (", 1)[0]
            self.assertNotEqual(personal.casefold(), "duskmaw")
            self.assertNotIn(personal.casefold(), non_humanoid_names)

        # Non-humanoid categories still work when explicitly non-humanoid
        for cat in ("creature", "ghost", "undead", "robot", "automaton", "construct", "daedra"):
            nh_name = name_generator.generate_lore_name(
                f"nh_{cat}", race=cat, append_role=False
            )
            self.assertTrue(nh_name)
            self.assertIsNone(_NUMERIC_FALLBACK_RE.search(nh_name), nh_name)

    def test_zero_collision_with_canon_morrowind_npcs(self):
        canon = name_generator.get_canon_excluded_names()
        for famous in ("fargoth", "arrille", "caius cosades", "divayth fyr", "jiub", "socucius ergalla"):
            self.assertIn(famous, canon)
        # Generic titles must NOT be treated as named canon NPCs
        for generic_title in ("guard", "ordinator", "dreamer", "smuggler"):
            self.assertNotIn(generic_title, canon)

        # Canon named NPCs pass through get_clean_name_for_display completely untouched
        with _in_temp_dir():
            for npc_id, npc_name, race in (
                ("fargoth", "Fargoth", "Wood Elf"),
                ("caius cosades", "Caius Cosades", "Imperial"),
                ("divayth fyr", "Divayth Fyr", "Dark Elf"),
                ("arrille", "Arrille", "High Elf"),
                ("imsin the dreamer", "Imsin the Dreamer", "Imperial"),
                ("miner arobar", "Miner Arobar", "Dark Elf"),
            ):
                resolved = mw_memory.get_clean_name_for_display(
                    "world_canon_check", npc_id, npc_name, race=race
                )
                self.assertEqual(resolved, npc_name)

        # Generate 660 names across all 10 playable races (heavy Bosmer check too)
        for race in name_generator.PLAYABLE_RACES:
            used: set[str] = set()
            count = 120 if race == "bosmer" else 60
            for idx in range(count):
                generated = name_generator.generate_lore_name(
                    f"canon_check|{race}|{idx}",
                    race=race,
                    gender="male" if idx % 2 == 0 else "female",
                    used_names=used,
                    append_role=False,
                )
                self.assertNotIn(generated.casefold(), canon, f"Canon collision for {race}: {generated}")
                self.assertNotEqual(generated.casefold(), "fargoth")
                used.add(generated)

    def test_250_dunmer_guards_unique_without_numeric_suffixes(self):
        with _in_temp_dir():
            assigned: list[str] = []
            canon = name_generator.get_canon_excluded_names()
            for idx in range(250):
                display = mw_memory.get_clean_name_for_display(
                    "world_vivec_mega",
                    f"redoran_guard_{idx:03d}",
                    "Guard",
                    race="Dark Elf",
                    role="guard",
                    gender="male" if idx % 2 == 0 else "female",
                    instance_id=f"1_{idx}",
                )
                self.assertTrue(display.endswith(" (Guard)"), display)
                personal = display[: -len(" (Guard)")]
                self.assertIsNone(_NUMERIC_FALLBACK_RE.search(personal), display)
                self.assertNotIn(personal.casefold(), canon)
                assigned.append(display)

            self.assertEqual(len(assigned), 250)
            self.assertEqual(len({name.casefold() for name in assigned}), 250)

    def test_procedural_syllable_fallback_produces_clean_names_when_pool_exhausted(self):
        # Exhaust the creature curated pool completely (28 direct + 380 part combos + procedural)
        used: set[str] = set()
        for idx in range(440):
            generated = name_generator.generate_lore_name(
                f"exhaust_creature_{idx}",
                race="creature",
                used_names=used,
                append_role=False,
            )
            self.assertNotIn(generated.casefold(), {u.casefold() for u in used})
            self.assertIsNone(_NUMERIC_FALLBACK_RE.search(generated), generated)
            used.add(generated)

        # Directly verify procedural syllable synthesis across all 10 playable races
        canon = name_generator.get_canon_excluded_names()
        for race in name_generator.PLAYABLE_RACES:
            for gender in ("male", "female"):
                synthesized = name_generator._synthesize_procedural_name(race, gender, f"seed_{race}", 0)
                self.assertTrue(synthesized.strip())
                self.assertIsNone(_NUMERIC_FALLBACK_RE.search(synthesized), synthesized)
                self.assertNotIn(synthesized.casefold(), canon)
                if race == "orc":
                    self.assertIn(" gro-" if gender == "male" else " gra-", synthesized)
                if race == "khajiit":
                    self.assertIn("'", synthesized)

    def test_generic_detection_covers_morrowind_roles_and_release_bundle(self):
        for generic in (
            "Guard", "Guard 3", "Imperial Guard", "Imperial Guard 1",
            "Redoran Guard", "Hlaalu Guard", "Telvanni Guard",
            "Ordinator", "Ordinator 2", "High Ordinator", "Buoyant Armiger",
            "Dark Brotherhood Assassin", "Camonna Tong", "Morag Tong",
            "Slave", "Dreamer", "Sleeper", "Smuggler", "Bandit", "Citizen",
            "Ashlander", "Caravaner", "Shipmaster", "Gondolier",
        ):
            self.assertTrue(name_generator.is_generic_actor_name(generic), generic)

        self.assertTrue(name_generator.is_generic_actor_name("Custom Mod Patrol", db_count=2))
        self.assertFalse(name_generator.is_generic_actor_name("Fargoth"))
        self.assertFalse(name_generator.is_generic_actor_name("Caius Cosades"))
        self.assertFalse(name_generator.is_generic_actor_name("Imsin the Dreamer"))
        self.assertFalse(name_generator.is_generic_actor_name("Miner Arobar"))
        self.assertFalse(name_generator.is_generic_actor_name("Cassian Valerius (Guard)"))

        bundled = {src for src, _ in create_release_zip.FILES_TO_PACK}
        self.assertIn("sentient_core/name_generator.py", bundled)

    def test_all_esm_creatures_and_modded_content_parity(self):
        import csv
        from pathlib import Path

        repo_root = Path(__file__).resolve().parents[1]
        creatures_csv = repo_root / "data" / "esm_creatures.csv"
        npcs_csv = repo_root / "data" / "esm_npcs.csv"

        # 1. Generic Morrowind / Tribunal / Bloodmoon creatures must be detected & classified cleanly
        generic_samples = [
            ("cliff racer", "Cliff Racer", "creature"),
            ("cliff racer_blighted", "Blighted Cliff Racer", "creature"),
            ("nix-hound blighted", "Blighted Nix-Hound", "creature"),
            ("mudcrab", "Mudcrab", "creature"),
            ("guar_pack", "Pack Guar", "creature"),
            ("netch_betty", "Betty Netch", "creature"),
            ("kwama warrior shurdan", "Blighted Kwama Warrior", "creature"),
            ("rat_telvanni_unique", "Telvanni Sewer Rat", "creature"),
            ("ancestor_ghost", "Ancestor Ghost", "ghost"),
            ("dwarven ghost", "Dwarven Spectre", "ghost"),
            ("gateway_haunt", "Gateway Haunt", "ghost"),
            ("skeleton champion", "Skeleton Champion", "undead"),
            ("bonelord", "Bonelord", "undead"),
            ("Bonewalker_Greater", "Greater Bonewalker", "undead"),
            ("ash_ghoul", "Ash Ghoul", "undead"),
            ("corprus_stalker", "Corprus Stalker", "undead"),
            ("lich", "Lich", "undead"),
            ("draugr", "draugr", "undead"),
            ("dremora_lord", "Dremora Lord", "daedra"),
            ("golden saint", "Golden Saint", "daedra"),
            ("winged twilight", "Winged Twilight", "daedra"),
            ("atronach_frost", "Frost  Atronach", "daedra"),
            ("atronach_frost_BM", "Dire Frost Atronach", "daedra"),
            ("scamp", "Scamp", "daedra"),
            ("centurion_steam", "Steam Centurion", "robot"),
            ("centurion_steam_advance", "Advanced Steam Centurion", "robot"),
            ("fabricant_hulking", "Hulking Fabricant", "robot"),
            ("BM_ice_troll_tough", "Fearsome Grahl", "creature"),
            ("BM_spriggan", "Spriggan", "creature"),
            ("goblin_footsoldier", "Goblin Footsoldier", "creature"),
        ]
        for cid, cname, expected_cat in generic_samples:
            self.assertTrue(
                name_generator.is_generic_actor_name(cname, entity_type="Creature"),
                f"Expected generic creature: {cname}",
            )
            self.assertEqual(
                name_generator.classify_creature_category(f"{cid} {cname}"),
                expected_cat,
                f"Wrong subtype for {cname}",
            )

        # 2. Unique named canon bosses/gods/pets MUST NEVER be renamed (even with db_count=2!)
        unique_creatures = [
            "Vivec",
            "Almalexia",
            "Dagoth Ur",
            "Dagoth Gares",
            "Dagoth Velos",
            "Yagrum Bagarn",
            "Creeper",
            "Hircine",
            "Hircine's Aspect of Guile",
            "Karstaag",
            "Heart of Lorkhan",
            "Imperfect",
            "Staada",
            "Krazzt",
            "Anhaedra",
            "Barilzar",
            "Beldoh the Undying",
            "Dahrk Mezalf",
            "Draugr Lord Aesliip",
            "Gedna Relvel",
            "Ghost of Galos Heleran",
            "Wraith of Sul-Senipul",
            "Lord Dregas Volar",
            "Molag Grunda",
            "Menta Na",
            "Hrelvesuu",
            "Radac Stungnthumz",
            "Warchief Durgoc",
            "Warchief Kurog",
            "Old Blue Fin",
            "Rollie the Guar",
            "Corky",
            "The White Guar",
            "The Udyrfrykte",
            "The Swimmer",
            "The Good Beast",
            "Tarvyn's Guar",
            "Ettiene of Glenmoril Wyrd",
        ]
        for u_name in unique_creatures:
            self.assertFalse(
                name_generator.is_generic_actor_name(u_name, db_count=2, entity_type="Creature"),
                f"Unique canon creature must NOT be treated as generic: {u_name}",
            )

        # 3. Sweep ALL 432 rows of data/esm_creatures.csv: every living non-unique creature is generic
        if creatures_csv.is_file():
            with creatures_csv.open("r", encoding="utf-8", errors="ignore", newline="") as handle:
                for row in csv.DictReader(handle):
                    cname = " ".join(str(row.get("name") or "").split())
                    if not cname:
                        continue
                    low = cname.casefold()
                    if low.startswith("dead ") or low == "skeletal corpse":
                        self.assertFalse(name_generator.is_generic_actor_name(cname, entity_type="Creature"), cname)
                    elif name_generator.is_unique_canon_creature(cname):
                        self.assertFalse(name_generator.is_generic_actor_name(cname, db_count=2, entity_type="Creature"), cname)
                    else:
                        self.assertTrue(
                            name_generator.is_generic_actor_name(cname, entity_type="Creature"),
                            f"Missed ESM creature: {cname} ({row.get('creature_id')})",
                        )

        # 4. Modded creatures, undead, Daedra, constructs, and modded generic NPCs
        self.assertTrue(name_generator.is_generic_actor_name("Swamp Troll", entity_type="Creature"))
        self.assertTrue(name_generator.is_generic_actor_name("Xivilai Ravager", entity_type="Creature", creature_type="Daedra"))
        self.assertEqual(name_generator.classify_creature_category("tr_xivilai_01 Xivilai Ravager", creature_type="Daedra"), "daedra")
        self.assertTrue(name_generator.is_generic_actor_name("Ayleid Lich", entity_type="Creature", creature_type="Undead"))
        self.assertEqual(name_generator.classify_creature_category("pc_ayleid_lich Ayleid Lich", creature_type="Undead"), "undead")
        # Totally invented modded undead name with authoritative creature_type="Undead"
        self.assertEqual(name_generator.classify_creature_category("mod_kragmor_01 Kragmor Hollow", creature_type="Undead"), "undead")
        self.assertTrue(name_generator.is_generic_actor_name("Bone Golem", entity_type="Creature"))
        self.assertEqual(name_generator.classify_creature_category("mod_bone_golem Bone Golem"), "robot")
        self.assertTrue(name_generator.is_generic_actor_name("Indoril Watchman", entity_type="NPC"))
        self.assertTrue(name_generator.is_generic_actor_name("Abacean Pirate", entity_type="NPC"))
        # Unique modded boss / pet / NPC must NOT be renamed
        self.assertFalse(name_generator.is_generic_actor_name("Malphas the Undying", entity_type="Creature"))
        self.assertFalse(name_generator.is_generic_actor_name("Barenziah's Guar", entity_type="Creature"))
        self.assertFalse(name_generator.is_generic_actor_name("Tervyn Indoril", entity_type="NPC"))

        # 5. Zero false positives on famous named NPCs in esm_npcs.csv (and sanity check multi-word named NPCs)
        if npcs_csv.is_file():
            with npcs_csv.open("r", encoding="utf-8", errors="ignore", newline="") as handle:
                rows = list(csv.DictReader(handle))
            false_positives = []
            for row in rows:
                nname = " ".join(str(row.get("name") or "").split())
                nid = str(row.get("npc_id") or "").lower()
                if not nname or " " not in nname:
                    continue
                probe = f"{nid} {nname.lower()}"
                # Skip real vanilla generic multi-word NPC titles
                if any(
                    tok in probe
                    for tok in (
                        "guard", "ordinator", "armiger", "archer", "dreamer", "sleeper",
                        "smuggler", "bandit", "assassin", "db_", "morag", "camonna",
                        "slave", "innocent", "berserker", "reaver", "hag", "hunter",
                        "tracker", "worker", "miner", "lunatic", "wanderer",
                        "necromancer", "dead", "corpse",
                    )
                ):
                    continue
                if name_generator.is_generic_actor_name(nname, entity_type="NPC"):
                    false_positives.append((nid, nname))
            self.assertEqual(false_positives, [], f"Named NPCs falsely matched as generic: {false_positives[:10]}")

        # 6. Subtype-accurate naming & OpenMW instance_id separation for creatures
        with _in_temp_dir():
            g1 = mw_memory.get_clean_name_for_display(
                "world_creature_test", "ancestor_ghost", "Ancestor Ghost",
                race="ghost", role="Undead", gender="creature",
                instance_id="1_501", entity_type="Creature", creature_type="Undead",
            )
            g2 = mw_memory.get_clean_name_for_display(
                "world_creature_test", "ancestor_ghost", "Ancestor Ghost",
                race="ghost", role="Undead", gender="creature",
                instance_id="1_502", entity_type="Creature", creature_type="Undead",
            )
            self.assertTrue(g1.endswith(" (Ancestor Ghost)"), g1)
            self.assertTrue(g2.endswith(" (Ancestor Ghost)"), g2)
            self.assertNotEqual(g1.casefold(), g2.casefold())
            # Frost  Atronach (double space in Morrowind.esm) formats cleanly with single space
            fa = mw_memory.get_clean_name_for_display(
                "world_creature_test", "atronach_frost", "Frost  Atronach",
                race="daedra", role="Daedra", gender="creature",
                instance_id="1_601", entity_type="Creature", creature_type="Daedra",
            )
            self.assertTrue(fa.endswith(" (Frost Atronach)"), fa)
            self.assertNotIn("  ", fa)


if __name__ == "__main__":
    unittest.main()
