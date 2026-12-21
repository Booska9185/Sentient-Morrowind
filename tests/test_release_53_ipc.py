"""Public regressions for 5.3's MO2/OpenMW connection and dialogue language settings."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import mw_ipc
from sentient_core import gameplay


class Connection53Tests(unittest.TestCase):
    def test_legacy_player_speech_is_correlated_without_mutating_existing_ids(self):
        old='{"command": "player_speak", "prompt": "Bonsoir"}'
        new=mw_ipc._correlate_player_speech(old)
        self.assertEqual(json.loads(new)["prompt"], "Bonsoir")
        self.assertTrue(json.loads(new)["request_id"].startswith("speech-"))
        self.assertEqual(mw_ipc._correlate_player_speech(new), new)
        ping='{"command": "ping"}'
        self.assertEqual(mw_ipc._correlate_player_speech(ping), ping)

    def test_openmw_replies_target_the_enabled_mod_path(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            reply=root/"Portable MO2"/"mods"/"Sentient"/"scripts"/"sentient_morrowind"/"ai_response.json"
            reply.parent.mkdir(parents=True)
            reply.write_text("{}",encoding="utf-8")
            log=root/"profile"/"openmw.log"
            log.parent.mkdir()
            log.touch()
            req="5.3-fixture"
            with patch.dict("os.environ", {"SENTIENT_OPENMW_RESPONSE":str(reply),"OPENMW_LOG":str(log)}), \
                 patch.object(mw_ipc, "_request_handler",lambda *_:json.dumps({"reply":"Bonsoir"})):
                self.assertEqual(mw_ipc.find_openmw_log(),str(log))
                mw_ipc._set_active_openmw_req(req)
                try:
                    mw_ipc._run_openmw_payload_sync('{"command":"dialogue"}',req,str(log),"","",False)
                finally:
                    mw_ipc._set_active_openmw_req("")
                self.assertEqual(json.loads(reply.read_text(encoding="utf-8"))["reply"],"Bonsoir")
                self.assertFalse(log.with_name("ai_response.json").exists())

    def test_dialogue_language_does_not_translate_protocol_keywords(self):
        for language in ("Spanish","Russian","Japanese","Chinese (Mandarin)"):
            with self.subTest(language=language), patch.dict("os.environ",{"AI_REPLY_LANGUAGE":language}):
                instruction=gameplay.language_instruction()
                self.assertIn(language,instruction)
                self.assertIn("untranslated",instruction)
