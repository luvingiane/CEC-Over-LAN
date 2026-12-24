"""Smart arrows for GTK windows.

GTK moves the focus with the arrows only inside a group (the rows of a list); leaving it, or
reaching the content from a header bar, takes Tab. After an arrow was sent, this looks at the
window through AT-SPI: if the focus did not move, it picks the nearest focusable widget in that
direction (from the positions the toolkit reports) and gets there with Tab / Shift+Tab presses,
checking the result. GTK 4 does not let AT-SPI move the focus directly (grab_focus fails), so
keys are the only way. Needs gir1.2-atspi-2.0 (python3-gi); without it nothing happens.
"""
import re
import threading
import time

try:
    import gi
    gi.require_version("Atspi", "2.0")
    from gi.repository import Atspi
except (ImportError, ValueError):
    Atspi = None

TEXTUAL = {"text", "entry", "password text", "spin button", "slider", "terminal", "combo box", "editbar"}
CONTAINERS = {"scroll pane", "panel", "frame", "filler", "grouping", "viewport", "list", "tree", "list box"}
DIRECTIONS = {"up": (0, -1), "down": (0, 1), "left": (-1, 0), "right": (1, 0)}


def contains(a, b):
    """Rectangle a (x, y, w, h) holds rectangle b."""
    return a[0] <= b[0] and a[1] <= b[1] and a[0] + a[2] >= b[0] + b[2] and a[1] + a[3] >= b[1] + b[3]


def pick_target(cur, cands, direction):
    """The candidate to move to from the focused one (cur, or None), in a direction, or None.
    Items are (role, name, (x, y, w, h)). The nearest along the direction wins, a miss across it costs more."""
    dx, dy = DIRECTIONS[direction]
    if cur is None or cur[0] in CONTAINERS:   # nothing usable has the focus: start from an edge
        ordered = sorted(cands, key=lambda c: (c[2][1], c[2][0]))
        if not ordered:
            return None
        return ordered[0] if direction in ("down", "right") else ordered[-1]
    x, y, w, h = cur[2]
    cx, cy = x + w / 2, y + h / 2
    best, best_score = None, None
    for c in cands:
        r = c[2]
        if r == cur[2] or contains(r, cur[2]) or contains(cur[2], r):
            continue
        rx, ry = r[0] + r[2] / 2, r[1] + r[3] / 2
        along = (rx - cx) * dx + (ry - cy) * dy
        if along <= 1:
            continue
        across_gap = max(0, max(r[0] - (x + w), x - (r[0] + r[2]))) if dx == 0 else \
            max(0, max(r[1] - (y + h), y - (r[1] + r[3])))
        if across_gap > along:
            continue                                  # outside the 45 degree cone of the direction
        across = abs((rx - cx) * dy) + abs((ry - cy) * dx)
        score = along + 3 * across_gap + 0.5 * across
        if best_score is None or score < best_score:
            best, best_score = c, score
    return best


GTK_ACTIONS = ("menu", "add", "back", "tab-next", "tab-prev")
MENU_NAME = re.compile(r"menu", re.I)
ADD_NAME = re.compile(r"\badd\b|\bnew\b|aggiung|nuov|crea|^\+$", re.I)
BACK_NAME = re.compile(r"\bback\b|indietro|previous|precedente", re.I)
HEADER_H = 60          # the header bar of a GTK window: buttons below this are not "the" menu or "+"


def gtk_action(pid, what):
    """Click the header-bar menu (the "..." button), the "add" (+) button, or select the next or
    previous page tab of a GTK window through AT-SPI's default action. Returns a short text."""
    if Atspi is None:
        return "no AT-SPI"
    desktop = Atspi.get_desktop(0)
    app = next((a for a in (desktop.get_child_at_index(i) for i in range(desktop.get_child_count()))
                if a is not None and a.get_process_id() == pid), None)
    if app is None:
        return "no window"
    tabs, head, back = [], [], []

    def walk(n, depth):
        st = n.get_state_set()
        if depth > 1 and not st.contains(Atspi.StateType.SHOWING):
            return
        role = n.get_role_name()
        if depth > 1 and role in ("page tab", "button", "toggle button", "menu button") and Atspi.Action.get_n_actions(n):
            e = Atspi.Component.get_extents(n, Atspi.CoordType.WINDOW)
            if role == "page tab":
                tabs.append((e.x, e.y, n, st.contains(Atspi.StateType.SELECTED) or st.contains(Atspi.StateType.CHECKED)))
            elif role != "page tab" and BACK_NAME.search(n.get_name() or ""):
                back.append(n)        # libadwaita reports this button at odd coordinates: no position test
            elif e.y < HEADER_H and e.y >= 0 and e.width > 0:
                head.append((e.x, n.get_name() or "", n))
        for j in range(n.get_child_count()):
            c = n.get_child_at_index(j)
            if c is not None:
                walk(c, depth + 1)

    frames = [app.get_child_at_index(j) for j in range(app.get_child_count())]
    frames = [f for f in frames if f is not None]
    active = [f for f in frames if f.get_state_set().contains(Atspi.StateType.ACTIVE)]
    for f in active or frames[:1]:
        walk(f, 1)
    if what == "back":
        if not back:
            return "no back button"
        target = (0, 0, back[0])
    elif what in ("tab-next", "tab-prev"):
        tabs.sort(key=lambda t: (t[1], t[0]))
        if len(tabs) < 2:
            return "no tabs"
        cur = next((i for i, t in enumerate(tabs) if t[3]), 0)
        target = tabs[(cur + (1 if what == "tab-next" else -1)) % len(tabs)]
    else:
        pat = MENU_NAME if what == "menu" else ADD_NAME
        head.sort(key=lambda h: -h[0])               # menu sits at the right edge, add button near the left
        if what == "add":
            head.reverse()
        hit = [h for h in head if pat.search(h[1])]
        if not hit:
            return "no " + what + " button"
        target = (0, 0, hit[0][2])
    return "ok" if Atspi.Action.do_action(target[2], 0) else "refused"


def scan_app(pid):
    """{"focus": item or None, "cands": [items]} for the active window of a process, or None."""
    if Atspi is None:
        return None
    desktop = Atspi.get_desktop(0)
    app = next((a for a in (desktop.get_child_at_index(i) for i in range(desktop.get_child_count()))
                if a is not None and a.get_process_id() == pid), None)
    if app is None:
        return None
    focus, cands = [], []

    def walk(n, depth):
        st = n.get_state_set()
        if depth > 1 and not st.contains(Atspi.StateType.SHOWING):
            return
        if depth > 1 and st.contains(Atspi.StateType.FOCUSABLE):
            e = Atspi.Component.get_extents(n, Atspi.CoordType.WINDOW)
            item = (n.get_role_name(), n.get_name() or "", (e.x, e.y, e.width, e.height))
            if st.contains(Atspi.StateType.FOCUSED):
                focus.append(item)
            if item[0] not in CONTAINERS and e.width > 0 and e.height > 0:
                cands.append(item)
        for j in range(n.get_child_count()):
            c = n.get_child_at_index(j)
            if c is not None:
                walk(c, depth + 1)

    for j in range(app.get_child_count()):
        frame = app.get_child_at_index(j)
        if frame is not None and frame.get_state_set().contains(Atspi.StateType.ACTIVE):
            walk(frame, 1)
    return {"focus": focus[0] if focus else None, "cands": cands}


class NavController:
    """Runs after every arrow sent to a GTK window. press(names) sends a key combination;
    enabled() says whether the feature is on; scan(pid) is replaceable for tests."""

    SETTLE_S = 0.12

    def __init__(self, press, enabled=lambda: True, scan=scan_app, settle_s=SETTLE_S):
        self.press, self.enabled, self.scan, self.settle_s = press, enabled, scan, settle_s
        self.last = {}                    # pid -> the widget that had the focus after the previous arrow
        self.busy = threading.Lock()

    def after_arrow(self, pid, direction):
        if self.enabled() and (Atspi is not None or self.scan is not scan_app):
            threading.Thread(target=self._run, args=(pid, direction), daemon=True).start()

    def _run(self, pid, direction):
        if not self.busy.acquire(blocking=False):
            return
        try:
            time.sleep(self.settle_s)
            snap = self.scan(pid)
            if snap is None:
                return
            focus = snap["focus"]
            moved = self.last.get(pid) != focus
            self.last[pid] = focus
            if focus is not None and focus[0] in TEXTUAL:
                return                                            # typing: the arrows are the user's
            if moved and focus is not None and focus[0] not in CONTAINERS:
                return                                            # GTK moved the focus by itself
            target = pick_target(focus, snap["cands"], direction)
            if target is not None:
                self.last[pid] = self._reach(pid, target, snap)
        finally:
            self.busy.release()

    def _reach(self, pid, target, snap):
        """Tab / Shift+Tab towards the target, looking again after each round (3 at most)."""
        for _ in range(3):
            order = sorted(snap["cands"], key=lambda c: (c[2][1], c[2][0]))
            cur = snap["focus"]
            if target not in order:
                break                                             # the window changed under us
            here = order.index(cur) if cur in order else -1
            steps = order.index(target) - here
            if steps == 0:
                break
            for _ in range(abs(steps)):
                self.press(["KEY_TAB"] if steps > 0 else ["KEY_LEFTSHIFT", "KEY_TAB"])
                time.sleep(0.03)
            time.sleep(self.settle_s)
            snap = self.scan(pid) or snap
            if snap["focus"] == target:
                break
        return snap["focus"]
