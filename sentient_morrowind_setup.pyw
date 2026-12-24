"""Install Sentient Morrowind and prepare its desktop Play shortcut."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk


PACKAGE_ROOT = Path(__file__).resolve().parent
CONFIG_NAME = ".sentient_launcher.json"
USER_CONFIG_NAME = "morrowind-install.json"
OPENMW_SETTINGS = Path("Data Files/scripts/sentient_morrowind/config")
try:
    import sentient_oneclick
except ImportError:
    sentient_oneclick = None
PRESERVE_RELATIVE = {
    Path(".env"),
    Path(".env.txt"),
    Path(".sentient_launcher.json"),
    Path("daemon_ready.json"),
    Path("daemon_debug.log"),
    Path("daemon_debug.log.old"),
    Path("openmw.log"),
    Path("supervisor_debug.log"),
    Path("supervisor_status.json"),
    Path("Data Files/scripts/sentient_morrowind/ai_response.json"),
    Path("Data Files/scripts/sentient_morrowind/actor_names.json"),
    Path("Data Files/scripts/sentient_morrowind/voice_status.json"),
    Path("Data Files/scripts/sentient_morrowind/chat_layout.json"),
    Path("Data Files/scripts/sentient_morrowind/config/gameplay.json"),
    Path("Data Files/scripts/sentient_morrowind/config/hotkeys.json"),
}


def release_files() -> list[Path]:
    """Return only files explicitly shipped by the release manifest.

    The allowlist prevents accidentally copying Bethesda/game files when a
    developer runs the helper from a full working Morrowind directory.
    """
    manifest = PACKAGE_ROOT / "release_manifest.json"
    try:
        payload = json.loads(manifest.read_text(encoding="utf-8"))
        entries = payload.get("files", [])
        result = []
        for entry in entries:
            relative = Path(str(entry))
            if relative.is_absolute() or ".." in relative.parts:
                continue
            result.append(relative)
        if result:
            # Preserve the allowlist for a subsequent relocated installer run or upgrade.
            relative_manifest = Path("release_manifest.json")
            if relative_manifest not in result:
                result.append(relative_manifest)
            return result
    except (OSError, ValueError, AttributeError):
        pass
    return [
        Path("main.py"),
        Path("mw_ipc.py"),
        Path("mw_memory.py"),
        Path("prompt_generator.py"),
        Path("morrowind_voice_adapter.py"),
        Path("env_template.txt"),
        Path("README_OPENMW.txt"),
        Path("README_INSTALL.txt"),
        Path("sentient_morrowind_setup.pyw"),
        Path("sentient_morrowind_launcher.pyw"),
    ]


def default_game_root() -> Path:
    """Prefer a nearby real Morrowind root when the archive was extracted elsewhere."""
    candidates = [PACKAGE_ROOT, *list(PACKAGE_ROOT.parents)[:3]]
    for key in ("ProgramFiles(x86)", "ProgramFiles"):
        if base := os.environ.get(key):
            root = Path(base)
            candidates += [
                root / "Steam/steamapps/common/Morrowind",
                root / "GOG Galaxy/Games/Morrowind",
                root / "GOG Games/Morrowind",
                root / "Epic Games/Morrowind",
                root / "Bethesda Softworks/Morrowind",
            ]
    if sys_drive := os.environ.get("SystemDrive"):
        drive_root = Path(sys_drive + "/")
        candidates += [
            drive_root / "GOG Games/Morrowind",
            drive_root / "Games/Morrowind",
        ]
    for candidate in candidates:
        if (candidate / "Data Files/Morrowind.esm").is_file():
            return candidate
    return Path.home()


def find_openmw(destination: Path) -> Path | None:
    candidates = [destination / "openmw.exe"]
    candidates.extend(sorted(destination.glob("OpenMW*/openmw.exe"), reverse=True))
    if found := shutil.which("openmw.exe"):
        candidates.append(Path(found))
    for key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        if base := os.environ.get(key):
            candidates += [Path(base) / "OpenMW/openmw.exe", Path(base) / "Programs/OpenMW/openmw.exe"]
    return next((path for path in candidates if path.is_file()), None)


def copy_package(destination: Path) -> tuple[int, int]:
    """Copy the archive's mod files while preserving user/runtime state."""
    destination.mkdir(parents=True, exist_ok=True)
    copied = 0
    preserved = 0
    for relative in release_files():
        source = PACKAGE_ROOT / relative
        if not source.is_file():
            continue
        if relative.parts and relative.parts[0].lower() == "fomod":
            # FOMOD metadata is for a mod manager, not the live game directory.
            continue
        target = destination / relative
        if source.resolve() == target.resolve():
            continue
        preserve = relative in PRESERVE_RELATIVE or (relative.parent == OPENMW_SETTINGS and relative.suffix == ".json")
        if preserve and target.exists():
            preserved += 1
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        copied += 1
    return copied, preserved


def write_config(destination: Path, engine: str, openmw_exe: str, manage_model: bool) -> None:
    payload = {
        "install_root": str(destination),
        "engine": engine,
        "openmw_exe": openmw_exe,
        "manage_model": manage_model,
    }
    contents = json.dumps(payload, indent=2) + "\n"
    (destination / CONFIG_NAME).write_text(contents, encoding="utf-8")
    if sentient_oneclick is not None:
        user_config = sentient_oneclick.runtime_dir().parent / USER_CONFIG_NAME
        user_config.parent.mkdir(parents=True, exist_ok=True)
        user_config.write_text(contents, encoding="utf-8")


class SetupWindow:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("Sentient Morrowind Setup")
        self.root.resizable(False, False)

        detected = default_game_root()
        self.destination = tk.StringVar(value=str(detected))
        self.engine = tk.StringVar(value="openmw")
        self.openmw_exe = tk.StringVar(value=str(find_openmw(detected) or ""))
        self.install_model = tk.BooleanVar(value=True)
        self.install_voices = tk.BooleanVar(value=False)
        self.status = tk.StringVar(value="Choose your Morrowind folder, then install.")

        frame = ttk.Frame(root, padding=16)
        frame.grid(sticky="nsew")
        ttk.Label(frame, text="Sentient Morrowind", font=("Segoe UI", 15, "bold")).grid(
            row=0, column=0, columnspan=3, sticky="w"
        )
        ttk.Label(
            frame,
            text="This copies only Sentient files. It never replaces saves or your existing settings.",
            wraplength=500,
        ).grid(row=1, column=0, columnspan=3, pady=(4, 14), sticky="w")

        ttk.Label(frame, text="Morrowind folder:").grid(row=2, column=0, sticky="w")
        ttk.Entry(frame, textvariable=self.destination, width=58).grid(row=3, column=0, columnspan=2, sticky="ew")
        ttk.Button(frame, text="Browse…", command=self.browse_destination).grid(row=3, column=2, padx=(8, 0))

        ttk.Label(frame, text="Engine:").grid(row=4, column=0, pady=(14, 2), sticky="w")
        ttk.Radiobutton(frame, text="OpenMW", variable=self.engine, value="openmw", command=self.update_engine).grid(
            row=5, column=0, sticky="w"
        )
        ttk.Radiobutton(
            frame, text="Original Morrowind + MWSE", variable=self.engine, value="mwse", command=self.update_engine
        ).grid(row=5, column=1, columnspan=2, sticky="w")

        self.openmw_label = ttk.Label(frame, text="OpenMW executable (optional):")
        self.openmw_label.grid(row=6, column=0, pady=(10, 2), sticky="w")
        self.openmw_entry = ttk.Entry(frame, textvariable=self.openmw_exe, width=58)
        self.openmw_entry.grid(row=7, column=0, columnspan=2, sticky="ew")
        self.openmw_button = ttk.Button(frame, text="Browse…", command=self.browse_openmw)
        self.openmw_button.grid(row=7, column=2, padx=(8, 0))

        ttk.Checkbutton(frame, text="Install LM Studio and the local AI model if needed",
                        variable=self.install_model).grid(row=8, column=0, columnspan=3, pady=(10, 0), sticky="w")
        ttk.Checkbutton(frame, text="Set up cloned NPC voices (opens the voice setup)",
                        variable=self.install_voices).grid(row=9, column=0, columnspan=3, sticky="w")

        ttk.Label(frame, textvariable=self.status, wraplength=500).grid(
            row=10, column=0, columnspan=3, pady=(16, 12), sticky="w"
        )
        self.install_button = ttk.Button(frame, text="Install and prepare launcher", command=self.install)
        self.install_button.grid(row=11, column=0, columnspan=3, sticky="ew")
        self.update_engine()

    def update_engine(self) -> None:
        enabled = self.engine.get() == "openmw"
        state = "normal" if enabled else "disabled"
        self.openmw_entry.configure(state=state)
        self.openmw_button.configure(state=state)
        self.openmw_label.configure(state=state)

    def browse_destination(self) -> None:
        chosen = filedialog.askdirectory(initialdir=self.destination.get() or str(PACKAGE_ROOT))
        if chosen:
            self.destination.set(chosen)

    def browse_openmw(self) -> None:
        chosen = filedialog.askopenfilename(
            title="Select openmw.exe",
            filetypes=[("OpenMW executable", "openmw.exe"), ("All files", "*.*")],
        )
        if chosen:
            self.openmw_exe.set(chosen)

    def install(self) -> None:
        folder = self.destination.get().strip().strip('"')
        destination = Path(folder).expanduser().resolve()
        if not folder or not (destination / "Data Files/Morrowind.esm").is_file():
            messagebox.showerror("Sentient Morrowind", "Choose the Morrowind folder that contains Data Files\\Morrowind.esm.")
            return
        engine = self.engine.get()
        openmw = None
        if engine == "openmw":
            chosen = self.openmw_exe.get().strip().strip('"')
            openmw = Path(chosen).expanduser().resolve() if chosen else find_openmw(destination)
            if openmw is None or openmw.name.lower() != "openmw.exe" or not openmw.is_file():
                messagebox.showerror("Sentient Morrowind", "Use Browse to select your installed openmw.exe.")
                return
        elif not all((destination / name).is_file() for name in ("Morrowind.exe", "MWSE.dll")):
            messagebox.showerror("Sentient Morrowind", "Original Morrowind and MWSE must be installed in this folder.")
            return
        with_model = self.install_model.get()
        with_voices = self.install_voices.get()
        try:
            copied, preserved = copy_package(destination)
            write_config(destination, engine, str(openmw or ""), with_model)
            local_env = destination / ".env"
            if not local_env.exists() and not (destination / ".env.txt").exists():
                shutil.copyfile(destination / "env_template.txt", local_env)
        except OSError as exc:
            messagebox.showerror("Installation failed", str(exc))
            return

        self.install_button.configure(state="disabled")
        done = f"Installed {copied} files; preserved {preserved} user/runtime files."

        def say(message: str) -> None:
            self.root.after(0, lambda m=message: self.status.set(m))

        def finish(error: str = "") -> None:
            self.install_button.configure(state="normal")
            if error:
                self.status.set("Setup could not finish. Correct the issue and run setup again.")
                messagebox.showerror("Sentient Morrowind", error)
                return
            self.status.set(done + (" Desktop Play shortcut is ready." if sentient_oneclick else ""))
            activation = "Enable Sentient_Morrowind_Chat.esp in your load order."
            if engine == "openmw":
                activation = "Enable Sentient_Morrowind_Chat.esp and sentient_morrowind.omwscripts in OpenMW Launcher."
            if messagebox.askyesno("Sentient Morrowind is ready", f"{activation}\n\nAlready enabled? Play now?"):
                launcher = destination / "sentient_morrowind_launcher.pyw"
                if sentient_oneclick is not None:
                    pythonw, py_flags = sentient_oneclick.resolve_python(windowed=True)
                    if launcher.is_file():
                        try:
                            subprocess.Popen([str(pythonw), *py_flags, str(launcher), "--play"],
                                             cwd=str(destination))
                        except OSError as exc:
                            messagebox.showerror("Sentient Morrowind", f"Could not open the launcher:\n{exc}")
                elif launcher.is_file():
                    import os
                    os.startfile(str(launcher))

        def prepare() -> None:
            try:
                if sentient_oneclick is not None:
                    python = sentient_oneclick.unpack_runtime(PACKAGE_ROOT, say)
                    if python is not None:
                        py_flags = list(sentient_oneclick.PY_FLAGS)
                    else:
                        python, py_flags = sentient_oneclick.resolve_python(windowed=False)
                    sentient_oneclick.play_shortcut(sentient_oneclick.GAMES["morrowind"], destination)
                    try:
                        sentient_oneclick.install_mo2_startup(destination, PACKAGE_ROOT, say)
                    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                        say(f"MO2 startup setup: {exc}")
                    if with_model:
                        sentient_oneclick.install_ai(destination, say)
                    if with_voices:
                        script = destination / "tools/voice-clone/setup_voice.py"
                        say("Follow the cloned voice setup in the console window...")
                        voice = subprocess.run([str(python), *py_flags, str(script)],
                                               cwd=str(script.parent), creationflags=subprocess.CREATE_NEW_CONSOLE)
                        if voice.returncode:
                            raise RuntimeError("Voice setup did not finish. Run setup again to retry or clear the voices box.")
            except Exception as exc:
                error = str(exc)
                self.root.after(0, lambda e=error: finish(e))
                return
            self.root.after(0, finish)

        threading.Thread(target=prepare, daemon=True).start()


if __name__ == "__main__":
    app = tk.Tk()
    SetupWindow(app)
    app.mainloop()
