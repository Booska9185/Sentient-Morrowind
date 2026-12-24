"""Start Sentient when MO2 launches one of its supported games."""

import json
import os
from pathlib import Path
import subprocess
import shutil
import uuid

import mobase
from PyQt6.QtGui import QIcon
from PyQt6.QtWidgets import QMessageBox


GAMES = {
    "morrowind": {"morrowind.exe", "openmw.exe", "openmw-launcher.exe"},
    "oblivion": {"oblivion.exe", "obse_loader.exe", "obse_steam_loader.exe"},
    "fallout3": {"fallout3.exe", "fose_loader.exe"},
    "falloutnv": {"falloutnv.exe", "nvse_loader.exe"},
    "skyrim_le": {"tesv.exe", "skse_loader.exe"},
    "skyrim_se": {"skyrimse.exe", "skse64_loader.exe"},
    "fallout4": {"fallout4.exe", "f4se_loader.exe"},
}
GAME_BY_BINARY = dict(zip(("morrowind.exe", "oblivion.exe", "fallout3.exe", "falloutnv.exe", "tesv.exe",
                            "skyrimse.exe", "fallout4.exe"), GAMES))

def _is_openmw(application):
    return Path(application).name.casefold() == "openmw.exe"


def _morrowind_launch_env(organizer, application, base=None):
    """Attest the exact MO2 game callback; never inherit another engine's route."""
    env = dict(os.environ if base is None else base)
    for key in list(env):
        if (key.upper().startswith(("SENTIENT_MORROWIND_OPENMW_", "SENTIENT_OPENMW_"))
                or key.upper() in ("SENTIENT_MORROWIND_RUNTIME", "SENTIENT_MORROWIND_LAUNCH_BINARY")):
            env.pop(key, None)
    exe = Path(application)
    binary = exe.name.casefold()
    if binary not in ("morrowind.exe", "openmw.exe") or not exe.is_absolute() or not exe.is_file():
        raise ValueError("MO2 did not supply an existing absolute game executable")
    exe = exe.resolve(strict=True)
    env["SENTIENT_MORROWIND_LAUNCH_BINARY"] = str(exe)
    env["SENTIENT_MORROWIND_RUNTIME"] = "openmw" if binary == "openmw.exe" else "mwse"
    if binary == "morrowind.exe":
        return env
    env["SENTIENT_MORROWIND_OPENMW_EXECUTABLE"] = str(exe)
    # MO2's selected profile, not an inherited profile name or guessed Default.
    paths = []
    try:
        profile = organizer.profile()
        if profile is not None:
            paths.append(Path(profile.absolutePath()))
    except (AttributeError, OSError, TypeError, ValueError):
        pass
    try:
        paths.append(Path(organizer.profilePath()))
    except (AttributeError, OSError, TypeError, ValueError):
        pass
    profiles = {p.resolve(strict=True) for p in paths if p.is_absolute() and p.is_dir()}
    if len(profiles) != 1:
        raise ValueError("MO2 selected OpenMW profile missing or ambiguous")
    profile = next(iter(profiles))
    env["SENTIENT_MORROWIND_OPENMW_MO2_PROFILE"] = str(profile)
    env["SENTIENT_OPENMW_PROFILE"] = str(profile)  # older helper compatibility
    try:
        visible = Path(organizer.resolvePath("scripts/sentient_morrowind/ai_response.json"))
        if (not visible.is_absolute() or not visible.is_file()
                or tuple(p.casefold() for p in visible.parts[-3:]) !=
                    ("scripts", "sentient_morrowind", "ai_response.json")):
            raise ValueError("invalid resolved response file")
        env["SENTIENT_OPENMW_RESPONSE"] = str(visible.resolve(strict=True))
    except (AttributeError, OSError, TypeError, ValueError):
        pass  # diagnostic legacy hint only; backend attested OpenMW data-local is authoritative
    return env


def _pick_python(private, configured):
    values = (configured, private, shutil.which("python.exe"))
    for value in values:
        if value:
            candidate = Path(value)
            if ("windowsapps" not in {part.casefold() for part in candidate.parts}
                    and candidate.is_absolute() and candidate.is_file()):
                return str(candidate)
    return ""


class SentientStartup(mobase.IPluginTool):
    def __init__(self):
        super().__init__()

    def init(self, organizer):
        self.organizer = organizer
        self.sessions = {}
        return organizer.onAboutToRun(self.about_to_run) and organizer.onFinishedRun(self.finished_run)

    def name(self):
        return "Sentient Startup"

    def displayName(self):
        return "Sentient startup log"

    def tooltip(self):
        return "Open the Sentient startup log for the current game."

    def icon(self):
        return QIcon()

    def display(self):
        game = self.organizer.managedGame()
        if game is not None:
            log = Path(game.gameDirectory().absolutePath()) / "sentient_mo2.log"
            if log.is_file():
                os.startfile(str(log))
                return
        QMessageBox.information(None, "Sentient Startup", "No Sentient startup log exists for this game yet.")

    def author(self):
        return "Sentient"

    def description(self):
        return "Starts Sentient services for supported game launches."

    def version(self):
        return mobase.VersionInfo(1, 0, 0, mobase.ReleaseType.FINAL)

    def isActive(self):
        return True

    def requirements(self):
        return []

    def settings(self):
        return []

    def about_to_run(self, application):
        game = self.organizer.managedGame()
        if game is None:
            return True
        binary = Path(application).name.casefold()
        managed = Path(game.binaryName()).name.casefold()
        if binary == "openmw-launcher.exe":
            return True  # The launcher can exit while the actual game is starting.
        key = "morrowind" if _is_openmw(application) else GAME_BY_BINARY.get(managed)
        if not key or binary not in GAMES[key]:
            return True
        root = Path(game.gameDirectory().absolutePath())
        bootstrap = root / "sentient_mo2_start.py"
        if not bootstrap.is_file():
            if _is_openmw(application):
                print(f"Sentient: no daemon installed in {root}. Run Sentient Setup and select this MO2 instance's managed game folder.")
            return True

        previous = self.sessions.get(key)
        if previous and previous[0].poll() is None:
            if key == "morrowind" and any(Path(p).name.casefold() != Path(application).name.casefold() for p in previous[2]):
                print("Sentient: another Morrowind runtime is already running; close that session first.")
                return True
            previous[2].add(os.path.normcase(application))
            return True

        stop = root / f".sentient-mo2-{uuid.uuid4().hex}.stop"
        log_path = root / "sentient_mo2.log"
        try:
            settings = json.loads((root / ".sentient_mo2.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            settings = {}
        local_app_data = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
        private = local_app_data / "Sentient/python-3.12.10/python.exe"
        interpreter = _pick_python(private, settings.get("python"))
        if not interpreter:
            print(f"Sentient: Python was not found for {root}. Run Sentient Setup with your installed Python.")
            return True
        argv = [interpreter, "-E", "-s", "-B", str(bootstrap), key, str(stop), str(os.getpid())]
        if key == "oblivion":
            ini = self.organizer.resolvePath("OBSE/Plugins/OblivionAIChat.ini")
            if ini and Path(ini).is_file():
                argv.extend(("--oblivion-ini", ini))
        try:
            launch_options = {"env": _morrowind_launch_env(self.organizer, application)} if key == "morrowind" else {}
            with log_path.open("a", encoding="utf-8") as log:
                proc = subprocess.Popen(argv, cwd=root, stdin=subprocess.DEVNULL, stdout=log,
                                        stderr=subprocess.STDOUT, creationflags=subprocess.CREATE_NO_WINDOW, **launch_options)
        except (OSError, ValueError) as exc:
            print(f"Sentient startup failed for {root}: {exc}")
        else:
            self.sessions[key] = proc, stop, {os.path.normcase(application)}
        return True

    def finished_run(self, application, _exit_code):
        executable = os.path.normcase(application)
        for key, (_, stop, executables) in list(self.sessions.items()):
            if executable in executables:
                executables.discard(executable)
                if not executables:
                    try:
                        stop.touch()
                    except OSError as exc:
                        print(f"Sentient: could not notify the startup process that the game exited: {exc}")
                    del self.sessions[key]


def createPlugin():
    return SentientStartup()
