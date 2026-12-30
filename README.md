# Gamepad Macropad

Turn any gamepad into a mouse and a macro pad. A small always-on-top overlay
converts controller input for as long as it is open:

| Control | Does |
|---|---|
| **Left stick** | Moves the mouse cursor (dead zone, response curve and speed are tunable) |
| **Right stick** | Scroll wheel by default (up/down vertical, left/right horizontal). **Settings -> Sticks** or the overlay's right-click menu switches it to **arrows mode**, which snaps the stick to up/down/left/right arrow keys |
| **Every other button** | A key / hotkey, a mouse button, a double click, typed text, a recorded macro, or an app function |

Works with anything SDL2 recognizes as a game controller (Xbox, PlayStation,
Switch Pro, 8BitDo, most generic USB/Bluetooth pads). Unrecognized joysticks
fall back to an Xbox-style button order. Windows only.

Inspired by [JoyType](inspiration/JoyType-main) (Joy-Con / IINE -> desktop input).

## Default bindings

| Button | Action | Button | Action |
|---|---|---|---|
| A | Left mouse button (hold to drag) | LB | Ctrl (held) |
| B | Right mouse button | RB | Shift (held) |
| X | Tap: middle mouse button. Hold: macro wheel | LT | Esc |
| Y | Tap: double click. Hold: numpad wheel | RT | Enter |
| Left stick click | Mouse 4 (back) | Right stick click | Mouse 5 (forward) |
| D-pad | Arrow keys (auto-repeat) | Back / View | Switch mouse / keyboard |
| Start / Menu | Open settings | Guide | Number mode (keyboard mode) |
| Rear paddles | nothing | | |

**Rear paddles** appear in the button lists once the controller reports them. Pads
SDL knows (Joy-Con SL/SR, for example) list them on connect; other extra buttons
are listed the first time you press them. Pads in XInput mode usually cannot
report paddles at all: the pad itself makes them copy another button.

**Numpad wheel:** in mouse or keyboard mode, hold **Y**. The left stick picks
`0`-`9`, the right stick picks `+ - * / = . , ( ) %`. Let the stick go (or let go
of Y) to type the character.

**Macro wheel:** hold **X** the same way to pick one of the ready-made macros:
Mouse 4, Mouse 5, Ctrl+Z, Ctrl+Y, Ctrl+W, Ctrl+T, Scroll up, Scroll down, Ctrl -
and Ctrl +. They are also in **Settings -> Macros**, bound to no button.

**Changing the wheels:** in **Settings -> Wheels** you can add, change, remove and
reorder the slots of the macro wheel (any macro) and the number wheel (press the key
you want). There is no limit on the number of slots. Either
wheel can be moved to another button or turned off in **Settings -> Wheels**.

**Game mode:** triple-click **Back / View** to enter game mode, and triple-click it
again to leave (back to whichever of mouse or keyboard you came from). In game mode
the app injects nothing, so the pad is a normal controller. A single click of Back
switches mouse ↔ keyboard.

**Hiding the controller:** with [HidHide](https://github.com/nefarius/HidHide) installed,
other programs cannot open the controller in mouse and keyboard mode, only in game mode or
while the macropad is paused or closed. A program that already had the controller open keeps
it until that program restarts, or the controller is turned off and on while the macropad
is in mouse or keyboard mode. Turn it off in **Settings -> General**.
Replug the controller once after installing HidHide.

**Mic:** in mouse or keyboard mode, hold **Menu** (the small button on the right)
to dictate through the default microphone. Speech is typed as you talk. A short
tap of Menu still opens settings. The recognizer is [Vosk](https://alphacephei.com/vosk/)
(offline); the first hold downloads a small English model.

**Keyboard mode** (dual always-on radials): Back / View switches back to mouse mode.
Both sticks drive a 6-letter wheel at all times — push past **95%** deflection to
aim a sector, then release toward center to type it. A selection holds a little past
its border, so a small wobble does not jump to the next character; **Wheel stickiness** in
**Settings -> Wheels** sets how firmly. Stick clicks swap each side’s
letter layer. Defaults: left `T H N R S L` / alt `G Y P B W ?`; right `D C U M F V`
/ alt `K J X Q Z !`. Letter assortments are editable in **Settings → Wheels**
(every consonant plus `?` and `!` must appear exactly once). Vowels are on the
shoulders/triggers (LB=A, LT=E, RB=I, RT=O); A=space, B=backspace, D-pad ↑=`.`,
←=`,`. Guide toggles number mode.

**Vibration** tells you which mode you are in: one buzz for mouse, two for
keyboard, one long 2.5 second buzz for game. Turn it off in **Settings -> General**.

Change any of these in **Settings -> Buttons** and **Settings -> Keyboard**.

## Run from source

Requires Python 3.10+ on Windows.

```bat
py -3 -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python main.py
```

## Build the executable

```bat
build_exe.bat
```

produces `dist\GamepadMacropad.exe`, a single windowless executable. Double
click it to show the overlay; close the overlay (or right-click -> Quit) to
stop converting input.

## Using the overlay

- The dot shows state: green = converting, yellow = paused, grey = no
  controller, red = recording a macro / error.
- **Mouse / Keyboard / Game** switch modes, **Pause** stops and resumes the
  macropad, **123** (keyboard mode) switches letters and numbers.
- `–` minimizes to the taskbar like any other app and the macropad keeps working;
  click its taskbar button to bring it back. `□` shrinks the overlay to a small
  label, `✕` quits. Drag the overlay anywhere; position, opacity and
  compact state are remembered.
- Right-click the overlay for the same commands.

## Recording macros

1. Open **Settings -> Macros** (or pick *Play macro -> Record new...* when
   editing a button) and press **Record**.
2. After a 3 second countdown, everything you type, click and scroll in any
   application is recorded. Optionally record mouse positions so clicks replay
   at the same screen spots.
3. Press **any controller button** or the **Stop** button to finish. Review the
   steps (delete some, add waits or typed text), set playback speed, and save.
4. Bind the macro to a button in **Settings -> Buttons** or **Keyboard**.

Macros always release any keys they pressed when they finish or are stopped.
A playing macro is never re-recorded, and recording ignores clicks on the
app's own windows.

## Key / hotkey bindings

Pick *Key / hotkey*, then either type the keys (`ctrl+shift+s`, `f5`,
`volumeup`, `win+d`) or click **Press keys...** and press the combination on
your keyboard. Keys are held for as long as the controller button is held, so
a bumper bound to `shift` works like a real modifier alongside the stick
cursor and face-button clicks. Enable auto-repeat for things like arrows.

## Hold time

Every key, mouse button and macro binding has a **Counts as a hold after** slider
(double-click the button's row in Settings). Until then a press is a single tap.
0 holds right away. For the wheel buttons and Menu it sets how long until the wheel
opens or dictation starts. By default B in keyboard mode deletes once per press and
only keeps deleting after 2.5 seconds; every other button is 0.

## Configuration

Settings are saved automatically to
`%LOCALAPPDATA%\GamepadMacropad\config.json`. If a `config.json` exists next
to the executable it is used instead (portable mode). Logs go to
`%LOCALAPPDATA%\GamepadMacropad\gamepad_macropad.log`.

## Project layout

```
main.py                     entry point (also used by PyInstaller)
gamepad_macropad/
  app.py                    wiring: config + engine + Tk windows
  engine.py                 fixed-rate loop: sticks -> cursor/scroll, buttons -> actions
  gamepad.py                pygame-ce / SDL GameController reader, hotplug, fallback mapping
  macros.py                 macro recorder (LL hooks) and player
  win_input.py              SendInput: keys, mouse, vertical + horizontal wheel, text
  win_hooks.py              WH_KEYBOARD_LL / WH_MOUSE_LL session, hotkey chord capture
  keys.py                   key token <-> virtual-key tables
  config.py                 dataclasses, defaults, JSON persistence
  ui/                       overlay, settings, binding + macro dialogs (tkinter)
tests/                      unit tests for the pure logic
gamepad_macropad.spec       PyInstaller spec
```

## Tests

```bat
.venv\Scripts\python -m pytest tests
```
