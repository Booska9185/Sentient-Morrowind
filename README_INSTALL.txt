SENTIENT MORROWIND 5.0 - QUICK INSTALL
======================================

Works on BOTH OpenMW (0.51 / 0.52+) and Original Morrowind + MGE XE + MWSE 2.1.
All Python code uses Python's standard library only (zero pip installs needed
for the core mod, live 3D maps, or Control Panel).


OPTION A: EASY GUI INSTALL (NEXUS MODS EDITION — PURE SOURCE, NO BINARIES)
---------------------------------------------------------------------------
1. Install official Python 3.10+ once from https://www.python.org/downloads/
   - On Windows, tick "Add python.exe to PATH" during installation.
   - Zero pip installs are needed (all Sentient code uses Python's standard
     library only).
2. Extract the ENTIRE archive to any temporary folder, then double-click:
     sentient_morrowind_setup.pyw
   - Detects Steam, GOG, Epic, or lets you Browse to any custom/disc Morrowind
     folder (the folder containing Data Files\Morrowind.esm).
   - Lets you choose OpenMW or Original Morrowind + MWSE, creates .env on first
     run without overwriting your saves or settings, creates a desktop
     "Play Sentient Morrowind" shortcut, and installs the MO2 "Sentient Startup"
     plugin if Mod Organizer 2 manages your game.
   - Checkboxes let you skip optional downloads:
     [ ] Install LM Studio and local model -> leave ticked for automatic local
         AI, or untick if you prefer Ollama, llama.cpp, a smaller model, or
         cloud APIs (Gemini / OpenRouter).
     [ ] Set up cloned NPC voices -> downloads Coqui XTTS (asks for CPML license
         acceptance) and builds voice clips from YOUR OWN Morrowind voice files.
   * Standalone One-Click Bundle (External/GitHub): If your archive includes
     Install Sentient.cmd and runtime\sentient-python-3.12.10.zip, double-click
     Install Sentient.cmd instead (no separate Python download needed).
3. Activate the mod plugins in your engine (once):
   - OpenMW: OpenMW Launcher -> Content Files -> enable BOTH:
       sentient_morrowind.omwscripts
       Sentient_Morrowind_Chat.esp
   - MWSE: Enable Sentient_Morrowind_Chat.esp in your Morrowind load order
     (Data Files\MWSE\mods\core\main.lua loads automatically).
   - Do NOT enable Living Morrowind's chat plugin alongside Sentient.
4. Click "Play Sentient Morrowind" on your desktop (or launch through MO2 once
   restarted so Sentient Startup loads). The Control Panel opens automatically
   at http://127.0.0.1:50008.


OPTION B: MOD ORGANIZER 2, VORTEX, OR MANUAL INSTALL (NO ONE-CLICK NEEDED)
--------------------------------------------------------------------------
1. Install the archive with MO2/Vortex OR extract it directly into your real
   Morrowind folder (where Data Files\ lives).
   - Keep Sentient's OpenMW scripts/main.py in the real game folder (or ensure
     the daemon runs in the same folder where OpenMW reads Data Files\).
2. Enable Sentient_Morrowind_Chat.esp (and sentient_morrowind.omwscripts for
   OpenMW).
3. Start the daemon before playing:
   - MO2 automatic (if setup ran once): restart MO2 and launch Morrowind/OpenMW
     as usual — the "Sentient Startup" plugin starts/stops Sentient for you.
   - MO2 manual: start the daemon outside MO2 first:
       "%LOCALAPPDATA%\Sentient\python-3.12.10\python.exe" -E -s main.py
     (or `python main.py` if Python 3.10+ is on PATH), then run the game in MO2.
     Also add python.exe and pythonw.exe to MO2 Settings -> Workarounds ->
     Executables Blacklist so saves/memories stay in your real game folder.
   - Desktop/Manual without bundled Python: double-click
     sentient_morrowind_launcher.pyw or run `python main.py` + launch the game.


HARDWARE, OS & VOICE OPTIONS (DIVERSE PCS)
------------------------------------------
- Strong GPU (10-12 GB+ VRAM): Uses local google/gemma-4-12b-qat by default via
  LM Studio (http://127.0.0.1:1234/v1), llama.cpp, or Ollama.
- Mid/Low VRAM GPU (4-8 GB), Laptop, or Integrated Graphics: Untick LM Studio's
  auto-model download in Setup and either pick a compact 4B-8B model in LM
  Studio/Ollama (update LOCAL_LLM_MODEL in .env or the Control Panel), OR set
  API_PROVIDER=gemini or openrouter in .env / Control Panel (uses zero VRAM).
- Cloned NPC Voices (XTTS): Optional. tools\voice-clone\setup_voice.py auto-
  detects NVIDIA (CUDA) and AMD Radeon RX 6000/7000/9000 (ROCm) GPUs, or runs on
  CPU if neither is present. Subtitles work immediately with or without XTTS.
- Hands-Free Microphone ([V]): Optional. Requires a local whisper.cpp / OpenAI-
  compatible whisper-server on http://127.0.0.1:8080. Without a microphone,
  [Enter], * Chat *, [K], [O], [L], [Y], [N] all work with keyboard only.
- Other Languages: Set AI_REPLY_LANGUAGE (and MWSE_TEXT_ENCODING=cp1251 for
  Cyrillic on original MWSE) in .env or the Web Control Panel.
- Linux / Steam Deck (OpenMW): Run `python3 main.py` from your Morrowind folder
  before launching OpenMW. Core daemon + Control Panel + Live Map require only
  standard Python 3.10+.


NEXUS MODS SAFETY & TRANSPARENCY
--------------------------------
- Shipped inside the Nexus Mods archive (Sentient_Morrowind_Public_Release 5.0.zip):
  pure Python/Lua source scripts, default JSON configs, HUD status icons (.tga),
  canon index CSV/JSON, Sentient_Morrowind_Chat.esp, and minimal VFS placeholder JSONs.
  Zero .exe, .dll, .cmd, .bat, or nested .zip archives.
- Optional Standalone One-Click archive (hosted separately on GitHub / external
  mirror) adds Install Sentient.cmd, Play Sentient.cmd, and the unmodified
  official Python Software Foundation 3.12.10 Windows runtime.
- Never shipped in either edition: no Bethesda/copyrighted game assets, no
  third-party mods, no compiled mod injectors, no API keys, no .env, logs,
  saves, or DBs.
- Internet downloads occur ONLY if you choose to leave LM Studio / AI model or
  cloned voice setup enabled during installation, or choose a cloud AI provider.

See README_OPENMW.txt for full hotkeys, Control Panel features, and tips.
