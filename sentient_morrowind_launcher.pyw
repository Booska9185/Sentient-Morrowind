"""Simple one-click local launcher for Sentient Morrowind."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import filedialog, messagebox, ttk


SCRIPT_ROOT = Path(__file__).resolve().parent
CONFIG_PATH = SCRIPT_ROOT / ".sentient_launcher.json"
READY_PATH_NAME = "daemon_ready.json"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
try:
    import sentient_oneclick
except ImportError:
    sentient_oneclick = None


def load_config() -> dict:
    paths = [CONFIG_PATH]
    if sentient_oneclick is not None and "--play" in sys.argv[1:]:
        paths.append(sentient_oneclick.runtime_dir().parent / "morrowind-install.json")
    for path in paths:
        try:
            config = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(config, dict) and config.get("install_root"):
                return config
        except (OSError, ValueError):
            continue
    return {"install_root": str(SCRIPT_ROOT), "engine": "openmw", "openmw_exe": ""}


def openmw_candidates(root: Path) -> list[Path]:
    return [
        root / "OpenMW 0.52.0 RC1" / "openmw.exe",
        root / "OpenMW 0.51.0" / "openmw.exe",
        root / "openmw.exe",
    ]


class LauncherWindow:
    def __init__(self, root_window: tk.Tk) -> None:
        self.window = root_window
        self.window.title("Sentient Morrowind")
        self.window.resizable(False, False)
        self.config = load_config()
        self.install_root = Path(self.config.get("install_root") or SCRIPT_ROOT).expanduser()
        self.engine = tk.StringVar(value=str(self.config.get("engine") or "openmw"))
        self.openmw_exe = tk.StringVar(value=str(self.config.get("openmw_exe") or ""))
        self.status = tk.StringVar(value="Ready to start.")
        self.daemon = None
        self.game = None
        self.autoplay = "--play" in sys.argv[1:]

        frame = ttk.Frame(root_window, padding=16)
        frame.grid(sticky="nsew")
        ttk.Label(frame, text="Sentient Morrowind", font=("Segoe UI", 15, "bold")).grid(
            row=0, column=0, columnspan=3, sticky="w"
        )
        ttk.Label(frame, text=f"Game folder: {self.install_root}", wraplength=520).grid(
            row=1, column=0, columnspan=3, pady=(4, 12), sticky="w"
        )
        ttk.Radiobutton(frame, text="OpenMW", variable=self.engine, value="openmw", command=self.update_engine).grid(
            row=2, column=0, sticky="w"
        )
        ttk.Radiobutton(
            frame, text="Original Morrowind + MWSE", variable=self.engine, value="mwse", command=self.update_engine
        ).grid(row=2, column=1, columnspan=2, sticky="w")
        self.openmw_entry = ttk.Entry(frame, textvariable=self.openmw_exe, width=58)
        self.openmw_entry.grid(row=3, column=0, columnspan=2, pady=(10, 0), sticky="ew")
        self.openmw_button = ttk.Button(frame, text="Browse OpenMW…", command=self.browse_openmw)
        self.openmw_button.grid(row=3, column=2, padx=(8, 0), pady=(10, 0))
        ttk.Label(frame, textvariable=self.status, wraplength=520).grid(
            row=4, column=0, columnspan=3, pady=(16, 12), sticky="w"
        )
        self.start_button = ttk.Button(frame, text="Start Sentient Morrowind", command=self.start)
        self.start_button.grid(row=5, column=0, columnspan=3, sticky="ew")
        ttk.Button(frame, text="Open Control Panel", command=lambda: webbrowser.open("http://127.0.0.1:50008")).grid(
            row=6, column=0, columnspan=3, pady=(8, 0), sticky="ew"
        )
        self.update_engine()
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        if self.autoplay:
            self.window.after(300, self.start)

    def update_engine(self) -> None:
        enabled = self.engine.get() == "openmw"
        state = "normal" if enabled else "disabled"
        self.openmw_entry.configure(state=state)
        self.openmw_button.configure(state=state)

    def browse_openmw(self) -> None:
        chosen = filedialog.askopenfilename(
            title="Select openmw.exe",
            filetypes=[("OpenMW executable", "openmw.exe"), ("All files", "*.*")],
        )
        if chosen:
            self.openmw_exe.set(chosen)

    def game_path(self) -> Path | None:
        if self.engine.get() == "mwse":
            return self.install_root / "Morrowind.exe"
        configured = self.openmw_exe.get().strip().strip('"')
        if configured:
            candidate = Path(configured).expanduser()
            if candidate.is_file():
                return candidate
        for candidate in openmw_candidates(self.install_root):
            if candidate.is_file():
                return candidate
        selected = filedialog.askopenfilename(
            title="Select openmw.exe",
            filetypes=[("OpenMW executable", "openmw.exe"), ("All files", "*.*")],
        )
        if selected:
            self.openmw_exe.set(selected)
            return Path(selected)
        return None

    def start(self) -> None:
        if self.daemon is not None and self.daemon.poll() is None:
            messagebox.showinfo("Sentient Morrowind", "Sentient is already running.")
            return
        main_py = self.install_root / "main.py"
        if not main_py.is_file() or not (self.install_root / "Data Files/Morrowind.esm").is_file():
            messagebox.showerror(
                "Sentient Morrowind",
                "Run setup (sentient_morrowind_setup.pyw or Install Sentient.cmd) and select your Morrowind folder first.",
            )
            return
        game_path = self.game_path()
        if game_path is None or not game_path.is_file():
            messagebox.showerror("Sentient Morrowind", "The selected game executable was not found.")
            return
        if self.engine.get() == "mwse" and not (self.install_root / "MWSE.dll").is_file():
            if not messagebox.askyesno("MWSE check", "MWSE.dll was not found beside Morrowind.exe. Start anyway?"):
                return

        env_template = self.install_root / "env_template.txt"
        env_path = self.install_root / ".env"
        if not env_path.exists() and not (self.install_root / ".env.txt").exists() and env_template.is_file():
            try:
                shutil.copyfile(env_template, env_path)
            except OSError as exc:
                messagebox.showerror("Sentient Morrowind", f"Could not create .env:\n{exc}")
                return

        self.start_button.configure(state="disabled")
        if sentient_oneclick is None or not self.config.get("manage_model", True):
            self._spawn_daemon(main_py, game_path)
            return
        self.status.set("Starting LM Studio and the AI model...")

        def say(message: str) -> None:
            self.window.after(0, lambda m=message: self.status.set(m))

        def prepare() -> None:
            try:
                sentient_oneclick.ensure_ai_running(self.install_root, say)
            except Exception as exc:
                error = str(exc)
                self.window.after(0, lambda e=error: self.fail_start(e))
                return
            self.window.after(0, lambda: self._spawn_daemon(main_py, game_path))

        threading.Thread(target=prepare, daemon=True).start()

    def _spawn_daemon(self, main_py: Path, game_path: Path) -> None:
        try:
            (self.install_root / READY_PATH_NAME).unlink(missing_ok=True)
            private = sentient_oneclick.runtime_python() if sentient_oneclick else None
            python_exe = private or Path(sys.executable)
            if python_exe.name.lower() == "pythonw.exe" and (python_exe.parent / "python.exe").is_file():
                python_exe = python_exe.parent / "python.exe"
            flags = sentient_oneclick.PY_FLAGS if private else []
            env = dict(os.environ)
            env["SENTIENT_MORROWIND_RUNTIME"] = self.engine.get()
            if self.engine.get() == "openmw":
                env["SENTIENT_MORROWIND_OPENMW_EXECUTABLE"] = str(game_path)
            else:
                env.pop("SENTIENT_MORROWIND_OPENMW_EXECUTABLE", None)
            self.daemon = subprocess.Popen(
                [str(python_exe), *flags, "-B", str(main_py)],
                cwd=str(self.install_root), env=env,
                creationflags=CREATE_NO_WINDOW,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            self.fail_start(f"Could not start the AI:\n{exc}")
            return
        self.status.set("Starting the AI...")
        self._wait_for_daemon(game_path)

    def _wait_for_daemon(self, game_path: Path, started_at: float | None = None) -> None:
        if started_at is None:
            started_at = time.monotonic()
        if self.daemon is None or self.daemon.poll() is not None:
            self.fail_start("The AI stopped before it became ready. See daemon_debug.log.")
            return
        try:
            ready_path = self.install_root / READY_PATH_NAME
            ready = json.loads(ready_path.read_text(encoding="utf-8"))
            if (isinstance(ready, dict) and ready.get("pid") == self.daemon.pid
                    and ready.get("contract") == "sentient_morrowind.daemon_ready.v1"):
                webbrowser.open(str(ready.get("web_panel_url") or "http://127.0.0.1:50008"))
                self._start_game(game_path)
                return
        except (OSError, ValueError):
            pass
        if time.monotonic() - started_at > 45:
            self.fail_start("The AI did not become ready within 45 seconds. See daemon_debug.log.")
            return
        self.window.after(250, lambda: self._wait_for_daemon(game_path, started_at))

    def _start_game(self, game_path: Path) -> None:
        try:
            self.game = subprocess.Popen([str(game_path)], cwd=str(game_path.parent))
        except OSError as exc:
            self.fail_start(f"The game could not start: {exc}")
            return
        self.status.set("AI ready. Game started. Close the game to stop Sentient.")
        self.window.after(500, self._poll_game)

    def _poll_game(self) -> None:
        if self.game is not None and self.game.poll() is None:
            self.window.after(500, self._poll_game)
            return
        self.stop_daemon()
        self.status.set("Game closed. Sentient stopped.")
        self.start_button.configure(state="normal")

    def fail_start(self, message: str) -> None:
        self.stop_daemon()
        self.status.set(message)
        self.start_button.configure(state="normal")
        messagebox.showerror("Sentient Morrowind", message)

    def stop_daemon(self) -> None:
        if self.daemon is not None and self.daemon.poll() is None:
            try:
                self.daemon.terminate()
                self.daemon.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    self.daemon.kill()
                except OSError:
                    pass
        self.daemon = None

    def close(self) -> None:
        if self.game is not None and self.game.poll() is None:
            if not messagebox.askyesno("Sentient Morrowind", "The game is still running. Stop the AI and close this launcher?"):
                return
        self.stop_daemon()
        self.window.destroy()


if __name__ == "__main__":
    app = tk.Tk()
    LauncherWindow(app)
    app.mainloop()
