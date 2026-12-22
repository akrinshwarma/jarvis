<p align="center">
  <img src="assets/jarvisv1.jpeg" alt="J.A.R.V.I.S. active telemetry HUD" width="85%" />
</p>
<p align="center">
  <img src="assets/jarvisminimized%20v1.png" alt="J.A.R.V.I.S. compact pill HUD" width="60%" />
</p>

# J.A.R.V.I.S. for macOS

![Version](https://img.shields.io/badge/version-1.0.0-00d4ff?style=flat-square)
![Platform](https://img.shields.io/badge/platform-macOS%20(Apple%20Silicon)-black?style=flat-square)
![Python](https://img.shields.io/badge/python-3.10%2B-3776ab?style=flat-square)
![Architecture](https://img.shields.io/badge/architecture-Local--First%20%7C%20Zero--Cost-22c55e?style=flat-square)

**J.A.R.V.I.S.** is an always-on, local-first, voice-activated macOS AI assistant inspired by *Iron Man*. Built natively for Apple Silicon, it combines local wake-word detection, speaker verification, a 60 FPS AppKit holographic HUD, dual-brain online/offline reasoning, closed-loop OS and browser automation, and a self-healing `launchd` process watchdog—running entirely on local models and free-tier APIs.

---

## Core Capabilities

- **Always-On Local Wake & Voiceprint Gating:** Listens silently in standby using local `openWakeWord` (`hey_jarvis` ONNX) and verifies the speaker against an enrolled spectral voiceprint (`voiceprint.npy`) before waking.
- **Custom Local British Voice Engine:** Synthesises speech locally via **Kokoro-82M ONNX** (`72% bm_fable` + `28% bm_daniel` blend, earpiece DSP smoothing, 40 ms chunk streaming, and pre-cached 0 ms wake greetings) with **mid-sentence barge-in** so you can interrupt him naturally.
- **Dual-Brain Online / Offline Intelligence:**
  - **Online Reflex Brain:** Free-tier Gemini Live (`gemini-4-live` → `gemini-3.8-live`) for low-latency real-time voice interaction while rendering all audio locally through Kokoro.
  - **Online Autonomous Agent:** Free-tier Gemini Flash/Hydrogen (`gemini-4-hydrogen` → `gemini-3.8-flash` → `gemini-3.6-flash` → `gemini-3.5-flash-lite`) for multi-step planning, verification, and self-modification.
  - **Automatic Offline Fallback:** Seamless failover to local RMS VAD + cached **`faster-whisper` (`base.en`)** + local **`Ollama` (`qwen2.5:3b` / `qwen2.5:7b`)** whenever Wi-Fi drops or API rate limits hit.
- **60 FPS Movie-Inspired Holographic HUD:** Native `PyObjC` / `AppKit` transparent overlay featuring counter-rotating concentric Stark rings, a 150-particle 3D neural sphere with synaptic filaments, a 21-band live FFT radial audio spectrum, real macOS telemetry (battery, CPU, memory, RTT), state-driven Cyan/Amber/Crimson themes, auto-docking into a top-center pill after 4.5 s, and full-screen click/chess targeting reticles.
- **Structured OS, Apple Music & Browser Automation:**
  - **4-Tier Closed-Loop Apple Music Engine:** Persistent-ID playlist targeting, fuzzy name matching, verified shuffle enforcement (`Controls → Shuffle` fallback), and library/streaming search.
  - **Universal macOS App Navigator:** Escalates cleanly from native AppleScript → Menu Bar inspection (`app_click_menu`) → macOS Accessibility tree (`AXUIElement` via `app_inspect_ui` / `app_click_ui`) → grid-calibrated vision fallback (`see_screen` + `click_screen`).
  - **Helium Browser DOM Control:** Opens searches/URLs in new tabs by default, inspects live DOM elements, and verifies YouTube/video playback before confirming success.
- **Self-Reliance & Background Autonomy:**
  - **Closed-Loop Verification:** Captures frontmost app, window title, Helium URL, and Apple Music state before and after actions to catch silent misses.
  - **Self-Authoring Playbooks & Named Protocols:** Distils solved multi-step workflows into `playbooks.json` and executes multi-step macros (`workshop`, `stealth`, `study`) from `protocols.json`.
  - **Standby Scheduler & Watchers:** Runs timed daily/one-off routines, automatic folder organisation watchers, and asynchronous terminal builds that announce completion aloud even while in standby.
- **Self-Healing Supervision & Controlled Self-Evolution:** `supervisor.py` classifies crashes (separating network/quota/auth/permission errors from code bugs), validates syntax-checked repairs, rolls back `.bak` backups on boot loops, and runs headless on login via macOS `launchd`.

---

## System Architecture

```text
                      ┌──────────────────────────────────────────┐
                      │         supervisor.py (launchd)          │
                      │  Crash Classifier • Auto-Repair • .bak   │
                      └────────────────────┬─────────────────────┘
                                           │ supervises (exit 0 / exit 42)
                                           ▼
  Microphone ──► openWakeWord + Spectral Voiceprint ──► jarvis.py (Orchestrator)
                                                             │
              ┌────────────────────────┬─────────────────────┼───────────────────────┐
              ▼                        ▼                     ▼                       ▼
     Online Dual-Brain          Offline Local Core       hud.py (60 FPS)     mac_browser_tools.py
  • Gemini Live (Reflex)       • faster-whisper STT     • AppKit / PyObjC   • Apple Music (4-tier)
  • Gemini Flash/Hydrogen      • Ollama Tool Calling    • 3D Particle Core  • AXUIElement + Menus
  • Vision + Webcam + Chess    • Zero-LLM Fast Reflex   • 21-Band Live FFT  • Helium JS DOM
              │                        │                • Target Reticles   • System Controls
              └───────────┬────────────┘
                          ▼
               Kokoro-82M ONNX British TTS (40 ms chunks + Barge-In) ──► Speaker
```

### Repository Structure

| File | Responsibility |
| :--- | :--- |
| `jarvis.py` | Main orchestrator, audio pipeline, wake-word + voiceprint verification, Kokoro TTS, Gemini Live/Flash connectors, memory/protocols, and hardened self-modification. |
| `hud.py` | Persistent background 60 FPS `AppKit` holographic overlay driven via `stdin` (`CMD:*`, `STATE:*`, `LATENCY:*`, `TARGET:*`, and 21-band FFT vectors). |
| `mac_browser_tools.py` | 4-tier Apple Music controller, universal macOS app navigation (`AXUIElement` + Menu Bar), Helium browser DOM automation, and macOS system utilities. |
| `autonomy_engine.py` | Offline local brain (`faster-whisper` + `Ollama`), closed-loop environment snapshots, playbooks (`playbooks.json`), scheduler/folder watchers (`schedules.json`), async builds, and `venv` package installer. |
| `supervisor.py` | Self-healing process watchdog with crash classification, free-tier auto-repair, and automatic backup rollback. |
| `requirements.txt` | Python dependencies for the local virtual environment. |
| `.env.example` | Environment template for `GEMINI_API_KEY` and `OLLAMA_URL`. |

---

## Prerequisites

- **Hardware / OS:** macOS on Apple Silicon (tested on macOS with Python 3.10+).
- **API Key:** Free-tier Google AI Studio `GEMINI_API_KEY` (no paid billing required).
- **Kokoro TTS Weights:** Download `kokoro-v1.0.onnx` and `voices-v1.0.bin` into the project root directory.
- **Optional Offline LLM:** [Ollama](https://ollama.com/) (`brew install ollama`) for full offline conversation and tool routing.
- **Optional Browser Integration:** [Helium](https://github.com/imputnet/helium) (or update `DEFAULT_BROWSER` in `mac_browser_tools.py`).

---

## Installation & Setup

### 1. Clone and Create Virtual Environment
```bash
git clone https://github.com/akrinshwarma/jarvis.git
cd jarvis
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
```

### 2. Configure Environment & Local Models
Copy `.env.example` to `.env` and add your free-tier Gemini API key:
```bash
cp .env.example .env
chmod 600 .env
```

Place `kokoro-v1.0.onnx` and `voices-v1.0.bin` in the repository root, then pre-cache Whisper `base.en` locally and pull a lightweight Ollama model so offline mode works with Wi-Fi disabled:
```bash
./venv/bin/python -c "from faster_whisper import WhisperModel; WhisperModel('base.en', device='cpu', compute_type='int8', download_root='./models/whisper')"
brew install ollama
brew services start ollama
ollama pull qwen2.5:3b
```

### 3. Grant macOS Permissions
Enable the following under **System Settings → Privacy & Security** for Terminal and `./venv/bin/python`:
- **Microphone** — Wake-word listening and voice sessions.
- **Accessibility** — Universal macOS app navigation (`AXUIElement`, menus, shortcuts).
- **Screen Recording** — `see_screen` vision fallback and chess board calibration.
- **Automation** — Control over `Music`, `System Events`, `Finder`, `Notes`, `Reminders`, and `Helium`.
- **Helium Browser:** Enable **View → Developer → Allow JavaScript from Apple Events** for DOM inspection and playback verification.

### 4. Enroll Voiceprint & Run
```bash
./venv/bin/python jarvis.py --enroll
./venv/bin/python supervisor.py
```

---

## Headless Auto-Boot (`launchd`)

To run J.A.R.V.I.S. automatically on login without keeping a Terminal window open, create `~/Library/LaunchAgents/com.jarvis.assistant.plist` (replace `/ABSOLUTE/PATH/TO/jarvis` with your local path):

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.jarvis.assistant</string>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
        <key>HF_HOME</key>
        <string>/ABSOLUTE/PATH/TO/jarvis/models/hf_cache</string>
        <key>PYTHONUNBUFFERED</key>
        <string>1</string>
    </dict>
    <key>ProgramArguments</key>
    <array>
        <string>/ABSOLUTE/PATH/TO/jarvis/venv/bin/python</string>
        <string>/ABSOLUTE/PATH/TO/jarvis/supervisor.py</string>
    </array>
    <key>WorkingDirectory</key>
    <string>/ABSOLUTE/PATH/TO/jarvis</string>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <dict>
        <key>SuccessfulExit</key>
        <false/>
    </dict>
    <key>StandardOutPath</key>
    <string>/ABSOLUTE/PATH/TO/jarvis/jarvis.out.log</string>
    <key>StandardErrorPath</key>
    <string>/ABSOLUTE/PATH/TO/jarvis/jarvis.err.log</string>
</dict>
</plist>
```

Load the agent:
```bash
launchctl load ~/Library/LaunchAgents/com.jarvis.assistant.plist
```

`SuccessfulExit: false` ensures macOS restarts the supervisor on unexpected crashes while keeping J.A.R.V.I.S. completely off whenever you issue a clean **"Turn off"** / **"Shut down"** voice command.

---

## Example Voice Commands

| Category | Example Prompt |
| :--- | :--- |
| **Apple Music** | *"Hey Jarvis, play my late night playlist on shuffle."* / *"Skip this track and favourite the next one."* |
| **Helium Browser** | *"Open YouTube in Helium and play the first lofi beats video."* |
| **OS & App Control** | *"Toggle dark mode, set volume to 35 percent, and open Obsidian."* |
| **Stark Protocols** | *"Initiate workshop protocol."* / *"Save a focus protocol that opens Obsidian and mutes audio."* |
| **Background Autonomy** | *"Watch my Desktop and move all screenshots into a Screenshots folder."* / *"Schedule a daily morning weather and battery briefing at 8 AM."* |
| **HUD & Vision** | *"Expand the HUD."* / *"Look at my screen and play e2 to e4."* |
| **Power States** | *"Stop"* (cancel current task) • *"Go to sleep"* (standby, HUD hidden) • *"Shut down"* (clean exit, releases mic) |

---

## Security & Privacy

- All sensitive and runtime files (`.env`, `voiceprint.npy`, `memory.txt`, `session_context.txt`, `schedules.json`, `playbooks.json`, logs, and local model binaries) are excluded via `.gitignore`.
- Voiceprint matching acts as a convenience speaker gate for wake triggers—not cryptographic authentication for destructive operations.
- Self-modification is restricted to an explicit module allowlist with timestamped backups, `py_compile` verification, and atomic file swaps (`os.replace`).

---

## Roadmap (v1.1+)

- Semantic/vector retrieval for long-term memory (`memory.txt` → local embedding index).
- Upgraded local speaker verification and faster Apple Silicon MPS Whisper acceleration.
- Multi-monitor dynamic display tracking for the `AppKit` HUD.
- Parallel tool execution and confirmation gates for sensitive system actions.
## Interface & HUD

<p align="center">
  <img src="assets/jarvisminimized%20v1.png" alt="J.A.R.V.I.S. compact pill HUD" width="80%" />
  <br />
  <sub><em>Compact idle pill overlay showing status and power telemetry</em></sub>
</p>

<p align="center">
  <img src="assets/jarvisv1.jpeg" alt="J.A.R.V.I.S. active telemetry HUD" width="80%" />
  <br />
  <sub><em>Active voice telemetry HUD displaying live RTT latency, CPU/MEM usage, and link state</em></sub>
</p>
