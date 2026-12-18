from collections import deque
from datetime import datetime
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

from google import genai

BASE_DIR = Path(__file__).parent.resolve()
JARVIS_SCRIPT = BASE_DIR / "jarvis.py"
CLEAN_SHUTDOWN_FLAG = BASE_DIR / ".clean_shutdown"
SUPERVISOR_LOG = BASE_DIR / "supervisor.log"

REPAIRABLE_FILES = {"jarvis.py", "hud.py", "mac_browser_tools.py", "autonomy_engine.py"}
# Verified free-tier models only (Dec 2026)
REPAIR_MODELS = [
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
]
BOOT_GRACE_SEC = 15.0
EXIT_REBOOT = 42


def _setup_env():
    extra = ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
    current = os.environ.get("PATH", "").split(":")
    os.environ["PATH"] = ":".join(dict.fromkeys(p for p in extra + current if p))
    os.environ.setdefault("HF_HOME", str(BASE_DIR / "models" / "hf_cache"))

    env_path = BASE_DIR / ".env"
    if not env_path.exists():
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def _log(msg: str):
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{stamp}] {msg}"
    print(line, flush=True)
    try:
        with SUPERVISOR_LOG.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def _classify_crash(traceback_text: str) -> str:
    """Distinguish transient/config/permission failures from actual repairable Python code bugs."""
    low = traceback_text.lower()
    if any(k in low for k in ("429", "resource_exhausted", "quota", "rate limit")):
        return "quota"
    if any(k in low for k in ("api_key_invalid", "keyerror: 'gemini_api_key'", "unauthenticated", "permission_denied")):
        return "auth"
    if any(k in low for k in ("gaierror", "connection refused", "timed out", "network is unreachable", "nodename nor servname")):
        return "network"
    if any(k in low for k in ("not permitted", "accessibility", "microphone", "tcc", "paerror")):
        return "permission"
    if "modulenotfounderror" in low:
        return "dependency"
    if any(k in low for k in ("syntaxerror", "indentationerror", "nameerror", "attributeerror", "typeerror", "importerror", "traceback (most recent call last)")):
        return "code_bug"
    return "unknown"


def _find_failing_file(traceback_text: str) -> str:
    matches = re.findall(r'File "([^"]+)"', traceback_text)
    for m in reversed(matches):
        name = Path(m).name
        if name in REPAIRABLE_FILES:
            return name
    return "jarvis.py"


def _rollback_backups() -> list[str]:
    restored = []
    for name in REPAIRABLE_FILES:
        bak = BASE_DIR / f"{name}.bak"
        dst = BASE_DIR / name
        if bak.exists():
            shutil.copy2(bak, dst)
            restored.append(name)
    return restored


def _validate_candidate(code: str, target_path: Path) -> tuple[bool, str]:
    try:
        compile(code, str(target_path), "exec")
    except SyntaxError as e:
        return False, f"SyntaxError: {e}"
    # Basic AST sanity check to make sure the model didn't truncate the file
    if len(code.splitlines()) < 30:
        return False, "Candidate file suspiciously short."
    return True, "OK"


def _attempt_gemini_repair(traceback_text: str) -> bool:
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        _log("Auto-repair skipped: GEMINI_API_KEY not set in .env.")
        return False

    target_name = _find_failing_file(traceback_text)
    target_path = BASE_DIR / target_name
    if not target_path.exists():
        return False

    original_code = target_path.read_text(encoding="utf-8")
    bak_path = BASE_DIR / f"{target_name}.bak"
    if not bak_path.exists():
        bak_path.write_text(original_code, encoding="utf-8")

    client = genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})
    prompt = (
        f"You are J.A.R.V.I.S.'s crash recovery supervisor repairing {target_name}.\n"
        f"The process crashed with this traceback:\n{traceback_text}\n\n"
        "Fix ONLY the root cause while preserving all features, imports, and structure.\n"
        "Return ONLY the complete, valid Python source code with no markdown fences or commentary.\n\n"
        f"CURRENT {target_name}:\n{original_code}"
    )

    for model_id in REPAIR_MODELS:
        try:
            _log(f"Requesting free-tier auto-repair of {target_name} via {model_id}...")
            resp = client.models.generate_content(model=model_id, contents=prompt)
            new_code = (resp.text or "").strip()
            if new_code.startswith("```"):
                lines = new_code.splitlines()
                new_code = "\n".join(lines[1:-1] if lines[-1].strip() == "```" else lines[1:])

            ok, reason = _validate_candidate(new_code, target_path)
            if not ok:
                _log(f"Rejected repair from {model_id}: {reason}")
                continue

            tmp = target_path.with_suffix(".py.tmp")
            tmp.write_text(new_code, encoding="utf-8")
            os.replace(tmp, target_path)
            _log(f"Auto-repair validated and atomically applied to {target_name}.")
            return True
        except Exception as e:
            _log(f"Repair attempt with {model_id} failed: {e}")
    return False


def main():
    _setup_env()
    consecutive_boot_crashes = 0
    backoff_sec = 2.0

    while True:
        if CLEAN_SHUTDOWN_FLAG.exists():
            CLEAN_SHUTDOWN_FLAG.unlink(missing_ok=True)

        env = os.environ.copy()
        env["JARVIS_SUPERVISED"] = "1"
        env["PYTHONUNBUFFERED"] = "1"

        _log("Launching jarvis.py under self-healing supervisor...")
        started_at = time.time()
        tail_lines: deque[str] = deque(maxlen=90)

        proc = subprocess.Popen(
            [sys.executable, str(JARVIS_SCRIPT)] + sys.argv[1:],
            cwd=str(BASE_DIR),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )

        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                sys.stdout.write(line)
                sys.stdout.flush()
                tail_lines.append(line.rstrip("\n"))
            exit_code = proc.wait()
        except KeyboardInterrupt:
            _log("Supervisor interrupted by user (Ctrl+C). Exiting cleanly.")
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except Exception:
                proc.kill()
            sys.exit(0)

        uptime = time.time() - started_at

        # 1. Clean intentional shutdown ("Turn off" / "Shut down")
        if exit_code == 0 or CLEAN_SHUTDOWN_FLAG.exists():
            CLEAN_SHUTDOWN_FLAG.unlink(missing_ok=True)
            _log("Clean shutdown detected. Stopping supervisor (exit 0).")
            sys.exit(0)

        # 2. Intentional self-upgrade reboot ("restart_jarvis")
        if exit_code == EXIT_REBOOT:
            _log("Intentional self-upgrade reboot requested. Relaunching immediately...")
            consecutive_boot_crashes = 0
            backoff_sec = 2.0
            continue

        # 3. Crash classification (never rewrite code for network/quota/auth/permission issues)
        tb_text = "\n".join(tail_lines)
        kind = _classify_crash(tb_text)
        _log(f"jarvis.py exited unexpectedly (exit={exit_code}, uptime={uptime:.1f}s, class={kind}).")

        if kind in ("network", "quota", "auth", "permission"):
            backoff_sec = min(60.0, max(5.0, backoff_sec * 1.8))
            _log(f"Non-code issue ({kind}). Skipping AI code repair; retrying in {backoff_sec:.0f}s.")
            time.sleep(backoff_sec)
            continue

        if uptime < BOOT_GRACE_SEC:
            consecutive_boot_crashes += 1
            if consecutive_boot_crashes == 1 and kind == "code_bug":
                if _attempt_gemini_repair(tb_text):
                    time.sleep(1.0)
                    continue
            elif consecutive_boot_crashes == 2:
                restored = _rollback_backups()
                _log(f"Consecutive boot crash. Rolled back backups: {restored or 'none available'}.")
                time.sleep(2.0)
                continue
            else:
                backoff_sec = min(60.0, backoff_sec * 2.0)
                _log(f"Crash-loop protection: waiting {backoff_sec:.0f}s before retry.")
                time.sleep(backoff_sec)
        else:
            consecutive_boot_crashes = 0
            backoff_sec = 2.0
            _log("Runtime crash after stable uptime. Restarting in 2s...")
            time.sleep(2.0)


if __name__ == "__main__":
    main()