#!/usr/bin/env python3
"""Floating Wayland recording HUD for kotodama.

Renders a Dynamic Island-inspired obsidian glass pill with a pulsing live
beacon, layered Siri-style audio-reactive aurora wave ribbons, and a live
elapsed timer on the active monitor while microphone recording is in progress.

Runs on the system Python (PyGObject/Cairo/PangoCairo/gtk4-layer-shell) using
only the standard library plus GTK/Cairo/Pango, keeping it decoupled from the
project's uv virtualenv.
"""
import argparse
import array
import ctypes
import json
import math
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

# Use Cairo software renderer by default for GTK4: avoids spinning up a full
# Vulkan/GL context just for a compact Cairo-drawn pill, cutting startup
# latency and memory usage.
os.environ.setdefault("GSK_RENDERER", "cairo")

# gtk4-layer-shell must be loaded into the global symbol table before libwayland-client
# (which is pulled in when GTK/GDK initializes). Fall back to GTK3 + gtk-layer-shell
# if gtk4-layer-shell is not installed.
GTK_MAJOR = None
for _lib_name in ("libgtk4-layer-shell.so", "libgtk4-layer-shell.so.0"):
    try:
        ctypes.CDLL(_lib_name, mode=ctypes.RTLD_GLOBAL)
        GTK_MAJOR = 4
        break
    except OSError:
        continue

import cairo
import gi

if GTK_MAJOR == 4:
    try:
        gi.require_version("Gtk", "4.0")
        gi.require_version("Gdk", "4.0")
        gi.require_version("Gtk4LayerShell", "1.0")
        from gi.repository import Gdk, GLib, Gtk, Gtk4LayerShell as LayerShell
    except (ImportError, ValueError):
        GTK_MAJOR = None

if GTK_MAJOR is None:
    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    gi.require_version("GtkLayerShell", "0.1")
    from gi.repository import Gdk, GLib, Gtk, GtkLayerShell as LayerShell
    GTK_MAJOR = 3

try:
    gi.require_version("Pango", "1.0")
    gi.require_version("PangoCairo", "1.0")
    from gi.repository import Pango, PangoCairo
except (ImportError, ValueError):
    Pango = None
    PangoCairo = None

try:
    from gi.repository import GLibUnix as _GLibUnix
except ImportError:
    _GLibUnix = None


# Logical pixel geometry of the floating pill + transparent glow canvas padding.
PILL_W = 224
PILL_H = 44
PAD_X = 18
PAD_Y = 14
WIN_W = PILL_W + PAD_X * 2
WIN_H = PILL_H + PAD_Y * 2

FPS = 60
TICK_MS = int(round(1000 / FPS))

# Gap between a reserved bar (like Waybar) and the visible pill edge.
BAR_CLEARANCE = 10
EDGE_FALLBACK_MARGIN = 18

# Watchdog grace period before self-exiting if recording.pid disappears or dies.
# Long enough to ride smoothly across `session.py split` recreating pw-record.
WATCHDOG_GRACE_SEC = 1.5

# Wave geometry resolution (number of sample points across the wave width).
WAVE_SAMPLES = 56


class LiveAudioMeter:
    """Reads the latest PCM tail from pw-record's live WAV file without opening
    a second audio capture stream. Produces three subtly distinct energy
    channels (low/body, mid/vocal, high/transient) for organic multi-ribbon motion."""

    def __init__(self, wav_path):
        self.wav_path = Path(wav_path) if wav_path else None
        self._last_size = 0
        self._last_inode = None
        self.segment_started_at = time.monotonic()
        self.level_slow = 0.0
        self.level_mid = 0.0
        self.level_fast = 0.0

    def sample(self):
        """Update and return (slow, mid, fast) levels in [0.0, 1.0]."""
        if self.wav_path is None:
            return (0.0, 0.0, 0.0)

        try:
            st = self.wav_path.stat()
        except OSError:
            self._decay()
            return (self.level_slow, self.level_mid, self.level_fast)

        size = st.st_size
        inode = st.st_ino

        if self._last_inode is not None and (inode != self._last_inode or size < self._last_size):
            # WAV rotated/recreated (e.g. session split) -> reset elapsed timer.
            self.segment_started_at = time.monotonic()
            self._last_size = 0
        self._last_inode = inode

        if size <= 44:
            self._decay()
            return (self.level_slow, self.level_mid, self.level_fast)

        # Read the last ~100ms of 16kHz 16-bit mono PCM (3200 bytes).
        window_bytes = 3200
        start = max(44, size - window_bytes)
        if (start - 44) % 2 != 0:
            start += 1
        length = ((size - start) // 2) * 2
        if length <= 0:
            self._decay()
            return (self.level_slow, self.level_mid, self.level_fast)

        grew = size > self._last_size
        self._last_size = size

        try:
            with open(self.wav_path, "rb") as f:
                f.seek(start)
                raw = f.read(length)
        except OSError:
            self._decay()
            return (self.level_slow, self.level_mid, self.level_fast)

        samples = array.array("h")
        samples.frombytes(raw[: (len(raw) // 2) * 2])
        n = len(samples)
        if n < 4:
            self._decay()
            return (self.level_slow, self.level_mid, self.level_fast)

        # Overall RMS + high-frequency first-difference energy (captures vocal transients).
        sum_sq = 0.0
        diff_sq = 0.0
        prev = samples[0]
        for s in samples:
            sum_sq += s * s
            d = s - prev
            diff_sq += d * d
            prev = s

        rms = math.sqrt(sum_sq / n)
        hf_rms = math.sqrt(diff_sq / n)

        noise_floor = 140.0
        if rms <= noise_floor:
            body_target = 0.0
            bright_target = 0.0
        else:
            body_target = min(1.0, ((rms - noise_floor) / 3400.0) ** 0.56)
            bright_target = min(1.0, (max(0.0, hf_rms - 90.0) / 2600.0) ** 0.58)

        if not grew:
            body_target *= 0.84
            bright_target *= 0.80

        self.level_slow += (body_target - self.level_slow) * (0.24 if body_target > self.level_slow else 0.09)
        self.level_mid += (body_target - self.level_mid) * (0.42 if body_target > self.level_mid else 0.16)
        fast_target = 0.55 * body_target + 0.45 * bright_target
        self.level_fast += (fast_target - self.level_fast) * (0.58 if fast_target > self.level_fast else 0.22)

        return (self.level_slow, self.level_mid, self.level_fast)

    def _decay(self):
        self.level_slow *= 0.90
        self.level_mid *= 0.85
        self.level_fast *= 0.80


def hyprland_monitors():
    """Return parsed JSON list from `hyprctl monitors -j`, or []."""
    try:
        out = subprocess.check_output(
            ["hyprctl", "monitors", "-j"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=1.0,
        )
        return json.loads(out)
    except Exception:
        return []


def focused_hyprland_monitor():
    """Return the connector name (e.g. 'DP-1') of Hyprland's focused monitor, or None."""
    monitors = hyprland_monitors()
    for m in monitors:
        if m.get("focused"):
            return m.get("name")
    if monitors:
        return monitors[0].get("name")
    return None


def monitor_reserved_insets(connector_name):
    """Return (left, top, right, bottom) reserved pixels for a Hyprland monitor."""
    for m in hyprland_monitors():
        if connector_name and m.get("name") == connector_name:
            res = m.get("reserved") or [0, 0, 0, 0]
            if len(res) == 4:
                return tuple(int(v) for v in res)
    # Fallback to focused monitor if name not matched
    for m in hyprland_monitors():
        if m.get("focused"):
            res = m.get("reserved") or [0, 0, 0, 0]
            if len(res) == 4:
                return tuple(int(v) for v in res)
    return (0, 0, 0, 0)


def find_gdk_monitor(connector_name):
    """Map a Wayland output connector name (e.g. 'DP-1') to a Gdk.Monitor."""
    if not connector_name:
        return None
    display = Gdk.Display.get_default()
    if display is None:
        return None

    if GTK_MAJOR == 4:
        monitors = display.get_monitors()
        for i in range(monitors.get_n_items()):
            mon = monitors.get_item(i)
            if mon is not None and mon.get_connector() == connector_name:
                return mon
    else:
        for hm in hyprland_monitors():
            if hm.get("name") == connector_name:
                hx, hy = hm.get("x"), hm.get("y")
                for i in range(display.get_n_monitors()):
                    mon = display.get_monitor(i)
                    g = mon.get_geometry()
                    if g.x == hx and g.y == hy:
                        return mon
    return None


def draw_rounded_rect(cr, x, y, w, h, r):
    r = min(r, w / 2.0, h / 2.0)
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    cr.close_path()


class RecordingIndicator:
    def __init__(self, wav_path, pid_file, position="top", monitor_mode="focused"):
        self.meter = LiveAudioMeter(wav_path)
        self.pid_file = Path(pid_file) if pid_file else None
        self.position = position if position in ("top", "bottom", "center") else "top"
        self.monitor_mode = monitor_mode or "focused"

        self.start_time = time.monotonic()
        self.missing_since = None
        self.current_monitor_name = None

        self.level_slow = 0.0
        self.level_mid = 0.0
        self.level_fast = 0.0
        self._phase = 0.0
        self._last_tick = self.start_time

        self._hypr_sock = None
        self._hypr_buf = b""
        self._hypr_watch_id = None
        self._main_loop = None

        self._timer_font = None
        if Pango is not None:
            self._timer_font = Pango.FontDescription.from_string("FiraCode Nerd Font Medium 9.5")

        self._setup_css()
        self.win = Gtk.Window()
        self._setup_layer_shell()
        self._setup_drawing_area()
        self._apply_initial_monitor()
        self._apply_edge_margin(self.current_monitor_name)
        self._setup_hyprland_monitor_watch()

    def _setup_css(self):
        provider = Gtk.CssProvider()
        css = b"""
        window, window.background {
            background-color: transparent;
            background-image: none;
            box-shadow: none;
            border: none;
        }
        """
        if GTK_MAJOR == 4:
            provider.load_from_data(css.decode("utf-8"))
            Gtk.StyleContext.add_provider_for_display(
                Gdk.Display.get_default(),
                provider,
                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
            )
        else:
            provider.load_from_data(css)
            screen = Gdk.Screen.get_default()
            if screen is not None:
                Gtk.StyleContext.add_provider_for_screen(
                    screen,
                    provider,
                    Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
                )

    def _setup_layer_shell(self):
        LayerShell.init_for_window(self.win)
        LayerShell.set_namespace(self.win, "kotodama-indicator")
        LayerShell.set_layer(self.win, LayerShell.Layer.OVERLAY)
        LayerShell.set_keyboard_mode(self.win, LayerShell.KeyboardMode.NONE)
        LayerShell.set_exclusive_zone(self.win, -1)

        if self.position == "top":
            LayerShell.set_anchor(self.win, LayerShell.Edge.TOP, True)
        elif self.position == "bottom":
            LayerShell.set_anchor(self.win, LayerShell.Edge.BOTTOM, True)
        # "center": leave all edges unanchored -> wlr-layer-shell centers the surface.

        self.win.set_decorated(False)
        self.win.set_resizable(False)

        if GTK_MAJOR == 3:
            self.win.set_app_paintable(True)
            screen = self.win.get_screen()
            visual = screen.get_rgba_visual() if screen else None
            if visual is not None:
                self.win.set_visual(visual)

        self.win.connect("map", self._apply_click_through)
        if GTK_MAJOR == 4:
            self.win.connect("realize", self._apply_click_through)

    def _apply_edge_margin(self, connector_name):
        """Position the visible pill cleanly clear of any top/bottom desktop bar."""
        if self.position == "center":
            return
        _left, top_res, _right, bottom_res = monitor_reserved_insets(connector_name)
        if self.position == "top":
            # Keep the visible pill edge BAR_CLEARANCE px below the top bar's reserved zone.
            desired_pill_top = (top_res + BAR_CLEARANCE) if top_res > 0 else EDGE_FALLBACK_MARGIN
            margin = max(0, desired_pill_top - PAD_Y)
            LayerShell.set_margin(self.win, LayerShell.Edge.TOP, margin)
        elif self.position == "bottom":
            desired_pill_bottom = (bottom_res + BAR_CLEARANCE) if bottom_res > 0 else EDGE_FALLBACK_MARGIN
            margin = max(0, desired_pill_bottom - PAD_Y)
            LayerShell.set_margin(self.win, LayerShell.Edge.BOTTOM, margin)

    def _apply_click_through(self, *_args):
        empty = cairo.Region()
        if GTK_MAJOR == 4:
            surf = self.win.get_surface()
            if surf is not None:
                surf.set_input_region(empty)
        else:
            self.win.input_shape_combine_region(empty)

    def _setup_drawing_area(self):
        self.area = Gtk.DrawingArea()
        if GTK_MAJOR == 4:
            self.area.set_content_width(WIN_W)
            self.area.set_content_height(WIN_H)
            self.area.set_draw_func(self._on_draw_gtk4)
            self.win.set_child(self.area)
        else:
            self.area.set_size_request(WIN_W, WIN_H)
            self.area.connect("draw", self._on_draw_gtk3)
            self.win.add(self.area)

    def _set_target_monitor(self, connector_name):
        if not connector_name or connector_name == self.current_monitor_name:
            return
        mon = find_gdk_monitor(connector_name)
        if mon is None:
            return
        self.current_monitor_name = connector_name
        LayerShell.set_monitor(self.win, mon)
        self._apply_edge_margin(connector_name)
        GLib.idle_add(self._reapply_click_through_idle)

    def _reapply_click_through_idle(self):
        self._apply_click_through()
        return False

    def _apply_initial_monitor(self):
        if self.monitor_mode in ("focused", "start"):
            name = focused_hyprland_monitor()
            if name:
                self._set_target_monitor(name)
        else:
            mon = find_gdk_monitor(self.monitor_mode)
            if mon is not None:
                self.current_monitor_name = self.monitor_mode
                LayerShell.set_monitor(self.win, mon)
            else:
                name = focused_hyprland_monitor()
                if name:
                    self._set_target_monitor(name)

    def _setup_hyprland_monitor_watch(self):
        """Follow Hyprland active-monitor changes so the indicator always stays
        on whichever single display the user is currently looking at."""
        if self.monitor_mode != "focused":
            return
        sig = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
        xrd = os.environ.get("XDG_RUNTIME_DIR")
        if not sig or not xrd:
            return
        sock_path = os.path.join(xrd, "hypr", sig, ".socket2.sock")
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.connect(sock_path)
            sock.setblocking(False)
            self._hypr_sock = sock
            self._hypr_watch_id = GLib.io_add_watch(
                sock.fileno(),
                GLib.IOCondition.IN | GLib.IOCondition.HUP | GLib.IOCondition.ERR,
                self._on_hypr_event,
            )
        except OSError:
            self._hypr_sock = None

    def _on_hypr_event(self, _fd, condition):
        if condition & (GLib.IOCondition.HUP | GLib.IOCondition.ERR):
            self._close_hypr_sock()
            return False
        try:
            chunk = self._hypr_sock.recv(4096)
        except BlockingIOError:
            return True
        except OSError:
            self._close_hypr_sock()
            return False
        if not chunk:
            self._close_hypr_sock()
            return False

        self._hypr_buf += chunk
        while b"\n" in self._hypr_buf:
            line, self._hypr_buf = self._hypr_buf.split(b"\n", 1)
            text = line.decode("utf-8", errors="ignore")
            if text.startswith("focusedmon>>") or text.startswith("focusedmonv2>>"):
                payload = text.split(">>", 1)[1]
                mon_name = payload.split(",", 1)[0].strip()
                if mon_name:
                    self._set_target_monitor(mon_name)
        return True

    def _close_hypr_sock(self):
        if self._hypr_watch_id is not None:
            GLib.source_remove(self._hypr_watch_id)
            self._hypr_watch_id = None
        if self._hypr_sock is not None:
            try:
                self._hypr_sock.close()
            except OSError:
                pass
            self._hypr_sock = None

    def _recording_alive(self):
        if self.pid_file is None:
            return True
        try:
            pid = int(self.pid_file.read_text().strip())
        except (OSError, ValueError):
            return False
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    def _on_tick(self):
        now = time.monotonic()
        dt = min(0.05, max(0.001, now - self._last_tick))
        self._last_tick = now

        # Watchdog: self-terminate cleanly if the recording process disappears.
        if self.pid_file is not None:
            if self._recording_alive():
                self.missing_since = None
            else:
                if self.missing_since is None:
                    self.missing_since = now
                elif now - self.missing_since >= WATCHDOG_GRACE_SEC:
                    self.quit()
                    return False

        self.level_slow, self.level_mid, self.level_fast = self.meter.sample()
        # Gently accelerate wave flow when speaking for lively motion.
        self._phase += dt * (2.6 + 3.4 * self.level_mid)

        self.area.queue_draw()
        return True

    def _on_draw_gtk4(self, _area, cr, width, height):
        self._render(cr, width, height)

    def _on_draw_gtk3(self, _area, cr):
        self._render(cr, WIN_W, WIN_H)
        return False

    def _draw_wave_ribbon(self, cr, x0, x1, cy, max_amp, freq, speed, phase_offset, fill_stops, stroke_rgba, stroke_width, energy):
        """Draw a single smooth, edge-tapered symmetric aurora wave ribbon."""
        w = x1 - x0
        phase = self._phase * speed + phase_offset

        top_pts = []
        bot_pts = []
        for idx in range(WAVE_SAMPLES + 1):
            u = idx / WAVE_SAMPLES
            x = x0 + u * w
            # Smooth Hann-style window so both ends taper cleanly to zero.
            env = math.sin(math.pi * u) ** 1.75

            # Blend two harmonics so the ribbon undulates organically rather than as a rigid sine.
            s1 = math.sin(u * math.tau * freq - phase)
            s2 = 0.45 * math.sin(u * math.tau * (freq * 1.65) + phase * 0.72 + phase_offset)
            wave = (s1 + s2) / 1.45

            # Baseline silk ripple in silence + full bloom when speaking.
            amp = (2.6 + (max_amp - 2.6) * energy) * env
            y_off = wave * amp
            thickness = (1.6 + 3.8 * energy) * env

            top_pts.append((x, cy + y_off - thickness * 0.5))
            bot_pts.append((x, cy - y_off * 0.55 + thickness * 0.5))

        # Filled translucent ribbon body.
        cr.new_path()
        cr.move_to(*top_pts[0])
        for pt in top_pts[1:]:
            cr.line_to(*pt)
        for pt in reversed(bot_pts):
            cr.line_to(*pt)
        cr.close_path()

        grad = cairo.LinearGradient(x0, cy - max_amp, x1, cy + max_amp)
        for stop, r, g, b, a in fill_stops:
            grad.add_color_stop_rgba(stop, r, g, b, a)
        cr.set_source(grad)
        cr.fill()

        # Luminous crest stroke along the primary wave path, softly feathered at both ends
        # so the ribbons dissolve into mist instead of stacking into bright end tips.
        cr.new_path()
        cr.move_to(*top_pts[0])
        for pt in top_pts[1:]:
            cr.line_to(*pt)
        cr.set_line_width(stroke_width)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        sr, sg, sb, sa = stroke_rgba
        stroke_grad = cairo.LinearGradient(x0, cy, x1, cy)
        stroke_grad.add_color_stop_rgba(0.0, sr, sg, sb, 0.0)
        stroke_grad.add_color_stop_rgba(0.16, sr, sg, sb, sa)
        stroke_grad.add_color_stop_rgba(0.84, sr, sg, sb, sa)
        stroke_grad.add_color_stop_rgba(1.0, sr, sg, sb, 0.0)
        cr.set_source(stroke_grad)
        cr.stroke()

    def _render(self, cr, width, height):
        # Clear entire surface to full transparency.
        cr.save()
        cr.set_operator(cairo.OPERATOR_CLEAR)
        cr.paint()
        cr.restore()

        px = (width - PILL_W) / 2.0
        py = (height - PILL_H) / 2.0
        radius = PILL_H / 2.0
        cy = py + PILL_H / 2.0
        t = time.monotonic() - self.start_time
        voice = self.level_mid

        # 1. Soft multi-step Gaussian-like drop shadow + subtle ambient aurora halo.
        for step_i in range(6, 0, -1):
            frac = step_i / 6.0
            expand = 9.0 * frac
            dy = 3.5 * frac
            alpha = 0.042 * ((1.0 - frac * 0.72) ** 1.6)
            draw_rounded_rect(
                cr,
                px - expand,
                py - expand + dy,
                PILL_W + expand * 2,
                PILL_H + expand * 2,
                radius + expand,
            )
            cr.set_source_rgba(0.0, 0.0, 0.0, alpha)
            cr.fill()

        # Silky aurora aura around the capsule that intensifies gently with voice.
        aura_strength = 0.032 + 0.042 * voice
        for step_i in range(6, 0, -1):
            frac = step_i / 6.0
            expand = 7.5 * frac
            mult = (1.0 - frac * 0.78) ** 1.5
            draw_rounded_rect(
                cr,
                px - expand,
                py - expand,
                PILL_W + expand * 2,
                PILL_H + expand * 2,
                radius + expand,
            )
            aura = cairo.LinearGradient(px, py, px + PILL_W, py)
            aura.add_color_stop_rgba(0.0, 1.0, 0.25, 0.42, aura_strength * mult)
            aura.add_color_stop_rgba(0.45, 0.64, 0.34, 1.0, aura_strength * mult)
            aura.add_color_stop_rgba(1.0, 0.20, 0.76, 1.0, aura_strength * mult)
            cr.set_source(aura)
            cr.fill()

        # 2. Obsidian glass capsule body.
        draw_rounded_rect(cr, px, py, PILL_W, PILL_H, radius)
        body_grad = cairo.LinearGradient(px, py, px, py + PILL_H)
        body_grad.add_color_stop_rgba(0.0, 0.085, 0.095, 0.135, 0.95)
        body_grad.add_color_stop_rgba(0.55, 0.052, 0.058, 0.086, 0.96)
        body_grad.add_color_stop_rgba(1.0, 0.038, 0.042, 0.064, 0.96)
        cr.set_source(body_grad)
        cr.fill()

        # Clipped interior effects: glass top sheen, ambient inner glow, and aurora waves.
        cr.save()
        draw_rounded_rect(cr, px, py, PILL_W, PILL_H, radius)
        cr.clip()

        # Subtle top glass specular highlight.
        sheen = cairo.LinearGradient(px, py, px, py + PILL_H * 0.45)
        sheen.add_color_stop_rgba(0.0, 1.0, 1.0, 1.0, 0.10)
        sheen.add_color_stop_rgba(1.0, 1.0, 1.0, 1.0, 0.0)
        cr.rectangle(px, py, PILL_W, PILL_H * 0.45)
        cr.set_source(sheen)
        cr.fill()

        # Soft internal aurora wash behind the wave center.
        wave_cx = px + 106.0
        inner_glow = cairo.RadialGradient(wave_cx, cy, 2.0, wave_cx, cy, 56.0)
        inner_glow.add_color_stop_rgba(0.0, 0.56, 0.32, 0.98, 0.13 + 0.16 * voice)
        inner_glow.add_color_stop_rgba(0.55, 0.20, 0.70, 0.98, 0.05 + 0.07 * voice)
        inner_glow.add_color_stop_rgba(1.0, 0.0, 0.0, 0.0, 0.0)
        cr.set_source(inner_glow)
        cr.paint()

        # 3. Layered Siri-style luminous aurora wave ribbons (center section).
        wave_x0 = px + 44.0
        wave_x1 = px + PILL_W - 56.0

        # Subtle horizontal baseline thread connecting the wave ends.
        base_grad = cairo.LinearGradient(wave_x0, cy, wave_x1, cy)
        base_grad.add_color_stop_rgba(0.0, 1.0, 1.0, 1.0, 0.0)
        base_grad.add_color_stop_rgba(0.5, 0.75, 0.85, 1.0, 0.16 + 0.12 * voice)
        base_grad.add_color_stop_rgba(1.0, 1.0, 1.0, 1.0, 0.0)
        cr.set_line_width(1.0)
        cr.move_to(wave_x0, cy)
        cr.line_to(wave_x1, cy)
        cr.set_source(base_grad)
        cr.stroke()

        # Additive-like luminous blend for overlapping ribbons.
        cr.save()
        cr.set_operator(cairo.OPERATOR_ADD)

        # Back ribbon: electric cyan (broad, smooth body).
        self._draw_wave_ribbon(
            cr,
            wave_x0,
            wave_x1,
            cy,
            max_amp=13.5,
            freq=1.35,
            speed=0.92,
            phase_offset=0.0,
            fill_stops=[
                (0.0, 0.18, 0.76, 1.0, 0.26 + 0.18 * self.level_slow),
                (1.0, 0.24, 0.56, 1.0, 0.16 + 0.14 * self.level_slow),
            ],
            stroke_rgba=(0.35, 0.85, 1.0, 0.72 + 0.24 * self.level_slow),
            stroke_width=1.4,
            energy=self.level_slow,
        )

        # Mid ribbon: luminous violet-indigo.
        self._draw_wave_ribbon(
            cr,
            wave_x0,
            wave_x1,
            cy,
            max_amp=15.0,
            freq=1.85,
            speed=1.18,
            phase_offset=2.1,
            fill_stops=[
                (0.0, 0.66, 0.34, 1.0, 0.26 + 0.20 * self.level_mid),
                (1.0, 0.88, 0.34, 0.76, 0.18 + 0.16 * self.level_mid),
            ],
            stroke_rgba=(0.76, 0.52, 1.0, 0.78 + 0.20 * self.level_mid),
            stroke_width=1.55,
            energy=self.level_mid,
        )

        # Front ribbon: warm coral-rose + crisp luminous crest.
        self._draw_wave_ribbon(
            cr,
            wave_x0,
            wave_x1,
            cy,
            max_amp=14.0,
            freq=2.35,
            speed=1.48,
            phase_offset=4.2,
            fill_stops=[
                (0.0, 1.0, 0.36, 0.52, 0.22 + 0.20 * self.level_fast),
                (1.0, 1.0, 0.58, 0.44, 0.14 + 0.16 * self.level_fast),
            ],
            stroke_rgba=(1.0, 0.62, 0.72, 0.80 + 0.20 * self.level_fast),
            stroke_width=1.45,
            energy=self.level_fast,
        )
        cr.restore()

        cr.restore()  # end pill clip

        # 4. Animated luminous aurora hairline border around the capsule.
        shift = 0.5 + 0.5 * math.sin(t * 1.1)
        rim = cairo.LinearGradient(
            px + PILL_W * (0.15 * shift),
            py,
            px + PILL_W * (1.0 - 0.15 * shift),
            py + PILL_H,
        )
        rim_alpha = 0.34 + 0.26 * voice
        rim.add_color_stop_rgba(0.0, 1.0, 0.38, 0.54, rim_alpha)
        rim.add_color_stop_rgba(0.48, 0.68, 0.45, 1.0, rim_alpha * 1.05)
        rim.add_color_stop_rgba(1.0, 0.28, 0.82, 1.0, rim_alpha)
        draw_rounded_rect(cr, px + 0.5, py + 0.5, PILL_W - 1.0, PILL_H - 1.0, radius - 0.5)
        cr.set_line_width(1.15)
        cr.set_source(rim)
        cr.stroke()

        # 5. Left live-recording beacon (expanding ripple ring + glowing coral core).
        dot_x = px + 23.0
        dot_y = cy

        ripple_progress = (t * 0.72) % 1.0
        ripple_r = 4.6 + 8.5 * ripple_progress
        ripple_alpha = (1.0 - ripple_progress) ** 1.6 * (0.55 + 0.25 * voice)
        cr.set_line_width(1.3)
        cr.set_source_rgba(1.0, 0.26, 0.40, ripple_alpha)
        cr.arc(dot_x, dot_y, ripple_r, 0, math.tau)
        cr.stroke()

        pulse = 0.5 + 0.5 * math.sin(t * 4.2)
        glow_r = 8.5 + 1.8 * pulse + 2.2 * voice
        glow = cairo.RadialGradient(dot_x, dot_y, 1.5, dot_x, dot_y, glow_r)
        glow.add_color_stop_rgba(0.0, 1.0, 0.24, 0.38, 0.56 + 0.22 * pulse)
        glow.add_color_stop_rgba(1.0, 1.0, 0.24, 0.38, 0.0)
        cr.set_source(glow)
        cr.arc(dot_x, dot_y, glow_r, 0, math.tau)
        cr.fill()

        cr.set_source_rgba(1.0, 0.27, 0.39, 1.0)
        cr.arc(dot_x, dot_y, 4.3, 0, math.tau)
        cr.fill()

        # Tiny specular glint inside the beacon dot.
        cr.set_source_rgba(1.0, 0.82, 0.86, 0.75)
        cr.arc(dot_x - 1.2, dot_y - 1.2, 1.2, 0, math.tau)
        cr.fill()

        # 6. Right elapsed recording timer (tabular monospace, clean & calm).
        elapsed = max(0, int(time.monotonic() - self.meter.segment_started_at))
        timer_text = f"{elapsed // 60}:{elapsed % 60:02d}"

        # Delicate divider between wave and timer.
        div_x = px + PILL_W - 49.0
        cr.set_line_width(1.0)
        cr.set_source_rgba(1.0, 1.0, 1.0, 0.12)
        cr.move_to(div_x, cy - 7.5)
        cr.line_to(div_x, cy + 7.5)
        cr.stroke()

        if PangoCairo is not None and self._timer_font is not None:
            layout = PangoCairo.create_layout(cr)
            layout.set_font_description(self._timer_font)
            layout.set_text(timer_text, -1)
            ink, logical = layout.get_pixel_extents()
            tx = px + PILL_W - 15.0 - logical.width
            ty = cy - logical.height / 2.0
            cr.set_source_rgba(0.94, 0.96, 1.0, 0.86)
            cr.move_to(tx, ty)
            PangoCairo.show_layout(cr, layout)
        else:
            cr.select_font_face("monospace", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
            cr.set_font_size(11.5)
            ext = cr.text_extents(timer_text)
            tx = px + PILL_W - 15.0 - ext.width
            ty = cy + ext.height / 2.0
            cr.set_source_rgba(0.94, 0.96, 1.0, 0.86)
            cr.move_to(tx, ty)
            cr.show_text(timer_text)

    def run(self):
        self._main_loop = GLib.MainLoop()

        add_signal = (
            _GLibUnix.signal_add
            if _GLibUnix is not None and hasattr(_GLibUnix, "signal_add")
            else GLib.unix_signal_add
        )
        for sig in (signal.SIGTERM, signal.SIGINT):
            add_signal(GLib.PRIORITY_HIGH, sig, self._on_signal)

        GLib.timeout_add(TICK_MS, self._on_tick)

        if GTK_MAJOR == 4:
            self.win.present()
        else:
            self.win.show_all()

        self._main_loop.run()

    def _on_signal(self):
        self.quit()
        return False

    def quit(self):
        self._close_hypr_sock()
        try:
            self.win.close()
        except Exception:
            pass
        if self._main_loop is not None and self._main_loop.is_running():
            self._main_loop.quit()


def main():
    parser = argparse.ArgumentParser(description="kotodama live recording HUD")
    parser.add_argument("--wav", help="Path to the live WAV file written by pw-record")
    parser.add_argument("--pid-file", help="Path to .state/recording.pid for watchdog cleanup")
    parser.add_argument(
        "--position",
        default=os.environ.get("KOTODAMA_INDICATOR_POSITION", "top"),
        choices=["top", "bottom", "center"],
        help="Vertical placement of the centered pill (default: top, below any top bar)",
    )
    parser.add_argument(
        "--monitor",
        default=os.environ.get("KOTODAMA_INDICATOR_MONITOR", "focused"),
        help="Monitor mode: 'focused' (follows active monitor), 'start' (pins to starting monitor), or a connector name like 'DP-1'",
    )
    args = parser.parse_args()

    if GTK_MAJOR == 4:
        Gtk.init()
    else:
        Gtk.init(sys.argv)

    indicator = RecordingIndicator(
        wav_path=args.wav,
        pid_file=args.pid_file,
        position=args.position,
        monitor_mode=args.monitor,
    )
    indicator.run()


if __name__ == "__main__":
    main()
