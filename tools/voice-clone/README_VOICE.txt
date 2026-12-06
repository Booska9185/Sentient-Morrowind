SENTIENT MORROWIND - NPC VOICE SERVER (optional)
================================================

Gives NPCs spoken voices cloned from Morrowind's own voice actors (XTTS v2).
Without it the mod works fine with subtitles only.

ONE-TIME SETUP
  1. Open a terminal in your Morrowind folder (File Explorer: click the address bar,
     type cmd, press Enter).
  2. Run:   python tools\voice-clone\setup_voice.py
  3. Type "I accept" when asked about the voice model license (see below).
  4. Wait. It downloads about 3-5 GB, builds voice clips from YOUR game's own voice
     files, and test-loads the voice model. Nothing from the game is shipped with the mod.
  5. Make sure VOICE_OUTPUT_ENABLED=true in .env (or switch on "Spoken NPC voices" in
     the Web Control Panel at http://127.0.0.1:50008).

From then on, just start the game. The mod starts the voice server by itself; voices
begin about 20 seconds after launch, once the voice model has loaded.

YOUR GRAPHICS CARD
  Setup detects it and installs the matching build automatically:
  - NVIDIA (GTX 16xx and newer): fast, about 1 s per line.
  - AMD Radeon RX 6000 / 7000 / 9000 on Windows: GPU via AMD ROCm. On an RX 9070 XT a
    line is ready in about 0.7x the time it takes to speak. Needs a recent Adrenalin driver.
  - Anything else: runs on the CPU, about 10 s per line.
  The strongest GPU is picked automatically, so a CPU's built-in graphics never win.
  To force one: setup_voice.py --device nvidia|amd|cpu   (AMD: --amd-arch gfx1201, etc.)

VOICES
  speakers\ holds one clip per voice: mw_<race>_<m|f>.wav, mw_npc_<name>.wav for NPCs
  with their own voiced lines, and unique characters (mw_vivec.wav, mw_dagoth_ur.wav...).
  Add your own clip with the same naming to give a custom race or companion a voice.
  Re-run  venv\Scripts\python.exe build_voices.py  after installing voice mods
  (existing clips are kept; add --force to rebuild them all).

LICENSE
  The XTTS v2 model is licensed under the Coqui Public Model License (CPML):
  free for non-commercial use only. https://coqui.ai/cpml
  Setup asks you to accept it; your acceptance is stored in LICENSE_ACCEPTED.txt.

TROUBLESHOOTING
  clone_server.log in this folder says which GPU is used and how long each line takes.
