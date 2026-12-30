"""Engine behaviour with fake input injection and hand-made pad states (Windows only)."""

from __future__ import annotations

import math
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only module")

from gamepad_macropad import engine as engine_mod  # noqa: E402
from gamepad_macropad.config import Binding, Config  # noqa: E402
from gamepad_macropad.gamepad import GamepadReader, PadState  # noqa: E402

DT = 0.004


class Rig:
    """An engine whose injected input is recorded in ``sent`` instead of reaching Windows."""

    def __init__(self, monkeypatch, mode: str = "mouse") -> None:
        self.sent: list[tuple] = []
        self.refuse = False
        for fn in ("chord_down", "chord_up", "mouse_down", "mouse_up", "click", "type_text", "tap_key", "tap_chord",
                   "move_relative", "wheel", "hwheel", "key_down", "key_up", "release_all_modifiers"):
            monkeypatch.setattr(engine_mod.win_input, fn, self._recorder(fn))
        self.events: list[tuple[str, dict]] = []
        cfg = Config.defaults()
        cfg.input_mode = mode
        self.engine = engine_mod.Engine(cfg, ui_event=lambda k, d: self.events.append((k, d)))
        self.played: list[str] = []
        monkeypatch.setattr(self.engine._player, "play", lambda m, held=None: self.played.append(m.name) or True)
        self.armed_mic: list[bool] = []
        monkeypatch.setattr(self.engine._mic, "set_listening", self.armed_mic.append)
        self.now = 100.0

    def _recorder(self, fn):
        def call(*args):
            if self.refuse:
                raise OSError("refused")
            self.sent.append((fn, *args))
        return call

    def step(self, *buttons: str, left=(0.0, 0.0), right=(0.0, 0.0), seconds: float = DT) -> None:
        state = PadState(frozenset(buttons), *left, *right)
        for _ in range(max(1, round(seconds / DT))):
            self.now += DT
            self.engine._tick(self.engine.config, state, self.now, DT)

    def calls(self, fn: str) -> list[tuple]:
        return [c[1:] for c in self.sent if c[0] == fn]

    @property
    def typed(self) -> str:
        return "".join(c[0] for c in self.calls("type_text"))


UP, DOWN, RIGHT = (0.0, -1.0), (0.0, 1.0), (1.0, 0.0)


def test_stick_clicks_are_held_side_buttons_in_mouse_mode(monkeypatch):
    rig = Rig(monkeypatch)
    rig.step("LS", seconds=0.1)
    assert rig.sent == [("mouse_down", "x1")]
    rig.step()
    rig.step("RS")
    rig.step()
    assert rig.sent[1:] == [("mouse_up", "x1"), ("mouse_down", "x2"), ("mouse_up", "x2")]


def test_stick_clicks_still_switch_letter_layers_in_keyboard_mode(monkeypatch):
    rig = Rig(monkeypatch, "keyboard")
    rig.step("LS")
    rig.step()
    assert (rig.engine._left_layer, rig.engine._right_layer) == (1, 0)
    assert rig.sent == []


@pytest.mark.parametrize("mode", ["mouse", "keyboard"])
def test_hold_y_types_digits_and_symbols(monkeypatch, mode):
    rig = Rig(monkeypatch, mode)
    rig.step("Y", seconds=0.4)
    assert rig.engine._wheel_open
    rig.step("Y", left=UP)
    rig.step("Y")
    rig.step("Y", left=DOWN)
    rig.step("Y")
    rig.step("Y", right=UP)
    rig.step("Y")
    rig.step()
    assert rig.typed == "05+"
    assert not rig.engine._wheel_open
    assert not rig.calls("move_relative") and not rig.calls("click") and not rig.calls("wheel")


def test_aiming_opens_numpad_at_once_and_letting_go_of_y_types_it(monkeypatch):
    rig = Rig(monkeypatch)
    rig.step("Y")
    rig.step("Y", left=UP)
    rig.step(left=UP, seconds=0.2)  # Y released, stick still tilted
    assert rig.typed == "0"
    assert not rig.calls("move_relative"), "cursor must not jump until the stick recenters"
    rig.step()
    rig.step(left=RIGHT, seconds=0.1)
    assert rig.calls("move_relative")


def test_tapping_y_or_x_keeps_the_normal_action(monkeypatch):
    rig = Rig(monkeypatch)
    rig.step("Y", seconds=0.1)
    assert rig.sent == []
    rig.step()
    rig.step("X", seconds=0.1)
    rig.step()
    assert rig.sent == [("click", "left", 2), ("mouse_down", "middle"), ("mouse_up", "middle")]


def test_cursor_keeps_moving_when_y_is_tapped_mid_move(monkeypatch):
    rig = Rig(monkeypatch)
    rig.step(left=RIGHT, seconds=0.05)
    before = len(rig.calls("move_relative"))
    rig.step("Y", left=RIGHT, seconds=0.1)
    assert len(rig.calls("move_relative")) > before
    rig.step(left=RIGHT)
    assert rig.typed == "" and rig.calls("click")


@pytest.mark.parametrize("mode", ["mouse", "keyboard"])
def test_hold_x_plays_macros_from_both_wheels(monkeypatch, mode):
    rig = Rig(monkeypatch, mode)
    rig.step("X", seconds=0.4)
    rig.step("X", left=UP)
    rig.step("X")
    rig.step("X", right=UP)
    rig.step()
    wheels = rig.engine.config.macro_wheels()
    assert rig.played == [wheels["left"][0], wheels["right"][0]] == ["Mouse 4", "Ctrl+T"]
    assert rig.typed == ""


def test_wheels_can_be_moved_or_turned_off(monkeypatch):
    rig = Rig(monkeypatch)
    rig.engine.config.keyboard.numpad_button = "PADDLE1"
    rig.engine.config.keyboard.macro_wheel_button = ""
    rig.step("X", seconds=0.4)
    assert rig.calls("mouse_down") == [("middle",)]
    rig.step()
    rig.step("PADDLE1")
    rig.step("PADDLE1", left=UP)
    rig.step("PADDLE1")
    assert rig.typed == "0"


def test_wheels_do_nothing_in_game_mode_or_while_paused(monkeypatch):
    rig = Rig(monkeypatch, "game")
    rig.step("Y", left=UP, seconds=0.5)
    rig.step()
    rig = Rig(monkeypatch)
    rig.engine.set_enabled(False)
    rig.step("Y", left=UP, seconds=0.5)
    rig.step()
    assert rig.sent == []


def test_bound_paddle_acts_and_unbound_paddle_does_nothing(monkeypatch):
    rig = Rig(monkeypatch)
    rig.step("PADDLE1")
    rig.step()
    assert rig.sent == []
    rig.engine.config.bindings["PADDLE1"] = Binding.for_mouse("x1")
    rig.step("PADDLE1")
    rig.step()
    assert rig.sent == [("mouse_down", "x1"), ("mouse_up", "x1")]


def test_refused_release_is_retried_so_buttons_do_not_stick(monkeypatch):
    rig = Rig(monkeypatch)
    rig.step("A")
    rig.refuse = True
    rig.step(seconds=0.3)
    assert not rig.calls("mouse_up")
    rig.refuse = False
    rig.step(seconds=0.3)
    assert rig.calls("mouse_up") == [("left",)]


def test_menu_button_stops_recording_without_its_own_action(monkeypatch):
    rig = Rig(monkeypatch)
    rig.engine.set_button_interceptor(lambda name: True)
    rig.step("START")
    rig.engine.set_button_interceptor(None)
    rig.step("START", seconds=1.0)
    rig.step()
    assert rig.events == [] and True not in rig.armed_mic


def test_menu_hold_does_not_dictate_while_paused(monkeypatch):
    rig = Rig(monkeypatch)
    rig.engine.set_enabled(False)
    rig.step("START", seconds=1.0)
    assert True not in rig.armed_mic


def _click_back(rig, times, gap=0.1):
    for _ in range(times):
        rig.step("BACK", seconds=0.05)
        rig.engine._release_requested = False  # the run loop normally handles this
        rig.step(seconds=gap)


@pytest.mark.parametrize("mode", ["mouse", "keyboard"])
def test_triple_click_back_enters_and_leaves_game_mode(monkeypatch, mode):
    rig = Rig(monkeypatch, mode)
    _click_back(rig, 3)
    assert rig.engine.input_mode == "game"
    _click_back(rig, 1)
    assert rig.engine.input_mode == "game"
    rig.step(seconds=1.0)
    _click_back(rig, 3)
    assert rig.engine.input_mode == mode


def test_single_and_slow_back_clicks_only_switch_mouse_and_keyboard(monkeypatch):
    rig = Rig(monkeypatch)
    _click_back(rig, 1)
    assert rig.engine.input_mode == "keyboard"
    rig.step(seconds=1.0)
    _click_back(rig, 3, gap=0.6)
    assert rig.engine.input_mode == "mouse"


def test_holding_both_triggers_no_longer_does_anything_special(monkeypatch):
    rig = Rig(monkeypatch)
    rig.step("LT", "RT", seconds=9.0)
    assert rig.engine.input_mode == "mouse"
    assert len(rig.calls("chord_down")) == 2


# --- paddle detection ------------------------------------------------------------------

class FakePad:
    def __init__(self, buttons: int, mapping: dict[str, str] | None = None) -> None:
        self.n, self.mapping, self.down = buttons, mapping or {}, set()

    def get_numbuttons(self):
        return self.n

    def get_mapping(self):
        return self.mapping

    def get_button(self, i):
        return i in self.down


def _reader(joystick: FakePad, controller: FakePad | None) -> GamepadReader:
    reader = GamepadReader()
    reader._joystick, reader._controller = joystick, controller
    reader._detect_paddles()
    return reader


def test_paddles_known_to_sdl_are_detected_on_connect():
    pad = FakePad(20, {"a": "b0", "paddle1": "b16", "paddle2": "b17"})
    reader = _reader(FakePad(2), pad)
    assert reader.paddles == {"PADDLE1", "PADDLE2"}
    pad.down = {17}
    assert reader._read_paddles() == {"PADDLE2"}


def test_unmapped_extra_buttons_become_paddles_once_pressed():
    joystick = FakePad(13)
    reader = _reader(joystick, None)
    assert reader.paddles == frozenset()
    joystick.down = {12}
    assert reader._read_paddles() == {"PADDLE2"}
    joystick.down = set()
    reader._read_paddles()
    assert reader.paddles == {"PADDLE2"}


def test_plain_xinput_pad_reports_no_paddles():
    mapping = {f"x{i}": f"b{i}" for i in range(11)}
    joystick = FakePad(11)
    joystick.down = set(range(11))
    reader = _reader(joystick, FakePad(11, mapping))
    assert reader._read_paddles() == set() and reader.paddles == frozenset()


# --- vibration -------------------------------------------------------------------------

def _pulses(rig, monkeypatch, seconds: float = 4.0) -> list[tuple[float, float, int]]:
    """Play the pending vibration; returns (start time, strength, milliseconds)."""
    out: list[tuple[float, float, int]] = []
    clock = [0.0]
    monkeypatch.setattr(rig.engine._reader, "rumble", lambda low, high, ms: out.append((clock[0], low, ms)))
    while clock[0] < seconds:
        rig.engine._rumble_tick(rig.engine.config, connected=True, now=clock[0])
        clock[0] += DT
    return out


def test_each_mode_has_its_own_vibration(monkeypatch):
    rig = Rig(monkeypatch)
    rig.engine.set_input_mode("keyboard")
    double = _pulses(rig, monkeypatch)
    assert [p[1] > 0 for p in double] == [True, False, True]
    assert double[2][0] >= (double[0][2] + double[1][2]) / 1000
    rig.engine.set_input_mode("mouse")
    assert len(_pulses(rig, monkeypatch)) == 1
    rig.engine.set_input_mode("game")
    assert [p[2] for p in _pulses(rig, monkeypatch)] == [2500]


def test_triple_click_ends_on_the_long_game_vibration(monkeypatch):
    rig = Rig(monkeypatch)
    _click_back(rig, 3)
    assert [p[2] for p in _pulses(rig, monkeypatch)] == [2500]


def test_light_tick_does_not_cut_a_mode_vibration_short(monkeypatch):
    rig = Rig(monkeypatch)
    out = []
    monkeypatch.setattr(rig.engine._reader, "rumble", lambda low, high, ms: out.append(ms))
    rig.engine.set_input_mode("game")
    rig.engine._rumble_tick(rig.engine.config, connected=True, now=0.0)
    rig.engine.rumble()
    rig.engine._rumble_tick(rig.engine.config, connected=True, now=1.0)
    assert out == [2500]


def test_no_vibration_when_turned_off(monkeypatch):
    rig = Rig(monkeypatch)
    rig.engine.config.haptics = False
    rig.engine.set_input_mode("game")
    assert _pulses(rig, monkeypatch) == []


# --- steady wheel selection --------------------------------------------------------------

def _at(sectors: float, n: int) -> tuple[float, float]:
    """Full tilt, ``sectors`` clockwise from up on an ``n``-item wheel."""
    a = sectors * 2 * math.pi / n
    return math.sin(a), -math.cos(a)


@pytest.mark.parametrize("button, n", [((), 6), (("Y",), 10), (("X",), 5)])
def test_wobble_at_a_border_keeps_the_selection_but_a_clear_move_switches(monkeypatch, button, n):
    rig = Rig(monkeypatch, "keyboard")
    index = lambda: rig.engine._radial_index.get("left")
    rig.step(*button)  # a stick already tilted when the button goes down is ignored
    rig.step(*button, left=_at(0, n))
    for where in (0.45, 0.6, 0.4, 0.7):
        rig.step(*button, left=_at(where, n))
        assert index() == 0
    rig.step(*button, left=_at(0.8, n))  # one tick is enough: no added delay
    assert index() == 1
    rig.step(*button, left=_at(0.3, n))
    assert index() == 1
    rig.step(*button, left=_at(0, n))
    assert index() == 0
    rig.step(*button, left=_at(-0.7, n))  # same on the other side, across the top
    assert index() == 0
    rig.step(*button, left=_at(-1, n))
    assert index() == n - 1


def test_a_fresh_aim_picks_the_nearest_sector(monkeypatch):
    rig = Rig(monkeypatch, "keyboard")
    rig.step(left=_at(0, 6))
    rig.step()
    rig.step(left=_at(0.55, 6))
    rig.step()
    assert rig.typed == "th"


# --- hold time -----------------------------------------------------------------------------

def test_b_deletes_once_until_held_for_a_long_time(monkeypatch):
    rig = Rig(monkeypatch, "keyboard")
    rig.step("B", seconds=2.4)
    rig.step()
    assert rig.sent == [("tap_chord", [0x08])]
    rig.sent.clear()
    rig.step("B", seconds=3.0)
    assert rig.calls("tap_chord") == [([0x08],)] and rig.calls("chord_down") == [([0x08],)]
    assert 8 <= len(rig.calls("key_down")) <= 14  # about half a second of repeats at 25 / s
    rig.step()
    assert rig.sent[-1] == ("chord_up", [0x08])
    rig.sent.clear()
    rig.step(seconds=1.0)
    assert rig.sent == []


def test_hold_time_works_for_mouse_buttons_and_looping_macros(monkeypatch):
    rig = Rig(monkeypatch)
    rig.engine.config.bindings["A"].hold_after = 1.0
    rig.engine.config.bindings["LB"] = Binding(type="macro", macro="Scroll up", hold_after=1.0)
    rig.step("A", "LB", seconds=0.9)
    assert rig.sent == [("click", "left")] and rig.played == ["Scroll up"]
    rig.step("A", "LB", seconds=0.2)
    assert rig.calls("mouse_down") == [("left",)] and rig.played == ["Scroll up"] * 2
    rig.step()
    assert rig.sent[-1] == ("mouse_up", "left")


def test_hold_time_sets_when_a_wheel_opens(monkeypatch):
    rig = Rig(monkeypatch)
    rig.engine.config.bindings["Y"].hold_after = 1.0
    rig.step("Y", seconds=0.9)
    assert not rig.engine._wheel_open
    rig.step("Y", seconds=0.2)
    assert rig.engine._wheel_open


def test_tapped_ctrl_does_not_turn_letters_into_shortcuts(monkeypatch):
    rig = Rig(monkeypatch, "keyboard")
    rig.engine.config.keyboard.bindings["DPAD_DOWN"].hold_after = 1.0
    rig.step("DPAD_DOWN", seconds=0.5)
    assert not rig.engine._ctrl_held
    rig.step("DPAD_DOWN", seconds=0.6)
    assert rig.engine._ctrl_held


def test_v8_gives_an_untouched_b_the_long_hold_and_keeps_a_custom_one():
    def load(b):
        return Config.from_dict({"version": 7, "keyboard": {"bindings": {"B": b}}}).keyboard.binding("B")
    old = load({"type": "key", "keys": ["backspace"], "repeat": False})
    assert (old.hold_after, old.repeat) == (2.5, True)
    assert load({"type": "key", "keys": ["delete"]}).hold_after == 0
    cfg = Config.defaults()
    cfg.keyboard.bindings["B"].hold_after = 1.2
    assert Config.from_dict(cfg.to_dict()).keyboard.binding("B").hold_after == 1.2


@pytest.mark.parametrize("stickiness, stays_until, leaves_by", [(0, 0.49, 0.51), (100, 0.94, 0.96)])
def test_wheel_stickiness_setting(monkeypatch, stickiness, stays_until, leaves_by):
    rig = Rig(monkeypatch, "keyboard")
    kb = rig.engine.config.keyboard
    kb.wheel_stickiness = stickiness
    assert Config.from_dict(rig.engine.config.to_dict()).keyboard.wheel_stickiness == stickiness
    rig.step(left=_at(0, 6))
    rig.step(left=_at(stays_until, 6))
    assert rig.engine._radial_index["left"] == 0
    rig.step(left=_at(leaves_by, 6))
    assert rig.engine._radial_index["left"] == 1


# --- custom wheels --------------------------------------------------------------------------

def test_custom_number_wheel_types_characters_and_keys(monkeypatch):
    rig = Rig(monkeypatch)
    slots = rig.engine.config.keyboard.numpad_left = ["A", "enter", "ctrl+c", *"0123456789" * 2]
    n = len(slots)
    rig.step("Y")
    for i in (0, 1, 2, n - 1):
        rig.step("Y", left=_at(i, n))
        rig.step("Y")
    assert rig.typed == "A9"
    assert rig.calls("tap_chord") == [([0x0D],), ([0x11, ord("C")],)]


@pytest.mark.parametrize("slots, played", [([], []), (["Ctrl+Z"], ["Ctrl+Z"])])
def test_empty_and_single_slot_macro_wheels(monkeypatch, slots, played):
    rig = Rig(monkeypatch)
    rig.engine.config.keyboard.macro_left = slots
    rig.step("X")
    rig.step("X", left=DOWN)
    rig.step()
    assert rig.played == played


def test_captured_keys_become_slots():
    from gamepad_macropad.win_input import slot_from_vks
    assert slot_from_vks([ord("7")]) == "7" and slot_from_vks([0x65]) == "5"
    assert slot_from_vks([0x0D]) == "enter" and slot_from_vks([0x20]) == "space"
    assert slot_from_vks([0xA0, ord("A")]) == "A" and slot_from_vks([ord("A")]) == "a"
    assert slot_from_vks([0xA2, ord("C")]) == "ctrl+c"
    assert slot_from_vks([0xA0]) == "shift" and slot_from_vks([0xFF]) == ""
