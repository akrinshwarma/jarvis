# J.A.R.V.I.S. for macOS (v1.0)

Local-first, voice-activated macOS AI assistant with a 60 FPS AppKit holographic HUD, dual-brain online/offline execution, native macOS app automation, and a self-healing crash supervisor.

## Architecture
- `jarvis.py`: Main orchestrator, openWakeWord standby loop, spectral voiceprint verification, dual-brain Gemini Live + Flash routing, and Kokoro-82M ONNX TTS.
- `hud.py`: 60 FPS native AppKit/PyObjC holographic core with a 3D particle sphere, 21-band live FFT audio spectrum, macOS telemetry, auto-docking pill, and targeting reticles.
- `mac_browser_tools.py`: Closed-loop Apple Music controller, universal macOS app navigation via AXUIElement and Menu Bar escalation, and Helium browser DOM automation.
- `autonomy_engine.py`: Offline local brain (faster-whisper + Ollama), environment snapshots, self-authoring playbooks, scheduler, folder watchers, and async background runner.
- `supervisor.py`: Self-healing watchdog with crash classification, syntax-verified auto-repair, and `.bak` rollback for headless launchd boot.

## Quick Setup
1. Install dependencies: `python3 -m venv venv && ./venv/bin/pip install -r requirements.txt`
2. Add Kokoro ONNX weights (`kokoro-v1.0.onnx`, `voices-v1.0.bin`), copy `.env.example` to `.env`, and set `GEMINI_API_KEY`.
3. Optional offline mode: `brew install ollama && brew services start ollama && ollama pull qwen2.5:3b`
4. Enroll voiceprint and run: `./venv/bin/python jarvis.py --enroll && ./venv/bin/python supervisor.py`
