"""Always-on-top frameless overlay. While it is open the engine runs."""

from __future__ import annotations

import time
import tkinter as tk
from typing import TYPE_CHECKING

from ..engine import EngineStatus
from ..keys import slot_label
from ..win_input import is_minimized, make_taskbar_window, minimize_window
from . import theme

if TYPE_CHECKING:  # pragma: no cover
    from ..app import App


_MODES = (("mouse", "Mouse"), ("keyboard", "Keyboard"), ("game", "Game"))
_MODE_NAMES = dict(_MODES)


class Overlay:
    def __init__(self, root: tk.Tk, app: "App") -> None:
        self.root = root
        self.app = app
        self._compact = bool(app.config.overlay.compact)
        self._drag_origin: tuple[int, int, int, int] | None = None
        self._flash_until = 0.0
        self._flash_text = ""
        self._last_status = EngineStatus()
        self._window_title = ""

        root.title("Gamepad Macropad")
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        root.attributes("-alpha", float(app.config.overlay.opacity))
        root.configure(bg=theme.BORDER)
        root.protocol("WM_DELETE_WINDOW", app.quit)

        self.frame = tk.Frame(root, bg=theme.BG, padx=10, pady=7)
        self.frame.pack(fill="both", expand=True, padx=1, pady=1)
        self._build()
        self._place_initial()
        self._bind_drag(self.frame)
        self.root.after(20, self._join_taskbar)
        self.root.after(1500, self._keep_on_top)

    # -- construction ------------------------------------------------------------

    def _build(self) -> None:
        f = self.frame
        top = tk.Frame(f, bg=theme.BG)
        top.pack(fill="x")
        self.dot = tk.Canvas(top, width=12, height=12, bg=theme.BG, highlightthickness=0)
        self.dot.pack(side="left", padx=(0, 6))
        self._dot_id = self.dot.create_oval(1, 1, 11, 11, fill=theme.FG_DIM, outline="")
        self.title = tk.Label(top, text="Gamepad Macropad", bg=theme.BG, fg=theme.FG, font=theme.FONT_BOLD, anchor="w")
        self.title.pack(side="left", fill="x", expand=True)

        self.btn_close = theme.flat_button(top, "\u2715", self.app.quit, fg=theme.FG_DIM)
        self.btn_close.pack(side="right")
        self.btn_compact = theme.flat_button(top, "\u25A1", self.toggle_compact, fg=theme.FG_DIM)
        self.btn_compact.pack(side="right")
        self.btn_minimize = theme.flat_button(top, "\u2013", self.minimize, fg=theme.FG_DIM)
        self.btn_minimize.pack(side="right")

        self.controls = tk.Frame(f, bg=theme.BG)
        self.controls.pack(fill="x", pady=(6, 0))
        self.mode_buttons: dict[str, tk.Label] = {}
        for mode, name in _MODES:
            btn = theme.flat_button(self.controls, name, lambda m=mode: self.app.set_input_mode(m), padx=10)
            btn.pack(side="left", padx=(0, 2))
            self.mode_buttons[mode] = btn
        self.btn_settings = theme.flat_button(self.controls, "Settings", self.app.open_settings, font=theme.FONT)
        self.btn_settings.pack(side="right")
        self.btn_pause = theme.flat_button(self.controls, "Pause", self.app.toggle_enabled, font=theme.FONT)
        self.btn_pause.pack(side="right", padx=(14, 0))
        # Only shown in keyboard mode.
        self.btn_numbers = theme.flat_button(self.controls, "123", self.app.toggle_number_mode, font=theme.FONT)

        self.bottom = tk.Frame(f, bg=theme.BG)
        self.bottom.pack(fill="x", pady=(5, 0))
        self.info = tk.Label(self.bottom, text="", bg=theme.BG, fg=theme.FG_DIM, font=theme.FONT_SMALL, anchor="w",
                             justify="left", width=58, wraplength=theme.px(400))
        self.info.pack(side="left", fill="x", expand=True)

        self.menu = tk.Menu(self.root, tearoff=0, bg=theme.BG_RAISED, fg=theme.FG,
                            activebackground=theme.ACCENT_DARK, activeforeground="#fff", bd=0)
        self.menu.add_command(label="Settings...", command=self.app.open_settings)
        self.menu.add_command(label="Switch mouse / keyboard", command=self.app.toggle_input_mode)
        self.menu.add_command(label="Right stick: scroll / arrow keys", command=self.app.toggle_right_stick_mode)
        self.menu.add_command(label="Letters / numbers (keyboard mode)", command=self.app.toggle_number_mode)
        self.menu.add_command(label="Pause / resume", command=self.app.toggle_enabled)
        self.menu.add_command(label="Minimize", command=self.minimize)
        self.menu.add_command(label="Shrink / expand", command=self.toggle_compact)
        self.menu.add_separator()
        self.menu.add_command(label="Quit", command=self.app.quit)
        for w in (self.frame, top, self.title, self.controls, self.bottom, self.info, self.dot):
            w.bind("<Button-3>", self._popup)
            self._bind_drag(w)
        if self._compact:
            self._apply_compact()

    def _place_initial(self) -> None:
        self.root.update_idletasks()
        ov = self.app.config.overlay
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        w, h = max(self.root.winfo_reqwidth(), 280), self.root.winfo_reqheight()
        x = ov.x if ov.x is not None else sw - w - 24
        y = ov.y if ov.y is not None else sh - h - 80
        x = max(0, min(sw - 60, int(x)))
        y = max(0, min(sh - 40, int(y)))
        self.root.geometry(f"+{x}+{y}")

    # -- drag -------------------------------------------------------------------------

    def _bind_drag(self, widget: tk.Misc) -> None:
        widget.bind("<ButtonPress-1>", self._drag_start)
        widget.bind("<B1-Motion>", self._drag_move)
        widget.bind("<ButtonRelease-1>", self._drag_end)

    def _drag_start(self, event) -> None:
        self._drag_origin = (event.x_root, event.y_root, self.root.winfo_x(), self.root.winfo_y())

    def _drag_move(self, event) -> None:
        if self._drag_origin is None:
            return
        ox, oy, wx, wy = self._drag_origin
        self.root.geometry(f"+{wx + event.x_root - ox}+{wy + event.y_root - oy}")

    def _drag_end(self, event) -> None:
        if self._drag_origin is None:
            return
        self._drag_origin = None
        self.app.config.overlay.x = self.root.winfo_x()
        self.app.config.overlay.y = self.root.winfo_y()
        self.app.save_config()

    def _popup(self, event) -> None:
        try:
            self.menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.menu.grab_release()

    def _keep_on_top(self) -> None:
        try:
            if not is_minimized(self.root.winfo_id()):
                self.root.attributes("-topmost", True)
                self.root.lift()
        except tk.TclError:
            return
        self.root.after(1500, self._keep_on_top)

    # -- taskbar -------------------------------------------------------------------

    def _join_taskbar(self) -> None:
        try:
            make_taskbar_window(self.root.winfo_id())
        except tk.TclError:
            pass

    def minimize(self) -> None:
        minimize_window(self.root.winfo_id())

    # -- modes ---------------------------------------------------------------------

    def toggle_compact(self) -> None:
        self._compact = not self._compact
        self.app.config.overlay.compact = self._compact
        self.app.save_config()
        self._apply_compact()

    def _apply_compact(self) -> None:
        if self._compact:
            self.controls.pack_forget()
            self.bottom.pack_forget()
        else:
            self.controls.pack(fill="x", pady=(6, 0))
            self.bottom.pack(fill="x", pady=(5, 0))
        self.refresh(self._last_status, force=True)

    def set_opacity(self, value: float) -> None:
        self.root.attributes("-alpha", max(0.2, min(1.0, float(value))))

    def flash(self, text: str, seconds: float = 2.0) -> None:
        self._flash_text = text
        self._flash_until = time.monotonic() + seconds

    # -- status ------------------------------------------------------------------------

    def refresh(self, status: EngineStatus, *, force: bool = False) -> None:
        self._last_status = status
        if status.error:
            color, title, info = theme.ERR, "Error", status.error
        elif not status.connected:
            color, title, info = theme.FG_DIM, "No controller", "Connect a controller by USB or Bluetooth"
        elif status.dictating:
            color, title, info = theme.ACCENT, status.device_name, "Listening... let go of Menu when you are done"
        elif not status.enabled:
            color, title, info = theme.WARN, status.device_name, "Paused. Press Resume to carry on."
        elif self.app.recording:
            color, title, info = theme.ERR, "Recording macro", "Press any controller button to stop"
        elif status.playing_macro:
            color, title, info = theme.ACCENT, status.device_name, f"Playing macro: {status.playing_macro}"
        else:
            color, title = theme.OK, status.device_name
            if status.input_mode == "keyboard":
                aimed = " ".join(slot_label(g) if status.wheel == "numpad" else g for g in (status.left_radial_glyph, status.right_radial_glyph) if g)
                info = f"Let go to type: {aimed}" if aimed else "Push a stick all the way, then let go to type"
            elif status.input_mode == "game":
                info = "Your game has the controller. Press Back 3 times to leave."
            else:
                stick = "sends arrow keys" if status.right_stick_mode == "arrows" else "scrolls"
                info = f"Right stick {stick}. Hold Menu to dictate. Back 3 times: game."
            if not status.is_controller:
                info += " (unrecognized controller)"
        if self._flash_text and time.monotonic() < self._flash_until:
            info = self._flash_text
        elif self._flash_text:
            self._flash_text = ""
        self.dot.itemconfigure(self._dot_id, fill=color)
        mode = status.input_mode
        mode_name = _MODE_NAMES.get(mode, "Mouse")
        if self._compact:
            # The small version says the one thing worth knowing: what the controller does now.
            self.title.configure(text=mode_name if color in (theme.OK, theme.ACCENT) else
                                 ("Paused" if color == theme.WARN else title))
        else:
            self.title.configure(text=title[:34] if title else "Gamepad Macropad")
            self.info.configure(text=info)
        for name, btn in self.mode_buttons.items():
            on = name == mode
            theme.paint_button(btn, bg=theme.ACCENT_DARK if on else theme.BG_RAISED,
                               fg="#ffffff" if on else theme.FG_DIM)
        self.btn_pause.configure(text="Pause" if status.enabled else "Resume")
        theme.paint_button(self.btn_pause, bg=theme.BG, fg=theme.FG if status.enabled else theme.WARN)
        theme.paint_button(self.btn_numbers, bg=theme.BG, fg=theme.ACCENT if status.number_mode else theme.FG)
        if mode == "keyboard" and not self.btn_numbers.winfo_manager():
            self.btn_numbers.pack(side="right", after=self.btn_pause)
        elif mode != "keyboard" and self.btn_numbers.winfo_manager():
            self.btn_numbers.pack_forget()
        window_title = f"Gamepad Macropad - {mode_name}"
        if window_title != self._window_title:  # shown on the taskbar button
            self._window_title = window_title
            self.root.title(window_title)
