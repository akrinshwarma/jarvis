from datetime import datetime
import fnmatch
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from typing import Callable
import urllib.request

import numpy as np

BASE_DIR = Path(__file__).parent.resolve()
PLAYBOOKS_FILE = BASE_DIR / "playbooks.json"
SCHEDULES_FILE = BASE_DIR / "schedules.json"
WHISPER_CACHE_DIR = BASE_DIR / "models" / "whisper"
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")
PREFERRED_OLLAMA_MODELS = [
    "qwen2.5:7b",
    "qwen2.5:3b",
    "llama3.1:8b",
    "llama3.2:latest",
    "llama3.2:3b",
    "llama3.2",
]

_ANNOUNCE_CB: Callable[[str], None] | None = None
_EXECUTE_CB: Callable[[str], str] | None = None
_SCHED_LOCK = threading.Lock()


def ensure_homebrew_path() -> None:
    """Ensure LaunchAgent processes can locate Homebrew tools (ollama, ffmpeg, imagesnap)."""
    extra = ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
    current = os.environ.get("PATH", "").split(":")
    merged = []
    for p in extra + current:
        if p and p not in merged:
            merged.append(p)
    os.environ["PATH"] = ":".join(merged)
    os.environ.setdefault("HF_HOME", str(BASE_DIR / "models" / "hf_cache"))


def load_env_file(base_dir: Path = BASE_DIR) -> None:
    """Load KEY=VALUE pairs from .env into os.environ without overwriting existing vars."""
    ensure_homebrew_path()
    env_path = base_dir / ".env"
    if not env_path.exists():
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


def has_internet(timeout: float = 1.8) -> bool:
    """Fast connectivity probe to determine whether cloud Gemini APIs are reachable."""
    for host, port in (("generativelanguage.googleapis.com", 443), ("1.1.1.1", 443)):
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            continue
    return False


# ==========================================
# 1. CLOSED-LOOP ENVIRONMENT VERIFICATION
# ==========================================

def _osascript_quiet(script: str, timeout: int = 4) -> str:
    try:
        res = subprocess.run(
            ["osascript", "-e", script], capture_output=True, text=True, timeout=timeout
        )
        return res.stdout.strip() if res.returncode == 0 else ""
    except Exception:
        return ""


def get_environment_snapshot() -> str:
    """Capture a lightweight state snapshot (active app, window title, Helium URL, Apple Music state) to verify whether an action succeeded."""
    front_app = _osascript_quiet(
        'tell application "System Events" to get name of first application process whose frontmost is true'
    )
    win_title = _osascript_quiet(
        'tell application "System Events" to get name of front window of (first application process whose frontmost is true)'
    )
    parts = [f"FrontApp: {front_app or 'unknown'}"]
    if win_title:
        parts.append(f"Window: {win_title[:90]}")

    if front_app == "Helium":
        url = _osascript_quiet('tell application "Helium" to get URL of active tab of front window')
        if url:
            parts.append(f"HeliumURL: {url[:110]}")

    music_running = _osascript_quiet(
        'tell application "System Events" to (name of processes) contains "Music"'
    )
    if music_running == "true":
        m_state = _osascript_quiet(
            'tell application "Music" to if player state is playing then return "Playing: " & (name of current track) & " (shuffle=" & (shuffle enabled as text) & ")" else return "Paused"'
        )
        if m_state:
            parts.append(f"Music: {m_state}")

    return " | ".join(parts)


# ==========================================
# 2. SELF-AUTHORING PLAYBOOKS (playbooks.json)
# ==========================================

def _read_playbooks() -> dict[str, dict]:
    if not PLAYBOOKS_FILE.exists():
        return {}
    try:
        data = json.loads(PLAYBOOKS_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_playbooks(data: dict[str, dict]) -> None:
    tmp = PLAYBOOKS_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, PLAYBOOKS_FILE)


def save_playbook(name: str, trigger: str, steps: str) -> str:
    """Save a proven, reusable multi-step recipe to playbooks.json so J.A.R.V.I.S. executes it accurately on the first try next time."""
    key = re.sub(r"[^a-z0-9_]+", "_", name.strip().lower()).strip("_") or f"playbook_{int(time.time())}"
    books = _read_playbooks()
    books[key] = {
        "name": name.strip(),
        "trigger": trigger.strip(),
        "steps": steps.strip(),
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
    }
    _write_playbooks(books)
    return f"Saved playbook '{name}' to playbooks.json."


def list_playbooks() -> str:
    """List all learned multi-step playbooks."""
    books = _read_playbooks()
    if not books:
        return "No learned playbooks yet."
    return "\n".join(
        f"- {v.get('name', k)} (when: {v.get('trigger', '')}): {v.get('steps', '')}"
        for k, v in books.items()
    )


def search_playbooks(query: str, limit: int = 3) -> str:
    """Find saved playbooks relevant to a task or app before starting execution."""
    books = _read_playbooks()
    if not books:
        return ""
    q_words = set(re.findall(r"[a-z0-9]+", query.lower()))
    if not q_words:
        return ""
    scored = []
    for k, v in books.items():
        haystack = f"{k} {v.get('name', '')} {v.get('trigger', '')} {v.get('steps', '')}".lower()
        h_words = set(re.findall(r"[a-z0-9]+", haystack))
        overlap = len(q_words & h_words)
        if overlap > 0:
            scored.append((overlap, v))
    scored.sort(key=lambda item: item[0], reverse=True)
    if not scored:
        return ""
    return "\n".join(f"- {v.get('name')}: {v.get('steps')}" for _, v in scored[:limit])


# ==========================================
# 3. BACKGROUND SCHEDULER, WATCHERS & ASYNC BUILDS
# ==========================================

def _read_schedules() -> dict:
    default = {"tasks": [], "watchers": []}
    if not SCHEDULES_FILE.exists():
        SCHEDULES_FILE.write_text(json.dumps(default, indent=2), encoding="utf-8")
        return default
    try:
        data = json.loads(SCHEDULES_FILE.read_text(encoding="utf-8"))
        data.setdefault("tasks", [])
        data.setdefault("watchers", [])
        return data
    except Exception:
        return default


def _write_schedules(data: dict) -> None:
    tmp = SCHEDULES_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, SCHEDULES_FILE)


def schedule_task(
    name: str,
    time_hhmm: str,
    action_goal: str,
    repeat_daily: bool = True,
) -> str:
    """Schedule an autonomous background task at a 24-hour time (e.g., '08:00' or '23:00'). Runs even while J.A.R.V.I.S. is in standby."""
    if not re.match(r"^\d{1,2}:\d{2}$", time_hhmm.strip()):
        return "Invalid time format. Use 24-hour HH:MM like '08:30' or '23:00'."
    hh, mm = [int(x) for x in time_hhmm.strip().split(":")]
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return "Time out of range. Use 00:00 to 23:59."
    norm_time = f"{hh:02d}:{mm:02d}"

    with _SCHED_LOCK:
        data = _read_schedules()
        data["tasks"] = [t for t in data["tasks"] if t.get("name", "").lower() != name.strip().lower()]
        data["tasks"].append({
            "name": name.strip(),
            "time": norm_time,
            "goal": action_goal.strip(),
            "repeat_daily": bool(repeat_daily),
            "last_run_date": "",
        })
        _write_schedules(data)
    cadence = "daily" if repeat_daily else "once"
    return f"Scheduled '{name}' at {norm_time} ({cadence})."


def remove_schedule(name: str) -> str:
    """Delete a scheduled task or folder watcher by name."""
    target = name.strip().lower()
    with _SCHED_LOCK:
        data = _read_schedules()
        before = len(data["tasks"]) + len(data["watchers"])
        data["tasks"] = [t for t in data["tasks"] if t.get("name", "").lower() != target]
        data["watchers"] = [w for w in data["watchers"] if w.get("name", "").lower() != target]
        after = len(data["tasks"]) + len(data["watchers"])
        _write_schedules(data)
    if before == after:
        return f"No schedule or watcher named '{name}' found."
    return f"Removed '{name}'."


def add_folder_watcher(
    name: str,
    folder_path: str,
    file_pattern: str,
    destination_folder: str,
) -> str:
    """Automatically watch a folder (e.g., '~/Desktop' or '~/Downloads') and move matching files (e.g., 'Screenshot*.png' or '*.pdf') into destination_folder."""
    src = str(Path(folder_path).expanduser().resolve())
    dst = str(Path(destination_folder).expanduser().resolve())
    if not os.path.isdir(src):
        return f"Source folder does not exist: {src}"
    os.makedirs(dst, exist_ok=True)

    with _SCHED_LOCK:
        data = _read_schedules()
        data["watchers"] = [w for w in data["watchers"] if w.get("name", "").lower() != name.strip().lower()]
        data["watchers"].append({
            "name": name.strip(),
            "source": src,
            "pattern": file_pattern.strip(),
            "destination": dst,
        })
        _write_schedules(data)
    return f"Watcher '{name}' active: moving '{file_pattern}' from {src} to {dst}."


def list_schedules() -> str:
    """List all scheduled autonomous tasks and active folder watchers."""
    with _SCHED_LOCK:
        data = _read_schedules()
    lines = []
    if data["tasks"]:
        lines.append("Scheduled Tasks:")
        for t in data["tasks"]:
            lines.append(f"- {t['name']} at {t['time']} ({'daily' if t.get('repeat_daily') else 'once'}): {t['goal']}")
    if data["watchers"]:
        lines.append("Folder Watchers:")
        for w in data["watchers"]:
            lines.append(f"- {w['name']}: '{w['pattern']}' in {w['source']} -> {w['destination']}")
    return "\n".join(lines) or "No scheduled tasks or folder watchers configured."


def run_background_command(cmd: str, label: str = "Background job", cwd: str = "") -> str:
    """Start a long-running terminal command, build, or script asynchronously in the background. J.A.R.V.I.S. will announce aloud when it completes."""
    work_dir = str(Path(cwd).expanduser().resolve()) if cwd.strip() else str(BASE_DIR)
    if not os.path.isdir(work_dir):
        work_dir = str(BASE_DIR)

    def _worker():
        started = time.time()
        try:
            res = subprocess.run(
                cmd, shell=True, cwd=work_dir, capture_output=True, text=True, timeout=1800
            )
            elapsed = int(time.time() - started)
            if res.returncode == 0:
                msg = f"Sir, {label} finished cleanly in {elapsed} seconds."
            else:
                err_tail = (res.stderr or res.stdout).strip().splitlines()
                err_hint = err_tail[-1][:90] if err_tail else f"exit code {res.returncode}"
                msg = f"Apologies, sir—{label} failed with exit code {res.returncode}: {err_hint}."
        except subprocess.TimeoutExpired:
            msg = f"Sir, {label} timed out after 30 minutes."
        except Exception as e:
            msg = f"Sir, {label} ran into an error: {e}."

        print(f"[Background Job] {msg}", flush=True)
        if _ANNOUNCE_CB is not None:
            _ANNOUNCE_CB(msg)

    threading.Thread(target=_worker, daemon=True).start()
    return f"Started '{label}' in the background. I will notify you as soon as it finishes."


def start_background_daemons(
    announce_cb: Callable[[str], None],
    execute_cb: Callable[[str], str],
    stop_event: threading.Event,
) -> None:
    """Start persistent daemon thread handling scheduled tasks and folder watchers (active even in standby)."""
    global _ANNOUNCE_CB, _EXECUTE_CB
    _ANNOUNCE_CB = announce_cb
    _EXECUTE_CB = execute_cb
    _read_schedules()

    def _daemon_loop():
        while not stop_event.is_set():
            now = datetime.now()
            today = now.strftime("%Y-%m-%d")
            hhmm = now.strftime("%H:%M")

            due_tasks = []
            with _SCHED_LOCK:
                data = _read_schedules()
                changed = False
                kept_tasks = []
                for task in data["tasks"]:
                    if task.get("time") == hhmm and task.get("last_run_date") != today:
                        due_tasks.append(dict(task))
                        task["last_run_date"] = today
                        changed = True
                        if task.get("repeat_daily", True):
                            kept_tasks.append(task)
                    else:
                        kept_tasks.append(task)
                if changed:
                    data["tasks"] = kept_tasks
                    _write_schedules(data)
                watchers = list(data["watchers"])

            for task in due_tasks:
                def _run_scheduled(t=task):
                    print(f"[Scheduler] Triggering '{t['name']}': {t['goal']}", flush=True)
                    try:
                        summary = execute_cb(t["goal"])
                        if summary:
                            announce_cb(f"Scheduled update for {t['name']}, sir: {summary}")
                    except Exception as e:
                        print(f"[Scheduler Error] {t['name']}: {e}", flush=True)
                threading.Thread(target=_run_scheduled, daemon=True).start()

            for w in watchers:
                src = Path(w["source"])
                dst = Path(w["destination"])
                pattern = w["pattern"]
                if not src.is_dir():
                    continue
                try:
                    for item in src.iterdir():
                        if not item.is_file() or item.name.startswith("."):
                            continue
                        if not fnmatch.fnmatch(item.name, pattern):
                            continue
                        if (time.time() - item.stat().st_mtime) < 4.0:
                            continue
                        dst.mkdir(parents=True, exist_ok=True)
                        target_path = dst / item.name
                        if target_path.exists():
                            target_path = dst / f"{item.stem}_{int(time.time())}{item.suffix}"
                        shutil.move(str(item), str(target_path))
                        print(f"[Watcher:{w['name']}] Moved {item.name} -> {target_path}", flush=True)
                except Exception as e:
                    print(f"[Watcher Error] {w['name']}: {e}", flush=True)

            stop_event.wait(15.0)

    threading.Thread(target=_daemon_loop, daemon=True).start()


# ==========================================
# 4. SELF-MANAGED VENV DEPENDENCY INSTALLER
# ==========================================

def install_venv_package(package_name: str) -> str:
    """Install a Python package into J.A.R.V.I.S.'s own virtual environment so self-modified code can use new libraries."""
    pkg = package_name.strip()
    if not re.match(r"^[A-Za-z0-9_.\-\[\]>=<,!~]+$", pkg):
        return f"Refused: '{pkg}' does not look like a valid PyPI package specifier."
    try:
        res = subprocess.run(
            [sys.executable, "-m", "pip", "install", "-U", pkg],
            capture_output=True,
            text=True,
            timeout=180,
        )
        if res.returncode == 0:
            return f"Installed '{pkg}' into J.A.R.V.I.S.'s venv."
        err_lines = (res.stderr or res.stdout).strip().splitlines()
        return f"pip install failed for '{pkg}': {err_lines[-1] if err_lines else res.returncode}"
    except Exception as e:
        return f"pip install error: {e}"


# ==========================================
# 5. HARDENED OFFLINE LOCAL AUTONOMY (faster-whisper + Ollama)
# ==========================================

class OfflineAutonomousBrain:
    """Reliable local STT (faster-whisper with pinned project cache) + local tool-calling LLM (Ollama)."""

    def __init__(self):
        self._whisper_model = None
        self._whisper_last_error: str = ""
        self._ollama_model: str | None = None
        self._ollama_last_error: str = ""
        self._ollama_launch_attempted = False

    def _ensure_whisper(self):
        if self._whisper_model is not None:
            return self._whisper_model

        WHISPER_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        try:
            from faster_whisper import WhisperModel
        except Exception as e:
            self._whisper_last_error = f"faster-whisper not installed in venv ({e})"
            print(f"[Offline STT] {self._whisper_last_error}", flush=True)
            return None

        # 1. Try local cached model first so offline mode NEVER hits HuggingFace
        try:
            self._whisper_model = WhisperModel(
                "base.en",
                device="cpu",
                compute_type="int8",
                download_root=str(WHISPER_CACHE_DIR),
                local_files_only=True,
            )
            self._whisper_last_error = ""
            print(f"[Offline STT] Loaded cached Whisper base.en from {WHISPER_CACHE_DIR}", flush=True)
            return self._whisper_model
        except Exception as local_err:
            # 2. If online, download once into pinned project cache
            if has_internet(timeout=1.5):
                try:
                    print("[Offline STT] Caching Whisper base.en locally for future offline use...", flush=True)
                    self._whisper_model = WhisperModel(
                        "base.en",
                        device="cpu",
                        compute_type="int8",
                        download_root=str(WHISPER_CACHE_DIR),
                        local_files_only=False,
                    )
                    self._whisper_last_error = ""
                    return self._whisper_model
                except Exception as dl_err:
                    self._whisper_last_error = f"Download failed: {dl_err}"
            else:
                self._whisper_last_error = (
                    f"Whisper base.en not cached at {WHISPER_CACHE_DIR} ({local_err})"
                )
            print(f"[Offline STT Error] {self._whisper_last_error}", flush=True)
            return None

    def warm_cache_if_online(self) -> None:
        """Non-blocking startup warm-up so Whisper base.en is ready before Wi-Fi ever drops."""
        def _bg():
            if has_internet(timeout=1.5):
                self._ensure_whisper()
        threading.Thread(target=_bg, daemon=True).start()

    def transcribe_pcm16(self, pcm_int16: np.ndarray) -> tuple[str, str]:
        """Return (transcript, error_message)."""
        model = self._ensure_whisper()
        if model is None:
            return "", self._whisper_last_error or "Local Whisper model unavailable."
        try:
            audio_f32 = pcm_int16.astype(np.float32) / 32768.0
            segments, _ = model.transcribe(
                audio_f32,
                language="en",
                beam_size=1,
                vad_filter=True,
            )
            text = " ".join(seg.text.strip() for seg in segments).strip()
            return text, ""
        except Exception as e:
            self._whisper_last_error = str(e)
            print(f"[Offline STT Runtime Error] {e}", flush=True)
            return "", str(e)

    def _query_ollama_tags(self) -> list[str]:
        with urllib.request.urlopen(f"{OLLAMA_URL}/api/tags", timeout=2.5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return [m["name"] for m in data.get("models", []) if "name" in m]

    def _ensure_ollama_running(self) -> bool:
        try:
            self._query_ollama_tags()
            return True
        except Exception:
            pass

        if self._ollama_launch_attempted:
            return False
        self._ollama_launch_attempted = True
        ensure_homebrew_path()
        ollama_bin = shutil.which("ollama")
        if not ollama_bin:
            self._ollama_last_error = "Ollama binary not found in PATH (/opt/homebrew/bin)."
            return False

        try:
            print(f"[Offline LLM] Starting Ollama server via {ollama_bin} serve...", flush=True)
            subprocess.Popen(
                [ollama_bin, "serve"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            for _ in range(12):
                time.sleep(0.5)
                try:
                    self._query_ollama_tags()
                    return True
                except Exception:
                    continue
        except Exception as e:
            self._ollama_last_error = f"Failed to launch Ollama: {e}"
        return False

    def _pick_ollama_model(self) -> str | None:
        if not self._ensure_ollama_running():
            if not self._ollama_last_error:
                self._ollama_last_error = f"Ollama daemon unreachable at {OLLAMA_URL}."
            return None
        try:
            installed = self._query_ollama_tags()
            if not installed:
                self._ollama_last_error = "Ollama is running, but no local models are pulled (run: ollama pull qwen2.5:3b)."
                return None
            for pref in PREFERRED_OLLAMA_MODELS:
                if pref in installed:
                    self._ollama_model = pref
                    self._ollama_last_error = ""
                    return pref
            self._ollama_model = installed[0]
            self._ollama_last_error = ""
            return self._ollama_model
        except Exception as e:
            self._ollama_last_error = f"Ollama tag lookup failed: {e}"
            return None

    def _ollama_chat(self, model: str, messages: list[dict]) -> str:
        payload = json.dumps({
            "model": model,
            "messages": messages,
            "stream": False,
            "options": {"temperature": 0.2},
        }).encode("utf-8")
        req = urllib.request.Request(
            f"{OLLAMA_URL}/api/chat",
            data=payload,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=45) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return (data.get("message", {}).get("content") or "").strip()

    def _fast_local_command(self, user_text: str, tools_map: dict) -> tuple[str, str] | None:
        """Zero-LLM instant local reflexes that always work even if Ollama isn't running."""
        low = user_text.lower().strip()
        if any(p in low for p in ("turn off", "shut down", "power off", "exit jarvis")):
            return "Powering down local systems, sir. Goodbye.", "SHUTDOWN"
        if any(p in low for p in ("go to sleep", "standby", "sleep mode")):
            return "Entering local standby, sir.", "SLEEP"
        if "pause music" in low and "music_playback_control" in tools_map:
            tools_map["music_playback_control"]("pause")
            return "Paused Apple Music, sir.", ""
        if "next song" in low or "next track" in low:
            if "music_playback_control" in tools_map:
                tools_map["music_playback_control"]("next")
                return "Skipped to the next track, sir.", ""
        m_vol = re.search(r"volume\s+(?:to\s+)?(\d{1,3})", low)
        if m_vol and "system_volume" in tools_map:
            lvl = max(0, min(100, int(m_vol.group(1))))
            tools_map["system_volume"](level=lvl)
            return f"Volume set to {lvl} percent, sir.", ""
        return None

    def respond(self, user_text: str, tools_map: dict) -> tuple[str, str]:
        """Process a spoken request offline using Ollama and local Mac tools.
        Returns (spoken_reply, control_signal) where control_signal is '', 'SLEEP', or 'SHUTDOWN'."""
        instant = self._fast_local_command(user_text, tools_map)
        if instant is not None:
            return instant

        model = self._pick_ollama_model()
        if not model:
            print(f"[Offline LLM Error] {self._ollama_last_error}", flush=True)
            return (
                f"Local language model is offline, sir: {self._ollama_last_error}",
                "",
            )

        local_tool_names = [
            "system_volume", "mac_system_control", "manage_app", "get_system_info",
            "music_list_playlists", "music_play_playlist", "music_play_search",
            "music_playback_control", "music_navigate", "app_click_menu",
            "app_inspect_ui", "app_click_ui", "app_type_ui", "app_shortcut",
            "set_timer", "finder_search", "clipboard_tool", "apple_notes_reminders",
            "calculate_math", "run_command", "run_background_command",
            "read_memory", "remember_fact", "list_protocols",
        ]
        tool_guide = "\n".join(
            f"- {name}: {(tools_map[name].__doc__ or '').splitlines()[0]}"
            for name in local_tool_names
            if name in tools_map
        )

        sys_prompt = (
            "You are J.A.R.V.I.S. running in offline local autonomy mode on macOS. "
            "Respond like Paul Bettany's J.A.R.V.I.S.: refined British wit, 1-2 crisp spoken sentences, zero markdown. "
            "If you need to execute a local Mac tool, respond ONLY with valid JSON: "
            '{"tool": "tool_name", "args": {"param": "value"}}.\n'
            f"Available local tools:\n{tool_guide}"
        )

        messages = [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": user_text},
        ]

        try:
            reply = self._ollama_chat(model, messages)
            json_match = re.search(r"\{.*\}", reply, flags=re.DOTALL)
            if json_match:
                try:
                    call = json.loads(json_match.group(0))
                    tool_name = call.get("tool")
                    tool_args = call.get("args") or {}
                    if tool_name in tools_map and isinstance(tool_args, dict):
                        print(f"[Offline Tool] {tool_name}({tool_args})", flush=True)
                        result = tools_map[tool_name](**tool_args)
                        print(f"[Offline Result] {str(result)[:160]}", flush=True)
                        messages.append({"role": "assistant", "content": reply})
                        messages.append({
                            "role": "user",
                            "content": f"Tool result: {result}. Give a brief 1-sentence spoken confirmation.",
                        })
                        return self._ollama_chat(model, messages), ""
                except Exception as tool_err:
                    print(f"[Offline Tool Error] {tool_err}", flush=True)
            return reply, ""
        except Exception as e:
            self._ollama_last_error = str(e)
            print(f"[Offline LLM Runtime Error] {e}", flush=True)
            return f"Local brain hit a snag, sir: {e}.", ""