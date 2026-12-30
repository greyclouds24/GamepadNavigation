"""The conversion engine: gamepad state -> mouse motion, scrolling, actions.

One daemon thread owns the SDL reader and runs a fixed-rate loop
(``poll_hz``). Each tick it:

1. polls the pad and derives button press/release edges,
2. dispatches edges to the bound actions (keys, mouse buttons, macros, ...),
3. integrates the left stick into cursor motion and the right stick into
   vertical/horizontal wheel deltas (or arrow keys in arrows mode),
4. handles key auto-repeat for held bindings.

The UI thread only ever calls the small thread-safe API (``set_config``,
``set_enabled``, ``status`` ...).
"""

from __future__ import annotations

import logging
import math
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Callable

from . import keys, win_input
from .config import INPUT_MODES, RIGHT_STICK_MODES, Binding, Config
from .dictation import MicDictation
from .gamepad import GamepadReader, PadState
from .macros import MacroPlayer
from .radial import AIM_THRESHOLD, RELEASE_THRESHOLD, SIDES, select_side

log = logging.getLogger(__name__)

UiEvent = Callable[[str, dict], None]
WHEEL_DELTA = 120
_SMOOTH_SCROLL_INTERVAL = 1.0 / 60.0
_GAME_CLICK_GAP_S = 0.45  # longest pause between clicks of a triple click
_MIC_ARM_S = 0.40
# Holding a wheel button (numpad / macros) this long opens it; aiming a stick opens them at once.
_NUMPAD_HOLD_S = 0.25
# A stick must come back inside this before it is trusted again after a hold wheel.
_STICK_CENTERED = 0.25
_LAYER_SPECIALS = ("toggle_left_layer", "toggle_right_layer")
# App functions that still work while conversion is paused.
_PAUSED_SPECIALS = ("toggle_enabled", "toggle_input_mode", "toggle_number_mode", "toggle_right_stick_mode")
_SEND_ERROR_LOG_INTERVAL_S = 10.0
_RELEASE_RETRY_S = 0.25
# Post-deadzone stick fractions for the three-band response curve:
#   [0, _PRECISION_END)  precision band (scaled by precision_scale + response curve)
#   [_PRECISION_END, _FULL_SPEED_AT)  steep ramp from the precision ceiling to full speed
#   [_FULL_SPEED_AT, 1]  full speed
_PRECISION_END = 0.90
_FULL_SPEED_AT = 0.96
# Extra power on the outer rim so the last push snaps instead of easing in.
_RIM_EXPONENT = 2.4
# Right-stick scroll has no sub-rim slider; this is its precision-band ceiling.
SCROLL_PRECISION = 0.55
# Vibration patterns: (strength, milliseconds) pulses, strength 0 = pause between pulses.
_TICK = "tick"  # light feedback for macros and layer switches
RUMBLE_PATTERNS: dict[str, tuple[tuple[float, int], ...]] = {
    _TICK: ((0.35, 70),),
    "mouse": ((0.9, 220),),
    "keyboard": ((0.9, 180), (0.0, 140), (0.9, 180)),
    "game": ((0.9, 2500),),
}
_CARDINAL_DIRS = ("up", "right", "down", "left")


@dataclass(frozen=True)
class EngineStatus:
    running: bool = False
    connected: bool = False
    device_name: str = ""
    device_guid: str = ""
    is_controller: bool = True
    enabled: bool = True
    input_mode: str = "mouse"  # mouse | keyboard | game
    number_mode: bool = False
    wheel: str = ""  # hold wheel on screen: "" | numpad | macros
    right_stick_mode: str = "wheel"  # wheel | arrows (mouse mode)
    dictating: bool = False
    playing_macro: str | None = None
    pressed: frozenset[str] = frozenset()
    paddles: frozenset[str] = frozenset()  # rear paddles detected on this pad
    left_layer: int = 0
    right_layer: int = 0
    left_radial_index: int = -1
    left_radial_glyph: str = ""
    right_radial_index: int = -1
    right_radial_glyph: str = ""
    ctrl_held: bool = False
    lx: float = 0.0
    ly: float = 0.0
    rx: float = 0.0
    ry: float = 0.0
    error: str = ""


@dataclass
class _Held:
    """What we actually pressed for a button, so release always matches."""

    binding: Binding
    vks: list[int] = field(default_factory=list)
    mouse_button: str = ""
    pressed_at: float = 0.0
    next_repeat: float = 0.0
    hold_at: float = 0.0  # still only a tap; becomes a hold at this time


def _curve_magnitude(norm: float, accel: float, *, precision_scale: float = 1.0) -> float:
    """Map post-deadzone deflection [0,1] to output strength [0,1].

    - Under 90%: precision band — response curve scaled by ``precision_scale``
      (0 at center → ``precision_scale`` at 90%). Higher accel stays quieter
      longer, then climbs hard into the sub-rim ceiling.
    - 90%–96%: a much steeper rim than the precision band, from that ceiling
      up to full speed.
    - 96%+: full speed (1.0).
    """
    if norm >= _FULL_SPEED_AT:
        return 1.0
    slow = max(0.01, min(1.0, float(precision_scale)))
    exp = max(0.2, float(accel))
    if norm <= _PRECISION_END:
        t = norm / _PRECISION_END
        return slow * (t ** exp)
    # 90% → 96%: hang near the sub-rim ceiling, then snap to full speed.
    u = (norm - _PRECISION_END) / (_FULL_SPEED_AT - _PRECISION_END)
    blend = u ** (exp * _RIM_EXPONENT)
    return slow + (1.0 - slow) * blend


def shape_radial(
    x: float, y: float, deadzone: float, accel: float, *, precision_scale: float = 1.0,
) -> tuple[float, float, float]:
    """Radial deadzone + power curve. Returns (ux*m, uy*m, m) with m in [0,1]."""
    mag = math.hypot(x, y)
    if mag <= deadzone or mag == 0.0:
        return 0.0, 0.0, 0.0
    norm = min(1.0, (mag - deadzone) / (1.0 - deadzone))
    shaped = _curve_magnitude(norm, accel, precision_scale=precision_scale)
    return x / mag * shaped, y / mag * shaped, shaped


def _is_keyboard_action(binding: Binding) -> bool:
    if binding.type in ("key", "macro"):
        return True
    return binding.type == "special" and binding.special in _LAYER_SPECIALS


def shape_axis(
    v: float, deadzone: float, accel: float, *, precision_scale: float = 1.0,
) -> float:
    """Per-axis deadzone + power curve, sign preserved."""
    a = abs(v)
    if a <= deadzone:
        return 0.0
    norm = min(1.0, (a - deadzone) / (1.0 - deadzone))
    return math.copysign(_curve_magnitude(norm, accel, precision_scale=precision_scale), v)


def nearest_cardinal(x: float, y: float) -> str:
    """Round stick vector to nearest of up / right / down / left (SDL y+ down)."""
    # atan2(x, -y): 0 = up, then clockwise. ±45° boundaries between cardinals.
    angle = math.atan2(x, -y)
    sector = int(round(angle / (math.pi / 2.0))) % 4
    return _CARDINAL_DIRS[sector]


def _stick(state: PadState, side: str) -> tuple[float, float]:
    return (state.lx, state.ly) if side == "left" else (state.rx, state.ry)


class Engine:
    def __init__(self, cfg: Config, *, ui_event: UiEvent | None = None) -> None:
        self._cfg = cfg
        self._ui_event = ui_event or (lambda kind, data: None)
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._enabled = bool(cfg.start_enabled)
        self._status = EngineStatus()
        self._reader = GamepadReader(preferred_guid=cfg.preferred_device)
        self._player = MacroPlayer(on_state=self._on_macro_state)
        self._held: dict[str, _Held] = {}
        self._prev_buttons: frozenset[str] = frozenset()
        self._pressed_now: frozenset[str] = frozenset()
        self._interceptor: Callable[[str], bool] | None = None
        self._acc_x = 0.0
        self._acc_y = 0.0
        self._acc_v = 0.0
        self._acc_h = 0.0
        self._last_scroll_emit = 0.0
        self._rumble_request = ""
        self._rumble_name = ""                          # pattern being played
        self._rumble_pulses: list[tuple[float, int]] = []  # pulses still to play
        self._rumble_next = 0.0
        self._devices_cache: list = []
        self._release_requested = False
        self._rescan_requested = False
        self._number_mode = False
        self._left_layer = 0
        self._right_layer = 0
        # Presses eaten by the interceptor; ignored until the button is let go.
        self._swallowed: set[str] = set()
        # Releases Windows refused (an elevated window had focus); retried until they land.
        self._unreleased: list[_Held] = []
        self._next_release_retry = 0.0
        self._next_send_error_log = 0.0
        # Hold wheels: Y = numpad, X = macros (one at a time).
        self._wheel_button = ""
        self._wheel_kind = ""                 # numpad | macros
        self._wheel_since = 0.0
        self._wheel_delay = _NUMPAD_HOLD_S
        self._wheel_open = False
        self._wheel_ignore: set[str] = set()  # sticks already tilted when it was pressed
        self._muted_sticks: set[str] = set()  # sticks still tilted when it closed
        # Per-side aim state: glyph/index while armed, cleared on release-commit.
        self._radial_selection: dict[str, str] = {}
        self._radial_index: dict[str, int] = {}
        self._radial_armed: dict[str, bool] = {"left": False, "right": False}
        self._shift_held = False
        self._ctrl_held = False
        self._arrow_held: str | None = None
        self._arrow_next_repeat = 0.0
        self._mic = MicDictation()
        self._mic_armed = False
        self._pause_since: float | None = None
        self._back_clicks = 0
        self._last_back_click = 0.0
        self._mode_before_game = "mouse"

    # -- public API (any thread) ---------------------------------------------

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="engine", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)
        self._thread = None

    def set_config(self, cfg: Config) -> None:
        self._cfg = cfg
        if cfg.preferred_device != self._reader.preferred_guid:
            self._reader.reselect(cfg.preferred_device)

    @property
    def input_mode(self) -> str:
        return self._cfg.input_mode if self._cfg.input_mode in INPUT_MODES else "mouse"

    def set_input_mode(self, mode: str) -> None:
        mode = mode if mode in INPUT_MODES else "mouse"
        if mode == self._cfg.input_mode:
            return
        if mode == "game" and self.input_mode in ("mouse", "keyboard"):
            self._mode_before_game = self.input_mode
        self._request_release_all()
        self._stop_mic()
        self._cfg.input_mode = mode
        self._number_mode = False
        self._release_stick_arrow()
        self._left_layer = 0
        self._right_layer = 0
        self._clear_radial_state()
        self._ui_event("input_mode", {"mode": mode})
        self.rumble(mode)

    def toggle_input_mode(self) -> None:
        """Back, and the overlay button: mouse ↔ keyboard. Game mode is a triple click of Back."""
        if self.input_mode == "game":
            self.set_input_mode(self._mode_before_game)
        else:
            self.set_input_mode("keyboard" if self.input_mode == "mouse" else "mouse")

    def toggle_number_mode(self) -> None:
        if self.input_mode != "keyboard":
            return
        self._number_mode = not self._number_mode
        self._ui_event("number_mode", {"enabled": self._number_mode})

    @property
    def right_stick_mode(self) -> str:
        return self._cfg.right_stick_mode if self._cfg.right_stick_mode in RIGHT_STICK_MODES else "wheel"

    def set_right_stick_mode(self, mode: str) -> None:
        mode = "arrows" if mode == "arrows" else "wheel"
        if mode == self._cfg.right_stick_mode:
            return
        self._release_stick_arrow()
        self._acc_v = self._acc_h = 0.0
        self._cfg.right_stick_mode = mode
        self._ui_event("right_stick_mode", {"mode": mode})

    def toggle_right_stick_mode(self) -> None:
        if self.input_mode != "mouse":
            return
        self.set_right_stick_mode("arrows" if self.right_stick_mode == "wheel" else "wheel")
        self.rumble()

    @property
    def config(self) -> Config:
        return self._cfg

    @property
    def enabled(self) -> bool:
        return self._enabled

    def set_enabled(self, enabled: bool) -> None:
        enabled = bool(enabled)
        if enabled == self._enabled:
            return
        self._enabled = enabled
        if not enabled:
            self._request_release_all()
        self._ui_event("enabled", {"enabled": enabled})

    def toggle_enabled(self) -> None:
        self.set_enabled(not self._enabled)

    def set_button_interceptor(self, fn: Callable[[str], bool] | None) -> None:
        """Route button presses to ``fn`` (returns True to swallow) instead of actions."""
        self._interceptor = fn

    def stop_macros(self) -> None:
        self._player.stop()

    def play_macro(self, macro) -> bool:
        """Play a macro once (used by the UI's test button)."""
        return self._player.play(macro)

    def rumble(self, pattern: str = _TICK) -> None:
        """Ask the engine thread to vibrate the pad. Mode patterns win over light ticks."""
        if pattern != _TICK or not self._rumble_request:
            self._rumble_request = pattern

    def status(self) -> EngineStatus:
        with self._lock:
            return self._status

    def list_devices(self):
        """Devices seen by the engine thread (cached)."""
        with self._lock:
            return list(self._devices_cache)

    def request_rescan(self) -> None:
        """Ask the engine thread to re-enumerate gamepads."""
        self._rescan_requested = True

    def _request_release_all(self) -> None:
        self._release_requested = True

    # -- engine thread ----------------------------------------------------------

    def _run(self) -> None:
        error = ""
        try:
            self._reader.open()
        except Exception as exc:  # pragma: no cover - needs SDL failure
            log.exception("gamepad backend failed to start")
            error = f"Gamepad backend failed: {exc}"
            self._publish(error=error)
            return
        win_input.begin_high_res_timer(1)
        win_input.release_all_modifiers()
        self._mic.preload()
        last = time.perf_counter()
        next_tick = last
        last_devices = 0.0
        try:
            while not self._stop.is_set():
                cfg = self._cfg
                period = 1.0 / max(30, min(1000, int(cfg.poll_hz)))
                now = time.perf_counter()
                dt = min(0.1, max(1e-4, now - last))
                last = now

                if self._release_requested:
                    self._release_requested = False
                    self._release_everything()

                if self._rescan_requested:
                    self._rescan_requested = False
                    self._reader.request_rescan()
                state = self._reader.poll(cfg.trigger_threshold)
                if now - last_devices > 0.5:
                    last_devices = now
                    devices = self._reader.list_devices()
                    with self._lock:
                        self._devices_cache = devices

                if state is None:
                    if self._prev_buttons or self._held:
                        self._release_everything()
                        self._prev_buttons = frozenset()
                        self._swallowed.clear()
                    self._stop_mic()
                    self._pause_since = None
                    self._back_clicks = 0
                    self._publish(state=None)
                else:
                    self._tick(cfg, state, now, dt)
                    self._publish(state=state)

                self._rumble_tick(cfg, connected=state is not None, now=now)

                next_tick += period
                sleep_for = next_tick - time.perf_counter()
                if sleep_for > 0:
                    time.sleep(sleep_for)
                else:
                    next_tick = time.perf_counter()
        except Exception as exc:
            log.exception("engine loop crashed")
            error = f"Engine error: {exc}"
        finally:
            try:
                self._release_everything()
            finally:
                self._mic.shutdown()
                win_input.end_high_res_timer(1)
                self._reader.close()
                self._publish(state=None, error=error, stopped=True)

    def _publish(self, *, state: PadState | None, error: str = "", stopped: bool = False) -> None:
        info = self._reader.info
        status = EngineStatus(
            running=not stopped,
            connected=info is not None,
            device_name=info.name if info else "",
            device_guid=info.guid if info else "",
            is_controller=info.is_controller if info else True,
            enabled=self._enabled,
            input_mode=self.input_mode,
            number_mode=self._number_mode,
            wheel=self._wheel_kind if self._wheel_open else "",
            right_stick_mode=self.right_stick_mode,
            dictating=self._mic_armed,
            playing_macro=self._player.playing,
            pressed=state.buttons if state else frozenset(),
            paddles=self._reader.paddles,
            left_layer=self._left_layer,
            right_layer=self._right_layer,
            left_radial_index=self._radial_index.get("left", -1),
            left_radial_glyph=self._radial_selection.get("left", ""),
            right_radial_index=self._radial_index.get("right", -1),
            right_radial_glyph=self._radial_selection.get("right", ""),
            ctrl_held=self._ctrl_held,
            lx=state.lx if state else 0.0,
            ly=state.ly if state else 0.0,
            rx=state.rx if state else 0.0,
            ry=state.ry if state else 0.0,
            error=error,
        )
        with self._lock:
            self._status = status

    def _rumble_tick(self, cfg: Config, *, connected: bool, now: float) -> None:
        """Start a requested vibration pattern and play its pulses when they are due."""
        request, self._rumble_request = self._rumble_request, ""
        if not connected or not cfg.haptics:
            if self._rumble_name and connected:
                self._reader.rumble(0.0, 0.0, 0)
            self._rumble_name = ""
            self._rumble_pulses = []
            return
        if request and (request != _TICK or self._rumble_name in ("", _TICK)):
            self._rumble_name = request
            self._rumble_pulses = list(RUMBLE_PATTERNS[request])
            self._rumble_next = now
        if not self._rumble_name or now < self._rumble_next:
            return
        if not self._rumble_pulses:
            self._rumble_name = ""
            return
        strength, duration_ms = self._rumble_pulses.pop(0)
        self._reader.rumble(strength, strength, duration_ms)
        self._rumble_next = now + duration_ms / 1000.0

    # -- per tick -----------------------------------------------------------------

    def _tick(self, cfg: Config, state: PadState, now: float, dt: float) -> None:
        self._pressed_now = state.buttons
        newly_pressed = state.buttons - self._prev_buttons
        newly_released = self._prev_buttons - state.buttons
        self._prev_buttons = state.buttons
        self._swallowed &= state.buttons
        if self._unreleased and now >= self._next_release_retry:
            self._retry_releases(now)
        self._drain_mic()
        self._tick_menu_button(cfg, state, now)
        mode = self.input_mode
        keyboard = mode == "keyboard"
        game = mode == "game"

        for name in sorted(newly_pressed):
            if not game and self._intercepted(name):
                continue
            if name == "BACK" and self._game_mode_click(now):
                continue
            # Menu/Start is hold-to-dictate (short tap still runs its binding).
            if name == "START" and not game:
                continue
            if self._enabled and not game and self._wheel_press(cfg, name, state, now):
                continue
            self._dispatch_button(cfg, name, now, game=game, keyboard=keyboard)

        for name in sorted(newly_released):
            if name == self._wheel_button:
                self._wheel_release(cfg, state, now, keyboard=keyboard)
            self._release(name)

        # A press above may just have switched modes.
        mode = self.input_mode
        keyboard = mode == "keyboard"
        game = mode == "game"
        if game or not self._enabled:
            self._clear_radial_state()
            self._clear_wheel()
            self._release_stick_arrow()
            return

        state = self._wheel_tick(cfg, state, now)
        if self._wheel_open:
            self._release_stick_arrow()
            if keyboard:
                self._sync_modifiers()
            self._repeat(cfg, now)
            return

        if keyboard:
            self._release_stick_arrow()
            self._keyboard_tick(cfg, state, now)
            return

        self._repeat(cfg, now)
        self._pointer(cfg, state, dt)
        if self.right_stick_mode == "arrows":
            self._acc_v = self._acc_h = 0.0
            self._right_stick_arrows(cfg, state, now)
        else:
            self._release_stick_arrow()
            self._scroll(cfg, state, dt, now)

    def _intercepted(self, name: str) -> bool:
        """Offer a press to the UI (it stops macro recording). True if it was taken."""
        if self._interceptor is None:
            return False
        try:
            taken = self._interceptor(name)
        except Exception:
            log.exception("button interceptor failed")
            return False
        if taken:
            self._swallowed.add(name)
            if name == "START":
                self._pause_since = None
        return taken

    # -- hold wheels (numpad, macros) ---------------------------------------------------

    def _wheel_press(self, cfg: Config, name: str, state: PadState, now: float) -> bool:
        """Start holding ``name`` for its wheel. False if it is an ordinary button."""
        if name == cfg.keyboard.numpad_button:
            kind = "numpad"
        elif name == cfg.keyboard.macro_wheel_button:
            kind = "macros"
        else:
            return False
        if self._wheel_button:
            return True  # the other wheel is already held
        self._wheel_button = name
        self._wheel_kind = kind
        self._wheel_since = now
        self._wheel_delay = self._hold_after(cfg, name, _NUMPAD_HOLD_S)
        self._wheel_open = False
        # A stick already in use keeps doing its job until it is recentered.
        self._wheel_ignore = {s for s in SIDES if math.hypot(*_stick(state, s)) >= _STICK_CENTERED}
        return True

    def _wheel_release(self, cfg: Config, state: PadState, now: float, *, keyboard: bool) -> None:
        name, was_open = self._wheel_button, self._wheel_open
        if was_open:
            for side in SIDES:
                self._commit_side(side)
            # Don't let a stick that is still tilted jerk the cursor or type a letter.
            self._muted_sticks = {s for s in SIDES if math.hypot(*_stick(state, s)) >= _STICK_CENTERED}
        self._clear_wheel()
        if not was_open:  # a tap: run the button's normal action
            self._dispatch_button(cfg, name, now, game=False, keyboard=keyboard)

    def _wheel_tick(self, cfg: Config, state: PadState, now: float) -> PadState:
        """Drive the held wheel. Returns ``state`` with sticks it has claimed zeroed."""
        tilt = {s: math.hypot(*_stick(state, s)) for s in SIDES}
        centered = {s for s in SIDES if tilt[s] < _STICK_CENTERED}
        self._muted_sticks -= centered
        self._wheel_ignore -= centered
        claimed = set(self._muted_sticks)
        if self._wheel_button:
            free = [s for s in SIDES if s not in self._wheel_ignore]
            if not self._wheel_open and (
                now - self._wheel_since >= self._wheel_delay or any(tilt[s] >= AIM_THRESHOLD for s in free)
            ):
                self._wheel_open = True
                self._clear_radial_state()
                self._acc_x = self._acc_y = self._acc_v = self._acc_h = 0.0
            if self._wheel_open:
                wheels = cfg.keyboard.numpad_wheels() if self._wheel_kind == "numpad" else cfg.macro_wheels()
                for side in free:
                    self._tick_side(side, *_stick(state, side), items=wheels[side])
            claimed.update(free)
        if "left" in claimed:
            state = replace(state, lx=0.0, ly=0.0)
        if "right" in claimed:
            state = replace(state, rx=0.0, ry=0.0)
        return state

    def _clear_wheel(self) -> None:
        self._wheel_button = ""
        self._wheel_kind = ""
        self._wheel_open = False
        self._wheel_ignore = set()

    # -- actions --------------------------------------------------------------------

    def _input_failed(self, what: str, exc: Exception) -> None:
        """Log refused input sparingly: it can fail on every tick while an admin window has focus."""
        now = time.perf_counter()
        if now < self._next_send_error_log:
            return
        self._next_send_error_log = now + _SEND_ERROR_LOG_INTERVAL_S
        log.warning("%s failed: %s (Windows blocks input to windows running as administrator)", what, exc)

    def _retry_releases(self, now: float) -> None:
        self._next_release_retry = now + _RELEASE_RETRY_S
        pending, self._unreleased = self._unreleased, []
        for held in pending:
            self._send_release(held)

    def _send_release(self, held: _Held) -> None:
        try:
            if held.vks:
                win_input.chord_up(held.vks)
            if held.mouse_button:
                win_input.mouse_up(held.mouse_button)
        except OSError as exc:
            self._unreleased.append(held)
            self._input_failed("releasing a held button", exc)

    def _dispatch_button(
        self, cfg: Config, name: str, now: float, *, game: bool, keyboard: bool,
    ) -> None:
        binding = cfg.binding(name)
        if game:
            return
        if not self._enabled:
            if binding.type == "special" and binding.special in _PAUSED_SPECIALS:
                self._special(binding.special)
            return
        if keyboard:
            kb_binding = cfg.keyboard.binding(name)
            if _is_keyboard_action(kb_binding):
                self._press(name, kb_binding, now)
                return
            if binding.type == "special":
                self._press(name, binding, now)
            return
        self._press(name, binding, now)

    def _hold_after(self, cfg: Config, name: str, default: float) -> float:
        """The hold time set for ``name`` in the current mode, or ``default`` when it has none."""
        source = cfg.keyboard if self.input_mode == "keyboard" else cfg
        return source.binding(name).hold_after or default

    def _press(self, name: str, binding: Binding, now: float) -> None:
        kind = binding.type
        held = _Held(binding=binding, pressed_at=now)
        if binding.hold_after > 0 and kind in ("key", "mouse", "macro"):
            held.hold_at = now + binding.hold_after
        try:
            if kind == "key":
                vks = []
                for token in binding.keys:
                    try:
                        vks.append(keys.resolve_vk(token))
                    except KeyError:
                        log.warning("unknown key token %r in binding %s", token, name)
                if vks and held.hold_at:
                    win_input.tap_chord(vks)
                elif vks:
                    win_input.chord_down(vks)
                    held.vks = vks
            elif kind == "mouse":
                button = binding.button if binding.button in win_input.MOUSE_BUTTONS else "left"
                if held.hold_at:
                    win_input.click(button)
                else:
                    win_input.mouse_down(button)
                    held.mouse_button = button
            elif kind == "double_click":
                button = binding.button if binding.button in win_input.MOUSE_BUTTONS else "left"
                win_input.click(button, 2)
            elif kind == "text":
                text = binding.text
                if text:
                    threading.Thread(target=self._type_text, args=(text,), daemon=True).start()
            elif kind == "macro":
                macro = self._cfg.macros.get(binding.macro)
                if macro is None:
                    log.warning("binding %s refers to missing macro %r", name, binding.macro)
                elif self._player.play(
                    macro, held=None if held.hold_at else (lambda n=name: n in self._pressed_now),
                ):
                    self.rumble()
            elif kind == "special":
                self._special(binding.special)
        except OSError as exc:
            self._input_failed(f"action for {name}", exc)
        if binding.repeat and (held.vks or held.mouse_button):
            held.next_repeat = now + max(0.05, self._cfg.repeat_delay_ms / 1000.0)
        self._held[name] = held

    def _release(self, name: str) -> None:
        held = self._held.pop(name, None)
        if held is not None:
            self._send_release(held)

    def _start_holds(self, cfg: Config, now: float) -> None:
        """Turn taps whose button has now been down long enough into real holds."""
        for name, held in list(self._held.items()):
            if not held.hold_at or now < held.hold_at:
                continue
            held.hold_at = 0.0
            binding = held.binding
            if binding.type == "macro":
                macro = cfg.macros.get(binding.macro)
                if macro is not None and macro.loop_while_held:
                    self._player.play(macro, held=lambda n=name: n in self._pressed_now)
                continue
            # Press it again, this time without letting go.
            self._press(name, replace(binding, hold_after=0.0), now)
            again = self._held[name]
            if again.next_repeat:
                again.next_repeat = now + 1.0 / max(1.0, float(cfg.repeat_rate_hz))

    def _repeat(self, cfg: Config, now: float) -> None:
        self._start_holds(cfg, now)
        interval = 1.0 / max(1.0, float(cfg.repeat_rate_hz))
        for held in self._held.values():
            if not held.next_repeat or now < held.next_repeat:
                continue
            held.next_repeat = now + interval
            try:
                if held.vks:
                    win_input.key_down(held.vks[-1])
                elif held.mouse_button:
                    win_input.mouse_up(held.mouse_button)
                    win_input.mouse_down(held.mouse_button)
            except OSError as exc:
                self._input_failed("repeat", exc)

    def _special(self, which: str) -> None:
        if which == "toggle_enabled":
            # In keyboard mode the pause control toggles number mode instead.
            if self.input_mode == "keyboard":
                self.toggle_number_mode()
            else:
                self.set_enabled(not self._enabled)
        elif which == "toggle_input_mode":
            self.toggle_input_mode()
        elif which == "toggle_number_mode":
            self.toggle_number_mode()
        elif which == "toggle_right_stick_mode":
            self.toggle_right_stick_mode()
        elif which == "toggle_left_layer":
            if self.input_mode == "keyboard":
                self._left_layer = 1 - self._left_layer
                self._clear_side("left")
                self.rumble()
        elif which == "toggle_right_layer":
            if self.input_mode == "keyboard":
                self._right_layer = 1 - self._right_layer
                self._clear_side("right")
                self.rumble()
        elif which == "open_settings":
            self._ui_event("open_settings", {})
        elif which == "toggle_overlay":
            self._ui_event("toggle_overlay", {})
        elif which == "stop_macros":
            self._player.stop()

    def _keyboard_tick(self, cfg: Config, state: PadState, now: float) -> None:
        self._sync_modifiers()
        self._repeat(cfg, now)

        # Dual always-on wheels: aim at ≥95%, type the aimed glyph on release.
        self._tick_side("left", state.lx, state.ly, self._left_layer)
        self._tick_side("right", state.rx, state.ry, self._right_layer)

    def _tick_side(self, side: str, x: float, y: float, layer: int = 0,
                   *, items: tuple[str, ...] | None = None) -> None:
        mag = math.hypot(x, y)
        sel = select_side(
            side, x, y, layer=layer, number_mode=self._number_mode, items=items,
            layers=self._cfg.keyboard.layers_for(side),
            current=self._radial_index.get(side),
            stickiness=self._cfg.keyboard.wheel_stickiness,
        )
        if sel is not None:
            self._radial_selection[side] = sel.glyph
            self._radial_index[side] = sel.index
            self._radial_armed[side] = True
            return
        if mag < RELEASE_THRESHOLD:
            self._commit_side(side)

    def _commit_side(self, side: str) -> None:
        """Type the glyph (or play the macro) ``side`` is aimed at, if any."""
        glyph = self._radial_selection.get(side, "") if self._radial_armed.get(side) else ""
        self._clear_side(side)
        if not glyph:
            return
        if self._wheel_open and self._wheel_kind == "macros":
            macro = self._cfg.macros.get(glyph)
            if macro is not None and self._player.play(macro):
                self.rumble()
        elif self._wheel_open:
            self._emit_slot(glyph)
        else:
            self._emit_char(glyph)

    def _clear_side(self, side: str) -> None:
        self._radial_selection.pop(side, None)
        self._radial_index.pop(side, None)
        self._radial_armed[side] = False

    def _clear_radial_state(self) -> None:
        self._radial_selection.clear()
        self._radial_index.clear()
        self._radial_armed = {"left": False, "right": False}

    def _emit_char(self, glyph: str) -> None:
        ch = glyph
        if len(ch) == 1 and ch.isalpha():
            ch = ch.upper() if self._shift_held else ch.lower()
        if self._ctrl_held and len(ch) == 1 and ch.isalpha():
            try:
                # Ctrl is already held by the controller binding, so the letter alone completes the chord.
                win_input.tap_key(keys.resolve_vk(ch.lower()))
            except (KeyError, OSError) as exc:
                self._input_failed(f"ctrl+{ch}", exc)
            return
        self._type_text(ch)

    def _emit_slot(self, slot: str) -> None:
        """Type a number wheel slot: a character exactly as shown, or a key combination."""
        if len(slot) == 1:
            if self._ctrl_held and slot.isalpha():
                self._emit_char(slot)
            else:
                self._type_text(slot.upper() if self._shift_held else slot)
            return
        try:
            win_input.tap_chord([keys.resolve_vk(token) for token in slot.split("+")])
        except (KeyError, OSError) as exc:
            self._input_failed(f"key {slot}", exc)

    def _type_text(self, text: str) -> None:
        try:
            win_input.type_text(text)
        except OSError as exc:
            self._input_failed("typing", exc)

    def _release_everything(self) -> None:
        for name in list(self._held):
            self._release(name)
        self._held.clear()
        self._clear_radial_state()
        self._clear_wheel()
        self._muted_sticks.clear()
        self._release_stick_arrow()
        self._shift_held = False
        self._ctrl_held = False
        self._player.stop()
        self._stop_mic()
        self._acc_x = self._acc_y = self._acc_v = self._acc_h = 0.0
        win_input.release_all_modifiers()

    def _on_macro_state(self, name: str | None) -> None:
        self._ui_event("macro", {"name": name})

    def _game_mode_click(self, now: float) -> bool:
        """Count quick Back presses; the third enters or leaves game mode. True if this was it.

        The first two still run Back's own action straight away. With the default
        binding they switch mouse / keyboard and back again, so nothing is lost.
        """
        self._back_clicks = self._back_clicks + 1 if now - self._last_back_click <= _GAME_CLICK_GAP_S else 1
        self._last_back_click = now
        if self._back_clicks < 3:
            return False
        self._back_clicks = 0
        self.set_input_mode(self._mode_before_game if self.input_mode == "game" else "game")
        return True

    def _tick_menu_button(self, cfg: Config, state: PadState, now: float) -> None:
        """Menu: hold dictates, a short tap runs its binding (mouse / keyboard mode)."""
        start = "START" in state.buttons and "START" not in self._swallowed
        if self.input_mode == "game":
            self._stop_mic()
            self._pause_since = None
            return
        if start:
            if self._pause_since is None:
                self._pause_since = now
            elif self._enabled and not self._mic_armed and (
                now - self._pause_since >= self._hold_after(cfg, "START", _MIC_ARM_S)
            ):
                self._mic_armed = True
                self._mic.set_listening(True)
            return
        if self._pause_since is not None and not self._mic_armed:
            self._fire_start_tap(cfg, now)
        self._pause_since = None
        if self._mic_armed:
            self._stop_mic()

    def _sync_modifiers(self) -> None:
        shift = False
        ctrl = False
        for held in self._held.values():
            if held.binding.type != "key" or held.hold_at:
                continue
            tokens = {token.lower() for token in held.binding.keys}
            if tokens & {"shift", "lshift", "rshift"}:
                shift = True
            if tokens & {"ctrl", "control", "lctrl", "rctrl"}:
                ctrl = True
        self._shift_held = shift
        self._ctrl_held = ctrl

    def _fire_start_tap(self, cfg: Config, now: float) -> None:
        """A short Menu press runs the keyboard binding, or the mouse-mode binding."""
        if self.input_mode == "keyboard":
            kb_binding = cfg.keyboard.binding("START")
            if _is_keyboard_action(kb_binding):
                self._press("START", kb_binding, now)
                self._release("START")
                return
        binding = cfg.binding("START")
        if not self._enabled:
            if binding.type == "special" and binding.special in _PAUSED_SPECIALS:
                self._special(binding.special)
            return
        if self.input_mode == "keyboard" and binding.type != "special":
            return
        self._press("START", binding, now)
        self._release("START")

    def _stop_mic(self) -> None:
        if not self._mic_armed and not self._mic.listening:
            self._mic_armed = False
            return
        self._mic_armed = False
        self._mic.set_listening(False)

    def _drain_mic(self) -> None:
        for note in self._mic.drain_notes():
            self._ui_event("mic", {"message": note})
        for phrase in self._mic.drain_text():
            spoken = phrase[:1].upper() + phrase[1:]
            self._type_text(spoken + " ")

    # -- sticks -----------------------------------------------------------------------

    def _pointer(self, cfg: Config, state: PadState, dt: float) -> None:
        p = cfg.pointer
        ux, uy, mag = shape_radial(
            state.lx, state.ly, p.deadzone, p.acceleration, precision_scale=p.precision_scale,
        )
        if mag == 0.0:
            self._acc_x = self._acc_y = 0.0
            return
        speed = p.speed
        if p.invert_y:
            uy = -uy
        self._acc_x += ux * speed * dt
        self._acc_y += uy * speed * dt
        dx = int(self._acc_x)
        dy = int(self._acc_y)
        if dx or dy:
            self._acc_x -= dx
            self._acc_y -= dy
            try:
                win_input.move_relative(dx, dy)
            except OSError as exc:
                self._input_failed("mouse move", exc)

    def _scroll(self, cfg: Config, state: PadState, dt: float, now: float) -> None:
        s = cfg.scroll
        v = shape_axis(state.ry, s.deadzone, s.acceleration, precision_scale=SCROLL_PRECISION)
        h = (
            shape_axis(state.rx, s.deadzone, s.acceleration, precision_scale=SCROLL_PRECISION)
            if s.horizontal_enabled else 0.0
        )
        if v == 0.0 and h == 0.0:
            self._acc_v = self._acc_h = 0.0
            return
        # Stick up (negative SDL y) scrolls up (positive wheel delta).
        v_dir = 1.0 if s.invert_vertical else -1.0
        h_dir = -1.0 if s.invert_horizontal else 1.0
        self._acc_v += v * v_dir * s.speed * WHEEL_DELTA * dt
        self._acc_h += h * h_dir * s.horizontal_speed * WHEEL_DELTA * dt

        if s.smooth:
            if now - self._last_scroll_emit < _SMOOTH_SCROLL_INTERVAL:
                return
            self._last_scroll_emit = now
            dv = int(self._acc_v)
            dh = int(self._acc_h)
        else:
            dv = int(self._acc_v / WHEEL_DELTA) * WHEEL_DELTA
            dh = int(self._acc_h / WHEEL_DELTA) * WHEEL_DELTA
        if dv:
            self._acc_v -= dv
        if dh:
            self._acc_h -= dh
        try:
            if dv:
                win_input.wheel(dv)
            if dh:
                win_input.hwheel(dh)
        except OSError as exc:
            self._input_failed("scroll", exc)

    def _right_stick_arrows(self, cfg: Config, state: PadState, now: float) -> None:
        """Map right stick to arrow keys, snapping to the nearest cardinal."""
        deadzone = cfg.scroll.deadzone
        mag = math.hypot(state.rx, state.ry)
        direction = nearest_cardinal(state.rx, state.ry) if mag > deadzone else None
        if direction != self._arrow_held:
            self._release_stick_arrow()
            if direction is not None:
                self._press_stick_arrow(direction, now)
            return
        if direction is None or now < self._arrow_next_repeat:
            return
        interval = 1.0 / max(1.0, float(cfg.repeat_rate_hz))
        self._arrow_next_repeat = now + interval
        try:
            win_input.key_down(keys.resolve_vk(direction))
        except (KeyError, OSError) as exc:
            self._input_failed(f"arrow {direction}", exc)

    def _press_stick_arrow(self, direction: str, now: float) -> None:
        try:
            win_input.key_down(keys.resolve_vk(direction))
            self._arrow_held = direction
            self._arrow_next_repeat = now + max(0.05, self._cfg.repeat_delay_ms / 1000.0)
        except (KeyError, OSError) as exc:
            self._input_failed(f"arrow {direction}", exc)
            self._arrow_held = None

    def _release_stick_arrow(self) -> None:
        direction = self._arrow_held
        if direction is None:
            return
        self._arrow_held = None
        self._arrow_next_repeat = 0.0
        try:
            win_input.key_up(keys.resolve_vk(direction))
        except (KeyError, OSError) as exc:
            self._input_failed(f"releasing arrow {direction}", exc)
