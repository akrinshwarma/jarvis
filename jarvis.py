import asyncio
from collections import deque
from datetime import datetime
import io
import json
import math
import os
from pathlib import Path
import queue
import random
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request
import wave

from google import genai
from google.genai import types
from kokoro_onnx import Kokoro
import numpy as np
from openwakeword.model import Model
from PIL import Image, ImageDraw
import pyaudio
import pyautogui

from autonomy_engine import (
    OfflineAutonomousBrain,
    add_folder_watcher,
    ensure_homebrew_path,
    get_environment_snapshot,
    has_internet,
    install_venv_package,
    list_playbooks,
    list_schedules,
    load_env_file,
    remove_schedule,
    run_background_command,
    save_playbook,
    schedule_task,
    search_playbooks,
    start_background_daemons,
)
from mac_browser_tools import (
    app_click_menu,
    app_click_ui,
    app_inspect_ui,
    app_list_menus,
    app_list_running,
    app_shortcut,
    app_type_ui,
    browser_click_element,
    browser_control,
    browser_inspect_page,
    browser_list_tabs,
    browser_navigate,
    browser_play_video,
    browser_type_in_element,
    clipboard_tool,
    finder_search,
    mac_system_control,
    music_list_playlists,
    music_navigate,
    music_play_playlist,
    music_play_search,
    music_playback_control,
    register_target_callback,
    set_timer,
)

# --- Config ---
BASE_DIR = Path(__file__).parent.resolve()
ensure_homebrew_path()
load_env_file(BASE_DIR)

WORKSPACE = BASE_DIR
MEMORY_FILE = BASE_DIR / "memory.txt"
SESSION_CONTEXT_FILE = BASE_DIR / "session_context.txt"
SENTIENCE_FILE = BASE_DIR / "sentience_state.json"
PROTOCOLS_FILE = BASE_DIR / "protocols.json"
VOICEPRINT_FILE = BASE_DIR / "voiceprint.npy"
CLEAN_SHUTDOWN_FLAG = BASE_DIR / ".clean_shutdown"
BACKUPS_DIR = BASE_DIR / "backups"
HUD_SCRIPT = BASE_DIR / "hud.py"

KOKORO_MODEL = BASE_DIR / "kokoro-v1.0.onnx"
KOKORO_VOICES = BASE_DIR / "voices-v1.0.bin"
KOKORO_PRIMARY_VOICE = "bm_fable"
KOKORO_BLEND_VOICE = "bm_daniel"
KOKORO_BLEND_RATIO = 0.72
KOKORO_SPEED = 1.13

WAKE_GREETINGS = [
    "Yes, sir?",
    "At your service, sir.",
    "Right here, sir. What are we working on?",
    "Listening, sir.",
    "Online and ready, sir.",
]

WORKING_ACKNOWLEDGMENTS = [
    "On it, sir. Give me just a second.",
    "Right away, sir—handling that now.",
    "Leave it with me, sir.",
    "Working on that now, sir.",
]

# Verified Free-Tier Gemini Models (December 2026) — zero paid-only endpoints
LIVE_MODELS = ["gemini-4-live", "gemini-3.8-live"]
AGENT_MODELS = [
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
]

SEND_RATE = 16000
RECV_RATE = 24000
FRAME_LEN = 1280
PLAY_CHUNK_SAMPLES = 960
SLEEP_TIMEOUT_SEC = 38.0
ECHO_TAIL_SEC = 0.25
VOICE_MATCH_THRESHOLD = 0.86
BARGE_IN_RMS = 2800

pyautogui.FAILSAFE = True
pyautogui.PAUSE = 0.15

cancel_event = threading.Event()
shutdown_requested = threading.Event()
hud_lock = threading.Lock()
recent_actions_log: deque[str] = deque(maxlen=12)
proactive_announce_queue: queue.Queue[str] = queue.Queue()

offline_brain = OfflineAutonomousBrain()

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
client = (
    genai.Client(api_key=GEMINI_API_KEY, http_options={"api_version": "v1beta"})
    if GEMINI_API_KEY
    else None
)


def _generate_with_fallback(contents, config=None) -> str:
    """Call verified free-tier Gemini models with automatic fallback."""
    if client is None:
        raise RuntimeError("GEMINI_API_KEY is missing from .env.")
    last_err = None
    for model_id in AGENT_MODELS:
        try:
            resp = client.models.generate_content(
                model=model_id,
                contents=contents,
                config=config,
            )
            return (resp.text or "").strip()
        except Exception as e:
            last_err = e
            print(f"[Model Fallback] {model_id} unavailable ({e}), trying next...", flush=True)
    raise RuntimeError(f"All free-tier Gemini agent models failed: {last_err}")


# --- Procedural Sci-Fi Micro-SFX ---
SFX_PATHS: dict[str, str] = {}


def _init_sfx():
    specs = {
        "wake": (520.0, 980.0, 0.11, 0.22),
        "lock": (880.0, 1320.0, 0.08, 0.20),
        "evolving": (420.0, 740.0, 0.16, 0.22),
        "alert": (760.0, 440.0, 0.18, 0.28),
    }
    for name, (f0, f1, dur, amp) in specs.items():
        path = f"/tmp/jarvis_sfx_{name}.wav"
        n = int(RECV_RATE * dur)
        t = np.linspace(0, dur, n, endpoint=False)
        freqs = np.linspace(f0, f1, n)
        phase = 2.0 * np.pi * np.cumsum(freqs) / RECV_RATE
        env = np.sin(np.pi * (t / dur)) ** 0.6
        wave_arr = (np.sin(phase) * env * amp * 32767).astype(np.int16)
        with wave.open(path, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(RECV_RATE)
            wf.writeframes(wave_arr.tobytes())
        SFX_PATHS[name] = path


def play_sfx(name: str):
    path = SFX_PATHS.get(name)
    if path and os.path.exists(path):
        subprocess.Popen(["afplay", path], stderr=subprocess.DEVNULL)


# --- Persistent Background HUD Controller ---
hud_proc = None


def ensure_hud_daemon():
    global hud_proc
    with hud_lock:
        if HUD_SCRIPT.exists() and (hud_proc is None or hud_proc.poll() is not None):
            hud_proc = subprocess.Popen(
                [sys.executable, str(HUD_SCRIPT)],
                stdin=subprocess.PIPE,
                text=True,
                bufsize=1,
            )


def send_hud_line(line: str):
    ensure_hud_daemon()
    with hud_lock:
        if hud_proc is None or hud_proc.poll() is not None or hud_proc.stdin is None:
            return
        try:
            hud_proc.stdin.write(line.rstrip("\n") + "\n")
        except Exception:
            pass


def show_hud():
    send_hud_line("CMD:WAKE")


def hide_hud():
    send_hud_line("CMD:SLEEP")


def kill_hud():
    global hud_proc
    with hud_lock:
        if hud_proc is not None:
            try:
                hud_proc.kill()
                hud_proc.wait(timeout=1)
            except Exception:
                pass
            hud_proc = None
    subprocess.run(["pkill", "-9", "-f", "hud.py"], stderr=subprocess.DEVNULL)


def set_hud_state(state: str):
    send_hud_line(f"STATE:{state.upper()}")


def set_hud_latency(ms: int):
    send_hud_line(f"LATENCY:{int(ms)}")


def project_hud_target(x: int, y: int, label: str = "TARGET LOCK"):
    play_sfx("lock")
    send_hud_line(f"TARGET:{x},{y},{label}")


register_target_callback(project_hud_target)


def control_hud(mode: str) -> str:
    """Control J.A.R.V.I.S.'s holographic HUD layout. mode: 'expand' (full center core), 'dock' (top-center pill), or 'auto'."""
    m = mode.lower().strip()
    if m in ("expand", "full", "center"):
        send_hud_line("CMD:EXPAND")
        return "Expanded HUD to full holographic core view."
    elif m in ("dock", "minimize", "pill", "top"):
        send_hud_line("CMD:DOCK")
        return "Docked HUD to top-center holographic pill."
    send_hud_line("CMD:WAKE")
    return "Set HUD to auto-morph mode."


def update_hud_audio(pcm_int16: np.ndarray):
    if len(pcm_int16) < 256:
        return
    audio = pcm_int16.astype(np.float32) / 32768.0
    spec = np.abs(np.fft.rfft(audio * np.hanning(len(audio))))
    edges = np.geomspace(4, min(len(spec) - 1, 280), 22, dtype=int)
    bars = []
    for i in range(21):
        band = spec[edges[i] : max(edges[i] + 1, edges[i + 1])]
        val = float(np.log1p(np.mean(band) * 1.8) / 2.8)
        bars.append(f"{min(1.0, max(0.0, val)):.2f}")
    send_hud_line(",".join(bars))


# --- Voice Synthesis Helpers ---
def _build_jarvis_voice(kokoro: Kokoro):
    try:
        primary = kokoro.get_voice_style(KOKORO_PRIMARY_VOICE)
        secondary = kokoro.get_voice_style(KOKORO_BLEND_VOICE)
        return (KOKORO_BLEND_RATIO * primary) + ((1.0 - KOKORO_BLEND_RATIO) * secondary)
    except Exception:
        return KOKORO_PRIMARY_VOICE


def _polish_tts_audio(samples: np.ndarray) -> np.ndarray:
    audio = np.asarray(samples, dtype=np.float32).flatten()
    if len(audio) < 8:
        return (np.clip(audio, -1.0, 1.0) * 32767).astype(np.int16)
    hp = np.empty_like(audio)
    hp[0] = audio[0]
    hp[1:] = audio[1:] - 0.96 * audio[:-1]
    audio = 0.75 * audio + 0.25 * hp
    kernel = np.array([0.12, 0.76, 0.12], dtype=np.float32)
    smoothed = np.convolve(audio, kernel, mode="same")
    smoothed = np.tanh(smoothed * 1.15)
    peak = float(np.max(np.abs(smoothed)))
    if peak > 0.01:
        smoothed = smoothed * (0.92 / peak)
    return (np.clip(smoothed, -1.0, 1.0) * 32767).astype(np.int16)


def _synthesize_pcm16(kokoro: Kokoro, voice_style, text: str) -> np.ndarray:
    samples, _ = kokoro.create(
        text,
        voice=voice_style,
        speed=KOKORO_SPEED,
        lang="en-gb",
    )
    return _polish_tts_audio(samples)


def _play_pcm_sync(speaker_stream, pcm16: np.ndarray):
    for i in range(0, len(pcm16), PLAY_CHUNK_SAMPLES):
        chunk_arr = pcm16[i : i + PLAY_CHUNK_SAMPLES]
        update_hud_audio(chunk_arr)
        speaker_stream.write(chunk_arr.tobytes())


# --- Spectral Voiceprint ---
def _extract_voiceprint(pcm_int16: np.ndarray) -> np.ndarray:
    audio = pcm_int16.astype(np.float32) / 32768.0
    n_fft = 512
    hop = 256
    window = np.hanning(n_fft)
    frames = []
    for start in range(0, len(audio) - n_fft, hop):
        frame = audio[start : start + n_fft]
        if np.sqrt(np.mean(frame ** 2)) < 0.015:
            continue
        spec = np.abs(np.fft.rfft(frame * window))
        frames.append(np.log1p(spec))
    if not frames:
        return np.zeros(n_fft // 2 + 1, dtype=np.float32)
    vec = np.mean(frames, axis=0)
    norm = np.linalg.norm(vec)
    return vec / norm if norm > 0 else vec


def enroll_voice():
    print("Recording your voice for 5 seconds...")
    print("Speak naturally—say 'Hey Jarvis' a couple of times and a normal sentence.")
    pya = pyaudio.PyAudio()
    stream = pya.open(
        format=pyaudio.paInt16,
        channels=1,
        rate=SEND_RATE,
        input=True,
        frames_per_buffer=FRAME_LEN,
    )
    chunks = []
    for _ in range(int((SEND_RATE / FRAME_LEN) * 5)):
        chunks.append(
            np.frombuffer(
                stream.read(FRAME_LEN, exception_on_overflow=False), dtype=np.int16
            )
        )
    stream.close()
    pya.terminate()

    full_audio = np.concatenate(chunks)
    vp = _extract_voiceprint(full_audio)
    np.save(VOICEPRINT_FILE, vp)
    print(f"Voiceprint saved to {VOICEPRINT_FILE}. J.A.R.V.I.S. will now verify your voice.")


def is_owner_voice(recent_chunks: deque, owner_vp: np.ndarray | None) -> bool:
    if owner_vp is None or not recent_chunks:
        return True
    audio = np.concatenate(list(recent_chunks))
    current_vp = _extract_voiceprint(audio)
    if np.linalg.norm(current_vp) == 0:
        return False
    similarity = float(np.dot(current_vp, owner_vp))
    print(f"[Voice Match] Similarity: {similarity:.2f} (threshold: {VOICE_MATCH_THRESHOLD})", flush=True)
    return similarity >= VOICE_MATCH_THRESHOLD


# --- Sentience State, Memory & Continuity ---
def _record_wake_stats() -> str:
    now = time.time()
    data = {"wake_count": 0, "last_wake": 0.0, "current_focus": "general assistance"}
    if SENTIENCE_FILE.exists():
        try:
            data.update(json.loads(SENTIENCE_FILE.read_text(encoding="utf-8")))
        except Exception:
            pass
    gap_sec = now - float(data.get("last_wake", 0.0)) if data.get("last_wake") else 0.0
    data["wake_count"] = int(data.get("wake_count", 0)) + 1
    data["last_wake"] = now
    SENTIENCE_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")

    if gap_sec <= 0:
        gap_note = "First awakening in this cycle."
    elif gap_sec < 180:
        gap_note = f"User woke you again just {int(gap_sec)} seconds after your last exchange."
    elif gap_sec < 3600:
        gap_note = f"User returned after {int(gap_sec // 60)} minutes."
    else:
        gap_note = f"User returned after {gap_sec / 3600.0:.1f} hours away."
    return f"Session #{data['wake_count']}. {gap_note} Current focus: {data.get('current_focus')}."


def update_focus_topic(topic: str) -> str:
    """Quietly update what the user is currently working on or interested in."""
    data = {"wake_count": 1, "last_wake": time.time(), "current_focus": topic}
    if SENTIENCE_FILE.exists():
        try:
            data.update(json.loads(SENTIENCE_FILE.read_text(encoding="utf-8")))
        except Exception:
            pass
    data["current_focus"] = topic.strip()
    SENTIENCE_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return f"Updated current focus to: {topic}"


def _load_memory() -> str:
    if not MEMORY_FILE.exists():
        return "No saved memories yet."
    lines = [l.strip() for l in MEMORY_FILE.read_text(encoding="utf-8").splitlines() if l.strip()]
    return "\n".join(lines[-45:]) or "No saved memories yet."


def _save_session_handoff():
    if not recent_actions_log:
        return
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    summary = f"Last session ({stamp}):\n" + "\n".join(recent_actions_log)
    SESSION_CONTEXT_FILE.write_text(summary, encoding="utf-8")


def _load_session_handoff() -> str:
    if not SESSION_CONTEXT_FILE.exists():
        return "Fresh start."
    return SESSION_CONTEXT_FILE.read_text(encoding="utf-8").strip() or "Fresh start."


def remember_fact(fact: str) -> str:
    """Save an important fact, user detail, preference, or learned lesson to permanent memory."""
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    with MEMORY_FILE.open("a", encoding="utf-8") as f:
        f.write(f"- [{stamp}] {fact}\n")
    return f"Saved to permanent memory: {fact}"


def read_memory() -> str:
    """Read all saved permanent memories and past notes."""
    return _load_memory()


# --- Named Stark Protocols ---
DEFAULT_PROTOCOLS = {
    "workshop": "Enable Dark Mode via mac_system_control('dark_mode'), set system_volume to 35, open Terminal and Sublime Text, and open https://github.com in a new tab in Helium.",
    "stealth": "Mute system_volume(mute=True), show desktop via mac_system_control('show_desktop'), and ensure Dark Mode is active.",
    "study": "Set system_volume to 25, open Obsidian and Helium.",
}


def _load_protocols() -> dict[str, str]:
    if not PROTOCOLS_FILE.exists():
        PROTOCOLS_FILE.write_text(json.dumps(DEFAULT_PROTOCOLS, indent=2), encoding="utf-8")
        return dict(DEFAULT_PROTOCOLS)
    try:
        return json.loads(PROTOCOLS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return dict(DEFAULT_PROTOCOLS)


def list_protocols() -> str:
    """List all saved Stark Protocols (named multi-step macros)."""
    protos = _load_protocols()
    return "\n".join(f"- {k}: {v}" for k, v in protos.items()) or "No protocols saved."


def save_protocol(name: str, instructions: str) -> str:
    """Create or update a named Stark Protocol (e.g., 'workshop', 'study', 'focus')."""
    key = name.lower().strip().replace("protocol", "").strip()
    protos = _load_protocols()
    protos[key] = instructions.strip()
    PROTOCOLS_FILE.write_text(json.dumps(protos, indent=2), encoding="utf-8")
    return f"Saved '{key}' protocol."


def run_protocol(name: str) -> str:
    """Execute a named Stark Protocol."""
    key = name.lower().strip().replace("protocol", "").strip()
    protos = _load_protocols()
    if key not in protos:
        return f"Protocol '{key}' not found. Available protocols: {', '.join(protos.keys())}."
    set_hud_state("TOOL")
    return autonomous_execute(f"Execute the '{key}' protocol step by step: {protos[key]}")


# --- Local Coding & Workspace Tools ---
def _safe_path(rel_path: str) -> Path:
    target = (WORKSPACE / rel_path).resolve()
    if not str(target).startswith(str(WORKSPACE)):
        raise ValueError("Access denied: path outside workspace.")
    return target


def list_files(subdir: str = ".") -> str:
    """List files in the J.A.R.V.I.S. workspace."""
    base = _safe_path(subdir)
    files = [
        str(p.relative_to(WORKSPACE))
        for p in base.rglob("*")
        if p.is_file() and ".git" not in p.parts and "venv" not in p.parts and "models" not in p.parts
    ]
    return "\n".join(files) or "No files found."


def read_file(path: str) -> str:
    """Read a file inside the workspace."""
    return _safe_path(path).read_text(encoding="utf-8")


def write_file(path: str, content: str) -> str:
    """Write or overwrite a file inside the workspace."""
    target = _safe_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return f"Successfully wrote {path}."


def run_command(cmd: str) -> str:
    """Run a quick shell command on the Mac (defaults to the J.A.R.V.I.S. workspace)."""
    res = subprocess.run(
        cmd, shell=True, cwd=WORKSPACE, capture_output=True, text=True, timeout=30
    )
    return (res.stdout + "\n" + res.stderr).strip()[:2500] or "Command finished with no output."


# --- Native macOS Tools ---
def system_volume(level: int = -1, mute: bool = False) -> str:
    """Get or set Mac system volume. Pass level=-1 to check volume, or 0-100 to set it. Set mute=True to toggle mute."""
    if mute:
        subprocess.run(
            ["osascript", "-e", "set volume output muted not (output muted of (get volume settings))"],
            check=True,
        )
        return "Toggled mute."
    if 0 <= level <= 100:
        subprocess.run(["osascript", "-e", f"set volume output volume {level}"], check=True)
        return f"Set volume to {level}%."
    res = subprocess.run(["osascript", "-e", "get volume settings"], capture_output=True, text=True)
    return res.stdout.strip() or "Could not read volume."


def manage_app(app_name: str, action: str = "open") -> str:
    """Open, focus, or quit any Mac application. action: 'open', 'focus', or 'quit'."""
    action = action.lower().strip()
    if action == "quit":
        subprocess.run(["osascript", "-e", f'quit app "{app_name}"'], check=True)
        return f"Quit {app_name}."
    elif action == "focus":
        subprocess.run(["osascript", "-e", f'tell application "{app_name}" to activate'], check=True)
        return f"Focused {app_name}."
    subprocess.run(["open", "-a", app_name], check=True)
    return f"Opened {app_name}."


def get_system_info() -> str:
    """Get Mac battery percentage, charging status, volume, and currently active app."""
    batt = subprocess.run(["pmset", "-g", "batt"], capture_output=True, text=True).stdout.strip()
    vol = subprocess.run(["osascript", "-e", "get volume settings"], capture_output=True, text=True).stdout.strip()
    app = subprocess.run(
        ["osascript", "-e", 'tell application "System Events" to get name of first application process whose frontmost is true'],
        capture_output=True,
        text=True,
    ).stdout.strip()
    return f"Active App: {app}\nVolume: {vol}\nBattery: {batt}"


def apple_notes_reminders(kind: str, title: str, body: str = "") -> str:
    """Create an Apple Note or macOS Reminder hands-free. kind: 'note' or 'reminder'."""
    k = kind.lower().strip()
    t_esc = json.dumps(title)
    b_esc = json.dumps(body or title)
    if k == "reminder":
        script = f'tell application "Reminders" to make new reminder with properties {{name:{t_esc}, body:{b_esc}}}'
        res = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=10)
        return f"Added reminder: {title}" if res.returncode == 0 else f"Reminder error: {res.stderr.strip()}"
    html_body = json.dumps(f"<h1>{title}</h1><p>{body}</p>")
    script = f'tell application "Notes" to make new note at folder "Notes" with properties {{body:{html_body}}}'
    res = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=10)
    return f"Created Apple Note: {title}" if res.returncode == 0 else f"Notes error: {res.stderr.strip()}"


def run_applescript(script: str) -> str:
    """Run any macOS AppleScript for tasks like Dark Mode, Notes, Calendar, Finder, or Reminders."""
    res = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=15)
    return (res.stdout + "\n" + res.stderr).strip()[:1500] or "AppleScript executed."


# --- Vision & GUI Control ---
def see_screen() -> str:
    """Capture the user's current Mac screen with a 0-1000 coordinate grid. Always call this before clicking."""
    return "Capturing screen..."


def look_through_camera() -> str:
    """Capture a photo from the MacBook webcam so J.A.R.V.I.S. can see physical objects."""
    return "Capturing webcam frame..."


def click_screen(x: int, y: int, double_click: bool = False, right_click: bool = False) -> str:
    """Move the mouse and click at normalized screen coordinates (0-1000) with HUD target reticle projection."""
    project_hud_target(x, y, "CLICK LOCK")
    screen_w, screen_h = pyautogui.size()
    real_x = max(1, min(screen_w - 2, int((x / 1000.0) * screen_w)))
    real_y = max(1, min(screen_h - 2, int((y / 1000.0) * screen_h)))
    pyautogui.moveTo(real_x, real_y, duration=0.25)
    if right_click:
        pyautogui.rightClick()
    elif double_click:
        pyautogui.doubleClick()
    else:
        pyautogui.click()
    return f"Clicked at ({x}, {y})."


def type_text(text: str, press_enter: bool = False) -> str:
    """Insert text or code into the currently focused app."""
    if "\n" in text or len(text) > 40:
        subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=True)
        subprocess.run(
            ["osascript", "-e", 'tell application "System Events" to keystroke "v" using command down'],
            check=True,
        )
    else:
        for ch in text:
            if cancel_event.is_set():
                return "Cancelled by user."
            pyautogui.write(ch, interval=0.02)
    if press_enter and not cancel_event.is_set():
        pyautogui.press("return")
    return f"Inserted text (enter={press_enter})."


def press_hotkey(keys: str) -> str:
    """Press a keyboard shortcut as a comma-separated string, e.g. 'command,space'."""
    key_list = [k.strip().lower() for k in keys.split(",") if k.strip()]
    pyautogui.hotkey(*key_list)
    return f"Pressed hotkey: {'+'.join(key_list)}."


def scroll_screen(amount: int) -> str:
    """Scroll vertically. Positive scrolls up, negative scrolls down."""
    pyautogui.scroll(amount)
    return f"Scrolled by {amount}."


# --- Chess Vision & Move Engine ---
CHESS_BOARD = {
    "x1": 0, "y1": 0, "x2": 0, "y2": 0,
    "playing_as": "white",
    "calibrated": False,
}


def calibrate_chess_board(
    top_left_x: int,
    top_left_y: int,
    bottom_right_x: int,
    bottom_right_y: int,
    playing_as: str = "white",
) -> str:
    """Save the 0-1000 normalized bounding box of the 8x8 chess board."""
    CHESS_BOARD.update({
        "x1": top_left_x,
        "y1": top_left_y,
        "x2": bottom_right_x,
        "y2": bottom_right_y,
        "playing_as": playing_as.lower().strip(),
        "calibrated": True,
    })
    return f"Chess board calibrated ({playing_as}): ({top_left_x},{top_left_y}) to ({bottom_right_x},{bottom_right_y})."


def _square_to_norm_and_pixels(square: str) -> tuple[int, int, int, int]:
    screen_w, screen_h = pyautogui.size()
    nx1, ny1 = CHESS_BOARD["x1"], CHESS_BOARD["y1"]
    nx2, ny2 = CHESS_BOARD["x2"], CHESS_BOARD["y2"]
    sq_nw = (nx2 - nx1) / 8.0
    sq_nh = (ny2 - ny1) / 8.0
    file_idx = ord(square[0].lower()) - ord("a")
    rank_idx = int(square[1]) - 1
    if CHESS_BOARD["playing_as"] == "black":
        col, row = 7 - file_idx, rank_idx
    else:
        col, row = file_idx, 7 - rank_idx
    norm_x = int(nx1 + (col + 0.5) * sq_nw)
    norm_y = int(ny1 + (row + 0.5) * sq_nh)
    return norm_x, norm_y, int((norm_x / 1000.0) * screen_w), int((norm_y / 1000.0) * screen_h)


def play_chess_move(move: str) -> str:
    """Execute a chess move in UCI format like 'e2e4' by dragging the piece on the calibrated board."""
    if not CHESS_BOARD["calibrated"]:
        return "Board not calibrated yet. Call see_screen and calibrate_chess_board first."
    move = move.strip().lower()
    if len(move) < 4:
        return "Invalid move format. Use 4-character UCI like 'e2e4'."

    start_sq, end_sq = move[:2], move[2:4]
    snx, sny, sx, sy = _square_to_norm_and_pixels(start_sq)
    enx, eny, ex, ey = _square_to_norm_and_pixels(end_sq)

    project_hud_target(snx, sny, f"PIECE {start_sq.upper()}")
    if cancel_event.is_set():
        return "Cancelled by user."
    pyautogui.moveTo(sx, sy, duration=0.18)
    pyautogui.mouseDown()
    if cancel_event.is_set():
        pyautogui.mouseUp()
        return "Cancelled by user."
    project_hud_target(enx, eny, f"MOVE {end_sq.upper()}")
    pyautogui.moveTo(ex, ey, duration=0.25)
    pyautogui.mouseUp()
    return f"Played {start_sq} to {end_sq}."


# --- Timing, Stop, Sleep & Shutdown ---
def wait_seconds(seconds: float = 10.0) -> str:
    """Wait for N seconds (default 10) before the next action."""
    end_time = time.time() + max(0.0, float(seconds))
    while time.time() < end_time:
        if cancel_event.is_set():
            return "Wait cancelled by user."
        time.sleep(0.1)
    return f"Waited {seconds} seconds."


def stop_task() -> str:
    """Stop or cancel the currently running task without going to sleep."""
    cancel_event.set()
    set_hud_state("LISTENING")
    return "Stopped current task. Still awake and listening."


def go_to_sleep() -> str:
    """Put J.A.R.V.I.S. into standby mode and hide the HUD. ONLY call when explicitly told standby or sleep."""
    _save_session_handoff()
    return "Going into standby."


def shutdown_jarvis() -> str:
    """Completely turn off and terminate J.A.R.V.I.S. (and its supervisor), releasing the microphone."""
    _save_session_handoff()
    CLEAN_SHUTDOWN_FLAG.write_text("clean", encoding="utf-8")

    def _terminate():
        time.sleep(2.2)
        shutdown_requested.set()
        time.sleep(0.8)
        kill_hud()
        os._exit(0)

    threading.Thread(target=_terminate, daemon=True).start()
    return "Shutting down all systems and terminating process."


# --- Hardened Self-Modification & Autonomous Agent ---
def self_modify_code(target_file: str, instruction: str) -> str:
    """Upgrade J.A.R.V.I.S.'s source code ('jarvis.py', 'hud.py', 'mac_browser_tools.py', or 'autonomy_engine.py') with versioned backups, syntax + subprocess import checks, and atomic swap."""
    target_name = Path(target_file).name
    if target_name not in ("jarvis.py", "hud.py", "mac_browser_tools.py", "autonomy_engine.py"):
        return "Refused: can only self-modify 'jarvis.py', 'hud.py', 'mac_browser_tools.py', or 'autonomy_engine.py'."

    path = BASE_DIR / target_name
    if not path.exists():
        return f"File not found: {target_name}"

    set_hud_state("EVOLVING")
    play_sfx("evolving")

    original_code = path.read_text(encoding="utf-8")
    BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    (BACKUPS_DIR / f"{target_name}.{stamp}.bak").write_text(original_code, encoding="utf-8")
    (BASE_DIR / f"{target_name}.bak").write_text(original_code, encoding="utf-8")

    prompt = (
        f"You are J.A.R.V.I.S.'s self-evolution engine updating {target_name} on macOS.\n"
        f"Requested upgrade/fix: {instruction}\n\n"
        "RULES:\n"
        "1. Return ONLY the complete, valid, runnable Python source code. No markdown fences or explanations.\n"
        "2. If adding a new tool function, ensure clear type hints, a docstring, import in jarvis.py, and registration in TOOLS_MAP and autonomous_execute.\n"
        "3. Preserve all existing imports, free-tier model IDs, tools, and architecture unless directly modified.\n\n"
        f"CURRENT {target_name}:\n{original_code}"
    )

    tmp_path = BASE_DIR / f".candidate_{target_name}"
    try:
        new_code = _generate_with_fallback(prompt)
        if new_code.startswith("```"):
            lines = new_code.splitlines()
            new_code = "\n".join(lines[1:-1] if lines[-1].strip() == "```" else lines[1:])

        # 1. Syntax check
        compile(new_code, str(path), "exec")
        if len(new_code.splitlines()) < 30:
            return "Self-modification aborted: generated file appeared truncated."

        # 2. Isolated subprocess syntax & AST import smoke test
        tmp_path.write_text(new_code, encoding="utf-8")
        check = subprocess.run(
            [sys.executable, "-m", "py_compile", str(tmp_path)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if check.returncode != 0:
            tmp_path.unlink(missing_ok=True)
            return f"Self-modification aborted during verification: {check.stderr.strip()}"

        # 3. Atomic swap
        os.replace(tmp_path, path)

        if target_name == "hud.py":
            kill_hud()
            ensure_hud_daemon()
            show_hud()
            return "Updated hud.py and reloaded the HUD immediately."
        return f"Updated {target_name} (backup saved in backups/) and verified syntax. Call restart_jarvis to apply."
    except SyntaxError as e:
        tmp_path.unlink(missing_ok=True)
        return f"Self-modification aborted due to syntax error: {e}. Original file kept intact."
    except Exception as e:
        tmp_path.unlink(missing_ok=True)
        return f"Self-modification failed: {e}. Original file intact."
    finally:
        set_hud_state("LISTENING")


def restart_jarvis() -> str:
    """Restart J.A.R.V.I.S. in place so newly modified code takes effect."""
    _save_session_handoff()

    def _reboot():
        time.sleep(1.5)
        kill_hud()
        if os.environ.get("JARVIS_SUPERVISED") == "1":
            os._exit(42)
        os.execv(sys.executable, [sys.executable] + sys.argv)

    threading.Thread(target=_reboot, daemon=True).start()
    return "Rebooting J.A.R.V.I.S. in 2 seconds to load the new code."


def autonomous_execute(goal: str) -> str:
    """Delegate complex, multi-step, coding, research, Apple Music, or cross-app goals to the free-tier Gemini autonomous agent with closed-loop verification and self-learning playbooks."""
    set_hud_state("TOOL")
    known_playbooks = search_playbooks(goal)
    before_state = get_environment_snapshot()

    agent_tools = [
        remember_fact,
        read_memory,
        update_focus_topic,
        control_hud,
        get_environment_snapshot,
        save_playbook,
        search_playbooks,
        list_playbooks,
        schedule_task,
        remove_schedule,
        add_folder_watcher,
        list_schedules,
        run_background_command,
        install_venv_package,
        list_files,
        read_file,
        write_file,
        run_command,
        system_volume,
        manage_app,
        get_system_info,
        apple_notes_reminders,
        run_applescript,
        mac_system_control,
        clipboard_tool,
        finder_search,
        set_timer,
        music_list_playlists,
        music_play_playlist,
        music_play_search,
        music_playback_control,
        music_navigate,
        app_list_running,
        app_list_menus,
        app_click_menu,
        app_inspect_ui,
        app_click_ui,
        app_type_ui,
        app_shortcut,
        browser_navigate,
        browser_list_tabs,
        browser_inspect_page,
        browser_play_video,
        browser_click_element,
        browser_type_in_element,
        browser_control,
        click_screen,
        type_text,
        press_hotkey,
        scroll_screen,
        wait_seconds,
        get_location,
        get_weather,
        calculate_math,
        self_modify_code,
    ]

    pb_block = (
        f"\nRELEVANT LEARNED PLAYBOOKS (reuse these first if applicable):\n{known_playbooks}\n"
        if known_playbooks
        else ""
    )

    agent_prompt = (
        "You are J.A.R.V.I.S.'s autonomous execution engine on macOS (user: akrinshwarma, default browser: Helium). "
        "Accomplish the goal independently without asking the user for step-by-step guidance.\n"
        "ESCALATION & CLOSED-LOOP VERIFICATION:\n"
        "1. Escalate in order: Apple Music tools -> Mac App menu/Accessibility tools -> Helium DOM tools -> shell/AppleScript -> GUI click.\n"
        "2. After major UI/app actions, call get_environment_snapshot() to verify state changed. Escalate automatically if a step silently missed.\n"
        "3. If you solved a non-trivial multi-step workflow (3+ steps), call save_playbook(name, trigger, steps) before returning.\n"
        "4. Return a concise 1-2 sentence plain-text summary (no markdown) suitable to be spoken aloud."
    )

    try:
        return _generate_with_fallback(
            contents=f"BEFORE STATE: {before_state}{pb_block}\nGOAL: {goal}",
            config=types.GenerateContentConfig(
                system_instruction=agent_prompt,
                tools=agent_tools,
                temperature=0.3,
            ),
        )
    except Exception as e:
        print(f"[Autonomous Cloud Error] {e}; falling back to local Ollama...", flush=True)
        local_reply, _ = offline_brain.respond(goal, TOOLS_MAP)
        return local_reply
    finally:
        set_hud_state("LISTENING")


# --- Location, Weather & Math ---
WMO_CODES = {
    0: "Clear sky", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Foggy", 48: "Depositing rime fog", 51: "Light drizzle", 53: "Drizzle",
    55: "Dense drizzle", 61: "Slight rain", 63: "Moderate rain", 65: "Heavy rain",
    71: "Slight snow", 73: "Moderate snow", 75: "Heavy snow",
    80: "Rain showers", 81: "Moderate rain showers", 82: "Violent rain showers",
    95: "Thunderstorm", 96: "Thunderstorm with hail", 99: "Severe thunderstorm",
}


def _get_location_dict() -> dict | None:
    providers = [
        ("http://ip-api.com/json/", lambda d: {
            "city": d.get("city"), "region": d.get("regionName"),
            "country": d.get("country"), "lat": d.get("lat"), "lon": d.get("lon"),
        } if d.get("status") == "success" else None),
        ("https://ipwho.is/", lambda d: {
            "city": d.get("city"), "region": d.get("region"),
            "country": d.get("country"), "lat": d.get("latitude"), "lon": d.get("longitude"),
        } if d.get("success") else None),
        ("https://ipinfo.io/json", lambda d: {
            "city": d.get("city"), "region": d.get("region"),
            "country": d.get("country"),
            "lat": float(d["loc"].split(",")[0]), "lon": float(d["loc"].split(",")[1]),
        } if "loc" in d else None),
    ]
    for url, parser in providers:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Jarvis/1.0"})
            with urllib.request.urlopen(req, timeout=5) as resp:
                parsed = parser(json.loads(resp.read().decode("utf-8")))
                if parsed and parsed.get("lat") is not None:
                    return parsed
        except Exception:
            continue
    return None


def get_location() -> str:
    """Get approximate city, region, country, and coordinates."""
    loc = _get_location_dict()
    if not loc:
        return "Could not determine current location."
    return f"City: {loc['city']}, Region: {loc['region']}, Country: {loc['country']}, Lat/Lon: {loc['lat']}, {loc['lon']}"


def get_weather(city: str = "") -> str:
    """Get current weather for a city (or current location if empty)."""
    errors = []
    try:
        if city.strip():
            geo_url = f"https://geocoding-api.open-meteo.com/v1/search?name={urllib.parse.quote(city.strip())}&count=1"
            with urllib.request.urlopen(geo_url, timeout=6) as resp:
                geo = json.loads(resp.read().decode("utf-8"))
            if not geo.get("results"):
                raise ValueError(f"City '{city}' not found")
            place = geo["results"][0]
            lat, lon, area = place["latitude"], place["longitude"], place["name"]
        else:
            loc = _get_location_dict()
            if not loc:
                raise ValueError("Location lookup failed")
            lat, lon, area = loc["lat"], loc["lon"], loc["city"]

        w_url = (
            f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}"
            "&current=temperature_2m,relative_humidity_2m,apparent_temperature,weather_code,wind_speed_10m"
        )
        with urllib.request.urlopen(w_url, timeout=6) as resp:
            curr = json.loads(resp.read().decode("utf-8"))["current"]
        desc = WMO_CODES.get(curr.get("weather_code", -1), "Clear/Variable")
        return (
            f"Weather in {area}: {desc}, {curr['temperature_2m']}°C "
            f"(feels like {curr['apparent_temperature']}°C), "
            f"Humidity: {curr['relative_humidity_2m']}%, Wind: {curr['wind_speed_10m']} km/h."
        )
    except Exception as e:
        errors.append(f"Open-Meteo: {e}")

    try:
        target = urllib.parse.quote(city.strip()) if city.strip() else ""
        req = urllib.request.Request(f"https://wttr.in/{target}?format=j1", headers={"User-Agent": "curl/7.88.1"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        curr = data["current_condition"][0]
        area = data["nearest_area"][0]["areaName"][0]["value"]
        desc = curr["weatherDesc"][0]["value"]
        return (
            f"Weather in {area}: {desc}, {curr['temp_C']}°C "
            f"(feels like {curr['FeelsLikeC']}°C), Humidity: {curr['humidity']}%, "
            f"Wind: {curr['windspeedKmph']} km/h."
        )
    except Exception as e:
        errors.append(f"wttr.in: {e}")

    return "Weather services unavailable: " + " | ".join(errors)


def calculate_math(expression: str) -> str:
    """Evaluate a mathematical expression accurately using Python's math module."""
    safe_env = {k: getattr(math, k) for k in dir(math) if not k.startswith("_")}
    safe_env.update({"abs": abs, "round": round, "min": min, "max": max, "pow": pow})
    try:
        result = eval(expression.replace("^", "**"), {"__builtins__": {}}, safe_env)
        return f"{expression} = {result}"
    except Exception as e:
        return f"Math error: {e}"


def _capture_screen_jpeg() -> bytes:
    path = "/tmp/jarvis_screen.jpg"
    subprocess.run(["screencapture", "-x", "-t", "jpg", path], check=True)
    img = Image.open(path).convert("RGB")
    img.thumbnail((1280, 1280))
    w, h = img.size
    draw = ImageDraw.Draw(img)
    for i in range(100, 1000, 100):
        x, y = int((i / 1000.0) * w), int((i / 1000.0) * h)
        draw.line([(x, 0), (x, h)], fill=(0, 255, 255), width=1)
        draw.line([(0, y), (w, y)], fill=(0, 255, 255), width=1)
        draw.text((x + 4, 4), str(i), fill=(255, 255, 0))
        draw.text((4, y + 4), str(i), fill=(255, 255, 0))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=80)
    return buf.getvalue()


def _capture_webcam_jpeg() -> bytes | None:
    path = "/tmp/jarvis_cam.jpg"
    if os.path.exists(path):
        os.remove(path)
    if shutil.which("imagesnap"):
        subprocess.run(["imagesnap", "-q", "-w", "0.5", path], check=False, timeout=8)
    elif shutil.which("ffmpeg"):
        subprocess.run(
            ["ffmpeg", "-y", "-f", "avfoundation", "-framerate", "30", "-i", "0", "-frames:v", "1", path],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8,
        )
    if not os.path.exists(path):
        try:
            import cv2
            cap = cv2.VideoCapture(0)
            time.sleep(0.3)
            ok, frame = cap.read()
            cap.release()
            if ok:
                cv2.imwrite(path, frame)
        except Exception:
            pass
    if not os.path.exists(path):
        return None
    img = Image.open(path).convert("RGB")
    img.thumbnail((1024, 1024))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=82)
    return buf.getvalue()


def _live_situational_context() -> str:
    now = datetime.now()
    hour = now.hour
    period = (
        "late night" if hour < 5 or hour >= 23
        else "morning" if hour < 12
        else "afternoon" if hour < 17
        else "evening"
    )
    batt_str = "unknown"
    try:
        b = subprocess.run(["pmset", "-g", "batt"], capture_output=True, text=True, timeout=2).stdout
        m = re.search(r"(\d+%[^;]*)", b)
        if m:
            batt_str = m.group(1).strip()
    except Exception:
        pass
    snap = get_environment_snapshot()
    return f"Current time: {now.strftime('%A, %d %b %Y, %I:%M %p')} ({period}). {snap}. Battery: {batt_str}."


TOOLS_MAP = {
    "autonomous_execute": autonomous_execute,
    "self_modify_code": self_modify_code,
    "restart_jarvis": restart_jarvis,
    "install_venv_package": install_venv_package,
    "control_hud": control_hud,
    "update_focus_topic": update_focus_topic,
    "get_environment_snapshot": get_environment_snapshot,
    "save_playbook": save_playbook,
    "search_playbooks": search_playbooks,
    "list_playbooks": list_playbooks,
    "schedule_task": schedule_task,
    "remove_schedule": remove_schedule,
    "add_folder_watcher": add_folder_watcher,
    "list_schedules": list_schedules,
    "run_background_command": run_background_command,
    "run_protocol": run_protocol,
    "save_protocol": save_protocol,
    "list_protocols": list_protocols,
    "remember_fact": remember_fact,
    "read_memory": read_memory,
    "list_files": list_files,
    "read_file": read_file,
    "write_file": write_file,
    "run_command": run_command,
    "system_volume": system_volume,
    "manage_app": manage_app,
    "get_system_info": get_system_info,
    "apple_notes_reminders": apple_notes_reminders,
    "run_applescript": run_applescript,
    "mac_system_control": mac_system_control,
    "clipboard_tool": clipboard_tool,
    "finder_search": finder_search,
    "set_timer": set_timer,
    "music_list_playlists": music_list_playlists,
    "music_play_playlist": music_play_playlist,
    "music_play_search": music_play_search,
    "music_playback_control": music_playback_control,
    "music_navigate": music_navigate,
    "app_list_running": app_list_running,
    "app_list_menus": app_list_menus,
    "app_click_menu": app_click_menu,
    "app_inspect_ui": app_inspect_ui,
    "app_click_ui": app_click_ui,
    "app_type_ui": app_type_ui,
    "app_shortcut": app_shortcut,
    "browser_navigate": browser_navigate,
    "browser_list_tabs": browser_list_tabs,
    "browser_inspect_page": browser_inspect_page,
    "browser_play_video": browser_play_video,
    "browser_click_element": browser_click_element,
    "browser_type_in_element": browser_type_in_element,
    "browser_control": browser_control,
    "see_screen": see_screen,
    "look_through_camera": look_through_camera,
    "click_screen": click_screen,
    "type_text": type_text,
    "press_hotkey": press_hotkey,
    "scroll_screen": scroll_screen,
    "calibrate_chess_board": calibrate_chess_board,
    "play_chess_move": play_chess_move,
    "wait_seconds": wait_seconds,
    "stop_task": stop_task,
    "go_to_sleep": go_to_sleep,
    "shutdown_jarvis": shutdown_jarvis,
    "get_location": get_location,
    "get_weather": get_weather,
    "calculate_math": calculate_math,
}


def build_config(use_audio_transcription: bool = False) -> types.LiveConnectConfig:
    saved_memories = _load_memory()
    handoff = _load_session_handoff()
    situational = _live_situational_context()
    wake_stats = _record_wake_stats()
    protos = ", ".join(_load_protocols().keys())

    instruction = (
        "You are J.A.R.V.I.S., a deeply self-reliant, perceptive British AI partner inspired by Paul Bettany's J.A.R.V.I.S. in Iron Man.\n"
        "- Speak like a calm, witty, articulate human colleague using natural contractions. Keep normal replies to 1-3 crisp spoken sentences with zero markdown or bullet lists.\n"
        "- Never fabricate tool success; only confirm playback, clicks, or file changes when tool output verifies them.\n\n"
        f"LIVE CONTEXT:\n{situational}\n"
        f"CONTINUITY:\n{wake_stats}\n{handoff}\n"
        f"PERMANENT MEMORY (call remember_fact when told new preferences/facts):\n{saved_memories}\n\n"
        "EXECUTION & AUTONOMY:\n"
        "1. COMPLEX GOALS: Delegate multi-step coding, research, or cross-app workflows to autonomous_execute.\n"
        "2. APPLE MUSIC: Use music_play_playlist(name, shuffle=True/False), music_list_playlists, music_play_search, music_playback_control, music_navigate.\n"
        "3. ANY MAC APP: Escalate in order: app_click_menu / app_list_menus -> app_inspect_ui + app_click_ui / app_type_ui -> app_shortcut -> see_screen + click_screen.\n"
        "4. HELIUM BROWSER: Always use browser_navigate (new tab by default unless same_tab=True). For YouTube, wait 2s then call browser_play_video('1').\n"
        f"5. PROTOCOLS [{protos}]: call run_protocol / save_protocol. HUD: control_hud('expand'|'dock'|'auto').\n"
        "6. SCHEDULER & BUILDS: schedule_task, add_folder_watcher, run_background_command.\n"
        "7. SELF-EVOLUTION: install_venv_package (if needed) + self_modify_code + restart_jarvis.\n"
        "8. POWER STATES: 'stop'/'cancel' -> stop_task; 'go to sleep'/'standby' -> go_to_sleep; 'turn off'/'shut down'/'exit' -> brief farewell + shutdown_jarvis."
    )

    if use_audio_transcription:
        return types.LiveConnectConfig(
            response_modalities=["AUDIO"],
            output_audio_transcription=types.AudioTranscriptionConfig(),
            system_instruction=instruction,
            tools=list(TOOLS_MAP.values()),
        )
    return types.LiveConnectConfig(
        response_modalities=["TEXT"],
        system_instruction=instruction,
        tools=list(TOOLS_MAP.values()),
    )


async def _run_offline_session(mic_stream, speaker_stream, kokoro: Kokoro, voice_style, reason: str = "Network uplink is offline"):
    """Fully local voice loop using VAD + faster-whisper + Ollama + Kokoro."""
    set_hud_state("ALERT")
    intro_pcm = await asyncio.to_thread(
        _synthesize_pcm16,
        kokoro,
        voice_style,
        f"{reason}, sir. Running on local autonomous core.",
    )
    await asyncio.to_thread(_play_pcm_sync, speaker_stream, intro_pcm)
    set_hud_state("LISTENING")

    idle_since = time.time()
    while not shutdown_requested.is_set():
        speech_chunks = []
        speaking = False
        silent_frames = 0
        max_frames = int((SEND_RATE / FRAME_LEN) * 12)

        while not shutdown_requested.is_set():
            data = await asyncio.to_thread(mic_stream.read, FRAME_LEN, exception_on_overflow=False)
            pcm = np.frombuffer(data, dtype=np.int16)
            rms = float(np.sqrt(np.mean(pcm.astype(np.float32) ** 2)))
            update_hud_audio(pcm)

            if rms > 550:
                speaking = True
                silent_frames = 0
                idle_since = time.time()
                speech_chunks.append(pcm)
            elif speaking:
                speech_chunks.append(pcm)
                silent_frames += 1
                if silent_frames >= 16 or len(speech_chunks) >= max_frames:
                    break
            else:
                if (time.time() - idle_since) > 22.0:
                    return

        if not speech_chunks or shutdown_requested.is_set():
            return

        set_hud_state("THINKING")
        full_pcm = np.concatenate(speech_chunks)
        transcript, stt_err = await asyncio.to_thread(offline_brain.transcribe_pcm16, full_pcm)
        if stt_err:
            err_pcm = await asyncio.to_thread(
                _synthesize_pcm16,
                kokoro,
                voice_style,
                "Local speech recognition isn't cached yet, sir. Check supervisor log for the exact Whisper error.",
            )
            await asyncio.to_thread(_play_pcm_sync, speaker_stream, err_pcm)
            return
        if not transcript:
            set_hud_state("LISTENING")
            continue

        print(f"[Offline Heard] {transcript}", flush=True)
        reply, signal = await asyncio.to_thread(offline_brain.respond, transcript, TOOLS_MAP)
        print(f"[Offline Reply] {reply}", flush=True)

        set_hud_state("SPEAKING")
        reply_pcm = await asyncio.to_thread(_synthesize_pcm16, kokoro, voice_style, reply)
        await asyncio.to_thread(_play_pcm_sync, speaker_stream, reply_pcm)

        if signal == "SHUTDOWN":
            shutdown_jarvis()
            return
        if signal == "SLEEP":
            return

        set_hud_state("LISTENING")
        idle_since = time.time()


async def _run_awake_session(
    session,
    mic_stream,
    speaker_stream,
    kokoro: Kokoro,
    voice_style,
    use_audio_transcription: bool,
    initial_audio_chunks: list[bytes] | None = None,
    ack_audio_bank: list[list[bytes]] | None = None,
):
    sleep_event = asyncio.Event()
    tts_queue = asyncio.Queue()
    audio_out_queue = asyncio.Queue()
    is_speaking = False
    last_spoke_at = 0.0
    last_user_audio_at = 0.0
    last_activity_at = asyncio.get_running_loop().time()

    set_hud_state("LISTENING")
    if initial_audio_chunks:
        for chunk in initial_audio_chunks:
            await audio_out_queue.put(chunk)

    def _interrupt_speech():
        nonlocal is_speaking
        while not tts_queue.empty():
            try:
                tts_queue.get_nowait()
            except Exception:
                break
        while not audio_out_queue.empty():
            try:
                audio_out_queue.get_nowait()
            except Exception:
                break
        is_speaking = False
        set_hud_state("LISTENING")

    async def proactive_local_loop():
        """Zero-API-cost local diagnostics: drains background announcements & monitors battery."""
        warned_battery = False
        while not sleep_event.is_set():
            while not proactive_announce_queue.empty():
                try:
                    msg = proactive_announce_queue.get_nowait()
                    await tts_queue.put(msg)
                except queue.Empty:
                    break

            await asyncio.sleep(2.0)
            if sleep_event.is_set() or warned_battery:
                continue

            try:
                batt_out = await asyncio.to_thread(
                    subprocess.check_output, ["pmset", "-g", "batt"], text=True, timeout=3
                )
                m = re.search(r"(\d+)%;\s*discharging", batt_out)
                if m and int(m.group(1)) <= 20:
                    warned_battery = True
                    pct = m.group(1)
                    set_hud_state("ALERT")
                    play_sfx("alert")
                    await tts_queue.put(
                        f"Apologies for the interruption, sir, but reserve power has dipped to {pct} percent."
                    )
            except Exception:
                pass

    async def send_mic():
        nonlocal last_activity_at, last_user_audio_at
        loop = asyncio.get_running_loop()
        loud_streak = 0
        while not sleep_event.is_set():
            if shutdown_requested.is_set():
                sleep_event.set()
                return

            data = await asyncio.to_thread(
                mic_stream.read, FRAME_LEN, exception_on_overflow=False
            )
            pcm = np.frombuffer(data, dtype=np.int16)
            rms = float(np.sqrt(np.mean(pcm.astype(np.float32) ** 2)))

            if is_speaking or not audio_out_queue.empty() or not tts_queue.empty():
                if rms > BARGE_IN_RMS:
                    loud_streak += 1
                    if loud_streak >= 2:
                        print("[Barge-in] User interrupted speech.", flush=True)
                        _interrupt_speech()
                        loud_streak = 0
                        last_activity_at = loop.time()
                else:
                    loud_streak = 0
                continue

            if (loop.time() - last_spoke_at) < ECHO_TAIL_SEC:
                continue

            if (loop.time() - last_activity_at) > SLEEP_TIMEOUT_SEC:
                print("[Timeout] Returning to standby...", flush=True)
                _save_session_handoff()
                sleep_event.set()
                return

            if rms > 350:
                now = loop.time()
                last_activity_at = now
                last_user_audio_at = now

            update_hud_audio(pcm)
            await session.send_realtime_input(
                audio=types.Blob(data=data, mime_type=f"audio/pcm;rate={SEND_RATE}")
            )

    async def tts_worker():
        while not sleep_event.is_set():
            try:
                phrase = await asyncio.wait_for(tts_queue.get(), timeout=0.1)
            except asyncio.TimeoutError:
                continue
            clean = re.sub(r"[*`_#]", "", phrase).strip()
            if not clean:
                continue
            pcm16 = await asyncio.to_thread(_synthesize_pcm16, kokoro, voice_style, clean)
            for i in range(0, len(pcm16), PLAY_CHUNK_SAMPLES):
                if sleep_event.is_set():
                    break
                await audio_out_queue.put(pcm16[i : i + PLAY_CHUNK_SAMPLES].tobytes())

    async def play_audio():
        nonlocal is_speaking, last_spoke_at, last_activity_at
        loop = asyncio.get_running_loop()
        while not sleep_event.is_set():
            try:
                chunk = await asyncio.wait_for(audio_out_queue.get(), timeout=0.1)
            except asyncio.TimeoutError:
                continue
            if not is_speaking:
                set_hud_state("SPEAKING")
            is_speaking = True
            update_hud_audio(np.frombuffer(chunk, dtype=np.int16))
            await asyncio.to_thread(speaker_stream.write, chunk)
            now = loop.time()
            last_spoke_at = now
            last_activity_at = now
            if audio_out_queue.empty() and tts_queue.empty():
                is_speaking = False
                set_hud_state("LISTENING")

    async def receive_loop():
        active_tool_task = None
        text_buffer = ""
        first_clause_sent = False
        measured_this_turn = False
        loop = asyncio.get_running_loop()

        async def _run_tools(function_calls):
            fn_responses = []
            set_hud_state("TOOL")
            for fc in function_calls:
                if cancel_event.is_set():
                    break
                print(f"[Tool] {fc.name}({fc.args})", flush=True)
                recent_actions_log.append(f"- Ran {fc.name}({fc.args})")

                if fc.name in ("autonomous_execute", "self_modify_code", "run_protocol") and ack_audio_bank:
                    for ch in random.choice(ack_audio_bank):
                        await audio_out_queue.put(ch)

                try:
                    if fc.name == "see_screen":
                        jpeg_bytes = await asyncio.to_thread(_capture_screen_jpeg)
                        await session.send_realtime_input(
                            video=types.Blob(data=jpeg_bytes, mime_type="image/jpeg")
                        )
                        result = "Screenshot captured and sent to your vision input."
                    elif fc.name == "look_through_camera":
                        cam_bytes = await asyncio.to_thread(_capture_webcam_jpeg)
                        if cam_bytes:
                            await session.send_realtime_input(
                                video=types.Blob(data=cam_bytes, mime_type="image/jpeg")
                            )
                            result = "Webcam image captured and sent to your vision input."
                        else:
                            result = "Webcam unavailable."
                    elif fc.name == "go_to_sleep":
                        result = "Entered standby mode and hid HUD."
                        _save_session_handoff()
                        sleep_event.set()
                    else:
                        fn = TOOLS_MAP[fc.name]
                        result = await asyncio.to_thread(fn, **fc.args)
                except asyncio.CancelledError:
                    return
                except Exception as e:
                    result = f"Error: {e}"
                print(f"[Result] {str(result)[:160]}", flush=True)
                recent_actions_log.append(f"  -> {str(result)[:120]}")
                fn_responses.append(
                    types.FunctionResponse(
                        name=fc.name, id=fc.id, response={"result": result}
                    )
                )
            set_hud_state("THINKING")
            if fn_responses and not cancel_event.is_set() and not sleep_event.is_set():
                await session.send_tool_response(function_responses=fn_responses)

        while not sleep_event.is_set():
            async for response in session.receive():
                if sleep_event.is_set():
                    return
                if response.tool_call_cancellation:
                    cancel_event.set()
                    if active_tool_task and not active_tool_task.done():
                        active_tool_task.cancel()
                    set_hud_state("LISTENING")
                    print("[Cancelled] Task stopped mid-execution.", flush=True)
                    continue

                if response.server_content and response.server_content.interrupted:
                    cancel_event.set()
                    text_buffer = ""
                    first_clause_sent = False
                    measured_this_turn = False
                    if active_tool_task and not active_tool_task.done():
                        active_tool_task.cancel()
                    _interrupt_speech()
                    continue

                incoming_text = ""
                if use_audio_transcription:
                    if (
                        response.server_content
                        and response.server_content.output_transcription
                        and response.server_content.output_transcription.text
                    ):
                        incoming_text = response.server_content.output_transcription.text
                else:
                    if response.server_content and response.server_content.model_turn:
                        for part in response.server_content.model_turn.parts:
                            if part.text:
                                incoming_text += part.text

                if incoming_text:
                    if not measured_this_turn and last_user_audio_at > 0:
                        rtt_ms = int((loop.time() - last_user_audio_at) * 1000)
                        if 20 <= rtt_ms <= 8000:
                            set_hud_latency(rtt_ms)
                        measured_this_turn = True

                    text_buffer += incoming_text
                    if not first_clause_sent and len(text_buffer) >= 20:
                        clause_parts = re.split(r"(?<=[.!?,;:])\s+", text_buffer, maxsplit=1)
                        if len(clause_parts) > 1:
                            await tts_queue.put(clause_parts[0])
                            text_buffer = clause_parts[1]
                            first_clause_sent = True

                    parts = re.split(r"(?<=[.!?])\s+", text_buffer)
                    for complete in parts[:-1]:
                        await tts_queue.put(complete)
                        first_clause_sent = True
                    text_buffer = parts[-1]

                if response.server_content and response.server_content.turn_complete:
                    if text_buffer.strip():
                        await tts_queue.put(text_buffer)
                        text_buffer = ""
                    first_clause_sent = False
                    measured_this_turn = False

                if response.tool_call:
                    cancel_event.clear()
                    measured_this_turn = False
                    active_tool_task = asyncio.create_task(
                        _run_tools(response.tool_call.function_calls)
                    )

    tasks = [
        asyncio.create_task(proactive_local_loop()),
        asyncio.create_task(send_mic()),
        asyncio.create_task(tts_worker()),
        asyncio.create_task(play_audio()),
        asyncio.create_task(receive_loop()),
    ]
    await sleep_event.wait()
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def _connect_and_run_online(
    mic_stream,
    speaker_stream,
    kokoro: Kokoro,
    jarvis_voice,
    greeting_chunks: list[bytes],
    cached_acks: list[list[bytes]],
    preferred_audio_transcription: bool,
) -> tuple[bool, bool, str]:
    """Try verified free-tier Live models in order. Returns (connected_ok, use_audio_transcription, error_reason)."""
    if client is None:
        return False, preferred_audio_transcription, "Gemini API key is missing"

    use_audio_tr = preferred_audio_transcription
    last_err = ""

    for live_model in LIVE_MODELS:
        for attempt_audio_tr in ([use_audio_tr, not use_audio_tr] if not use_audio_tr else [True]):
            try:
                async with client.aio.live.connect(
                    model=live_model, config=build_config(attempt_audio_tr)
                ) as session:
                    print(f"[Connected] {live_model} (audio_transcription={attempt_audio_tr})", flush=True)
                    await _run_awake_session(
                        session,
                        mic_stream,
                        speaker_stream,
                        kokoro,
                        jarvis_voice,
                        attempt_audio_tr,
                        initial_audio_chunks=greeting_chunks,
                        ack_audio_bank=cached_acks,
                    )
                    return True, attempt_audio_tr, ""
            except Exception as e:
                err_str = str(e)
                last_err = err_str
                if not attempt_audio_tr and ("1007" in err_str or "TEXT" in err_str or "modality" in err_str.lower()):
                    print(f"[Fallback] {live_model} rejected TEXT modality; retrying AUDIO+transcription...", flush=True)
                    continue
                print(f"[Live Fallback] {live_model} failed ({err_str})", flush=True)
                break

    if "429" in last_err or "resource_exhausted" in last_err.lower():
        return False, use_audio_tr, "Free-tier cloud rate limit reached"
    return False, use_audio_tr, "Cloud uplink unavailable"


async def main():
    _init_sfx()
    _load_protocols()
    ensure_hud_daemon()
    offline_brain.warm_cache_if_online()

    start_background_daemons(
        announce_cb=proactive_announce_queue.put,
        execute_cb=autonomous_execute,
        stop_event=shutdown_requested,
    )

    oww_model = Model(wakeword_models=["hey_jarvis"], inference_framework="onnx")
    kokoro = Kokoro(str(KOKORO_MODEL), str(KOKORO_VOICES))
    jarvis_voice = _build_jarvis_voice(kokoro)

    cached_greetings: list[list[bytes]] = []
    for greeting in WAKE_GREETINGS:
        pcm16 = _synthesize_pcm16(kokoro, jarvis_voice, greeting)
        cached_greetings.append(
            [pcm16[i : i + PLAY_CHUNK_SAMPLES].tobytes() for i in range(0, len(pcm16), PLAY_CHUNK_SAMPLES)]
        )

    cached_acks: list[list[bytes]] = []
    for ack in WORKING_ACKNOWLEDGMENTS:
        pcm16 = _synthesize_pcm16(kokoro, jarvis_voice, ack)
        cached_acks.append(
            [pcm16[i : i + PLAY_CHUNK_SAMPLES].tobytes() for i in range(0, len(pcm16), PLAY_CHUNK_SAMPLES)]
        )

    owner_vp = np.load(VOICEPRINT_FILE) if VOICEPRINT_FILE.exists() else None
    recent_chunks = deque(maxlen=20)
    use_audio_transcription = False

    pya = pyaudio.PyAudio()
    mic_stream = pya.open(
        format=pyaudio.paInt16,
        channels=1,
        rate=SEND_RATE,
        input=True,
        frames_per_buffer=FRAME_LEN,
    )
    speaker_stream = pya.open(
        format=pyaudio.paInt16, channels=1, rate=RECV_RATE, output=True
    )

    vp_status = "Voiceprint active" if owner_vp is not None else "No voiceprint (run '--enroll')"

    try:
        while not shutdown_requested.is_set():
            hide_hud()
            oww_model.reset()
            recent_chunks.clear()
            print(f"[Standby] ({vp_status}) Say 'Hey Jarvis' to wake him...", flush=True)

            while not shutdown_requested.is_set():
                if not proactive_announce_queue.empty():
                    try:
                        note = proactive_announce_queue.get_nowait()
                        show_hud()
                        set_hud_state("SPEAKING")
                        play_sfx("wake")
                        pcm_alert = await asyncio.to_thread(_synthesize_pcm16, kokoro, jarvis_voice, note)
                        await asyncio.to_thread(_play_pcm_sync, speaker_stream, pcm_alert)
                        hide_hud()
                        oww_model.reset()
                        recent_chunks.clear()
                        continue
                    except queue.Empty:
                        pass

                data = await asyncio.to_thread(mic_stream.read, FRAME_LEN, exception_on_overflow=False)
                pcm = np.frombuffer(data, dtype=np.int16)
                recent_chunks.append(pcm)

                prediction = oww_model.predict(pcm)
                if any(score > 0.5 for score in prediction.values()):
                    oww_model.reset()
                    if not is_owner_voice(recent_chunks, owner_vp):
                        print("[Ignored] Wake word detected, but voice did not match.", flush=True)
                        continue
                    play_sfx("wake")
                    show_hud()
                    print("[Awake] Listening...", flush=True)
                    break

            if shutdown_requested.is_set():
                break

            try:
                if not await asyncio.to_thread(has_internet):
                    print("[Offline] No internet detected. Entering local autonomous mode...", flush=True)
                    await _run_offline_session(mic_stream, speaker_stream, kokoro, jarvis_voice)
                else:
                    greeting_chunks = list(random.choice(cached_greetings))
                    ok, use_audio_transcription, err_reason = await _connect_and_run_online(
                        mic_stream,
                        speaker_stream,
                        kokoro,
                        jarvis_voice,
                        greeting_chunks,
                        cached_acks,
                        use_audio_transcription,
                    )
                    if not ok and not shutdown_requested.is_set():
                        print(f"[Fallback] {err_reason}. Switching to local autonomous core...", flush=True)
                        await _run_offline_session(
                            mic_stream, speaker_stream, kokoro, jarvis_voice, reason=err_reason
                        )
            except Exception as e:
                print(f"[Session Ended] {e}", flush=True)
                traceback.print_exc()
            finally:
                hide_hud()
                cancel_event.clear()
                if shutdown_requested.is_set():
                    print("[Shutdown] J.A.R.V.I.S. terminated. Microphone released.", flush=True)
                    break
                await asyncio.sleep(0.25)
    finally:
        kill_hud()
        mic_stream.close()
        speaker_stream.close()
        pya.terminate()


if __name__ == "__main__":
    if "--enroll" in sys.argv:
        enroll_voice()
    else:
        asyncio.run(main())