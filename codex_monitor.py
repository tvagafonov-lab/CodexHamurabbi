#!/usr/bin/env python3
"""
CodexHamurabbi — Codex Desktop usage overlay for Windows.
Reads rate limits from ~/.codex/sessions JSONL — no auth, no API calls.
Double-click header to toggle compact mode. Right-click for settings.
"""

import tkinter as tk
import ctypes
from ctypes import wintypes
import json, os, subprocess, sys, time, threading
from pathlib import Path
from datetime import datetime, timedelta, timezone
import i18n
import fetch_codex

# ── Leave the launcher's Job Object (incident 2026-11-27) ─────────────────────
# Windows keeps every process an app starts inside that app's Job Object, and
# the app can kill the whole job when it exits. Claude Desktop runs each agent
# session in its own job: on 2026-11-27 a monitor relaunched from an agent
# shell (start_monitor.bat) died the second Claude Desktop restarted. So the
# first start re-execs itself with CREATE_BREAKAWAY_FROM_JOB and exits; the
# copy (marked by DETACHED_ARG) lives outside the launcher's job, like a
# Startup-shortcut launch. Only under pythonw.exe — a python.exe debug run
# keeps its console. If the job forbids breakaway, Popen raises and this
# process runs on as-is.
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
DETACHED_ARG = "--detached"


def _relaunch_outside_job() -> None:
    if DETACHED_ARG in sys.argv[1:]:
        return
    if Path(sys.executable).name.lower() != "pythonw.exe":
        return
    script = os.path.abspath(__file__)
    try:
        subprocess.Popen([sys.executable, script, DETACHED_ARG],
                         cwd=os.path.dirname(script),
                         creationflags=CREATE_BREAKAWAY_FROM_JOB)
    except OSError:
        return
    os._exit(0)


_relaunch_outside_job()

# Distinct AppUserModelID so Win11 shell treats this pythonw.exe instance
# as its own application (separate from any sibling overlay like JCC).
try:
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
        "CodexHamurabbi.Overlay.1")
except Exception:
    pass

# Tray-mode deps. Pystray+Pillow are optional — if they're missing the
# overlay still works in full / compact / dock. PIL is also used for
# antialiased dock rings via supersampling + LANCZOS downscale.
try:
    import pystray
    import pystray._win32 as _pystray_win32
    from pystray._win32 import win32 as _pystray_w32
    from PIL import Image, ImageDraw, ImageTk
    TRAY_AVAILABLE = True

    # Pystray uses `hID = id(self)` by default, which collides between two
    # sibling pythonw.exe overlays so Windows 11 deduplicates the second
    # icon into oblivion. NIF_GUID pins the icon by a stable GUID instead.
    def _pystray_message_patched(self, code, flags, **kwargs):
        guid = getattr(self, "_guid", None)
        if guid is not None:
            flags |= _pystray_w32.NIF_GUID
            kwargs["guidItem"] = guid
        _pystray_w32.Shell_NotifyIcon(code, _pystray_w32.NOTIFYICONDATAW(
            cbSize=ctypes.sizeof(_pystray_w32.NOTIFYICONDATAW),
            hWnd=self._hwnd,
            hID=getattr(self, "_uid", None) or id(self),
            uFlags=flags,
            **kwargs))
    _pystray_win32.Icon._message = _pystray_message_patched

    def _make_guid(d1, d2, d3, d4):
        G = _pystray_w32.NOTIFYICONDATAW.GUID
        return G(Data1=d1, Data2=d2, Data3=d3,
                 Data4=(ctypes.c_ubyte * 8)(*d4))

    class _CrispTrayIcon(pystray.Icon):
        """pystray.Icon whose HICON is exactly the image's size. Stock
        pystray saves the image as .ico with Pillow's default frame sizes
        (16/24/32/…, no 20) and loads it at this DPI-unaware process's
        default icon size (32), so the shell squeezes 32 → 20 px and the
        ring blurs. Here the .ico holds one frame of the image's own size
        and is loaded at that size, so the shell shows it 1:1. Any failure
        falls back to the stock loader."""
        def _assert_icon_handle(self):
            if self._icon_handle:
                return
            try:
                import tempfile
                px = self.icon.size[0]
                fd, path = tempfile.mkstemp(".ico")
                try:
                    with os.fdopen(fd, "wb") as f:
                        self.icon.save(f, format="ICO", sizes=[(px, px)])
                    self._icon_handle = _pystray_w32.LoadImage(
                        None, path, _pystray_w32.IMAGE_ICON, px, px,
                        _pystray_w32.LR_LOADFROMFILE)
                finally:
                    try: os.unlink(path)
                    except OSError: pass
                if self._icon_handle:
                    return
            except Exception:
                self._icon_handle = None
            super()._assert_icon_handle()
except Exception:
    TRAY_AVAILABLE = False

# Win32 indices for GetSystemMetrics / SystemParametersInfo.
SM_XVIRTUALSCREEN  = 76
SM_YVIRTUALSCREEN  = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79
SPI_GETWORKAREA    = 0x0030

# ── Paths ─────────────────────────────────────────────────────────────────────
CODEX_HOME    = Path(os.environ.get("USERPROFILE", Path.home())) / ".codex"
CACHE_FILE    = CODEX_HOME / "hamurabbi_cache.json"
SETTINGS_FILE = CODEX_HOME / "hamurabbi_settings.json"

DEFAULT_SETTINGS = {
    "opacity":        0.92,
    "compact":        False,
    "dock":           False,
    "tray":           False,   # fourth mode: hidden window, system-tray icon
    "dock_x":         -1,      # saved X in dock mode (-1 = default near Start)
    "lang":           "en",
    "show_remaining": True,    # True = remaining %, False = used %
    "pos_x":          -1,
    "pos_y":          -1,
}

# ── Colors — Codex violet on deep space ───────────────────────────────────────
C = {
    "bg":     "#0a0818",
    "bg2":    "#141025",
    "hdr":    "#1c1630",
    "accent": "#a78bfa",   # Codex violet
    "text":   "#e9e2ff",   # pale lavender
    "muted":  "#6a5a8a",
    "green":  "#7ecf6e",
    "yellow": "#e8a020",
    "red":    "#e06050",
    "bar":    "#2a2040",
}

W_FULL    = 265
W_COMPACT = 165

RING_SIZE           = 36   # ring canvas size (px) in dock mode
RING_PAD            = 3    # padding around each ring canvas
# +2 nudges the strip to 44 px total, matching the Win11 taskbar height so the
# dock sits flush above it without a hairline gap.
DOCK_H              = RING_SIZE + RING_PAD * 2 + 2
DOCK_DEFAULT_X      = 80   # default dock X near the Win11 Start button
TASKBAR_FALLBACK_H  = 48   # assumed taskbar height if SPI_GETWORKAREA fails
FALLBACK_FETCH_MS   = 180_000   # re-fetch every 3 min even when nothing changed

# Tray icon — drawn directly at the real tray size (SM_CXSMICON in physical
# pixels: 16 at 100 %, 20 at 125 %, 24 at 150 %, see _tray_icon_px) and
# handed to Windows at exactly that size (see _CrispTrayIcon), so nothing
# rescales it. Ring widths are fractions of that size, rounded to whole
# pixels, and every contour is a band exactly 1 px wide of its own, so all
# edges sit on pixel boundaries. Two rings at 20 px, from the edge in:
# contour 1, outer ring 3, contour 1, inner ring 2, contour 1, center disc.
TRAY_RING_STROKE    = 0.22  # ring thickness when the icon has one ring
TRAY_OUTER_STROKE   = 0.15  # two rings: outer (main window); the inner one is 1 px thinner
TRAY_TRACK          = (90, 90, 120, 90)    # unfilled part of a ring
TRAY_OUTLINE        = (30, 20, 60, 160)    # violet contour: outer edge, seam, inner edge
# Stable identity (do NOT change). Windows 11 binds (GUID→exe) at first
# NIM_ADD and refuses fresh GUID registrations from the same exe later.
TRAY_UID  = 0xC0DE_C0DE
TRAY_GUID = (0xC0DEC0DE, 0xCADE, 0xEAF0,
             (0x77, 0x77, 0xC0, 0xDE, 0xC0, 0xDE, 0xC0, 0xDE))


# ── Multi-monitor helpers ─────────────────────────────────────────────────────
def _virtual_screen_rect() -> "tuple[int, int, int, int] | None":
    """Bounding box of all currently connected monitors, in screen coords."""
    try:
        u = ctypes.windll.user32
        x = u.GetSystemMetrics(SM_XVIRTUALSCREEN)
        y = u.GetSystemMetrics(SM_YVIRTUALSCREEN)
        w = u.GetSystemMetrics(SM_CXVIRTUALSCREEN)
        h = u.GetSystemMetrics(SM_CYVIRTUALSCREEN)
        return (x, y, x + w, y + h)
    except Exception:
        return None


def _rect_on_screen(x: int, y: int, w: int, h: int, min_overlap: int = 40) -> bool:
    """True if the window rect overlaps the visible virtual desktop enough to be
    reachable — used to detect positions stranded on a now-disconnected monitor."""
    vs = _virtual_screen_rect()
    if vs is None:
        return True  # can't probe → assume OK
    vl, vt, vr, vb = vs
    return (min(x + w, vr) - max(x, vl) >= min_overlap
            and min(y + h, vb) - max(y, vt) >= min_overlap)


# Icons for the named rate-limit windows; per-model limits get _MODEL_ICON.
_KIND_ICONS   = {"row_5h": "⏱", "row_week": "📅"}
_MODEL_ICON   = "✦"
_CREDITS_ICON = "💳"


def _display_rows(cache: dict, lang: str) -> list:
    """Unified, ordered list of rows to render: one per rate-limit window in
    the cache (primary/secondary, then any per-model additional limits) plus
    a credits row. Single source of truth so _refresh_ui, the tray tooltip
    and the hover card all render from this instead of re-parsing the cache.

    Each row: {icon, label, pct, reset, window_s, credits, kind}. `reset` is a
    Unix timestamp or None; `window_s` is the limit window length (for the
    reset roll-forward); `credits` is the credits dict or None."""
    out = []
    for lim in (cache.get("limits") or []):
        lk = lim.get("label_key")
        if lk:                              # named window (5h / week)
            label, icon = i18n.get(lang, lk), _KIND_ICONS.get(lk, "◆")
        else:                               # per-model limit — label is the model name
            label, icon = (lim.get("label") or "?"), _MODEL_ICON
        out.append({"icon": icon, "label": label, "pct": lim.get("pct") or 0,
                    "reset": lim.get("reset"), "window_s": lim.get("window_s") or 0,
                    "credits": None, "kind": lim.get("kind")})
    cr = cache.get("credits")
    if cr:
        out.append({"icon": _CREDITS_ICON, "label": i18n.get(lang, "row_credits"),
                    "pct": 0, "reset": None, "window_s": 0,
                    "credits": cr, "kind": "credits"})
    return out


def _credits_text(cr: dict) -> str:
    """Reset-column text for the credits row."""
    if cr.get("unlimited"):
        return "∞"
    if cr.get("has_credits"):
        return f"{cr.get('balance', 0):.0f}"
    return "—"


# ── Settings ──────────────────────────────────────────────────────────────────
class Settings:
    def __init__(self):
        self._d = DEFAULT_SETTINGS.copy()
        try:
            if SETTINGS_FILE.exists():
                self._d.update(json.loads(SETTINGS_FILE.read_text("utf-8")))
        except Exception:
            pass

    def save(self):
        try:
            SETTINGS_FILE.write_text(json.dumps(self._d, indent=2), "utf-8")
        except Exception:
            pass

    def __getitem__(self, k):    return self._d.get(k)
    def __setitem__(self, k, v): self._d[k] = v; self.save()


# ── Helpers ───────────────────────────────────────────────────────────────────
_cache_data: dict = {}
_cache_mtime: float = 0.0


def read_cache() -> dict:
    """Return the parsed cache file, re-reading only when its mtime changes."""
    global _cache_data, _cache_mtime
    try:
        mt = os.path.getmtime(CACHE_FILE)
    except OSError:
        return _cache_data
    if mt != _cache_mtime:
        try:
            _cache_data  = json.loads(CACHE_FILE.read_text("utf-8"))
            _cache_mtime = mt
        except (OSError, ValueError):
            pass
    return _cache_data


def _reset_dt(unix_ts: int | None) -> "datetime | None":
    """Parse a Unix timestamp into an aware UTC datetime, or None if invalid."""
    if unix_ts is None:
        return None
    try:
        return datetime.fromtimestamp(int(unix_ts), tz=timezone.utc)
    except (ValueError, TypeError, OSError, OverflowError):
        return None


def reset_passed(unix_ts: int | None, now: "datetime | None" = None) -> bool:
    """True if the given Unix timestamp is in the past."""
    dt = _reset_dt(unix_ts)
    if dt is None:
        return False
    return dt < (now or datetime.now(tz=timezone.utc))


def fmt_reset(unix_ts: int | None, lang: str, window_seconds: int = 0,
              now: "datetime | None" = None) -> str:
    """Format a Unix int timestamp into a human-readable countdown.

    When the cached timestamp is in the past and `window_seconds` is known,
    roll it forward by whole windows so we show the *next* reset instead of a
    stale "reset" label (Codex only refreshes resets_at on new token_count).
    """
    tr = i18n.STRINGS.get(lang, i18n.STRINGS["en"])
    dt = _reset_dt(unix_ts)
    if dt is None:
        return "—"
    if now is None:
        now = datetime.now(tz=timezone.utc)
    diff = dt - now
    if diff.total_seconds() < 0:
        if window_seconds <= 0:
            return tr["reset_done"]
        cycles = int(-diff.total_seconds() // window_seconds) + 1
        dt     = dt + timedelta(seconds=window_seconds * cycles)
        diff   = dt - now
    mins = int(diff.total_seconds() // 60)
    h, m = divmod(mins, 60)
    if diff.total_seconds() < 86400:
        return f"{h}h {m:02}m" if h else f"{m}m"
    local = dt.astimezone()
    return f"{tr['days'][local.weekday()]} {local.strftime('%H:%M')}"


def bar_color(pct: float) -> str:
    if pct >= 90: return C["red"]
    if pct >= 60: return C["yellow"]
    return C["green"]


def pct_color(pct: float) -> str:
    if pct >= 90: return C["red"]
    if pct >= 60: return C["yellow"]
    return C["text"]


def ring_color(pct: float) -> tuple:
    """Saturated RGBA for tray/dock rings — reads at 16 px in the tray."""
    if pct >= 90: return (255,  68,  68, 255)
    if pct >= 60: return (255, 176,  32, 255)
    return              ( 34, 220,  85, 255)


def _pil_color(hex_str: str) -> tuple:
    """Convert '#rrggbb' to an opaque RGBA tuple for Pillow."""
    h = hex_str.lstrip("#")
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), 255)


def _tray_icon_px() -> int:
    """Real tray-icon (small icon) size in physical pixels, e.g. 20 at 125 %
    scaling. This process is DPI-unaware, so a plain GetSystemMetrics gets
    the virtualised 96-DPI answer (16); ask under a per-monitor-aware thread
    context instead and restore the old one. Falls back to 16."""
    try:
        u = ctypes.windll.user32
        u.SetThreadDpiAwarenessContext.restype  = ctypes.c_void_p
        u.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        old = u.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))  # PER_MONITOR_AWARE_V2
        try:
            px = u.GetSystemMetrics(49)                             # SM_CXSMICON
        finally:
            if old:
                u.SetThreadDpiAwarenessContext(ctypes.c_void_p(old))
        return px if 12 <= px <= 64 else 16
    except Exception:
        return 16


def _tray_stroke(frac: float, px: int) -> int:
    """Ring width for an icon of `px` pixels: `frac` of it, whole pixels, ≥1."""
    return max(1, round(frac * px))


def _tray_pcts(kind_pcts: list) -> "tuple | None":
    """(outer, inner) tray-ring values from the (kind, pct) pairs of the
    limit rows. Outer = the primary window (the 5-hour one when the plan has
    it; on this account as of 2026-11 the only window is the weekly one).
    Inner = the tightest of the remaining limits (the secondary window or a
    per-model limit), or None when there is nothing else (one ring).
    Credits are not a limit and are skipped. None when there are no limit
    rows (keep the previous rings)."""
    limits = [(k, p) for k, p in kind_pcts if k != "credits"]
    if not limits:
        return None
    kinds = [k for k, _ in limits]
    if "primary" in kinds:
        main = kinds.index("primary")
    else:
        main = max(range(len(limits)), key=lambda i: limits[i][1])
    rest = [p for i, (_, p) in enumerate(limits) if i != main]
    return limits[main][1], (max(rest) if rest else None)


def _render_rings(size, rings, supersample=8, center_rgba=None,
                  outline_rgba=None, outline_px=1):
    """Render concentric progress rings of `size`×`size` pixels, edge to edge.
    `rings` = [(pct, color_rgba, track_rgba, stroke), ...] from the outside
    in, stroke in output pixels; rings touch with no gap. With `outline_rgba`
    a contour runs along the outer edge, along every seam between two rings
    and along the inner edge. Each contour is its own band of `outline_px`
    whole pixels (it does not paint over a ring), so at tray size (16–24 px)
    it stays a crisp line instead of a smeared fraction of a pixel.
    Optional center disc. Drawn at `supersample`× and box-averaged down, so
    each output pixel is the exact coverage of its area — antialiased
    curves, no resampling blur on top."""
    S = size * supersample
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d   = ImageDraw.Draw(img)
    ow  = outline_px * supersample if outline_rgba is not None else 0
    m   = 0                                # inset of the next band's outer edge

    def contour():
        nonlocal m
        if ow and m < S // 2:
            d.ellipse((m, m, S - m - 1, S - m - 1), outline=outline_rgba, width=ow)
            m += ow

    contour()                              # outer edge
    for i, (pct, color_rgba, track_rgba, stroke) in enumerate(rings):
        if i:
            contour()                      # seam between two rings
        sw   = round(stroke * supersample)
        bbox = (m, m, S - m - 1, S - m - 1)
        d.ellipse(bbox, outline=track_rgba, width=sw)
        if pct > 0:
            span = max(1.0, min(359.9, 3.6 * pct))
            d.arc(bbox, start=-90, end=-90 + span, fill=color_rgba, width=sw)
        m += sw
    contour()                              # inner edge
    if center_rgba is not None and m < S // 2:
        d.ellipse((m, m, S - m - 1, S - m - 1), fill=center_rgba)
    return img.resize((size, size), Image.BOX)


# ── Main window ───────────────────────────────────────────────────────────────
class CodexHamurabbi:
    def __init__(self):
        self.cfg              = Settings()
        self.root             = tk.Tk()
        self._body            = None
        self._rows_widgets    = []
        self._refresh_id      = None
        # Tray state. Entering tray is deferred until the first _bg_fetch
        # lands (or a 5 s safety timer) so the icon doesn't bake in 0 %.
        self._tray_icon       = None
        self._hover_card      = None
        self._hover_hide_id   = None
        self._tray_outer      = 0.0   # tray outer ring: primary window (see _tray_pcts)
        self._tray_inner      = None  # tray inner ring: next tightest limit, None = no inner ring
        self._tray_wanted     = bool(self.cfg["tray"]) and TRAY_AVAILABLE
        self._build_window()
        self._build_content()
        self._fit_height()
        self._refresh_ui()
        # Startup breadcrumb: without it the fetch log can't tell a restart
        # (Startup shortcut, manual relaunch) from a merely late poll.
        fetch_codex._log(
            f"init: monitor PID {os.getpid()} started"
            f"{' (detached)' if DETACHED_ARG in sys.argv[1:] else ''}")
        self._schedule_bg_fetch()
        if self._tray_wanted:
            self.root.after(5_000, self._enter_tray_if_pending)

    def _t(self, key: str, **kwargs) -> str:
        return i18n.get(self.cfg["lang"], key, **kwargs)

    # ── Window (built once) ───────────────────────────────────────────────────
    def _build_window(self):
        r = self.root
        r.title("CodexHamurabbi")
        r.overrideredirect(True)
        r.attributes("-topmost", True)
        r.attributes("-alpha", self.cfg["opacity"])
        r.configure(bg=C["bg"])

        W = W_COMPACT if self.cfg["compact"] else W_FULL
        sw, sh = r.winfo_screenwidth(), r.winfo_screenheight()
        x = self.cfg["pos_x"] if self.cfg["pos_x"] >= 0 else sw - W - 20
        y = self.cfg["pos_y"] if self.cfg["pos_y"] >= 0 else sh - 200 - 60
        if not _rect_on_screen(x, y, W, 200):
            x, y = sw - W - 20, sh - 200 - 60  # stranded on a gone monitor
        r.geometry(f"{W}x200+{x}+{y}")

        r.bind("<Button-1>",        self._drag_start)
        r.bind("<B1-Motion>",       self._drag_move)
        r.bind("<ButtonRelease-1>", self._drag_end)
        r.bind("<Button-3>",        self._ctx_menu)
        r.bind("<Double-Button-1>", self._on_double_click)

        # Header — hidden in dock mode; packed/unpacked by _build_content
        self._hdr = tk.Frame(r, bg=C["hdr"], height=24)
        self._hdr.pack_propagate(False)

        self._title_var = tk.StringVar(value="◆ CodexHamurabbi")
        hdr_lbl = tk.Label(self._hdr, textvariable=self._title_var,
                           bg=C["hdr"], fg=C["accent"],
                           font=("Segoe UI", 8, "bold"), cursor="hand2")
        hdr_lbl.pack(side="left", padx=7)
        hdr_lbl.bind("<Double-Button-1>", lambda _: self._toggle_compact())

        x_lbl = tk.Label(self._hdr, text="✕", bg=C["hdr"], fg=C["muted"],
                         font=("Segoe UI", 10), cursor="hand2")
        x_lbl.pack(side="right", padx=5)
        x_lbl.bind("<Button-1>", lambda _: r.destroy())
        x_lbl.bind("<Enter>",    lambda _: x_lbl.config(fg=C["red"]))
        x_lbl.bind("<Leave>",    lambda _: x_lbl.config(fg=C["muted"]))

        self._upd_var = tk.StringVar(value="")
        tk.Label(self._hdr, textvariable=self._upd_var,
                 bg=C["hdr"], fg=C["muted"],
                 font=("Segoe UI", 7)).pack(side="right", padx=3)

    # ── Content (rebuilt on mode / language change) ───────────────────────────
    def _build_content(self):
        self._hdr.pack_forget()
        if self._body:
            self._body.destroy()

        if self.cfg["dock"]:
            self._build_dock()
            return

        self._hdr.pack(fill="x")
        compact = self.cfg["compact"]
        lang    = self.cfg["lang"]
        W       = W_COMPACT if compact else W_FULL

        self._title_var.set("◆ Codex" if compact else "◆ CodexHamurabbi")

        self._body = tk.Frame(self.root, bg=C["bg"],
                              padx=6 if compact else 10)
        self._body.pack(fill="x", pady=(4, 5))

        # One blank row widget per current display row; labels/icons live in
        # StringVars filled by _refresh_ui, so only a change in the NUMBER of
        # rows forces a rebuild (handled in _refresh_ui). `or 1` keeps at
        # least one row so a momentarily empty cache doesn't collapse it.
        n = len(_display_rows(read_cache(), lang)) or 1
        self._rows_widgets = []
        for _ in range(n):
            w = self._make_compact_row(self._body) if compact else self._make_full_row(self._body)
            self._rows_widgets.append(w)

        x, y = self.root.winfo_x(), self.root.winfo_y()
        self.root.geometry(f"{W}x1+{x}+{y}")

    def _make_full_row(self, parent) -> dict:
        f = tk.Frame(parent, bg=C["bg"])
        f.pack(fill="x", pady=1)

        name_var = tk.StringVar(value="")
        tk.Label(f, textvariable=name_var, bg=C["bg"], fg=C["muted"],
                 font=("Segoe UI", 7), width=12, anchor="w").pack(side="left")

        canvas = tk.Canvas(f, height=5, bg=C["bar"],
                           highlightthickness=0, bd=0, width=62)
        canvas.pack(side="left", padx=(2, 3))

        pct_var = tk.StringVar(value="—")
        pct_lbl = tk.Label(f, textvariable=pct_var, bg=C["bg"], fg=C["text"],
                           font=("Segoe UI", 7), width=4, anchor="e")
        pct_lbl.pack(side="left")

        rst_var = tk.StringVar(value="")
        tk.Label(f, textvariable=rst_var, bg=C["bg"], fg=C["muted"],
                 font=("Segoe UI", 7)).pack(side="left", padx=(3, 0))

        return {"mode": "full", "canvas": canvas, "name_var": name_var,
                "pct_var": pct_var, "pct_lbl": pct_lbl, "rst_var": rst_var}

    def _make_compact_row(self, parent) -> dict:
        f = tk.Frame(parent, bg=C["bg"])
        f.pack(fill="x", pady=1)

        icon_var = tk.StringVar(value="")
        tk.Label(f, textvariable=icon_var, bg=C["bg"], fg=C["muted"],
                 font=("Segoe UI", 8), width=2).pack(side="left")

        pct_var = tk.StringVar(value="—")
        pct_lbl = tk.Label(f, textvariable=pct_var, bg=C["bg"], fg=C["text"],
                           font=("Segoe UI", 8, "bold"), width=5, anchor="e")
        pct_lbl.pack(side="left")

        rst_var = tk.StringVar(value="")
        tk.Label(f, textvariable=rst_var, bg=C["bg"], fg=C["muted"],
                 font=("Segoe UI", 7)).pack(side="left", padx=(5, 0))

        return {"mode": "compact", "icon_var": icon_var, "pct_var": pct_var,
                "pct_lbl": pct_lbl, "rst_var": rst_var}

    def _draw_bar(self, canvas: tk.Canvas, pct: float, color: str):
        canvas.update_idletasks()
        w = canvas.winfo_width() or 62
        canvas.delete("all")
        canvas.create_rectangle(0, 0, w, 5, fill=C["bar"], outline="")
        fw = int(w * min(pct, 100) / 100)
        if fw > 0:
            canvas.create_rectangle(0, 0, fw, 5, fill=color, outline="")

    def _fit_height(self):
        if self.cfg["dock"]:
            return  # geometry fixed by _build_dock
        self.root.update_idletasks()
        h = self.root.winfo_reqheight()
        x, y = self.root.winfo_x(), self.root.winfo_y()
        W = W_COMPACT if self.cfg["compact"] else W_FULL
        self.root.geometry(f"{W}x{h}+{x}+{y}")

    # ── Data refresh ──────────────────────────────────────────────────────────
    def _refresh_ui(self):
        cache = read_cache()
        lang  = self.cfg["lang"]
        now   = datetime.now(tz=timezone.utc)   # single snapshot for the whole tick

        rows = _display_rows(cache, lang)

        # Rebuild widgets only when we have rows AND their count changed (a
        # per-model limit appeared/disappeared). Guarding on `rows` prevents an
        # empty cache (0 rows) from looping rebuild ↔ _refresh_ui forever
        # against _build_content's minimum of one widget.
        if rows and len(rows) != len(self._rows_widgets):
            self._rebuild_ui()
            return

        kind_pcts = []
        for i, row in enumerate(rows):
            pct = float(row["pct"] or 0)
            if row["reset"] and reset_passed(row["reset"], now):
                pct = 0.0  # stale cache after window rollover
            kind_pcts.append((row["kind"], pct))
            color = bar_color(pct)
            w     = self._rows_widgets[i]

            if row["credits"] is not None:
                rst_txt = _credits_text(row["credits"])
            else:
                rst_txt = fmt_reset(row["reset"], lang, row["window_s"], now)

            if w["mode"] == "dock":
                self.root.after(30 * i, lambda c=w["canvas"], p=pct, col=color:
                                self._draw_ring(c, p, col))
            else:
                display_pct = max(0.0, 100.0 - pct) if self.cfg["show_remaining"] else pct
                w["pct_var"].set(f"{display_pct:.0f}%")
                w["pct_lbl"].config(fg=pct_color(pct))  # color always by used %
                w["rst_var"].set(rst_txt)
                if w["mode"] == "full":
                    w["name_var"].set(f"{row['icon']} {row['label']}")
                    self.root.after(30 * i, lambda c=w["canvas"], p=pct, col=color:
                                    self._draw_bar(c, p, col))
                else:  # compact
                    w["icon_var"].set(row["icon"])

        rings = _tray_pcts(kind_pcts)
        if rings is not None:
            self._tray_outer, self._tray_inner = rings

        if cache.get("fetched_at"):
            try:
                dt = datetime.fromisoformat(cache["fetched_at"])
                self._upd_var.set(f"⟳ {dt.astimezone().strftime('%H:%M')}")
            except (ValueError, TypeError):
                pass

        self._reclaim_if_offscreen()

        if self.cfg["tray"] and self._tray_icon is not None:
            self._update_tray(cache, now)

        if self._refresh_id is not None:
            self.root.after_cancel(self._refresh_id)
        self._refresh_id = self.root.after(10_000, self._refresh_ui)

    def _reclaim_if_offscreen(self):
        """If a monitor was disconnected and our window is stranded, snap it back."""
        try:
            x, y = self.root.winfo_x(), self.root.winfo_y()
            w, h = self.root.winfo_width(), self.root.winfo_height()
        except Exception:
            return
        # Before Tk finishes laying out, winfo_width/height can return 1 from
        # the intermediate `{W}x1+{x}+{y}` set in _build_content. Reposition
        # decisions made then would put the window at nonsense coordinates.
        if w < 50 or h < 40:
            return
        if _rect_on_screen(x, y, w, h):
            return
        if self.cfg["dock"]:
            dw = self._dock_width()
            nx, ny = self._dock_snap_pos(dw, DOCK_H)
            self.root.geometry(f"{dw}x{DOCK_H}+{nx}+{ny}")
        else:
            sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
            W = W_COMPACT if self.cfg["compact"] else W_FULL
            # Center on the primary monitor — a deterministic visible spot
            # that survives DPI changes and monitor reshuffling.
            self.root.geometry(f"+{(sw - W) // 2}+{(sh - h) // 2}")

    # ── Mode & language ───────────────────────────────────────────────────────
    def _rebuild_ui(self):
        self._build_content()
        self.root.after(50, self._fit_height)
        self._refresh_ui()

    def _toggle_compact(self):
        self.cfg["compact"] = not self.cfg["compact"]
        self._rebuild_ui()

    def _set_lang(self, lang: str):
        self.cfg["lang"] = lang
        self._rebuild_ui()

    def _on_double_click(self, e):
        if self.cfg["dock"]:
            self._toggle_dock()
        # non-dock: header label handles its own double-click → toggle compact

    def _toggle_dock(self):
        self.cfg["dock"] = not self.cfg["dock"]
        self._rebuild_ui()

    # ── Dock mode helpers ─────────────────────────────────────────────────────
    def _dock_width(self) -> int:
        return len(self._rows_widgets) * (RING_SIZE + RING_PAD * 2) + 4

    def _dock_snap_pos(self, w: int, h: int) -> tuple:
        """Y: just above primary-monitor taskbar. X: saved dock_x, or a small
        default near the Start button. Falls back to the primary monitor if
        the saved X is stranded on a disconnected monitor."""
        try:
            wa = wintypes.RECT()
            ctypes.windll.user32.SystemParametersInfoW(
                SPI_GETWORKAREA, 0, ctypes.byref(wa), 0)
            y = wa.bottom - h
        except Exception:
            y = self.root.winfo_screenheight() - h - TASKBAR_FALLBACK_H
        x = self.cfg["dock_x"] if self.cfg["dock_x"] >= 0 else DOCK_DEFAULT_X
        if not _rect_on_screen(x, y, w, h):
            x = DOCK_DEFAULT_X
        return x, y

    def _build_dock(self):
        """Build the dock strip: one ring canvas per row, no header."""
        self._body = tk.Frame(self.root, bg=C["bg"])
        self._body.pack(fill="both", expand=True)
        n = len(_display_rows(read_cache(), self.cfg["lang"])) or 1
        self._rows_widgets = []
        for _ in range(n):
            c = tk.Canvas(self._body, width=RING_SIZE, height=RING_SIZE,
                          bg=C["bg"], highlightthickness=0, bd=0)
            c.pack(side="left", padx=RING_PAD, pady=RING_PAD)
            self._rows_widgets.append({"mode": "dock", "canvas": c})
        dw = self._dock_width()
        dx, dy = self._dock_snap_pos(dw, DOCK_H)
        self.root.geometry(f"{dw}x{DOCK_H}+{dx}+{dy}")

    def _draw_ring(self, canvas: tk.Canvas, pct: float, color: str):
        """Draw a donut-ring progress indicator on canvas."""
        canvas.delete("all")
        s, p = RING_SIZE, 3
        display_pct = max(0.0, 100.0 - pct) if self.cfg["show_remaining"] else pct
        # Background ring (full circle)
        canvas.create_arc(p, p, s - p, s - p,
                          start=90, extent=-359.9,
                          style="arc", width=4, outline=C["bar"])
        # Progress arc
        if display_pct > 0:
            canvas.create_arc(p, p, s - p, s - p,
                              start=90,
                              extent=-min(max(1.0, 3.6 * display_pct), 359.9),
                              style="arc", width=4, outline=color)
        # Center percentage text
        canvas.create_text(s // 2, s // 2,
                           text=f"{display_pct:.0f}",
                           fill=color if pct >= 1 else C["muted"],
                           font=("Segoe UI", 7, "bold"))

    # ── Background fetch ──────────────────────────────────────────────────────
    def _bg_fetch(self):
        def run():
            err = None
            result = None
            try:
                result = fetch_codex.fetch_and_save()
            except Exception as e:
                err = type(e).__name__
            if isinstance(result, dict) and result.get("error"):
                self.root.after(0, lambda e=result["error"]:
                                self._upd_var.set(f"⚠ {e}"))
            elif err:
                self.root.after(0, lambda: self._upd_var.set(f"⚠ {err}"))
            else:
                self.root.after(0, self._refresh_ui)
                # Enter tray only once the cache is populated, so the tray
                # icon's first render already has real percentages.
                self.root.after(0, self._enter_tray_if_pending)
        threading.Thread(target=run, daemon=True).start()
        self._upd_var.set("↻ …")

    # ── Tray mode ─────────────────────────────────────────────────────────────
    def _enter_tray_if_pending(self):
        """Honor a pending startup request to enter tray (called once after
        the first fetch succeeds, or by a 5 s fallback timer)."""
        if self._tray_wanted and self._tray_icon is None:
            self._tray_wanted = False
            self._enter_tray()

    def _toggle_tray(self):
        if not TRAY_AVAILABLE:
            return
        if self.cfg["tray"]:
            self._exit_tray()
        else:
            self._enter_tray()

    def _enter_tray(self):
        """Hide overlay, spawn a system-tray icon. Abort cleanly on any
        rendering / pystray failure so the window isn't left withdrawn
        with no tray control to bring it back."""
        try:
            icon_img = self._build_tray_image(self._tray_outer, self._tray_inner)
            tooltip  = self._build_tray_tooltip()
        except Exception:
            return
        self.cfg["tray"] = True
        self.root.withdraw()

        def on_show(icon, item):    self.root.after(0, self._show_hover_card)
        def on_restore(icon, item): self.root.after(0, self._exit_tray)
        def on_quit(icon, item):
            # "Quit" from tray = don't come back — clear the persisted flag.
            self.cfg["tray"] = False
            try: icon.stop()
            except Exception: pass
            self.root.after(0, self._quit_from_tray)

        menu = pystray.Menu(
            pystray.MenuItem(self._t("menu_tray"), on_show, default=True, visible=False),
            pystray.MenuItem(self._t("menu_exit_tray"), on_restore),
            pystray.MenuItem(self._t("menu_close"), on_quit),
        )
        self._tray_icon = _CrispTrayIcon("CodexHamurabbi", icon_img,
                                         title=tooltip, menu=menu)
        # Must set _uid/_guid BEFORE run_detached — the setup thread's first
        # Shell_NotifyIcon(NIM_ADD) reads these via the monkeypatch.
        self._tray_icon._uid  = TRAY_UID
        self._tray_icon._guid = _make_guid(*TRAY_GUID)
        self._last_tray_pcts  = (self._tray_outer, self._tray_inner)
        self._tray_icon.run_detached()

    def _exit_tray(self):
        """Stop tray icon, close hover-card, restore the overlay."""
        self.cfg["tray"] = False
        if self._tray_icon is not None:
            try: self._tray_icon.stop()
            except Exception: pass
            self._tray_icon = None
        self._hide_hover_card()
        self.root.deiconify()

    def _quit_from_tray(self):
        self._hide_hover_card()
        try: self.root.destroy()
        except Exception: pass

    def _update_tray(self, cache: dict, now: "datetime"):
        """Refresh tray bitmap + tooltip on each _refresh_ui tick.
        Skip the bitmap redraw when neither percentage moved."""
        if self._tray_icon is None:
            return
        pcts = (self._tray_outer, self._tray_inner)
        if pcts == getattr(self, "_last_tray_pcts", None):
            self._tray_icon.title = self._build_tray_tooltip(cache, now)
            return
        try:
            self._tray_icon.icon  = self._build_tray_image(*pcts)
            self._tray_icon.title = self._build_tray_tooltip(cache, now)
            self._last_tray_pcts  = pcts
        except Exception:
            pass

    def _build_tray_image(self, pct_outer: float, pct_inner: "float | None"):
        """Bold outer ring = primary window (5h if the plan has one, else the
        weekly one); inner ring 1 px thinner right against it, no gap = the
        next tightest limit, omitted when there is none — see _tray_pcts.
        1 px violet contours on the outer edge, the seam and the inner edge.
        Bright brand-tinted near-white center disc.
        Drawn at the real tray size, see _tray_icon_px / _CrispTrayIcon."""
        px = _tray_icon_px()
        if pct_inner is None:
            rings = [(pct_outer, ring_color(pct_outer), TRAY_TRACK,
                      _tray_stroke(TRAY_RING_STROKE, px))]
        else:
            outer = _tray_stroke(TRAY_OUTER_STROKE, px)
            rings = [(pct_outer, ring_color(pct_outer), TRAY_TRACK, outer),
                     (pct_inner, ring_color(pct_inner), TRAY_TRACK, max(1, outer - 1))]
        return _render_rings(px, rings,
                             center_rgba=(235, 220, 255, 255),  # near-white, Codex tint
                             outline_rgba=TRAY_OUTLINE, outline_px=1)

    def _build_tray_tooltip(self, cache: "dict | None" = None,
                            now: "datetime | None" = None) -> str:
        """Native Windows tray tooltip — all rows summarized."""
        if cache is None: cache = read_cache()
        if now   is None: now   = datetime.now(tz=timezone.utc)
        lang  = self.cfg["lang"]
        lines = ["CodexHamurabbi"]
        for row in _display_rows(cache, lang):
            if row["credits"] is not None:
                lines.append(f"{row['icon']} {row['label']}: "
                             f"{_credits_text(row['credits'])}".rstrip())
            else:
                pct = float(row["pct"] or 0)
                if row["reset"] and reset_passed(row["reset"], now):
                    pct = 0.0
                rst = fmt_reset(row["reset"], lang, row["window_s"], now)
                lines.append(f"{row['icon']} {row['label']}: {pct:.0f}%   {rst}")
        return "\n".join(lines)[:127]   # Win32 tooltip hard cap

    def _show_hover_card(self):
        """Compact Toplevel popup on tray left-click — closes on FocusOut
        or after an 8 s fallback timeout."""
        self._hide_hover_card()
        card = tk.Toplevel(self.root)
        card.overrideredirect(True)
        card.attributes("-topmost", True)
        card.attributes("-alpha", self.cfg["opacity"])
        card.configure(bg=C["bg"])

        hdr = tk.Frame(card, bg=C["hdr"])
        hdr.pack(fill="x")
        tk.Label(hdr, text="◆ CodexHamurabbi", bg=C["hdr"], fg=C["accent"],
                 font=("Segoe UI", 8, "bold")).pack(side="left", padx=7, pady=3)
        close = tk.Label(hdr, text="✕", bg=C["hdr"], fg=C["muted"],
                         font=("Segoe UI", 9), cursor="hand2")
        close.pack(side="right", padx=5)
        close.bind("<Button-1>", lambda _: self._hide_hover_card())

        body = tk.Frame(card, bg=C["bg"], padx=10, pady=6)
        body.pack(fill="x")
        cache = read_cache()
        lang  = self.cfg["lang"]
        now   = datetime.now(tz=timezone.utc)
        for drow in _display_rows(cache, lang):
            r = tk.Frame(body, bg=C["bg"])
            r.pack(fill="x", pady=1)
            tk.Label(r, text=f"{drow['icon']} {drow['label']}",
                     bg=C["bg"], fg=C["muted"], font=("Segoe UI", 8),
                     width=12, anchor="w").pack(side="left")
            if drow["credits"] is not None:
                tk.Label(r, text=_credits_text(drow["credits"]),
                         bg=C["bg"], fg=C["text"], font=("Segoe UI", 8)).pack(side="left")
            else:
                pct = float(drow["pct"] or 0)
                if drow["reset"] and reset_passed(drow["reset"], now):
                    pct = 0.0
                tk.Label(r, text=f"{pct:.0f}%", bg=C["bg"], fg=pct_color(pct),
                         font=("Segoe UI", 8, "bold"), width=5, anchor="e").pack(side="left")
                tk.Label(r, text=fmt_reset(drow["reset"], lang, drow["window_s"], now),
                         bg=C["bg"], fg=C["muted"], font=("Segoe UI", 8)
                         ).pack(side="left", padx=(6, 0))

        card.update_idletasks()
        w, h = card.winfo_reqwidth(), card.winfo_reqheight()
        cx, cy = self.root.winfo_pointerx(), self.root.winfo_pointery()
        x, y = cx - w // 2, cy - h - 12
        vs = _virtual_screen_rect() or (0, 0, 1920, 1080)
        vl, vt, vr, vb = vs
        x = max(vl + 4, min(x, vr - w - 4))
        y = max(vt + 4, min(y, vb - h - 4))
        card.geometry(f"{w}x{h}+{x}+{y}")
        card.bind("<FocusOut>",   lambda _: self._hide_hover_card())
        card.bind("<Button-1>",   lambda _: self._hide_hover_card())
        card.focus_force()
        self._hover_card    = card
        self._hover_hide_id = self.root.after(8_000, self._hide_hover_card)

    def _hide_hover_card(self):
        if self._hover_hide_id is not None:
            try: self.root.after_cancel(self._hover_hide_id)
            except Exception: pass
            self._hover_hide_id = None
        if self._hover_card is not None:
            try: self._hover_card.destroy()
            except Exception: pass
            self._hover_card = None

    def _schedule_bg_fetch(self):
        """First fetch on startup, then a periodic refresh every
        FALLBACK_FETCH_MS. The HTTP backend gives authoritative current
        values, so we don't need a file-mtime watcher anymore."""
        self._bg_fetch()
        self.root.after(FALLBACK_FETCH_MS, self._periodic_fetch)

    def _periodic_fetch(self):
        self._bg_fetch()
        self.root.after(FALLBACK_FETCH_MS, self._periodic_fetch)

    # ── Drag ──────────────────────────────────────────────────────────────────
    def _drag_start(self, e): self._ox, self._oy = e.x, e.y
    def _drag_move(self, e):
        x = self.root.winfo_x() + e.x - self._ox
        y = self.root.winfo_y() + e.y - self._oy
        self.root.geometry(f"+{x}+{y}")
    def _drag_end(self, e):
        if self.cfg["dock"]:
            self.cfg["dock_x"] = self.root.winfo_x()
        else:
            self.cfg["pos_x"] = self.root.winfo_x()
            self.cfg["pos_y"] = self.root.winfo_y()

    # ── Context menu ──────────────────────────────────────────────────────────
    def _ctx_menu(self, e):
        lang = self.cfg["lang"]
        m = tk.Menu(self.root, tearoff=0, bg=C["bg2"], fg=C["text"],
                    activebackground=C["accent"], font=("Segoe UI", 9), bd=0)

        if self.cfg["dock"]:
            m.add_command(label=self._t("menu_exit_dock"), command=self._toggle_dock)
        else:
            mode_key = "menu_full" if self.cfg["compact"] else "menu_compact"
            m.add_command(label=self._t(mode_key), command=self._toggle_compact)
            m.add_command(label=self._t("menu_dock"), command=self._toggle_dock)
            if TRAY_AVAILABLE:
                m.add_command(label=self._t("menu_tray"), command=self._toggle_tray)

        pct_key = "menu_show_used" if self.cfg["show_remaining"] else "menu_show_remaining"
        m.add_command(label=self._t(pct_key), command=self._toggle_show_remaining)
        m.add_separator()

        opacity_items = [(a, f"{int(a * 100)}%") for a in (1.0, 0.92, 0.80, 0.60)]
        m.add_cascade(label=self._t("menu_opacity"),
                      menu=self._submenu(m, opacity_items, self.cfg["opacity"],
                                         self._set_opacity,
                                         eq=lambda a, b: abs(a - b) < 0.01))

        lang_items = list(i18n.LANGUAGES.items())
        m.add_cascade(label=self._t("menu_language"),
                      menu=self._submenu(m, lang_items, lang, self._set_lang))

        m.add_separator()
        m.add_command(label=self._t("menu_close"), command=self.root.destroy)
        m.post(e.x_root, e.y_root)

    def _submenu(self, parent, items, current, on_select, eq=None):
        """Build a submenu with a ✓-prefix on the item matching `current`."""
        sub = tk.Menu(parent, tearoff=0, bg=C["bg2"], fg=C["text"],
                      activebackground=C["accent"], font=("Segoe UI", 9))
        match = eq or (lambda a, b: a == b)
        for value, label in items:
            mark = "✓  " if match(current, value) else "    "
            sub.add_command(label=f"{mark}{label}",
                            command=lambda v=value: on_select(v))
        return sub

    def _toggle_show_remaining(self):
        self.cfg["show_remaining"] = not self.cfg["show_remaining"]
        self._refresh_ui()

    def _set_opacity(self, v):
        self.cfg["opacity"] = v
        self.root.attributes("-alpha", v)

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    CodexHamurabbi().run()
