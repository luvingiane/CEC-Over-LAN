#!/usr/bin/env python3
"""On-screen keyboard driven by a TV remote (part of CEC-Over-LAN).

The receiver starts this program with the action "osk:toggle". While it is open the receiver
sends it the remote's D-pad over a local socket instead of injecting arrow keys:

    up / down / left / right   move the highlighted key
    ok                         type the highlighted key
    backspace                  delete the last character (the remote's Back button)
    close                      close the keyboard (the remote's Exit button, or the toggle button
                               pressed again)

The window never takes the keyboard focus (it is shown by Xwayland as a dock-type window with
"input = false"), so the text goes to the application that was in front. Characters are typed
with a virtual keyboard of its own (uinput), so the layout of the machine matters: the tables
below cover Italian, British (both with their Mac variant) and US; the layout is read from GNOME, or CEC_OSK_LAYOUT.

The model (OskModel) and the typing tables have no GTK dependency and are unit-tested;
GTK is imported only when the window is built.
"""
import ast
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

TOP_FILE = Path(os.environ.get("CEC_STATE_DIR", Path.home() / "cec-over-lan")) / "osk-top"   # exists = shown at the top
SOCKET_NAME = "\0cec-over-lan-osk-%d" % os.getuid()  # abstract socket: one instance, no file

# ---------------------------------------------------------------- layout model (no GTK)
# A key is (label, kind, value, width). kinds: char, shift, layer, space, backspace, enter,
# left, right, layout (next GNOME input source), move (top / bottom of the screen), close. Widths are relative; the real size follows the screen.


def _chars(text, width=2):
    return [(c, "char", c, width) for c in text]


LOWER = [
    _chars("1234567890") + [("⌫", "backspace", None, 3)],
    _chars("qwertyuiop"),
    _chars("asdfghjkl") + [("⏎", "enter", None, 3)],
    [("⇧", "shift", None, 3)] + _chars("zxcvbnm") + _chars(".,"),
    [("?123", "layer", "symbols", 3), ("🌐", "layout", None, 2), ("◀", "left", None, 2),
     ("space", "space", None, 6), ("▶", "right", None, 2), ("⇅", "move", None, 2), ("✕", "close", None, 3)],
]
UPPER = [
    LOWER[0],
    _chars("QWERTYUIOP"),
    _chars("ASDFGHJKL") + [LOWER[2][-1]],
    [("⇧", "shift", None, 3)] + _chars("ZXCVBNM") + _chars(".,"),
    LOWER[4],
]
SYMBOLS = [
    LOWER[0],
    _chars("!?@#&*()-_"),
    _chars("+=/:;\"'") + [("←", "left", None, 2), ("→", "right", None, 2),
                          ("⏎", "enter", None, 3)],
    [("⇧", "shift", None, 3)] + _chars(".,!?") + _chars("-_@"),
    [("ABC", "layer", "lower", 3), ("🌐", "layout", None, 2), ("◀", "left", None, 2),
     ("space", "space", None, 6), ("▶", "right", None, 2), ("⇅", "move", None, 2), ("✕", "close", None, 3)],
]
LAYERS = {"lower": LOWER, "upper": UPPER, "symbols": SYMBOLS}


def centre(row, col):
    """Horizontal centre of a key as a fraction of its row (to move up/down between rows)."""
    total = sum(k[3] for k in row)
    return (sum(k[3] for k in row[:col]) + row[col][3] / 2) / total


class OskModel:
    """Which key is highlighted and what pressing it does. One-shot shift, like phone keyboards."""

    def __init__(self):
        self.layer = "lower"
        self.row = 1
        self.col = 0

    @property
    def rows(self):
        return LAYERS[self.layer]

    @property
    def key(self):
        return self.rows[self.row][self.col]

    def _clamp(self):
        self.row = max(0, min(self.row, len(self.rows) - 1))
        self.col = max(0, min(self.col, len(self.rows[self.row]) - 1))

    def move(self, direction):
        rows = self.rows
        if direction in ("left", "right"):
            n = len(rows[self.row])
            self.col = (self.col + (1 if direction == "right" else -1)) % n
        elif direction in ("up", "down"):
            x = centre(rows[self.row], self.col)
            self.row = (self.row + (1 if direction == "down" else -1)) % len(rows)
            new = rows[self.row]
            self.col = min(range(len(new)), key=lambda c: abs(centre(new, c) - x))

    def press(self):
        """Press the highlighted key. Returns what to do outside the model, or None."""
        label, kind, value, _ = self.key
        if kind == "shift":
            self.layer = "lower" if self.layer == "upper" else "upper"
            self._clamp()
            return None
        if kind == "layer":
            self.layer = value
            self._clamp()
            return None
        if kind == "char":
            action = {"type": "char", "char": value}
            if self.layer == "upper":
                self.layer = "lower"  # one-shot shift
            return action
        return {"type": kind}  # space, backspace, enter, left, right, layout, move, close


# ---------------------------------------------------------------- typing tables (no GTK)
LETTERS = {c: ("KEY_" + c.upper(), ()) for c in "abcdefghijklmnopqrstuvwxyz"}
LETTERS.update({c.upper(): ("KEY_" + c.upper(), ("KEY_LEFTSHIFT",)) for c in "abcdefghijklmnopqrstuvwxyz"})
DIGITS = {d: ("KEY_" + d, ()) for d in "1234567890"}
SH, ALTGR = ("KEY_LEFTSHIFT",), ("KEY_RIGHTALT",)

TABLES = {
    # US layout
    "us": {**LETTERS, **DIGITS,
           ".": ("KEY_DOT", ()), ",": ("KEY_COMMA", ()), "-": ("KEY_MINUS", ()),
           "_": ("KEY_MINUS", SH), "+": ("KEY_EQUAL", SH), "=": ("KEY_EQUAL", ()),
           "/": ("KEY_SLASH", ()), "?": ("KEY_SLASH", SH), ":": ("KEY_SEMICOLON", SH),
           ";": ("KEY_SEMICOLON", ()), "\"": ("KEY_APOSTROPHE", SH), "'": ("KEY_APOSTROPHE", ()),
           "!": ("KEY_1", SH), "@": ("KEY_2", SH), "#": ("KEY_3", SH), "&": ("KEY_7", SH),
           "*": ("KEY_8", SH), "(": ("KEY_9", SH), ")": ("KEY_0", SH)},
    # Italian layout
    "it": {**LETTERS, **DIGITS,
           ".": ("KEY_DOT", ()), ",": ("KEY_COMMA", ()), "-": ("KEY_SLASH", ()),
           "_": ("KEY_SLASH", SH), "+": ("KEY_RIGHTBRACE", ()), "=": ("KEY_0", SH),
           "/": ("KEY_7", SH), "?": ("KEY_MINUS", SH), ":": ("KEY_DOT", SH),
           ";": ("KEY_COMMA", SH), "\"": ("KEY_2", SH), "'": ("KEY_MINUS", ()),
           "!": ("KEY_1", SH), "@": ("KEY_SEMICOLON", ALTGR), "#": ("KEY_APOSTROPHE", ALTGR),
           "&": ("KEY_6", SH), "*": ("KEY_RIGHTBRACE", SH), "(": ("KEY_8", SH), ")": ("KEY_9", SH)},
}
# British: " and @ swapped with respect to US, # on its own key; the Mac variant keeps them as in US, # is AltGr+3
TABLES["gb"] = {**TABLES["us"], "\"": ("KEY_2", SH), "@": ("KEY_APOSTROPHE", SH), "#": ("KEY_BACKSLASH", ())}
TABLES["gb+mac"] = {**TABLES["us"], "#": ("KEY_3", ALTGR)}
# Italian (Macintosh), an old QZERTY: from xkb macintosh_vndr/it. Digits are shifted, w / z swapped, m next to l
TABLES["it+mac"] = {
    **LETTERS, **{d: ("KEY_" + d, SH) for d in "1234567890"},
    "w": ("KEY_Z", ()), "W": ("KEY_Z", SH), "z": ("KEY_W", ()), "Z": ("KEY_W", SH),
    "m": ("KEY_SEMICOLON", ()), "M": ("KEY_SEMICOLON", SH),
    ",": ("KEY_M", ()), "?": ("KEY_M", SH), ";": ("KEY_COMMA", ()), ".": ("KEY_COMMA", SH),
    ":": ("KEY_DOT", ()), "/": ("KEY_DOT", SH), "!": ("KEY_SLASH", SH), "-": ("KEY_MINUS", ()), "_": ("KEY_MINUS", SH),
    "=": ("KEY_EQUAL", ()), "+": ("KEY_EQUAL", SH), "*": ("KEY_RIGHTBRACE", SH),
    "@": ("KEY_GRAVE", ()), "#": ("KEY_GRAVE", SH), "&": ("KEY_1", ()), "\"": ("KEY_2", ()), "'": ("KEY_3", ()),
    "(": ("KEY_4", ()), ")": ("KEY_7", ())}
SPECIAL = {"space": "KEY_SPACE", "backspace": "KEY_BACKSPACE", "enter": "KEY_ENTER",
           "left": "KEY_LEFT", "right": "KEY_RIGHT"}


def input_sources():
    """GNOME's keyboard layouts as (in the order of the settings, most recently used first): names like "it", "gb+mac".
    The first of the second list is the one in use."""
    found = []
    for schema_key in ("sources", "mru-sources"):
        try:
            out = subprocess.run(["gsettings", "get", "org.gnome.desktop.input-sources", schema_key],
                                 capture_output=True, text=True, timeout=3).stdout
            pairs = ast.literal_eval(re.sub(r"^@a\(ss\)\s*", "", out.strip()) or "[]")
        except (subprocess.TimeoutExpired, OSError, ValueError, SyntaxError):
            pairs = []
        found.append([name for kind, name in pairs if kind == "xkb"])
    sources, mru = found
    # as GNOME Shell does: the used ones first, then the others in the order of the settings
    return sources, [n for n in mru if n in sources] + [n for n in sources if n not in mru]


def next_layout_taps(sources, mru):
    """How many times Space is tapped with Super held to reach the layout after the one in use (0 = only one)."""
    if len(sources) < 2:
        return 0
    return mru.index(sources[(sources.index(mru[0]) + 1) % len(sources)])


def table_name(layout):
    """The typing table for a layout: its own, that of the layout without the variant, or US."""
    return next((n for n in (layout, layout.split("+")[0]) if n in TABLES), "us")


def detect_layout():
    """The layout in use in GNOME ("it", "gb+mac"...), or CEC_OSK_LAYOUT."""
    forced = os.environ.get("CEC_OSK_LAYOUT")
    if forced in TABLES:
        return forced
    return (input_sources()[1] or ["us"])[0]


GAP = 8                    # gap between keys, in pixels
KEY_UNIT_SHARE = 0.66 / 22  # a key of weight 1 is this share of the screen width: the key size
                            # the user found right (the panel is wider, the keys are not)


def key_unit(screen_width):
    """Pixels of one unit of key width (a normal key is 2 units, the space bar 8)."""
    return max(34, int(screen_width * KEY_UNIT_SHARE))


def all_layout_chars():
    return {k[2] for rows in LAYERS.values() for row in rows for k in row if k[1] == "char"}


class Typist:
    """Types characters through a virtual keyboard of its own."""

    def __init__(self, layout):
        self.table = TABLES[table_name(layout)]
        self.ui = None

    def open(self):
        from evdev import UInput, ecodes as e
        names = {n for t in TABLES.values() for ks, mods in t.values() for n in (ks, *mods)} | set(SPECIAL.values())
        names.add("KEY_LEFTMETA")
        self.e = e
        self.ui = UInput({e.EV_KEY: sorted(getattr(e, n) for n in names)},
                         name="TV Remote OSK (CEC-Over-LAN)")

    def _tap(self, key, mods=()):
        e, ui = self.e, self.ui
        for m in mods:
            ui.write(e.EV_KEY, getattr(e, m), 1)
        ui.write(e.EV_KEY, getattr(e, key), 1)
        ui.syn()
        time.sleep(0.01)
        ui.write(e.EV_KEY, getattr(e, key), 0)
        for m in reversed(mods):
            ui.write(e.EV_KEY, getattr(e, m), 0)
        ui.syn()
        time.sleep(0.01)

    def next_layout(self):
        """Super+Space in GNOME's own switcher, as many times as needed. False when there is nothing to switch to."""
        taps = next_layout_taps(*input_sources())
        if not taps:
            return False
        e, ui = self.e, self.ui
        ui.write(e.EV_KEY, e.KEY_LEFTMETA, 1)
        ui.syn()
        for _ in range(taps):
            time.sleep(0.05)
            self._tap("KEY_SPACE")
        time.sleep(0.05)
        ui.write(e.EV_KEY, e.KEY_LEFTMETA, 0)
        ui.syn()
        return True

    def do(self, action):
        if action["type"] == "char" and action["char"] in self.table:
            key, mods = self.table[action["char"]]
            self._tap(key, mods)
        elif action["type"] in SPECIAL:
            self._tap(SPECIAL[action["type"]])


# ---------------------------------------------------------------- the window (GTK)
CSS = b"""
window, window:backdrop { background: rgba(18,20,24,0.97); }
label.title, label.title:backdrop { color: #b4bac5; font-size: 18px; }
button, button:backdrop { font-size: 28px; min-height: 62px; border-radius: 10px; background: #2a2f38;
         color: #f2f4f8; border: 2px solid #3a404b; padding: 0; text-shadow: none; }
button.mod, button.mod:backdrop { background: #343a45; }
button.sel, button.sel:backdrop { background: #3d7bff; color: #ffffff; border-color: #a9c3ff; }
label.glyph, label.glyph:backdrop { color: #101216; background: #f2f4f8; font-weight: bold; font-size: 16px;
         padding: 3px 12px; border: 1px solid #3a404b; }
label.g-round, label.g-round:backdrop { background: #2a2f38; color: #ffffff; border-radius: 999px; padding: 3px 12px; }
label.g-pill, label.g-pill:backdrop { border-radius: 999px; }
button label, button:backdrop label { color: #f2f4f8; opacity: 1; text-shadow: none; }
button.sel label, button.sel:backdrop label { color: #ffffff; font-weight: bold; }
"""
# The window never has the focus, so GTK would draw everything with the dimmed ":backdrop" look;
# the rules above give both states the same colours.


# the remote's buttons as drawn in the web UI and in Steam: (text, css class, what it does)
HINTS = [("OK", "g-round", "types"), ("\u25c0 \u25b2 \u25bc \u25b6", "g-pill", "move"),
         ("\u2190", "g-round", "deletes"), ("EXIT", "g-pill", "closes")]


def hint_bar(Gtk, layout):
    """One line under the top edge: each remote button as a small glyph followed by its job.
    Returns the line and the label with the layout, which changes with it."""
    bar = Gtk.Box(spacing=10)
    bar.set_halign(Gtk.Align.CENTER)
    for glyph, css, job in HINTS:
        g = Gtk.Label(label=glyph)
        g.get_style_context().add_class("glyph")
        g.get_style_context().add_class(css)
        bar.pack_start(g, False, False, 0)
        text = Gtk.Label(label=job)
        text.get_style_context().add_class("title")
        bar.pack_start(text, False, False, 14)
    tail = Gtk.Label(label=f"layout: {layout}")
    tail.get_style_context().add_class("title")
    bar.pack_start(tail, False, False, 0)
    return bar, tail


def strut(height, screen_width, top):
    """_NET_WM_STRUT_PARTIAL: the strip of the screen kept free, so maximized windows shrink instead of being covered."""
    edges = [0, 0, height, 0] if top else [0, 0, 0, height]
    span = [0, screen_width - 1]
    return edges + [0, 0, 0, 0] + (span + [0, 0] if top else [0, 0] + span)


def main():
    import gi
    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    from gi.repository import Gdk, GdkX11, GLib, Gtk  # noqa: F401  (GdkX11 gives get_xid)

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    try:
        sock.bind(SOCKET_NAME)
    except OSError:
        sys.exit("the on-screen keyboard is already open")
    layout = detect_layout()
    typist = Typist(layout)
    typist.open()
    model = OskModel()

    win = Gtk.Window(title="CEC-Over-LAN keyboard")
    win.set_decorated(False)
    win.set_accept_focus(False)
    win.set_focus_on_map(False)
    win.set_keep_above(True)
    win.set_skip_taskbar_hint(True)
    win.set_skip_pager_hint(True)
    win.set_type_hint(Gdk.WindowTypeHint.DOCK)
    provider = Gtk.CssProvider()
    provider.load_from_data(CSS)
    # above the user's own theme (~/.config/gtk-3.0/gtk.css has priority USER = 800), otherwise a
    # custom theme can hide the highlighted key
    Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), provider,
                                             Gtk.STYLE_PROVIDER_PRIORITY_USER + 100)
    display = Gdk.Display.get_default()
    monitor = display.get_primary_monitor() or display.get_monitor(0)
    geo = monitor.get_geometry()
    unit = key_unit(geo.width)        # key size as in the first version

    outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=GAP)
    outer.set_halign(Gtk.Align.CENTER)   # the keys stay centred on a panel as wide as the screen
    outer.set_margin_start(16)
    outer.set_margin_end(16)
    outer.set_margin_top(12)
    outer.set_margin_bottom(0)        # flush with the bottom edge of the screen
    bar, layout_label = hint_bar(Gtk, layout)
    outer.pack_start(bar, False, False, 0)
    board = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=GAP)
    outer.pack_start(board, False, False, 0)
    win.add(outer)
    buttons = []

    def render():
        for child in board.get_children():
            board.remove(child)
        buttons.clear()
        for row in model.rows:
            box = Gtk.Box(spacing=GAP)
            box.set_halign(Gtk.Align.CENTER)
            line = []
            for label, kind, _value, width in row:
                b = Gtk.Button(label=label)
                b.set_can_focus(False)
                b.set_size_request(unit * width, -1)
                if kind != "char":
                    b.get_style_context().add_class("mod")
                box.pack_start(b, False, False, 0)
                line.append(b)
            buttons.append(line)
            board.pack_start(box, False, False, 0)
        board.show_all()
        highlight()

    def highlight():
        for r, line in enumerate(buttons):
            for c, b in enumerate(line):
                ctx = b.get_style_context()
                (ctx.add_class if (r, c) == (model.row, model.col) else ctx.remove_class)("sel")

    def on_message(_fd, _cond):
        msg = sock.recv(64).decode("ascii", "ignore").strip()
        if msg in ("up", "down", "left", "right"):
            model.move(msg)
            highlight()
        elif msg == "ok":
            before = model.layer
            action = model.press()
            if action and action["type"] == "close":
                Gtk.main_quit()
            elif action and action["type"] == "move":
                TOP_FILE.unlink() if TOP_FILE.exists() else TOP_FILE.touch()
                place()
            elif action and action["type"] == "layout":
                if not os.environ.get("CEC_OSK_LAYOUT") and typist.next_layout():
                    GLib.timeout_add(500, layout_changed)   # GNOME writes the new order a moment later
            elif action:
                typist.do(action)
            if model.layer != before:
                render()
            else:
                highlight()
        elif msg == "backspace":
            typist.do({"type": "backspace"})
        elif msg == "close":
            Gtk.main_quit()
        return True

    def layout_changed():
        now = detect_layout()
        typist.table = TABLES[table_name(now)]
        layout_label.set_text(f"layout: {now}")
        return False

    def place():
        """As wide as the screen, flush with the bottom edge (or the top one), its strip kept free of other windows."""
        top = TOP_FILE.exists()
        height = win.get_preferred_size()[1].height
        win.resize(geo.width, height)
        win.move(geo.x, geo.y if top else geo.y + geo.height - height)
        scale = win.get_scale_factor()      # the property is in X pixels
        values = ", ".join(map(str, strut(height * scale, geo.width * scale, top)))
        try:    # GDK 3 has no call for it; without xprop the keyboard only covers the windows, as before
            subprocess.run(["xprop", "-id", str(win.get_window().get_xid()), "-f", "_NET_WM_STRUT_PARTIAL", "32c",
                            "-set", "_NET_WM_STRUT_PARTIAL", values], timeout=3, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired):
            pass

    render()
    win.show_all()
    place()
    GLib.io_add_watch(sock.fileno(), GLib.IO_IN, on_message)

    snapshot = os.environ.get("CEC_OSK_SNAPSHOT")  # diagnostics: save a picture of the window
    if snapshot:
        def take_snapshot():
            gdk_win = win.get_window()
            pixbuf = Gdk.pixbuf_get_from_window(gdk_win, 0, 0, gdk_win.get_width(), gdk_win.get_height())
            print(f"[osk-snapshot] visible={gdk_win.is_visible()} viewable={gdk_win.is_viewable()} "
                  f"pos={win.get_position()} size={gdk_win.get_width()}x{gdk_win.get_height()} "
                  f"keys_block={outer.get_allocated_width()}px unit={unit} "
                  f"monitor={geo.width}x{geo.height}+{geo.x}+{geo.y} pixbuf={'ok' if pixbuf else 'None'}",
                  file=sys.stderr, flush=True)
            if pixbuf is not None:
                pixbuf.savev(snapshot, "png", [], [])
            return False
        GLib.timeout_add(int(float(os.environ.get("CEC_OSK_SNAPSHOT_DELAY", "4")) * 1000), take_snapshot)
    Gtk.main()


if __name__ == "__main__":
    main()
