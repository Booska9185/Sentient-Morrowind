================================================================================
                        SENTIENT MORROWIND 5.1
             Dual-Engine Living World AI & Live 3D Map (OpenMW & MWSE)
================================================================================

One unified AI mod for BOTH OpenMW (0.51 / 0.52+ Lua) and Original Morrowind
+ MGE XE + MWSE 2.1.

Talk by voice or keyboard, reply inside the native dialogue menu (* Chat *),
hear cloned Morrowind voices, watch NPCs & creatures converse naturally with
save-branched memories, and explore a live hardware-accelerated 3D World &
Local Map in the Web Control Panel (http://127.0.0.1:50008).

================================================================================
1. SYSTEM REQUIREMENTS & PC OPTIONS
================================================================================
- OS / Python:
  * Windows 10/11: Standard Python 3.10+ from python.org (stdlib only; zero
    pip dependencies for core AI, maps, and Control Panel). Tick "Add
    python.exe to PATH" during installation.
  * Linux / Steam Deck (OpenMW): Any system Python 3.10+.
- Game Engine (choose one):
  * OpenMW 0.51 or 0.52+ with Lua scripting enabled, OR
  * Original Morrowind + MGE XE + MWSE 2.1
- AI Model Provider (your choice of local or cloud):
  * High/Mid-High GPU (10-12 GB+ VRAM): Default local model
    google/gemma-4-12b-qat via LM Studio (http://127.0.0.1:1234/v1),
    llama.cpp, or Ollama.
  * Laptop / 4-8 GB VRAM / Integrated GPU: Run any smaller 4B-8B local model
    (set LOCAL_LLM_MODEL in .env or http://127.0.0.1:50008), OR switch to a
    cloud API (API_PROVIDER=gemini or openrouter) for 0 local VRAM usage.
- Optional Voice Stack (everything works in text/subtitle mode without these):
  * Cloned NPC Voices (XTTS v2): Auto-detects NVIDIA (CUDA), AMD Radeon
    RX 6000/7000/9000 (ROCm), or runs on CPU. Built from YOUR game's files.
  * Hands-Free Microphone ([V]): Any local whisper-server compatible with
    whisper.cpp HTTP /inference on http://127.0.0.1:8080.

================================================================================
2. INSTALLATION (ONE-CLICK OR MOD MANAGER / MANUAL)
================================================================================
METHOD 1 — GUIDED SETUP WINDOW (Windows, Steam / GOG / Epic / Custom)
1. Install Python 3.10+ once (python.org, check "Add python.exe to PATH"; zero
   pip installs), extract the archive, and double-click:
     sentient_morrowind_setup.pyw
2. Choose your Morrowind folder (auto-detects Steam/GOG/Epic or use Browse) and
   select OpenMW or Original Morrowind + MWSE, then click
   "Install and prepare launcher".
   - Creates .env from env_template.txt if missing (never overwrites saves or
     existing settings on upgrade).
   - Adds a "Play Sentient Morrowind" desktop shortcut.
   - Installs "Sentient Startup" into Mod Organizer 2 if MO2 manages this game.
   - Optionally installs LM Studio + local model and sets up cloned voices.
3. Enable the mod plugin(s) once:
   - OpenMW: OpenMW Launcher -> Content Files -> check BOTH
       sentient_morrowind.omwscripts
       Sentient_Morrowind_Chat.esp
   - MWSE: Check Sentient_Morrowind_Chat.esp in your load order
     (Data Files\MWSE\mods\core\main.lua loads automatically).
   - Important: Do NOT enable Living Morrowind's chat plugin alongside Sentient.
4. Play:
   - Without MO2 (or Steam/GOG/standalone OpenMW): Double-click the desktop
     "Play Sentient Morrowind" shortcut (or Play Sentient.cmd /
     sentient_morrowind_launcher.pyw).
   - With MO2: Restart MO2 once after Install Sentient.cmd so Sentient Startup
     loads, then launch your usual OpenMW or Morrowind/MWSE entry in MO2.

METHOD 2 — MOD MANAGER (MO2 / VORTEX) OR MANUAL INSTALL
1. Install the archive in Vortex / MO2, or extract its contents directly into
   the Morrowind folder containing Data Files\.
   - For OpenMW, keep Sentient's Data Files\scripts\sentient_morrowind\ files
     in the same folder where you run main.py so both share the IPC JSON files.
2. Enable Sentient_Morrowind_Chat.esp (and sentient_morrowind.omwscripts for
   OpenMW).
3. Start the daemon before launching the game:
     python main.py
   (On Windows without Python on PATH, run:
     "%LOCALAPPDATA%\Sentient\python-3.12.10\python.exe" -E -s main.py)
   MO2 users running manually: add python.exe and pythonw.exe to MO2
   Settings -> Workarounds -> Executables Blacklist so memories write directly
   to your game folder instead of MO2 Overwrite.
4. Open http://127.0.0.1:50008 in your browser (opens automatically when ready).

================================================================================
3. IN-GAME HOTKEYS & DIALOGUE MENU CHAT (IDENTICAL ON OPENMW & MWSE)
================================================================================
  [K]      Make someone answer: talk to the NPC/creature you look at, or the
           best-placed one in front of you (the failsafe in crowded rooms)
  [V]      Toggle hands-free microphone on/off (whoever is nearest or named
           answers; never turns itself off automatically)
  [Enter]  Open the quick typing box anywhere outside menus
  [L]      Toggle ambient listening & radiant conversations on/off
           (on by default: NPCs & creatures chat among themselves and call out)
  [O]      Speak your mind: your character speaks an in-character line aloud;
           nearby NPCs may answer
  [Y]      Accept offered items/gold or hand over what was asked
  [N]      Decline or refuse
  * Chat * Inside Morrowind's normal dialogue menu: click the "* Chat *" topic
           to open the "Say:" bar and talk with full voice, actions & trades.

All hotkeys, toggles, creature speech rules, AI provider, language, and
Control Panel features can be changed live at http://127.0.0.1:50008.

================================================================================
4. WHAT IS NEW & CORE FEATURES IN 5.1
================================================================================
- Smooth, Uninterrupted NPC Voices & Reliable Hotkeys (New in 5.1):
  Fixed duplicate OpenMW 3D voice dispatch that could restart/cut off lines
  mid-sentence, paused subtitle/voice timers while browsing menus, raised
  post-line pacing (+0.65s cushion + bounded voice hold on OpenMW & MWSE),
  added retry-safe IPC response writes in mw_ipc.py, and fixed an unreachable
  45s timeout so [V] and [O] never lock up waiting on a finished reply.
- Live 3D World & Local Maps (Web Control Panel -> Map):
  Reads your own Morrowind/MO2 load order and BSAs/meshes cleanly with a 3D
  terrain & interior map, real-time player/NPC/creature tracking, door markers,
  drag-pan, tilt, and floor filtering (no third-party mods required).
- Smarter Radiant Conversations & Open-Mic Coexistence:
  2+ actor conversations now take priority over solo ambient barks whenever a
  group is nearby, exterior town grid seams (like Balmora) no longer break or
  reset nearby scenes, idle 1-on-1 focus releases naturally after 25s, and
  radiant scenes can run cleanly even with [V] open-mic waiting silently.
- Living NPC Engine & Local ESM Lore Library:
  Indexes your own active ESMs/ESPs locally (books, dialogue topics, quests,
  NPCs, places) for grounded lore memory, social gossip spreading between towns,
  NPCs guiding you to nearby named people, companion join/ask support,
  skill/craft lessons, and RPG surrender/toll parley.
- Native Dialogue Menu Chat (`Sentient_Morrowind_Chat.esp`):
  Type freely under `* Chat *` with full voice, actions, trade buttons, and
  dialogue hotkey protection (set DIALOGUE_CHAT_VOICE=false for text-only).
- 100% Creature & Modded Content Parity:
  Vanilla, expansion, and modded NPCs and creatures (Tamriel Rebuilt, Project
  Cyrodiil, Skyrim: Home of the Nords, OAAB, custom mods) speak, hold memories,
  and get persistent Tamrielic names automatically.
- True Save-Branched SQLite Memories & 3-Tier Eavesdrop Privacy:
  Saving branches timelines cleanly; loading rewinds NPC minds to that save.
  Hidden eavesdroppers are never telepathically detected.

================================================================================
5. CREDITS & NEXUS SAFETY
================================================================================
- BooskTheBold: Sentient Morrowind.
- MVXK21: Living Morrowind (built on Sentient Morrowind) for the "* Chat *"
  topic layout, docked "Say:" bar, item offer buttons, and dialogue hotkey
  guard pattern. https://github.com/MVXK21/Living-Morrowind
- Nexus Safety: Ships Python/Lua source, configs, UI icons, canon CSV/JSON,
  Sentient_Morrowind_Chat.esp, and the unmodified official PSF Python 3.12.10
  runtime. Contains zero copyrighted Bethesda data, zero third-party mods,
  zero user saves/logs/keys, and zero compiled mod binaries.
