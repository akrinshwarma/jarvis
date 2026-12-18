import difflib
import json
import re
import subprocess
import threading
import time
import urllib.parse

import pyautogui

try:
    import AppKit
except Exception:
    AppKit = None

try:
    from ApplicationServices import (
        AXIsProcessTrusted,
        AXUIElementCopyAttributeValue,
        AXUIElementCreateApplication,
        AXUIElementPerformAction,
    )
    HAS_AX = True
except Exception:
    HAS_AX = False

DEFAULT_BROWSER = "Helium"

# Apps where AXPress often acknowledges without triggering the UI; coordinate click is more reliable
COORD_CLICK_APPS = {
    "helium", "google chrome", "arc", "brave browser", "obsidian",
    "code", "visual studio code", "electron", "discord", "slack",
    "spotify", "whatsapp", "music",
}

SYSTEM_PLAYLIST_NAMES = {
    "library", "music", "downloaded", "movies", "tv shows",
    "podcasts", "audiobooks", "genius", "music videos",
}

_CACHED_UI_ELEMENTS: list[dict] = []
_CACHED_UI_APP: str = ""
_TARGET_CALLBACK = None


def register_target_callback(fn):
    """Allow jarvis.py to project HUD target reticles when clicking native UI elements."""
    global _TARGET_CALLBACK
    _TARGET_CALLBACK = fn


def _notify_hud_target(px: int, py: int, label: str):
    if _TARGET_CALLBACK is None:
        return
    try:
        sw, sh = pyautogui.size()
        nx = max(0, min(1000, int((px / float(sw)) * 1000)))
        ny = max(0, min(1000, int((py / float(sh)) * 1000)))
        _TARGET_CALLBACK(nx, ny, label)
    except Exception:
        pass


def _osascript(script: str, timeout: int = 15) -> str:
    res = subprocess.run(
        ["osascript", "-e", script], capture_output=True, text=True, timeout=timeout
    )
    if res.returncode != 0 and res.stderr.strip():
        return f"AppleScript Error: {res.stderr.strip()}"
    return res.stdout.strip()


def _run_browser_js(js_code: str, browser: str = DEFAULT_BROWSER) -> str:
    js_escaped = json.dumps(js_code)
    script = f'tell application "{browser}" to execute active tab of front window javascript {js_escaped}'
    return _osascript(script)


# ==========================================
# 1. HARDENED APPLE MUSIC ENGINE (4-TIER CLOSED-LOOP)
# ==========================================

def _music_all_playlists_meta() -> list[dict]:
    """Return metadata for playable Apple Music playlists (excluding folder playlists)."""
    script = '''
    tell application "Music"
        set outList to {}
        repeat with p in every playlist
            try
                set isFolder to false
                try
                    if class of p is folder playlist then set isFolder to true
                end try
                if not isFolder then
                    set pId to persistent ID of p
                    set pName to name of p
                    set pKind to "other"
                    try
                        if class of p is user playlist then set pKind to "user"
                    end try
                    try
                        if class of p is subscription playlist then set pKind to "subscription"
                    end try
                    set pCount to 0
                    try
                        set pCount to count of tracks of p
                    end try
                    set end of outList to pId & tab & pKind & tab & (pCount as text) & tab & pName
                end if
            end try
        end repeat
        set AppleScript's text item delimiters to linefeed
        return outList as text
    end tell
    '''
    raw = _osascript(script, timeout=15)
    if "AppleScript Error" in raw or not raw:
        return []
    playlists = []
    seen_ids = set()
    for line in raw.splitlines():
        parts = line.split("\t", 3)
        if len(parts) != 4:
            continue
        pid, kind, count_str, name = parts
        name = name.strip()
        if not name or pid in seen_ids:
            continue
        seen_ids.add(pid)
        try:
            track_count = int(count_str)
        except ValueError:
            track_count = 0
        playlists.append({
            "id": pid.strip(),
            "kind": kind.strip(),
            "tracks": track_count,
            "name": name,
        })
    return playlists


def _fuzzy_match_playlist(query: str, playlists: list[dict]) -> dict | None:
    """Fuzzy-match a playlist while preferring user/non-empty playlists over system buckets."""
    if not playlists:
        return None
    q = query.strip().lower()
    filtered = [
        p for p in playlists
        if p["name"].lower() not in SYSTEM_PLAYLIST_NAMES or p["name"].lower() == q
    ] or playlists

    def _rank(p: dict) -> tuple:
        return (
            1 if p["kind"] in ("user", "subscription") else 0,
            1 if p["tracks"] > 0 else 0,
            p["tracks"],
            -len(p["name"]),
        )

    # 1. Exact case-insensitive match
    exact = [p for p in filtered if p["name"].lower() == q]
    if exact:
        exact.sort(key=_rank, reverse=True)
        return exact[0]

    # 2. Substring match
    subs = [p for p in filtered if q in p["name"].lower() or p["name"].lower() in q]
    if subs:
        subs.sort(key=_rank, reverse=True)
        return subs[0]

    # 3. Fuzzy sequence match
    names_lower = [p["name"].lower() for p in filtered]
    matches = difflib.get_close_matches(q, names_lower, n=3, cutoff=0.45)
    if matches:
        candidates = [p for p in filtered if p["name"].lower() in matches]
        candidates.sort(key=_rank, reverse=True)
        return candidates[0]
    return None


def _music_playback_state() -> dict:
    """Query verified live state from Apple Music."""
    script = '''
    tell application "Music"
        set pState to (player state as text)
        set shufOn to "false"
        set shufMode to "unknown"
        set repMode to "unknown"
        try
            set shufOn to (shuffle enabled as text)
        end try
        try
            set shufMode to (shuffle mode as text)
        end try
        try
            set repMode to (song repeat as text)
        end try
        set trName to ""
        set trArtist to ""
        set plName to ""
        try
            set trName to name of current track
            set trArtist to artist of current track
        end try
        try
            set plName to name of current playlist
        end try
        return pState & tab & shufOn & tab & shufMode & tab & repMode & tab & plName & tab & trName & tab & trArtist
    end tell
    '''
    raw = _osascript(script, timeout=8)
    parts = raw.split("\t")
    if len(parts) < 7:
        return {
            "state": "unknown",
            "shuffle_enabled": False,
            "shuffle_mode": "unknown",
            "repeat": "unknown",
            "playlist": "",
            "track": "",
            "artist": "",
            "raw": raw,
        }
    return {
        "state": parts[0].strip().lower(),
        "shuffle_enabled": parts[1].strip().lower() == "true",
        "shuffle_mode": parts[2].strip().lower(),
        "repeat": parts[3].strip().lower(),
        "playlist": parts[4].strip(),
        "track": parts[5].strip(),
        "artist": parts[6].strip(),
        "raw": raw,
    }


def _wait_for_music_playing(timeout_sec: float = 2.0) -> dict:
    deadline = time.time() + timeout_sec
    state = _music_playback_state()
    while time.time() < deadline:
        if state["state"] == "playing" and state["track"]:
            return state
        time.sleep(0.25)
        state = _music_playback_state()
    return state


def _enforce_music_shuffle(enable: bool) -> dict:
    """Enforce shuffle state via AppleScript first, then Controls > Shuffle menu bar if Music ignored it."""
    target_bool = "true" if enable else "false"
    if enable:
        _osascript(
            'tell application "Music"\n'
            '  try\n    set shuffle mode to songs\n  end try\n'
            '  try\n    set shuffle enabled to true\n  end try\n'
            'end tell'
        )
    else:
        _osascript('tell application "Music" to set shuffle enabled to false')

    time.sleep(0.2)
    state = _music_playback_state()
    if state["shuffle_enabled"] == enable:
        return state

    # Fallback: toggle via native macOS Menu Bar (Controls > Shuffle > On/Off)
    menu_target = "Controls > Shuffle > On" if enable else "Controls > Shuffle > Off"
    app_click_menu(menu_target, app_name="Music")
    if enable:
        time.sleep(0.15)
        app_click_menu("Controls > Shuffle > Songs", app_name="Music")
    time.sleep(0.25)
    return _music_playback_state()


def music_list_playlists() -> str:
    """List playable playlists available in Apple Music with track counts."""
    pls = [
        p for p in _music_all_playlists_meta()
        if p["name"].lower() not in SYSTEM_PLAYLIST_NAMES
    ]
    if not pls:
        return "No user playlists found in Apple Music (make sure Music app Automation permission is enabled)."
    return "Apple Music playlists:\n" + "\n".join(
        f"- {p['name']} ({p['tracks']} tracks, {p['kind']})" for p in pls[:60]
    )


def music_play_playlist(playlist_name: str, shuffle: bool = False) -> str:
    """Play a specific Apple Music playlist by name (fuzzy-matched) with verified shuffle enforcement and automatic UI fallback."""
    playlists = _music_all_playlists_meta()
    matched = _fuzzy_match_playlist(playlist_name, playlists)
    if not matched:
        sample = ", ".join(p["name"] for p in playlists[:12]) if playlists else "none found"
        return f"NOT_FOUND: Playlist '{playlist_name}' not found. Available playlists include: {sample}"

    pid_esc = json.dumps(matched["id"])
    pl_name = matched["name"]
    shuf_bool = "true" if shuffle else "false"
    notes = []

    # --- TIER 1: Clean AppleScript stop -> shuffle -> play by persistent ID ---
    script_t1 = f'''
    tell application "Music"
        activate
        set targetPl to first playlist whose persistent ID is {pid_esc}
        try
            stop
        end try
        delay 0.15
        try
            set shuffle mode to songs
            set shuffle enabled to {shuf_bool}
        end try
        try
            set view of front browser window to targetPl
        end try
        play targetPl
    end tell
    '''
    res_t1 = _osascript(script_t1, timeout=15)
    if "AppleScript Error" in res_t1:
        notes.append(f"Tier1={res_t1}")

    state = _wait_for_music_playing(timeout_sec=2.0)

    # --- TIER 2: If playing, verify shuffle and break linear Track-1 start ---
    if state["state"] == "playing":
        if shuffle:
            if not state["shuffle_enabled"]:
                state = _enforce_music_shuffle(True)
                notes.append("Enforced shuffle after play")
            # Apple Music often begins on track 1 even with shuffle on; advance once after queue loads
            first_track = _osascript(
                f'tell application "Music" to try\nreturn name of track 1 of (first playlist whose persistent ID is {pid_esc})\non error\nreturn ""\nend try'
            )
            if first_track and state["track"] == first_track and matched["tracks"] > 1 and state["shuffle_enabled"]:
                _osascript('tell application "Music" to next track')
                time.sleep(0.45)
                state = _music_playback_state()
    else:
        # --- TIER 3: Reveal playlist and click native UI "Shuffle" / "Play" button ---
        notes.append("Tier1 did not start playback; trying UI button")
        _osascript(
            f'tell application "Music"\nactivate\n'
            f'try\nset view of front browser window to (first playlist whose persistent ID is {pid_esc})\nend try\n'
            f'end tell'
        )
        time.sleep(0.8)
        btn_label = "Shuffle" if shuffle else "Play"
        inspect_out = app_inspect_ui("Music", filter_text=btn_label)
        if not inspect_out.startswith("No matching") and not inspect_out.startswith("Native Accessibility"):
            click_out = app_click_ui(btn_label)
            notes.append(f"Tier3={click_out}")
            state = _wait_for_music_playing(timeout_sec=2.0)
            if state["state"] == "playing" and shuffle and not state["shuffle_enabled"]:
                state = _enforce_music_shuffle(True)

    # --- TIER 4: Play a random track inside the playlist directly + enforce shuffle ---
    if state["state"] != "playing" and matched["tracks"] > 0:
        notes.append("Tier3 did not start playback; trying random track play")
        pick_clause = "some track of targetPl" if shuffle else "track 1 of targetPl"
        _osascript(
            f'tell application "Music"\nactivate\n'
            f'set targetPl to first playlist whose persistent ID is {pid_esc}\n'
            f'try\nset shuffle mode to songs\nset shuffle enabled to {shuf_bool}\nend try\n'
            f'play ({pick_clause})\n'
            f'end tell'
        )
        state = _wait_for_music_playing(timeout_sec=2.0)
        if state["state"] == "playing" and shuffle and not state["shuffle_enabled"]:
            state = _enforce_music_shuffle(True)

    # --- CLOSED-LOOP VERIFICATION REPORT ---
    track_str = f"{state['track']} by {state['artist']}" if state["track"] else "unknown track"
    is_playing = state["state"] == "playing"
    shuffle_ok = (not shuffle) or state["shuffle_enabled"]

    if is_playing and shuffle_ok:
        return (
            f"PLAYING_PLAYLIST: {pl_name} | Shuffle: {state['shuffle_enabled']} "
            f"| Mode: {state['shuffle_mode']} | Now playing: {track_str}"
        )

    return (
        f"FAILED_PLAYLIST_SHUFFLE: Target='{pl_name}' (tracks={matched['tracks']}, kind={matched['kind']}) "
        f"| Verified state={state['state']} | Shuffle={state['shuffle_enabled']} "
        f"| Track='{track_str}' | Notes={'; '.join(notes) or 'none'}"
    )


def music_play_search(query: str, filter_by: str = "all", shuffle: bool = False) -> str:
    """Search and play a song, artist, or album in Apple Music.
    filter_by: 'all', 'songs', 'artists', or 'albums'. Set shuffle=True to shuffle playback."""
    q_esc = json.dumps(query.strip())
    mode_map = {
        "songs": "only songs",
        "song": "only songs",
        "artists": "only artists",
        "artist": "only artists",
        "albums": "only albums",
        "album": "only albums",
        "all": "only all",
    }
    search_clause = mode_map.get(filter_by.lower().strip(), "only all")
    shuf_bool = "true" if shuffle else "false"

    script = f'''
    tell application "Music"
        activate
        set results to (search library playlist 1 for {q_esc} {search_clause})
        if (count of results) is 0 then
            set results to (search library playlist 1 for {q_esc})
        end if
        if (count of results) is 0 then
            return "NOT_IN_LIBRARY"
        end if
        try
            set shuffle mode to songs
            set shuffle enabled to {shuf_bool}
        end try
        if {shuf_bool} and (count of results) > 1 then
            set chosenTrack to some item of results
        else
            set chosenTrack to item 1 of results
        end if
        play chosenTrack
        return "STARTED:" & (count of results)
    end tell
    '''
    res = _osascript(script, timeout=15)
    if res == "NOT_IN_LIBRARY":
        _osascript('tell application "Music" to activate')
        time.sleep(0.35)
        pyautogui.hotkey("command", "f")
        time.sleep(0.25)
        subprocess.run(["pbcopy"], input=query.strip().encode("utf-8"), check=True)
        pyautogui.hotkey("command", "v")
        time.sleep(0.15)
        pyautogui.press("return")
        return (
            f"'{query}' was not found in your local library, so I searched for it in Apple Music. "
            "Wait 2 seconds and use see_screen + click_screen or app_inspect_ui('Music') to click the streaming result."
        )

    state = _wait_for_music_playing(timeout_sec=2.0)
    if state["state"] == "playing" and shuffle and not state["shuffle_enabled"]:
        state = _enforce_music_shuffle(True)
    if state["state"] == "playing":
        return (
            f"PLAYING_TRACK: {state['track']} by {state['artist']} "
            f"(shuffle={state['shuffle_enabled']})"
        )
    return f"FAILED_TRACK_PLAY: {res} | state={state['state']}"


def music_playback_control(action: str) -> str:
    """Control Apple Music playback & modes with verification.
    action: 'play', 'pause', 'playpause', 'next', 'previous', 'status', 'shuffle_on', 'shuffle_off', 'repeat_off', 'repeat_one', 'repeat_all', 'favorite'."""
    act = action.lower().strip()
    if act == "shuffle_on":
        st = _enforce_music_shuffle(True)
        return f"Apple Music shuffle: {st['shuffle_enabled']} (mode={st['shuffle_mode']})"
    if act == "shuffle_off":
        st = _enforce_music_shuffle(False)
        return f"Apple Music shuffle: {st['shuffle_enabled']}"
    if act == "status":
        st = _music_playback_state()
        if st["state"] == "playing":
            return (
                f"Playing: {st['track']} by {st['artist']} | Playlist: {st['playlist']} "
                f"| Shuffle: {st['shuffle_enabled']} ({st['shuffle_mode']}) | Repeat: {st['repeat']}"
            )
        return f"State: {st['state']} | Shuffle: {st['shuffle_enabled']} | Repeat: {st['repeat']}"

    scripts = {
        "play": 'tell application "Music" to play',
        "pause": 'tell application "Music" to pause',
        "playpause": 'tell application "Music" to playpause',
        "next": 'tell application "Music" to next track',
        "previous": 'tell application "Music" to previous track',
        "repeat_off": 'tell application "Music" to set song repeat to off',
        "repeat_one": 'tell application "Music" to set song repeat to one',
        "repeat_all": 'tell application "Music" to set song repeat to all',
        "favorite": 'tell application "Music" to set favorited of current track to true',
    }
    if act not in scripts:
        return f"Invalid music action '{action}'. Valid: {', '.join(list(scripts.keys()) + ['shuffle_on', 'shuffle_off', 'status'])}."
    res = _osascript(scripts[act])
    return res or f"Apple Music: {act} executed."


def music_navigate(section: str) -> str:
    """Navigate inside Apple Music to a section ('home', 'new', 'radio', 'songs', 'albums', 'artists', 'playlists', 'search') or a specific playlist name."""
    sec = section.strip().lower()
    _osascript('tell application "Music" to activate')
    time.sleep(0.3)

    if sec == "search":
        pyautogui.hotkey("command", "f")
        return "Focused Apple Music search bar."

    playlists = _music_all_playlists_meta()
    matched_pl = _fuzzy_match_playlist(section, playlists)
    if matched_pl and sec not in ("home", "new", "radio", "songs", "albums", "artists", "playlists"):
        res = _osascript(
            f'tell application "Music" to set view of front browser window to (first playlist whose persistent ID is {json.dumps(matched_pl["id"])})'
        )
        if "AppleScript Error" not in res:
            return f"Navigated Apple Music to playlist '{matched_pl['name']}'."

    app_inspect_ui("Music", filter_text=section)
    click_res = app_click_ui(section)
    if not click_res.startswith("NOT_FOUND"):
        return f"Navigated Apple Music to '{section}': {click_res}"
    return f"Opened Apple Music, but couldn't directly click '{section}'. Try app_inspect_ui('Music') or see_screen."


# ==========================================
# 2. UNIVERSAL MACOS APP NAVIGATOR (AXUIElement + MENU BAR)
# ==========================================

def app_list_running() -> str:
    """List currently running foreground macOS apps and identify the active frontmost app and window."""
    if AppKit is not None:
        ws = AppKit.NSWorkspace.sharedWorkspace()
        front = ws.frontmostApplication()
        front_name = front.localizedName() if front else "Unknown"
        apps = [
            a.localizedName()
            for a in ws.runningApplications()
            if a.activationPolicy() == AppKit.NSApplicationActivationPolicyRegular and a.localizedName()
        ]
        return f"Frontmost: {front_name}\nRunning apps: {', '.join(sorted(set(apps)))}"
    res = _osascript(
        'tell application "System Events" to get name of every application process whose background only is false'
    )
    return f"Running apps: {res}"


def app_list_menus(app_name: str = "") -> str:
    """List the top menu bar menus and key items of the active (or specified) Mac app."""
    target_clause = (
        f'process {json.dumps(app_name.strip())}'
        if app_name.strip()
        else 'first application process whose frontmost is true'
    )
    script = f'''
    tell application "System Events"
        tell {target_clause}
            set pName to name
            set outText to "App: " & pName & linefeed
            repeat with mb in menu bar items of menu bar 1
                set mName to name of mb
                if mName is not "Apple" then
                    try
                        set itemNames to name of every menu item of menu 1 of mb whose name is not missing value
                        set AppleScript's text item delimiters to ", "
                        set outText to outText & mName & ": " & (itemNames as text) & linefeed
                    end try
                end if
            end repeat
            return outText
        end tell
    end tell
    '''
    return _osascript(script, timeout=10)[:3000]


def app_click_menu(menu_path: str, app_name: str = "") -> str:
    """Click any macOS menu bar item in the active or specified app using 'Menu > Item' or 'Menu > Submenu > Item' (e.g. 'Controls > Shuffle > On', 'File > New Window')."""
    if app_name.strip():
        _osascript(f'tell application {json.dumps(app_name.strip())} to activate')
        time.sleep(0.25)

    parts = [p.strip() for p in menu_path.split(">") if p.strip()]
    if len(parts) < 2:
        return "Provide menu_path as 'Menu > Item' or 'Menu > Submenu > Item'."

    target_clause = (
        f'process {json.dumps(app_name.strip())}'
        if app_name.strip()
        else 'first application process whose frontmost is true'
    )
    m0 = json.dumps(parts[0])
    m1 = json.dumps(parts[1])

    if len(parts) == 2:
        script = f'''
        tell application "System Events"
            tell {target_clause}
                tell menu 1 of menu bar item {m0} of menu bar 1
                    try
                        click menu item {m1}
                        return "CLICKED_MENU: " & {json.dumps(menu_path)}
                    on error
                        repeat with mi in menu items
                            try
                                if (name of mi as text) contains {m1} then
                                    click mi
                                    return "CLICKED_MENU: " & (name of mi as text)
                                end if
                            end try
                        end repeat
                    end try
                end tell
            end tell
        end tell
        return "NOT_FOUND: Menu item not found."
        '''
    else:
        m2 = json.dumps(parts[2])
        script = f'''
        tell application "System Events"
            tell {target_clause}
                tell menu 1 of menu item {m1} of menu 1 of menu bar item {m0} of menu bar 1
                    try
                        click menu item {m2}
                        return "CLICKED_MENU: " & {json.dumps(menu_path)}
                    on error
                        repeat with mi in menu items
                            try
                                if (name of mi as text) contains {m2} then
                                    click mi
                                    return "CLICKED_MENU: " & (name of mi as text)
                                end if
                            end try
                        end repeat
                    end try
                end tell
            end tell
        end tell
        return "NOT_FOUND: Submenu item not found."
        '''
    return _osascript(script, timeout=10)


def _get_target_app_info(app_name: str = "") -> tuple[str, int | None]:
    if AppKit is None:
        return app_name or "Frontmost", None
    ws = AppKit.NSWorkspace.sharedWorkspace()
    if app_name.strip():
        q = app_name.strip().lower()
        for app in ws.runningApplications():
            lname = (app.localizedName() or "").lower()
            if lname == q or q in lname:
                app.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)
                time.sleep(0.3)
                return app.localizedName(), app.processIdentifier()
        subprocess.run(["open", "-a", app_name.strip()], check=False)
        time.sleep(0.8)
        for app in ws.runningApplications():
            lname = (app.localizedName() or "").lower()
            if lname == q or q in lname:
                return app.localizedName(), app.processIdentifier()
    front = ws.frontmostApplication()
    if front:
        return front.localizedName(), front.processIdentifier()
    return "Unknown", None


def _ax_attr(el, attr: str):
    try:
        err, val = AXUIElementCopyAttributeValue(el, attr, None)
        return val if err == 0 else None
    except Exception:
        return None


def _ax_bounds(el) -> tuple[float, float, float, float] | None:
    pos = _ax_attr(el, "AXPosition")
    size = _ax_attr(el, "AXSize")
    if pos is None or size is None:
        return None
    mp = re.search(r"x:([-0-9.]+)\s+y:([-0-9.]+)", str(pos))
    ms = re.search(r"w:([-0-9.]+)\s+h:([-0-9.]+)", str(size))
    if not mp or not ms:
        return None
    x, y = float(mp.group(1)), float(mp.group(2))
    w, h = float(ms.group(1)), float(ms.group(2))
    if w <= 0 or h <= 0:
        return None
    return x, y, w, h


def _ax_label(el, depth_text: int = 0) -> str:
    for key in ("AXTitle", "AXDescription", "AXPlaceholderValue", "AXHelp"):
        val = _ax_attr(el, key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    val = _ax_attr(el, "AXValue")
    if isinstance(val, str) and val.strip() and len(val.strip()) < 80:
        return val.strip()
    if depth_text > 0:
        children = _ax_attr(el, "AXChildren")
        if children:
            parts = []
            for ch in list(children)[:6]:
                txt = _ax_label(ch, depth_text - 1)
                if txt:
                    parts.append(txt)
            if parts:
                return " - ".join(parts)
    return ""


INTERACTIVE_ROLES = {
    "AXButton", "AXRadioButton", "AXCheckBox", "AXPopUpButton", "AXMenuButton",
    "AXTextField", "AXTextArea", "AXComboBox", "AXSearchField", "AXLink",
    "AXTab", "AXRow", "AXOutlineRow", "AXDisclosureTriangle", "AXIncrementor",
}


def app_inspect_ui(app_name: str = "", filter_text: str = "") -> str:
    """Inspect the active (or specified) Mac app's live UI buttons, sidebar rows, tabs, and text inputs via macOS Accessibility."""
    global _CACHED_UI_ELEMENTS, _CACHED_UI_APP
    if not HAS_AX:
        return (
            "Native Accessibility bindings not installed. Run: "
            "/Users/akrinshwarma/Desktop/jarvis/venv/bin/pip install pyobjc-framework-ApplicationServices"
        )
    if not AXIsProcessTrusted():
        return "Accessibility permission not granted. Enable your Python/Terminal runner in System Settings > Privacy & Security > Accessibility."

    resolved_name, pid = _get_target_app_info(app_name)
    if not pid:
        return f"Could not find running app '{app_name}'."

    ax_app = AXUIElementCreateApplication(pid)
    root = _ax_attr(ax_app, "AXFocusedWindow") or _ax_attr(ax_app, "AXMainWindow")
    if root is None:
        wins = _ax_attr(ax_app, "AXWindows")
        root = wins[0] if wins and len(wins) > 0 else ax_app

    win_title = _ax_label(root) or resolved_name
    deadline = time.time() + 1.8
    found: list[dict] = []
    seen_keys = set()
    visited = 0
    f_lower = filter_text.strip().lower()

    stack = [(root, 0)]
    while stack and visited < 900 and time.time() < deadline:
        node, depth = stack.pop()
        visited += 1
        role = str(_ax_attr(node, "AXRole") or "")
        subrole = str(_ax_attr(node, "AXSubrole") or "")
        effective_role = "AXSearchField" if subrole == "AXSearchField" else role

        if effective_role in INTERACTIVE_ROLES:
            bounds = _ax_bounds(node)
            if bounds:
                x, y, w, h = bounds
                cx, cy = int(x + w / 2.0), int(y + h / 2.0)
                lbl_depth = 2 if effective_role in ("AXRow", "AXOutlineRow") else 1
                label = re.sub(r"\s+", " ", _ax_label(node, lbl_depth)).strip()[:65]
                if label or effective_role in ("AXTextField", "AXTextArea", "AXSearchField", "AXComboBox"):
                    if not label:
                        label = f"({effective_role.replace('AX', '')})"
                    if not f_lower or f_lower in label.lower() or f_lower in effective_role.lower():
                        dedup = (effective_role, label.lower(), cx // 10, cy // 10)
                        if dedup not in seen_keys:
                            seen_keys.add(dedup)
                            found.append({
                                "el": node,
                                "role": effective_role.replace("AX", ""),
                                "label": label,
                                "cx": cx,
                                "cy": cy,
                            })
                            if len(found) >= 55:
                                break

        if depth < 11:
            children = _ax_attr(node, "AXChildren")
            if children:
                for ch in reversed(list(children)[:40]):
                    stack.append((ch, depth + 1))

    _CACHED_UI_ELEMENTS = found
    _CACHED_UI_APP = resolved_name

    if not found:
        return f"No matching UI elements found in {resolved_name} (window: '{win_title}'). Try app_list_menus or see_screen."

    lines = [
        f"[{i}] <{item['role']}> {item['label']} ({item['cx']},{item['cy']})"
        for i, item in enumerate(found)
    ]
    return f"App: {resolved_name} | Window: {win_title}\n" + "\n".join(lines)


def _resolve_cached_ui(target: str) -> dict | None:
    q = target.strip()
    if q.isdigit():
        idx = int(q)
        if 0 <= idx < len(_CACHED_UI_ELEMENTS):
            return _CACHED_UI_ELEMENTS[idx]
    q_low = q.lower()
    for item in _CACHED_UI_ELEMENTS:
        if item["label"].lower() == q_low:
            return item
    for item in _CACHED_UI_ELEMENTS:
        if q_low in item["label"].lower():
            return item
    labels = [item["label"].lower() for item in _CACHED_UI_ELEMENTS]
    close = difflib.get_close_matches(q_low, labels, n=1, cutoff=0.55)
    if close:
        return _CACHED_UI_ELEMENTS[labels.index(close[0])]
    return None


def app_click_ui(target: str, double_click: bool = False) -> str:
    """Click a UI element in the currently inspected Mac app by index or label. Call app_inspect_ui first."""
    item = _resolve_cached_ui(target)
    if not item:
        return f"NOT_FOUND: No cached UI element matching '{target}'. Call app_inspect_ui first."

    cx, cy = item["cx"], item["cy"]
    label = item["label"]
    _notify_hud_target(cx, cy, label[:18])

    use_coord_click = double_click or (_CACHED_UI_APP.lower() in COORD_CLICK_APPS)
    if not use_coord_click and HAS_AX:
        try:
            if AXUIElementPerformAction(item["el"], "AXPress") == 0:
                return f"CLICKED_UI (AXPress): <{item['role']}> {label}"
            if AXUIElementPerformAction(item["el"], "AXClick") == 0:
                return f"CLICKED_UI (AXClick): <{item['role']}> {label}"
        except Exception:
            pass

    pyautogui.moveTo(cx, cy, duration=0.18)
    if double_click:
        pyautogui.doubleClick()
    else:
        pyautogui.click()
    return f"CLICKED_UI (Mouse): <{item['role']}> {label} at ({cx}, {cy})"


def app_type_ui(target: str, text: str, press_enter: bool = True) -> str:
    """Click a search bar or text field from app_inspect_ui by index or label, replace its text, and optionally press Enter."""
    item = _resolve_cached_ui(target)
    if not item:
        return f"NOT_FOUND: No input matching '{target}'. Call app_inspect_ui first."

    cx, cy = item["cx"], item["cy"]
    _notify_hud_target(cx, cy, "TYPE LOCK")
    pyautogui.moveTo(cx, cy, duration=0.18)
    pyautogui.click()
    time.sleep(0.15)
    pyautogui.hotkey("command", "a")
    time.sleep(0.08)
    subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=True)
    pyautogui.hotkey("command", "v")
    if press_enter:
        time.sleep(0.1)
        pyautogui.press("return")
    return f"TYPED '{text}' into <{item['role']}> {item['label']} (enter={press_enter})."


def app_shortcut(app_name: str, keys: str) -> str:
    """Focus a Mac app and trigger a keyboard shortcut (e.g. app_name='Music', keys='command,f')."""
    if app_name.strip():
        _osascript(f'tell application {json.dumps(app_name.strip())} to activate')
        time.sleep(0.25)
    key_list = [k.strip().lower() for k in keys.split(",") if k.strip()]
    pyautogui.hotkey(*key_list)
    return f"Sent {'+'.join(key_list)} to {app_name or 'active app'}."


# ==========================================
# 3. CORE MACOS SYSTEM CONTROLS
# ==========================================

def mac_system_control(action: str, value: str = "") -> str:
    """Control core Mac features.
    action options: 'dark_mode', 'wifi_on', 'wifi_off', 'brightness_up', 'brightness_down', 'lock_screen', 'sleep_mac', 'empty_trash', 'screenshot', 'show_desktop'."""
    act = action.lower().strip()
    if act == "dark_mode":
        _osascript('tell application "System Events" to tell appearance preferences to set dark mode to not dark mode')
        return "Toggled Dark Mode."
    elif act in ("wifi_on", "wifi_off"):
        state = "on" if act == "wifi_on" else "off"
        subprocess.run(["networksetup", "-setairportpower", "en0", state], check=False)
        return f"Turned Wi-Fi {state}."
    elif act in ("brightness_up", "brightness_down"):
        steps = max(1, min(16, int(value) if value.isdigit() else 2))
        keycode = 144 if act == "brightness_up" else 145
        _osascript(f'tell application "System Events" to repeat {steps} times\nkey code {keycode}\nend repeat')
        return f"Adjusted brightness ({act} x{steps})."
    elif act == "lock_screen":
        _osascript('tell application "System Events" to keystroke "q" using {control down, command down}')
        return "Locked Mac screen."
    elif act == "sleep_mac":
        subprocess.run(["pmset", "sleepnow"], check=False)
        return "Putting Mac to sleep."
    elif act == "empty_trash":
        _osascript('tell application "Finder" to empty trash')
        return "Emptied Trash."
    elif act == "screenshot":
        path = f"/Users/akrinshwarma/Desktop/screenshot_{int(time.time())}.png"
        subprocess.run(["screencapture", "-x", path], check=True)
        return f"Saved screenshot to {path}."
    elif act == "show_desktop":
        _osascript('tell application "System Events" to key code 103')
        return "Toggled Show Desktop."
    return f"Unknown action: {action}"


def clipboard_tool(action: str = "read", text: str = "") -> str:
    """Read or write the macOS clipboard. action: 'read' or 'write'."""
    if action.lower().strip() == "write":
        subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=True)
        return "Copied text to clipboard."
    res = subprocess.run(["pbpaste"], capture_output=True, text=True)
    return res.stdout[:2000] or "Clipboard is empty."


def finder_search(query: str, limit: int = 8) -> str:
    """Search for files anywhere on the Mac using Spotlight (mdfind)."""
    res = subprocess.run(["mdfind", "-name", query], capture_output=True, text=True, timeout=10)
    lines = [l for l in res.stdout.splitlines() if l.strip()][:limit]
    return "\n".join(lines) or f"No files found matching '{query}'."


def set_timer(seconds: int, label: str = "Timer") -> str:
    """Set a background timer on the Mac that alerts with a sound and notification when done."""
    def _wait_and_ring():
        time.sleep(max(1, int(seconds)))
        subprocess.Popen(["afplay", "/System/Library/Sounds/Glass.aiff"])
        _osascript(f'display notification "{label} is complete!" with title "J.A.R.V.I.S."')

    threading.Thread(target=_wait_and_ring, daemon=True).start()
    return f"Timer '{label}' set for {seconds} seconds."


# ==========================================
# 4. HELIUM BROWSER CONTROL (NEW TAB DEFAULT)
# ==========================================

def browser_navigate(url_or_query: str, same_tab: bool = False) -> str:
    """Open a URL or Google search in Helium. Opens in a NEW TAB in the same window unless same_tab=True."""
    target = url_or_query.strip()
    if not target.startswith(("http://", "https://")):
        if "." in target and " " not in target:
            target = "https://" + target
        else:
            target = "https://www.google.com/search?q=" + urllib.parse.quote(target)

    url_esc = json.dumps(target)
    if same_tab:
        script = f'''
        tell application "{DEFAULT_BROWSER}"
            activate
            if (count of windows) is 0 then make new window
            set URL of active tab of front window to {url_esc}
        end tell
        '''
    else:
        script = f'''
        tell application "{DEFAULT_BROWSER}"
            activate
            if (count of windows) is 0 then
                make new window
                set URL of active tab of front window to {url_esc}
            else
                tell front window
                    make new tab at end of tabs with properties {{URL:{url_esc}}}
                end tell
            end if
        end tell
        '''
    res = _osascript(script)
    if "AppleScript Error" in res:
        subprocess.run(["open", "-a", DEFAULT_BROWSER, target], check=True)
    return f"Opened {target} in {DEFAULT_BROWSER} ({'same tab' if same_tab else 'new tab'})."


def browser_list_tabs() -> str:
    """List open tabs (title and URL) in Helium."""
    script = f'tell application "{DEFAULT_BROWSER}" to get {{title, URL}} of every tab of front window'
    return _osascript(script)[:2000] or f"Could not list tabs in {DEFAULT_BROWSER}."


def browser_inspect_page() -> str:
    """Inspect the active Helium tab: returns page title, URL, and a numbered list of main interactive elements."""
    js = r"""
    (() => {
      const priority = Array.from(document.querySelectorAll('a#video-title, ytd-video-renderer a#thumbnail, h3 a, main a, main button, input, textarea'));
      const fallback = Array.from(document.querySelectorAll('a, button, select, [role="button"], [role="link"]'));
      const seen = new Set();
      const els = [];
      for (const el of [...priority, ...fallback]) {
        if (seen.has(el)) continue;
        seen.add(el);
        const r = el.getBoundingClientRect();
        if (r.width > 0 && r.height > 0 && r.top >= -50 && r.top < window.innerHeight + 300) {
          els.push(el);
          if (els.length >= 45) break;
        }
      }
      window.__jarvisEls = els;
      const items = els.map((el, i) => {
        const tag = el.tagName.toLowerCase();
        const label = (el.innerText || el.getAttribute('title') || el.getAttribute('aria-label') || el.getAttribute('placeholder') || el.value || '').trim().replace(/\s+/g, ' ').slice(0, 60);
        return `[${i}] <${tag}> ${label}`;
      });
      return JSON.stringify({ title: document.title, url: location.href, elements: items });
    })();
    """
    return _run_browser_js(js)


def browser_play_video(target: str = "1") -> str:
    """Play a video on YouTube or any video page in Helium."""
    js = f"""
    (() => {{
      const q = {json.dumps(target.strip().lower())};
      const vid = document.querySelector('video');
      if (vid && (q === 'resume' || q === 'play' || location.pathname.includes('/watch'))) {{
        if (vid.paused) vid.play();
        return "PLAYING_VIDEO: " + document.title;
      }}
      const ytLinks = Array.from(document.querySelectorAll('a#video-title, ytd-video-renderer a#video-title'))
        .filter(a => a.href && a.offsetParent !== null);
      if (ytLinks.length > 0) {{
        let chosen = null;
        if (/^\\d+$/.test(q)) {{
          const idx = Math.max(0, Number(q) - 1);
          chosen = ytLinks[idx] || ytLinks[0];
        }} else {{
          chosen = ytLinks.find(a => (a.innerText || a.title || '').toLowerCase().includes(q)) || ytLinks[0];
        }}
        chosen.scrollIntoView({{block: 'center'}});
        chosen.click();
        return "OPENED_AND_PLAYING: " + (chosen.innerText || chosen.title || chosen.href).trim().slice(0, 70);
      }}
      if (vid) {{
        vid.play();
        return "PLAYING_VIDEO: " + document.title;
      }}
      return "FAILED: No playable video found on this page. Try browser_inspect_page or see_screen.";
    }})();
    """
    return _run_browser_js(js)


def browser_click_element(target: str) -> str:
    """Click an element in Helium by index from browser_inspect_page or visible text."""
    js = f"""
    (() => {{
      const q = {json.dumps(target.strip())};
      let el = null;
      if (/^\\d+$/.test(q) && window.__jarvisEls && window.__jarvisEls[Number(q)]) {{
        el = window.__jarvisEls[Number(q)];
      }} else {{
        const all = Array.from(document.querySelectorAll('a#video-title, a, button, input, [role="button"], [role="link"]'));
        el = all.find(e => ((e.innerText || e.getAttribute('title') || e.getAttribute('aria-label') || e.value || '').toLowerCase().includes(q.toLowerCase())));
      }}
      if (!el) return "NOT_FOUND: No element matching '" + q + "'. Call browser_inspect_page, scroll_down, or use see_screen + click_screen.";
      el.scrollIntoView({{block: 'center'}});
      el.click();
      return "CLICKED: " + (el.innerText || el.getAttribute('title') || el.getAttribute('aria-label') || el.tagName).trim().slice(0, 60);
    }})();
    """
    return _run_browser_js(js)


def browser_type_in_element(target: str, text: str, press_enter: bool = True) -> str:
    """Type text into an input/search box in Helium by index or placeholder/label."""
    js = f"""
    (() => {{
      const q = {json.dumps(target.strip())};
      const val = {json.dumps(text)};
      let el = null;
      if (/^\\d+$/.test(q) && window.__jarvisEls && window.__jarvisEls[Number(q)]) {{
        el = window.__jarvisEls[Number(q)];
      }} else {{
        const all = Array.from(document.querySelectorAll('input, textarea, [contenteditable="true"]'));
        el = all.find(e => ((e.getAttribute('placeholder') || e.getAttribute('aria-label') || e.name || '').toLowerCase().includes(q.toLowerCase())));
      }}
      if (!el) return "NOT_FOUND: No input matching '" + q + "'. Call browser_inspect_page to see available inputs.";
      el.focus();
      el.value = val;
      el.dispatchEvent(new Event('input', {{ bubbles: true }}));
      el.dispatchEvent(new Event('change', {{ bubbles: true }}));
      if ({str(press_enter).lower()}) {{
        el.dispatchEvent(new KeyboardEvent('keydown', {{ key: 'Enter', keyCode: 13, bubbles: true }}));
        if (el.form) el.form.submit();
      }}
      return "TYPED into " + (el.getAttribute('placeholder') || el.name || el.tagName);
    }})();
    """
    return _run_browser_js(js)


def browser_control(action: str) -> str:
    """Control Helium navigation and reading. action: 'back', 'forward', 'reload', 'scroll_down', 'scroll_up', 'read_text'."""
    act = action.lower().strip()
    actions_js = {
        "back": "history.back(); 'Went back.'",
        "forward": "history.forward(); 'Went forward.'",
        "reload": "location.reload(); 'Reloaded page.'",
        "scroll_down": "window.scrollBy(0, 650); 'Scrolled down.'",
        "scroll_up": "window.scrollBy(0, -650); 'Scrolled up.'",
        "read_text": "document.body.innerText.replace(/\\s+/g, ' ').slice(0, 2500);",
    }
    if act not in actions_js:
        return f"Unknown browser action: {action}"
    return _run_browser_js(actions_js[act])