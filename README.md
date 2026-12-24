# Sentient Morrowind 5.4

**Dual-Engine Living World AI & Live 3D Map for OpenMW (0.51 / 0.52+) and Original Morrowind + MGE XE + MWSE 2.1**

One unified AI overhaul across both engines featuring cloned Morrowind voices, `* Chat *` inside Morrowind's vanilla dialogue menu, save-synchronized branching memories, group radiant scenes, local ESM/ESP lore indexing, gameplay actions & parley, and a live 3D World & Local Map in the Web Control Panel (`http://127.0.0.1:50008`).

- **Community & Support Discord:** https://discord.gg/ahYdDkcdZ5
- **Downloads & Releases:** https://github.com/Booska9185/Sentient-Morrowind/releases

### What's New in 5.4
- Grounded Direct Chat, hands-free Auto Talk, Listen and Bark with verified live speaker identities and turn order.
- Better group dialogue, targeted retries, and six-turn cloud batches; unsupported actions are not reported as completed.
- Save-scoped NPC memories preserve the earlier timeline and exclude abandoned future conversations after loading an older save.
- Native dialogue playback and save/restart/load memory restoration tested in both MWSE and OpenMW. Model quality and individual mod combinations vary; full NEMAS playthrough and all in-session reload scenarios have not been certified.

### What's New in 5.3
- Pure-source Setup records the Python executable used by MO2. OpenMW replies use the active profile's Sentient response file, and the daemon can follow the profile's OpenMW log.
- The Control Panel provides 16 presets for NPC replies, microphone language and optional XTTS voice language. These are not game-menu translations. OpenMW fonts determine non-Western glyph coverage; MWSE remains limited to its configured code page.
- Nearby props no longer enter NPC dialogue targeting. Player speech keeps its scene context, and the lore database can open from paths containing characters such as \`#\`.

For [Nerevar Moon-and-Star](https://github.com/Sting-DR/Nerevar-Moon-and-Star), run Setup against the MO2-managed Morrowind game folder, restart MO2, enable Sentient in the active OpenMW Player profile, and use the NEMAS \`OpenMW.exe\` game entry, not the standalone shortcut. Portable-profile startup and response routing were tested; a full NEMAS playthrough was not.

### What's New in 5.2
- **Construction Set-style live 3D map:** sharper terrain color detail and land height samples, plus Morrowind’s placed tree NIFs with their native bark and leaf textures.

### 5.1 Highlights
- **Eliminated NPC Voice Cutoffs (OpenMW & MWSE):** Removed duplicate OpenMW 3D `Sentient_ActorSayVoice` dispatch (`sent_global.lua`), added menu-paused subtitle/voice timers with safety caps (`openmw_main.lua` and `MWSE/mods/core/main.lua`), and tuned playback pacing (`+0.65s` cushion) so back-to-back NPC lines finish naturally without cutting each other off.
- **Bulletproof OpenMW IPC & `[V]` / `[O]` Hotkeys:** Added thread-locked `PermissionError` retries in `mw_ipc.py` (`_atomic_write`) and fixed the unreachable 45-second timeout in `openmw_main.lua`, preventing finished AI replies from stranding `isThinking` or locking `[V]` and `[O]`.

---

## Downloads & Installation

### Option 1: Standalone Windows One-Click Bundle (Easiest — Python Included)
1. Download [**`Sentient-Morrowind-5.4-One-Click.zip`**](https://github.com/Booska9185/Sentient-Morrowind/releases/download/v5.4/Sentient-Morrowind-5.4-One-Click.zip) from GitHub Releases.
2. Extract the **entire** archive to any folder and double-click **`Install Sentient.cmd`**.
   - Unpacks an unmodified official Python Software Foundation `3.12.10` runtime once into `%LOCALAPPDATA%\Sentient\python-3.12.10` (never alters Windows `PATH` or any existing Python installation).
   - Auto-detects Steam, GOG, Epic, or custom Morrowind folders.
   - Lets you choose **OpenMW** or **Original Morrowind + MWSE**.
   - Creates `.env` cleanly on first install without overwriting saves or settings.
   - Installs the **Sentient Startup** plugin in Mod Organizer 2 (if MO2 manages the game) and adds a **Play Sentient Morrowind** desktop shortcut.
3. Enable `Sentient_Morrowind_Chat.esp` (plus `sentient_morrowind.omwscripts` in OpenMW Launcher). Do not enable Living Morrowind's chat plugin alongside Sentient.
4. Click **Play Sentient Morrowind** on your desktop (or launch through MO2 after restarting MO2 once).

### Option 2: Nexus Mods Pure-Source Edition (Zero `.cmd` / `.exe` / `.dll` / Nested `.zip`)
1. Download the **5.4 pure-source release**: [**`Sentient-Morrowind-5.4-Nexus.zip`**](https://github.com/Booska9185/Sentient-Morrowind/releases/download/v5.4/Sentient-Morrowind-5.4-Nexus.zip) from GitHub Releases, or clone this repository.
2. Install standard **Python 3.10+** from [python.org](https://www.python.org/downloads/) (tick **"Add python.exe to PATH"** on Windows).
   - All Sentient Morrowind code uses Python's **standard library only** — zero `pip install` commands required for the core daemon, Control Panel, or Live 3D Map.
3. Double-click **`sentient_morrowind_setup.pyw`** and follow the same guided installer.

### Option 3: MO2 / Vortex / Manual / Linux & Steam Deck (OpenMW)
- **MO2 / Vortex / Manual:** Install into your Morrowind folder (keeping `main.py` and `Data Files/scripts/sentient_morrowind/` together for OpenMW IPC). If running `main.py` outside MO2 without the Startup plugin, add `python.exe` and `pythonw.exe` to MO2 **Settings -> Workarounds -> Executables Blacklist** so memories stay in your game folder.
- **Linux / Steam Deck (OpenMW):** Run `python3 main.py` from your Morrowind directory before starting OpenMW (standard Python 3.10+ only).

See [`README_INSTALL.txt`](README_INSTALL.txt) and [`README_OPENMW.txt`](README_OPENMW.txt) for complete details.

---

## Hardware, Local/Cloud Models & Voice Options

- **10–12 GB+ VRAM GPUs:** Uses `google/gemma-4-12b-qat` locally via LM Studio (`http://127.0.0.1:1234/v1`), llama.cpp, or Ollama.
- **4–8 GB VRAM, Laptops & Integrated GPUs:** Untick automatic 12B model setup and choose any smaller 4B–8B local model, or set `API_PROVIDER=gemini` or `openrouter` in `.env` / Web Control Panel for **0 local VRAM**.
- **Optional Cloned NPC Voices (XTTS v2):** Run `tools/voice-clone/setup_voice.py` (or tick the setup checkbox). Auto-detects **NVIDIA CUDA**, **AMD Radeon RX 6000/7000/9000 ROCm**, or **CPU**, and generates voice references locally from your own installed game files. Subtitles work immediately with or without XTTS.
- **Optional Hands-Free Microphone (`[V]`):** Works with any local `whisper.cpp` HTTP `/inference` server on `http://127.0.0.1:8080`. All gameplay features work 100% keyboard-only.

---

## In-Game Controls (Identical on OpenMW & MWSE)

| Key | Action |
| :--- | :--- |
| **`[K]`** | Make someone answer (who you're looking at, or best-placed NPC in front of you) |
| **`[V]`** | Toggle hands-free microphone on/off (never turns itself off; coexists with radiant scenes) |
| **`[Enter]`** | Open quick typing box outside menus |
| **`[L]`** | Toggle ambient listening & radiant conversations on/off |
| **`[O]`** | Speak an in-character line aloud; nearby NPCs may respond |
| **`[Y]` / `[N]`** | Accept or decline offered items, gold, or parley requests |
| **`* Chat *`** | Free-text AI dialogue bar directly inside Morrowind's normal dialogue menu |

Live controls, hotkeys, language (`AI_REPLY_LANGUAGE`), creature rules, saves, lore, and the 3D Map live at **`http://127.0.0.1:50008`**.

---

## Security & Copyright Transparency

- **Open source only:** Ships Python/Lua scripts, HTML/JSON configs, TGA HUD icons, pre-indexed canon metadata, `Sentient_Morrowind_Chat.esp`, and automated tests.
- **Zero game assets or secrets:** Never ships Bethesda `.esm`/`.bsa` files, third-party mods, compiled binaries, `.env` keys, logs, saves, or local databases.
- **Safety:** Zero `loadstring` / dynamic evaluation of LLM text on OpenMW or MWSE; quest items remain protected across both engines.


## Credits for native text chat

[BooskTheBold — Sentient Morrowind](https://www.nexusmods.com/morrowind/mods/60221) and [MVXK21 — Living Morrowind](https://www.nexusmods.com/morrowind/mods/61045). Reuse of the Living Morrowind contribution follows the author's attribution and no-monetization terms.
