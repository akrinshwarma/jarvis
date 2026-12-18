import math
import os
import random
import re
import subprocess
import sys
import threading
import time

import AppKit
import Foundation
import objc

# --- Movie-Accurate Stark HUD Config ---
AUTO_DOCK_SEC = 4.5
MAX_DIM_ALPHA = 0.44      # Subtle cinematic backdrop contrast while core is expanded
NUM_PARTICLES = 150
PILL_WIDTH = 360.0
PILL_HEIGHT = 44.0

# RGB (0..1), Uplink Code, Status Label
STATE_THEMES = {
    "LISTENING": (0.14, 0.88, 1.00, "LIVE", "NOMINAL"),
    "SPEAKING":  (0.24, 0.94, 1.00, "VOICE", "ACTIVE"),
    "THINKING":  (1.00, 0.72, 0.16, "SYNC", "COMPUTING"),
    "TOOL":      (1.00, 0.62, 0.10, "EXEC", "EXECUTING"),
    "EVOLVING":  (1.00, 0.50, 0.12, "CORE", "EVOLVING"),
    "ALERT":     (1.00, 0.24, 0.24, "WARN", "ALERT"),
}


class HUDState:
    def __init__(self):
        self.lock = threading.Lock()
        self.bands = [0.0] * 21
        self.energy = 0.0
        self.battery_pct = 100
        self.cpu_pct = 12
        self.mem_pct = 45
        self.mode = "LISTENING"
        self.latency_ms = 0
        self.visible = False
        self.dock_mode = "auto"   # "auto", "expanded", "docked"
        self.woke_at = 0.0
        self.target = None        # (norm_x, norm_y, label, expires_at)


STATE = HUDState()


def _stdin_stream_reader():
    """Read CMD:WAKE/SLEEP/EXPAND/DOCK, STATE, LATENCY, TARGET, and 21-band FFT lines."""
    if sys.stdin is None or sys.stdin.isatty():
        return
    try:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue

            if line.startswith("CMD:"):
                cmd = line.split(":", 1)[1].strip().upper()
                with STATE.lock:
                    if cmd == "WAKE":
                        STATE.visible = True
                        STATE.dock_mode = "auto"
                        STATE.woke_at = time.time()
                        STATE.mode = "LISTENING"
                    elif cmd == "SLEEP":
                        STATE.visible = False
                        STATE.target = None
                    elif cmd == "EXPAND":
                        STATE.visible = True
                        STATE.dock_mode = "expanded"
                        STATE.woke_at = time.time()
                    elif cmd == "DOCK":
                        STATE.visible = True
                        STATE.dock_mode = "docked"
                continue

            if line.startswith("STATE:"):
                mode = line.split(":", 1)[1].strip().upper()
                if mode in STATE_THEMES:
                    with STATE.lock:
                        STATE.mode = mode
                        if mode in ("EVOLVING", "ALERT") and STATE.dock_mode == "auto":
                            STATE.woke_at = time.time()
                continue

            if line.startswith("LATENCY:"):
                try:
                    ms = int(float(line.split(":", 1)[1].strip()))
                    with STATE.lock:
                        STATE.latency_ms = max(0, min(9999, ms))
                except ValueError:
                    pass
                continue

            if line.startswith("TARGET:"):
                parts = line.split(":", 1)[1].split(",", 2)
                if len(parts) >= 2:
                    try:
                        tx = max(0.0, min(1000.0, float(parts[0])))
                        ty = max(0.0, min(1000.0, float(parts[1])))
                        lbl = parts[2].strip() if len(parts) == 3 else "LOCK"
                        with STATE.lock:
                            STATE.target = (tx, ty, lbl, time.time() + 1.5)
                    except ValueError:
                        pass
                continue

            parts = line.split(",")
            if len(parts) < 4:
                continue
            try:
                vals = [max(0.0, min(1.0, float(x))) for x in parts[:21]]
                while len(vals) < 21:
                    vals.append(0.0)
                avg_energy = sum(vals) / len(vals)
                with STATE.lock:
                    STATE.bands = vals
                    STATE.energy = avg_energy
            except ValueError:
                continue
    except Exception:
        pass


def _telemetry_poller():
    """Poll genuine macOS battery, CPU load, and memory utilization."""
    total_mem_bytes = 0
    try:
        total_mem_bytes = int(
            subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True, timeout=2).strip()
        )
    except Exception:
        pass

    while True:
        try:
            batt_out = subprocess.check_output(["pmset", "-g", "batt"], text=True, timeout=3)
            m = re.search(r"(\d+)%", batt_out)
            if m:
                with STATE.lock:
                    STATE.battery_pct = int(m.group(1))
        except Exception:
            pass

        try:
            load1, _, _ = os.getloadavg()
            cores = os.cpu_count() or 8
            cpu_load = max(1, min(100, int((load1 / cores) * 100)))
            with STATE.lock:
                STATE.cpu_pct = cpu_load
        except Exception:
            pass

        if total_mem_bytes > 0:
            try:
                vm = subprocess.check_output(["vm_stat"], text=True, timeout=2)
                m_page = re.search(r"page size of (\d+) bytes", vm)
                page_sz = int(m_page.group(1)) if m_page else 16384
                active = wired = compressed = 0
                for key, target in (
                    ("Pages active", "active"),
                    ("Pages wired down", "wired"),
                    ("Pages occupied by compressor", "compressed"),
                ):
                    mm = re.search(rf"{key}:\s+(\d+)", vm)
                    if mm:
                        val = int(mm.group(1))
                        if target == "active":
                            active = val
                        elif target == "wired":
                            wired = val
                        else:
                            compressed = val
                used = (active + wired + compressed) * page_sz
                mem_pct = max(5, min(99, int((used / total_mem_bytes) * 100)))
                with STATE.lock:
                    STATE.mem_pct = mem_pct
            except Exception:
                pass

        time.sleep(5.0)


def _lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def _smoothstep(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return t * t * (3.0 - 2.0 * t)


def _color(r: float, g: float, b: float, a: float):
    return AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(
        max(0.0, min(1.0, r)),
        max(0.0, min(1.0, g)),
        max(0.0, min(1.0, b)),
        max(0.0, min(1.0, a)),
    )


def _attr_str(text: str, font, color, kern: float = 0.0, glow_rgb=None, glow_alpha: float = 0.0):
    attrs = {
        AppKit.NSFontAttributeName: font,
        AppKit.NSForegroundColorAttributeName: color,
    }
    if kern != 0.0:
        attrs[AppKit.NSKernAttributeName] = kern
    if glow_alpha > 0.0 and glow_rgb is not None:
        shadow = AppKit.NSShadow.alloc().init()
        shadow.setShadowColor_(_color(glow_rgb[0], glow_rgb[1], glow_rgb[2], glow_alpha))
        shadow.setShadowOffset_(Foundation.NSMakeSize(0, 0))
        shadow.setShadowBlurRadius_(10.0)
        attrs[AppKit.NSShadowAttributeName] = shadow
    return Foundation.NSAttributedString.alloc().initWithString_attributes_(text, attrs)


def _draw_arc_segment(cx: float, cy: float, radius: float, start_rad: float, sweep_rad: float, width: float, col):
    if abs(sweep_rad) < 0.01 or radius <= 1.0:
        return
    col.setStroke()
    path = AppKit.NSBezierPath.bezierPath()
    path.setLineWidth_(width)
    path.setLineCapStyle_(AppKit.NSLineCapStyleButt)
    steps = max(6, int(abs(sweep_rad) * 18))
    for i in range(steps + 1):
        theta = start_rad + (sweep_rad * i / steps)
        px = cx + radius * math.cos(theta)
        py = cy + radius * math.sin(theta)
        if i == 0:
            path.moveToPoint_(Foundation.NSMakePoint(px, py))
        else:
            path.lineToPoint_(Foundation.NSMakePoint(px, py))
    path.stroke()


class StarkHolographicHUDView(AppKit.NSView):
    """Movie-accurate transparent Stark holographic core + auto-docking pill + screen targeting."""

    def initWithFrame_topInset_(self, frame, top_inset: float):
        self = objc.super(StarkHolographicHUDView, self).initWithFrame_(frame)
        if self is None:
            return None
        self.top_inset = top_inset
        self.window_ref = None
        self.is_ordered_front = False

        self.start_time = time.time()
        self.smooth_energy = 0.0
        self.smooth_bands = [0.0] * 21
        self.angle_y = 0.0
        self.angle_x = 0.22
        self.ring_phase = 0.0
        self.curr_rgb = [0.14, 0.88, 1.00]

        self.master_alpha = 0.0
        self.morph = 0.0   # 0.0 = Center Reactor Core, 1.0 = Top-Center Docked Strip

        rng = random.Random(42)
        self.particles = []
        golden = math.pi * (3.0 - math.sqrt(5.0))
        for i in range(NUM_PARTICLES):
            y = 1.0 - (i / float(NUM_PARTICLES - 1)) * 2.0
            r_slice = math.sqrt(max(0.0, 1.0 - y * y))
            theta = golden * i
            shell = rng.uniform(0.35, 1.0) ** 0.55
            self.particles.append((
                math.cos(theta) * r_slice * shell,
                y * shell,
                math.sin(theta) * r_slice * shell,
                rng.uniform(0.9, 2.2),
                i % 21,
            ))
        return self

    def isFlipped(self):
        return True

    def tick_(self, timer):
        now = time.time()
        with STATE.lock:
            visible = STATE.visible
            dock_mode = STATE.dock_mode
            woke_at = STATE.woke_at
            target_energy = STATE.energy
            target_bands = list(STATE.bands)
            mode = STATE.mode

        target_alpha = 1.0 if visible else 0.0
        self.master_alpha += (target_alpha - self.master_alpha) * (0.20 if visible else 0.16)

        if self.window_ref is not None:
            if self.master_alpha > 0.01 and not self.is_ordered_front:
                self.window_ref.orderFrontRegardless()
                self.is_ordered_front = True
            elif self.master_alpha <= 0.01 and not visible and self.is_ordered_front:
                self.master_alpha = 0.0
                self.morph = 0.0
                self.window_ref.orderOut_(None)
                self.is_ordered_front = False
                return

        if not self.is_ordered_front:
            return

        if dock_mode == "expanded":
            target_morph = 0.0
        elif dock_mode == "docked":
            target_morph = 1.0
        else:
            target_morph = 1.0 if (now - woke_at) > AUTO_DOCK_SEC else 0.0

        self.morph += (target_morph - self.morph) * 0.12

        tr, tg, tb, _, _ = STATE_THEMES.get(mode, STATE_THEMES["LISTENING"])
        self.curr_rgb[0] += (tr - self.curr_rgb[0]) * 0.12
        self.curr_rgb[1] += (tg - self.curr_rgb[1]) * 0.12
        self.curr_rgb[2] += (tb - self.curr_rgb[2]) * 0.12

        if target_energy > self.smooth_energy:
            self.smooth_energy += (target_energy - self.smooth_energy) * 0.45
        else:
            self.smooth_energy += (target_energy - self.smooth_energy) * 0.16

        for i in range(21):
            rate = 0.45 if target_bands[i] > self.smooth_bands[i] else 0.18
            self.smooth_bands[i] += (target_bands[i] - self.smooth_bands[i]) * rate

        active_boost = 0.028 if mode in ("THINKING", "TOOL", "EVOLVING") else 0.0
        self.angle_y += 0.010 + active_boost + self.smooth_energy * 0.050
        self.angle_x = 0.24 + 0.08 * math.sin((now - self.start_time) * 0.65)
        self.ring_phase += 0.014 + active_boost * 1.4 + self.smooth_energy * 0.030
        self.setNeedsDisplay_(True)

    def _draw_neural_core(self, cx: float, cy: float, radius: float, cr: float, cg: float, cb: float, alpha: float, detailed: bool):
        energy = self.smooth_energy

        # Subtle deep radial core bloom (not cheap neon)
        for step in range(6 if detailed else 3, 0, -1):
            frac = step / float(6 if detailed else 3)
            rg = radius * 1.15 * frac * (1.0 + 0.16 * energy)
            a = (0.04 + 0.04 * energy) * ((1.0 - frac) ** 1.6 + 0.12) * alpha
            _color(cr, cg, cb, min(0.32, a)).setFill()
            AppKit.NSBezierPath.bezierPathWithOvalInRect_(
                Foundation.NSMakeRect(cx - rg, cy - rg, rg * 2, rg * 2)
            ).fill()

        cos_y, sin_y = math.cos(self.angle_y), math.sin(self.angle_y)
        cos_x, sin_x = math.cos(self.angle_x), math.sin(self.angle_x)

        projected = []
        skip = 1 if detailed else 3
        for idx in range(0, len(self.particles), skip):
            px, py, pz, psize, band_idx = self.particles[idx]
            boost = 1.0 + 0.32 * self.smooth_bands[band_idx]
            x0, y0, z0 = px * boost, py * boost, pz * boost
            x1 = x0 * cos_y + z0 * sin_y
            z1 = -x0 * sin_y + z0 * cos_y
            y2 = y0 * cos_x - z1 * sin_x
            z2 = y0 * sin_x + z1 * cos_x
            projected.append((z2, x1, y2, psize))

        projected.sort(key=lambda p: p[0])

        # Fine synaptic neural filaments inside front hemisphere
        if detailed:
            front = [(cx + x1 * radius, cy + y2 * radius) for _, x1, y2, _ in projected[-28:]]
            _color(cr, cg, cb, (0.14 + 0.22 * energy) * alpha).setStroke()
            syn = AppKit.NSBezierPath.bezierPath()
            syn.setLineWidth_(0.65)
            for i in range(len(front) - 1):
                xa, ya = front[i]
                xb, yb = front[i + 1]
                if math.hypot(xa - xb, ya - yb) < 38.0:
                    syn.moveToPoint_(Foundation.NSMakePoint(xa, ya))
                    syn.lineToPoint_(Foundation.NSMakePoint(xb, yb))
            syn.stroke()

        scale = 1.0 if detailed else 0.55
        for z2, x1, y2, psize in projected:
            depth = (z2 + 1.2) / 2.4
            sx = cx + x1 * radius
            sy = cy + y2 * radius
            dr = psize * scale * (0.6 + 0.65 * depth) * (1.0 + 0.22 * energy)
            pa = min(1.0, (0.20 + 0.78 * depth) * (0.85 + 0.35 * energy)) * alpha
            hi = 0.50 * (depth ** 2)
            _color(cr + hi, cg + hi, cb + hi, pa).setFill()
            AppKit.NSBezierPath.bezierPathWithOvalInRect_(
                Foundation.NSMakeRect(sx - dr, sy - dr, dr * 2, dr * 2)
            ).fill()

        # Center pinpoint aperture
        _color(cr, cg, cb, 0.90 * alpha).setStroke()
        ap_r = (5.0 if detailed else 2.2) + 2.5 * energy
        ap = AppKit.NSBezierPath.bezierPathWithOvalInRect_(
            Foundation.NSMakeRect(cx - ap_r, cy - ap_r, ap_r * 2, ap_r * 2)
        )
        ap.setLineWidth_(0.9)
        ap.stroke()

    def _draw_stark_reactor_rings(self, cx: float, cy: float, scale: float, cr: float, cg: float, cb: float, alpha: float, mode: str):
        """Precision movie-style counter-rotating Stark rings, radial ticks, and circular audio spectrum."""
        energy = self.smooth_energy
        p = self.ring_phase
        # Amber secondary accent blends subtly into Stark instrument markers
        ar, ag, ab = (1.0, 0.72, 0.18) if mode in ("LISTENING", "SPEAKING") else (cr, cg, cb)

        # 1. Inner hairline orbital ring + 4 precision cardinal ticks
        r_inner = (102.0 + 6.0 * energy) * scale
        _color(cr, cg, cb, 0.42 * alpha).setStroke()
        c1 = AppKit.NSBezierPath.bezierPathWithOvalInRect_(
            Foundation.NSMakeRect(cx - r_inner, cy - r_inner, r_inner * 2, r_inner * 2)
        )
        c1.setLineWidth_(0.9)
        c1.stroke()

        # 2. Live 21-band Radial Audio Spectrum radiating around r_inner
        spec_r = (108.0 + 4.0 * energy) * scale
        spec_path = AppKit.NSBezierPath.bezierPath()
        spec_path.setLineWidth_(2.0 * scale)
        _color(cr, cg, cb, 0.78 * alpha).setStroke()
        num_bars = 42
        for i in range(num_bars):
            band = self.smooth_bands[i % 21]
            theta = (2.0 * math.pi * i / num_bars) + p * 0.25
            bar_len = (3.5 + band * 24.0) * scale
            x0 = cx + spec_r * math.cos(theta)
            y0 = cy + spec_r * math.sin(theta)
            x1 = cx + (spec_r + bar_len) * math.cos(theta)
            y1 = cy + (spec_r + bar_len) * math.sin(theta)
            spec_path.moveToPoint_(Foundation.NSMakePoint(x0, y0))
            spec_path.lineToPoint_(Foundation.NSMakePoint(x1, y1))
        spec_path.stroke()

        # 3. Counter-rotating segmented arc ring (3 bold mechanical arcs)
        r_mid = (138.0 + 7.0 * energy) * scale
        for i in range(3):
            base_a = -p * 0.85 + i * (2.0 * math.pi / 3.0)
            _draw_arc_segment(cx, cy, r_mid, base_a, 1.35, 3.0 * scale, _color(cr, cg, cb, 0.65 * alpha))
            _draw_arc_segment(cx, cy, r_mid - 6.0 * scale, base_a + 0.15, 0.85, 1.1 * scale, _color(ar, ag, ab, 0.55 * alpha))

        # 4. Precision outer degree compass ring (72 micro ticks every 5 degrees)
        r_comp = (164.0 + 5.0 * energy) * scale
        ticks = AppKit.NSBezierPath.bezierPath()
        ticks.setLineWidth_(0.85)
        _color(cr, cg, cb, 0.36 * alpha).setStroke()
        for deg in range(0, 360, 5):
            rad = math.radians(deg) + p * 0.18
            tick_len = (10.0 if deg % 45 == 0 else 6.0 if deg % 15 == 0 else 3.0) * scale
            ticks.moveToPoint_(Foundation.NSMakePoint(cx + r_comp * math.cos(rad), cy + r_comp * math.sin(rad)))
            ticks.lineToPoint_(Foundation.NSMakePoint(cx + (r_comp + tick_len) * math.cos(rad), cy + (r_comp + tick_len) * math.sin(rad)))
        ticks.stroke()

        # 5. Outer slow orbital broken arcs + orbiting sensor nodes
        r_out = (186.0 + 8.0 * energy) * scale
        for i in range(4):
            ang = p * 0.45 + i * (math.pi / 2.0)
            _draw_arc_segment(cx, cy, r_out, ang, 0.72, 1.2 * scale, _color(cr, cg, cb, 0.32 * alpha))
            nx = cx + r_out * math.cos(ang + 0.72)
            ny = cy + r_out * math.sin(ang + 0.72)
            _color(ar, ag, ab, 0.85 * alpha).setFill()
            AppKit.NSBezierPath.bezierPathWithOvalInRect_(
                Foundation.NSMakeRect(nx - 2.2, ny - 2.2, 4.4, 4.4)
            ).fill()

    def _draw_telemetry_callouts(self, cx: float, cy: float, scale: float, cr: float, cg: float, cb: float, alpha: float, batt: int, cpu: int, mem: int, lat_ms: int, uplink: str, status_word: str):
        """Precision technical Stark typography anchored cleanly with hairline leader lines."""
        mono_xs = AppKit.NSFont.monospacedSystemFontOfSize_weight_(8.8, AppKit.NSFontWeightMedium)
        mono_sm = AppKit.NSFont.monospacedSystemFontOfSize_weight_(10.5, AppKit.NSFontWeightBold)
        dim_col = _color(0.55, 0.78, 0.86, 0.82 * alpha)
        hi_col = _color(cr, cg, cb, 0.96 * alpha)
        line_col = _color(cr, cg, cb, 0.35 * alpha)

        # Left Telemetry Wing (Power, CPU, Memory)
        lx = cx - 224.0 * scale
        ly = cy - 36.0 * scale
        line_col.setStroke()
        lp = AppKit.NSBezierPath.bezierPath()
        lp.setLineWidth_(0.8)
        lp.moveToPoint_(Foundation.NSMakePoint(cx - 178.0 * scale, cy - 22.0 * scale))
        lp.lineToPoint_(Foundation.NSMakePoint(lx + 16.0, ly))
        lp.lineToPoint_(Foundation.NSMakePoint(lx - 86.0, ly))
        lp.stroke()

        _attr_str("SYS TELEMETRY", mono_xs, hi_col, kern=1.6).drawAtPoint_(Foundation.NSMakePoint(lx - 86.0, ly - 15.0))
        _attr_str(f"PWR  {batt:02d}%", mono_xs, dim_col, kern=1.2).drawAtPoint_(Foundation.NSMakePoint(lx - 86.0, ly + 6.0))
        _attr_str(f"CPU  {cpu:02d}%", mono_xs, dim_col, kern=1.2).drawAtPoint_(Foundation.NSMakePoint(lx - 86.0, ly + 21.0))
        _attr_str(f"MEM  {mem:02d}%", mono_xs, dim_col, kern=1.2).drawAtPoint_(Foundation.NSMakePoint(lx - 86.0, ly + 36.0))

        # Right Telemetry Wing (Core ID, Uplink, Latency)
        rx = cx + 224.0 * scale
        ry = cy - 36.0 * scale
        rp = AppKit.NSBezierPath.bezierPath()
        rp.setLineWidth_(0.8)
        rp.moveToPoint_(Foundation.NSMakePoint(cx + 178.0 * scale, cy - 22.0 * scale))
        rp.lineToPoint_(Foundation.NSMakePoint(rx - 16.0, ry))
        rp.lineToPoint_(Foundation.NSMakePoint(rx + 88.0, ry))
        rp.stroke()

        _attr_str("J.A.R.V.I.S.", mono_sm, hi_col, kern=2.2, glow_rgb=(cr, cg, cb), glow_alpha=0.65 * alpha).drawAtPoint_(
            Foundation.NSMakePoint(rx - 12.0, ry - 17.0)
        )
        _attr_str(f"LINK {uplink}", mono_xs, dim_col, kern=1.2).drawAtPoint_(Foundation.NSMakePoint(rx - 12.0, ry + 6.0))
        lat_txt = f"{lat_ms}MS" if lat_ms > 0 else "LOCAL"
        _attr_str(f"RTT  {lat_txt}", mono_xs, dim_col, kern=1.2).drawAtPoint_(Foundation.NSMakePoint(rx - 12.0, ry + 21.0))
        _attr_str(f"STAT {status_word}", mono_xs, hi_col, kern=1.2).drawAtPoint_(Foundation.NSMakePoint(rx - 12.0, ry + 36.0))

    def _draw_docked_pill(self, sw: float, cr: float, cg: float, cb: float, alpha: float, batt: int, status_word: str):
        """Sleek transparent top-center docked HUD strip with zero clutter."""
        px = (sw - PILL_WIDTH) / 2.0
        py = self.top_inset + 10.0
        cy = py + PILL_HEIGHT / 2.0

        rect = Foundation.NSMakeRect(px, py, PILL_WIDTH, PILL_HEIGHT)
        pill = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
            rect, PILL_HEIGHT / 2.0, PILL_HEIGHT / 2.0
        )
        _color(0.018, 0.048, 0.068, 0.82 * alpha).setFill()
        pill.fill()
        _color(cr, cg, cb, 0.55 * alpha).setStroke()
        pill.setLineWidth_(1.0)
        pill.stroke()

        # Mini spinning reactor core on left
        self._draw_neural_core(px + 26.0, cy, 13.0 * (1.0 + 0.15 * self.smooth_energy), cr, cg, cb, alpha, detailed=False)
        _draw_arc_segment(px + 26.0, cy, 16.0, self.ring_phase, 4.2, 1.1, _color(cr, cg, cb, 0.72 * alpha))

        # Precision 21-bar live micro-waveform in center
        bar_area_w = 148.0
        step = bar_area_w / 21.0
        bar_w = 2.4
        start_x = px + 60.0
        t = time.time() - self.start_time
        for i in range(21):
            idle = 0.07 + 0.04 * math.sin(t * 3.0 + i * 0.45)
            val = max(idle, self.smooth_bands[i])
            bh = max(2.5, val * 22.0)
            bx = start_x + i * step
            _color(cr, cg, cb, (0.45 + 0.55 * min(1.0, val * 1.4)) * alpha).setFill()
            AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                Foundation.NSMakeRect(bx, cy - bh / 2.0, bar_w, bh), 1.2, 1.2
            ).fill()

        # Minimal technical readout on right
        f_title = AppKit.NSFont.monospacedSystemFontOfSize_weight_(9.2, AppKit.NSFontWeightBold)
        f_sub = AppKit.NSFont.monospacedSystemFontOfSize_weight_(8.0, AppKit.NSFontWeightMedium)
        _attr_str("J.A.R.V.I.S.", f_title, _color(cr, cg, cb, 0.95 * alpha), kern=1.5).drawAtPoint_(
            Foundation.NSMakePoint(px + PILL_WIDTH - 134.0, cy - 11.5)
        )
        _attr_str(f"{status_word} // {batt}%", f_sub, _color(0.55, 0.76, 0.84, 0.85 * alpha), kern=0.9).drawAtPoint_(
            Foundation.NSMakePoint(px + PILL_WIDTH - 134.0, cy + 1.5)
        )

    def drawRect_(self, dirtyRect):
        bounds = self.bounds()
        sw, sh = bounds.size.width, bounds.size.height
        m_alpha = self.master_alpha
        if m_alpha <= 0.01:
            return

        ease = _smoothstep(self.morph)
        cr, cg, cb = self.curr_rgb

        with STATE.lock:
            batt = STATE.battery_pct
            cpu = STATE.cpu_pct
            mem = STATE.mem_pct
            lat_ms = STATE.latency_ms
            mode = STATE.mode
            target = STATE.target
            woke_at = STATE.woke_at

        _, _, _, uplink_text, status_word = STATE_THEMES.get(mode, STATE_THEMES["LISTENING"])

        # 1. Cinematic subtle screen dim while center reactor is active
        dim_alpha = MAX_DIM_ALPHA * m_alpha * (1.0 - ease)
        if dim_alpha > 0.005:
            _color(0.008, 0.020, 0.032, dim_alpha).setFill()
            AppKit.NSBezierPath.fillRect_(bounds)

        # 2. Expanded Center Holographic Core (smoothly expands on wake, dissolves into top pill)
        core_alpha = m_alpha * max(0.0, 1.0 - ease * 1.35)
        if core_alpha > 0.01:
            init_progress = _smoothstep(min(1.0, (time.time() - woke_at) / 0.55))
            scale = (0.72 + 0.28 * init_progress) * (1.0 - 0.35 * ease)
            cx = sw / 2.0
            cy = _lerp(sh / 2.0, self.top_inset + 34.0, ease * 0.65)
            breathe = 1.0 + 0.025 * math.sin((time.time() - self.start_time) * 2.2) + 0.20 * self.smooth_energy

            self._draw_stark_reactor_rings(cx, cy, scale, cr, cg, cb, core_alpha, mode)
            self._draw_neural_core(cx, cy, 74.0 * scale * breathe, cr, cg, cb, core_alpha, detailed=True)
            if init_progress > 0.35:
                self._draw_telemetry_callouts(
                    cx, cy, scale, cr, cg, cb, core_alpha * init_progress,
                    batt, cpu, mem, lat_ms, uplink_text, status_word,
                )

        # 3. Docked Top-Center Precision Pill
        pill_alpha = m_alpha * max(0.0, (ease - 0.30) / 0.70)
        if pill_alpha > 0.01:
            self._draw_docked_pill(sw, cr, cg, cb, pill_alpha, batt, status_word)

        # 4. Full-Screen Real-Coordinate Targeting Reticle
        if target:
            tx_norm, ty_norm, label, expires_at = target
            remaining = expires_at - time.time()
            if remaining <= 0:
                with STATE.lock:
                    STATE.target = None
            else:
                rcx = (tx_norm / 1000.0) * sw
                rcy = (ty_norm / 1000.0) * sh
                progress = 1.0 - (remaining / 1.5)
                r_alpha = min(1.0, remaining * 2.2)

                primary = _color(cr, cg, cb, 0.92 * r_alpha)
                outer_r = 44.0 - 18.0 * min(1.0, progress * 2.2)
                _draw_arc_segment(rcx, rcy, outer_r, progress * 3.0, 4.8, 1.6, primary)
                _draw_arc_segment(rcx, rcy, outer_r + 7.0, -progress * 4.0, 3.2, 0.9, _color(cr, cg, cb, 0.45 * r_alpha))

                primary.setStroke()
                ch = AppKit.NSBezierPath.bezierPath()
                ch.setLineWidth_(1.2)
                gap, span = 8.0, outer_r + 14.0
                ch.moveToPoint_(Foundation.NSMakePoint(rcx - span, rcy))
                ch.lineToPoint_(Foundation.NSMakePoint(rcx - gap, rcy))
                ch.moveToPoint_(Foundation.NSMakePoint(rcx + gap, rcy))
                ch.lineToPoint_(Foundation.NSMakePoint(rcx + span, rcy))
                ch.moveToPoint_(Foundation.NSMakePoint(rcx, rcy - span))
                ch.lineToPoint_(Foundation.NSMakePoint(rcx, rcy - gap))
                ch.moveToPoint_(Foundation.NSMakePoint(rcx, rcy + gap))
                ch.lineToPoint_(Foundation.NSMakePoint(rcx, rcy + span))
                ch.stroke()

                mono = AppKit.NSFont.monospacedSystemFontOfSize_weight_(9.5, AppKit.NSFontWeightBold)
                tag = _attr_str(
                    f"{label.upper()} [{int(tx_norm)},{int(ty_norm)}]",
                    mono, primary, kern=1.2, glow_rgb=(cr, cg, cb), glow_alpha=0.6 * r_alpha,
                )
                tag.drawAtPoint_(Foundation.NSMakePoint(rcx + outer_r + 12, rcy - 7))


def main():
    if sys.stdin is None or sys.stdin.isatty():
        STATE.visible = True
        STATE.woke_at = time.time()

    threading.Thread(target=_stdin_stream_reader, daemon=True).start()
    threading.Thread(target=_telemetry_poller, daemon=True).start()

    app = AppKit.NSApplication.sharedApplication()
    app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)

    main_screen = AppKit.NSScreen.mainScreen()
    full_frame = main_screen.frame()
    visible_frame = main_screen.visibleFrame()
    top_inset = max(0.0, full_frame.size.height - (visible_frame.origin.y + visible_frame.size.height))

    window = AppKit.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        full_frame,
        AppKit.NSWindowStyleMaskBorderless,
        AppKit.NSBackingStoreBuffered,
        False,
    )
    window.setOpaque_(False)
    window.setBackgroundColor_(AppKit.NSColor.clearColor())
    window.setLevel_(AppKit.NSFloatingWindowLevel + 1)
    window.setIgnoresMouseEvents_(True)
    window.setHasShadow_(False)
    window.setCollectionBehavior_(
        AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
        | AppKit.NSWindowCollectionBehaviorStationary
    )

    view = StarkHolographicHUDView.alloc().initWithFrame_topInset_(full_frame, top_inset)
    view.window_ref = window
    window.setContentView_(view)

    if STATE.visible:
        window.orderFrontRegardless()
        view.is_ordered_front = True

    Foundation.NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
        1.0 / 60.0, view, "tick:", None, True
    )
    app.run()


if __name__ == "__main__":
    main()