"""Edit what sits on the left and right stick wheels: add, change, remove, reorder."""

from __future__ import annotations

import tkinter as tk
from tkinter import ttk
from typing import Callable

from .. import keys, win_input
from ..radial import SIDES
from . import theme
from .dialogs import confirm

Slots = list[str]


class WheelEditor(ttk.Frame):
    """Two slot lists side by side. Subclasses decide how a slot's content is picked."""

    hint = ""

    def __init__(self, parent: tk.Misc, *, load: Callable[[str], Slots], save: Callable[[str, Slots], None],
                 defaults: Callable[[str], Slots]) -> None:
        super().__init__(parent, padding=10)
        self._load, self._save, self._defaults = load, save, defaults
        self._trees: dict[str, ttk.Treeview] = {}
        self._add_buttons: dict[str, ttk.Button] = {}

        self.status = ttk.Label(self, text=self.hint, style="Dim.TLabel", wraplength=theme.px(680), justify="left")
        self.status.grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 6))
        for column, side in enumerate(SIDES):
            self._build_side(side).grid(row=1, column=column, sticky="nsew", padx=(0 if column == 0 else 12, 0))
            self.columnconfigure(column, weight=1, uniform="side")
        self.rowconfigure(1, weight=1)
        ttk.Button(self, text="Reset both to defaults", command=self._reset).grid(
            row=2, column=1, sticky="e", pady=(8, 0))
        self.refresh()

    def _build_side(self, side: str) -> ttk.Frame:
        box = ttk.Frame(self)
        frame = ttk.Frame(box)
        frame.pack(fill="both", expand=True)
        tree = ttk.Treeview(frame, columns=("slot", "value"), show="headings", selectmode="browse", height=5)
        tree.heading("slot", text="Slot", anchor="w")
        tree.heading("value", text=f"{side.capitalize()} stick", anchor="w")
        tree.column("slot", width=theme.px(70), stretch=False, anchor="w")
        tree.column("value", width=theme.px(180), anchor="w")
        scroll = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        tree.bind("<Double-1>", lambda e: self._change(side) if tree.identify_row(e.y) else None)
        tree.bind("<Delete>", lambda _e: self._remove(side))
        self._trees[side] = tree

        row = ttk.Frame(box)
        row.pack(fill="x", pady=(6, 0))
        add = ttk.Button(row, text="Add", width=7, style="Accent.TButton", command=lambda: self._add(side))
        add.pack(side="left")
        self._add_buttons[side] = add
        ttk.Button(row, text="Change", width=8, command=lambda: self._change(side)).pack(side="left", padx=(6, 0))
        ttk.Button(row, text="Remove", width=8, command=lambda: self._remove(side)).pack(side="left", padx=(6, 0))
        row = ttk.Frame(box)
        row.pack(fill="x", pady=(6, 0))
        ttk.Button(row, text="Up", width=7, command=lambda: self._shift(side, -1)).pack(side="left")
        ttk.Button(row, text="Down", width=8, command=lambda: self._shift(side, 1)).pack(side="left", padx=(6, 0))
        other = "right" if side == "left" else "left"
        ttk.Button(row, text=f"To {other}", width=8, command=lambda: self._move_over(side, other)).pack(
            side="left", padx=(6, 0))
        return box

    # -- for subclasses --------------------------------------------------------------

    def label(self, value: str) -> str:
        return value

    def pick(self, side: str, done: Callable[[str], None]) -> None:
        """Ask for a slot's content, then call ``done`` with it (or never, if cancelled)."""
        raise NotImplementedError

    def cancel_pick(self) -> None:
        """Stop asking, if a pick is in progress."""

    # -- editing ----------------------------------------------------------------------

    def refresh(self) -> None:
        for side in SIDES:
            self._show(side)

    def _show(self, side: str, select: int | None = None) -> None:
        tree = self._trees[side]
        if select is None:
            select = self._selected(side)
        tree.delete(*tree.get_children())
        slots = self._load(side)
        for i, value in enumerate(slots):
            tree.insert("", "end", iid=str(i), values=(f"{i + 1} (top)" if i == 0 else i + 1, self.label(value)))
        if select is not None and slots:
            iid = str(max(0, min(select, len(slots) - 1)))
            tree.selection_set(iid)
            tree.see(iid)

    def _selected(self, side: str) -> int | None:
        selection = self._trees[side].selection()
        return int(selection[0]) if selection else None

    def _store(self, side: str, slots: Slots, select: int | None = None) -> None:
        self._save(side, slots)
        self._show(side, select)

    def _add(self, side: str) -> None:
        def done(value: str) -> None:
            slots = [*self._load(side), value]
            self._store(side, slots, len(slots) - 1)

        self.pick(side, done)

    def _change(self, side: str) -> None:
        index = self._selected(side)
        if index is None:
            return

        def done(value: str) -> None:
            slots = list(self._load(side))
            if index < len(slots):
                slots[index] = value
                self._store(side, slots, index)

        self.pick(side, done)

    def _remove(self, side: str) -> None:
        self.cancel_pick()
        index = self._selected(side)
        if index is not None:
            slots = list(self._load(side))
            del slots[index]
            self._store(side, slots, index)

    def _shift(self, side: str, step: int) -> None:
        self.cancel_pick()
        index = self._selected(side)
        slots = list(self._load(side))
        if index is None or not 0 <= index + step < len(slots):
            return
        slots[index], slots[index + step] = slots[index + step], slots[index]
        self._store(side, slots, index + step)

    def _move_over(self, side: str, other: str) -> None:
        self.cancel_pick()
        index = self._selected(side)
        if index is None:
            return
        slots = list(self._load(side))
        value = slots.pop(index)
        self._store(side, slots, index)
        target = [*self._load(other), value]
        self._store(other, target, len(target) - 1)

    def _reset(self) -> None:
        self.cancel_pick()
        if confirm(self, "Reset wheels", "Put both of these wheels back to how they came?"):
            for side in SIDES:
                self._store(side, list(self._defaults(side)))


class MacroWheelEditor(WheelEditor):
    hint = ("Slots go clockwise from the top. Add as many as you like, from any macro in the Macros tab. "
            "Double-click a slot to change it.")

    def __init__(self, parent: tk.Misc, *, names: Callable[[], list[str]], **kwargs) -> None:
        self._names = names
        super().__init__(parent, **kwargs)

    def pick(self, side: str, done: Callable[[str], None]) -> None:
        menu = tk.Menu(self, tearoff=0, bg=theme.BG_RAISED, fg=theme.FG, activebackground=theme.ACCENT_DARK,
                       activeforeground="#fff", bd=0, font=theme.FONT)
        names = self._names()
        for i, name in enumerate(names):
            menu.add_command(label=name, command=lambda n=name: done(n), columnbreak=bool(i and i % 20 == 0))
        if not names:
            menu.add_command(label="No macros yet. Record one in the Macros tab.", state="disabled")
        button = self._add_buttons[side]
        try:
            menu.tk_popup(button.winfo_rootx(), button.winfo_rooty() + button.winfo_height())
        finally:
            menu.grab_release()


class NumberWheelEditor(WheelEditor):
    hint = ("Slots go clockwise from the top. Press Add, then press any key or combination on your keyboard. "
            "Double-click a slot to change it.")

    def __init__(self, parent: tk.Misc, **kwargs) -> None:
        self._capture = None
        super().__init__(parent, **kwargs)

    def label(self, value: str) -> str:
        return keys.slot_label(value)

    def pick(self, side: str, done: Callable[[str], None]) -> None:
        if self._capture is not None:  # the button reads Cancel while waiting for a key
            self.cancel_pick()
            return
        from ..win_hooks import ChordCapture

        capture = ChordCapture(lambda vks: self.after(0, lambda: self._captured(capture, vks, done)))
        try:
            capture.start()
        except OSError as exc:
            self.status.configure(text=f"Key capture unavailable: {exc}")
            return
        self._capture = capture
        self._add_buttons[side].configure(text="Cancel")
        self.status.configure(text="Press the key you want in this slot...", foreground=theme.ACCENT)

    def cancel_pick(self) -> None:
        if self._capture is not None:
            self._capture.cancel()
        self._idle(self.hint)

    def _idle(self, message: str) -> None:
        self._capture = None
        for button in self._add_buttons.values():
            button.configure(text="Add")
        self.status.configure(text=message, foreground=theme.FG_DIM)

    def _captured(self, capture, vks: list[int], done: Callable[[str], None]) -> None:
        if not self.winfo_exists() or capture is not self._capture:
            return
        slot = win_input.slot_from_vks(vks)
        if not slot:
            self._idle("That key is not supported. Try another one.")
            return
        self._idle(self.hint)
        done(slot)
