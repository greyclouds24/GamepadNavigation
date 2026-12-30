"""Controller hiding, with the HidHide command line replaced by a fake."""

import json
import time

import pytest

from gamepad_macropad import hidhide

GUID = "0300fa6737350000bd10000000017801"
PAD = "HID\\VID_3537&PID_10BD&IG_01\\A&1&0&0000"
BASE = "USB\\VID_3537&PID_10BD\\7&1&0&1"


def _listing(*devices):
    return json.dumps([{"devices": [
        {"present": present, "gamingDevice": gaming, "deviceInstancePath": path,
         "baseContainerDeviceInstancePath": BASE} for path, present, gaming in devices]}])


@pytest.fixture
def driver(monkeypatch, tmp_path):
    class Driver:
        hidden, calls, fail, once, pad = set(), [], 0, False, PAD

        def cli(self, *args):
            self.calls.append(args)
            if self.fail:
                self.fail -= 1
                raise OSError("busy")
            if args == ("--dev-gaming",):
                return _listing((self.pad, True, True))
            for flag, value in zip(args, args[1:]):
                if flag == "--dev-hide":
                    self.hidden.add(value)
                elif flag == "--dev-unhide":
                    self.hidden.discard(value)
            return ""

    d = Driver()
    d.hidden, d.calls = set(), []
    monkeypatch.setattr(hidhide, "_cli", d.cli)
    monkeypatch.setattr(hidhide, "available", lambda: True)
    monkeypatch.setattr(hidhide.sys, "frozen", True, raising=False)
    monkeypatch.setattr(hidhide, "app_data_dir", lambda: tmp_path)
    monkeypatch.setattr(hidhide, "start_guard", lambda: None)
    monkeypatch.setattr(hidhide, "_with_parents", lambda path, base: [path, base])
    monkeypatch.setattr(hidhide, "_set_run_once", lambda on: setattr(d, "once", on))
    monkeypatch.setattr(hidhide, "_RETRY_S", 0.01)
    return d


def _until(check):
    end = time.monotonic() + 2
    while not check() and time.monotonic() < end:
        time.sleep(0.005)
    assert check()


def test_matches_only_the_present_pad_over_usb_or_bluetooth():
    assert hidhide.usb_ids(GUID) == ("3537", "10BD")
    assert hidhide.usb_ids("") is None and hidhide.usb_ids("0" * 32) is None
    other = "HID\\VID_045E&PID_0B20&IG_00\\1"
    text = _listing((PAD, True, True), (PAD + "x", False, True), (PAD + "y", True, False), (other, True, True))
    assert hidhide.match_devices(text, GUID) == [(PAD, BASE)]
    bluetooth = "HID\\{00001124-0000-1000-8000-00805F9B34FB}_VID&00023537_PID&10BD\\1"
    assert hidhide.match_devices(_listing((bluetooth, True, True)), GUID) == [(bluetooth, BASE)]


def test_follows_mode_and_shows_again_on_exit(driver):
    hider = hidhide.ControllerHider()
    hider.update(hide=True, guid=GUID)
    _until(lambda: driver.hidden == {PAD, BASE} and driver.once)
    hider.update(hide=False, guid=GUID)
    _until(lambda: not driver.hidden and not driver.once)
    hider.update(hide=True, guid=GUID)
    _until(lambda: driver.hidden)
    hider.close()
    assert not driver.hidden and not driver.once and not hidhide._state_path().exists()


def test_stays_hidden_while_disconnected_and_covers_a_new_path(driver):
    hider = hidhide.ControllerHider()
    hider.update(hide=True, guid=GUID)
    _until(lambda: driver.hidden == {PAD, BASE})
    driver.calls.clear()
    hider.update(hide=True, guid="")
    time.sleep(0.05)
    assert driver.hidden == {PAD, BASE} and not driver.calls
    driver.pad = PAD + "-other-slot"
    hider.update(hide=True, guid=GUID)
    _until(lambda: driver.hidden == {PAD, driver.pad, BASE})
    assert not any("--dev-unhide" in call for call in driver.calls)  # never visible in between
    hider.close()
    assert not driver.hidden


def test_a_known_pad_is_hidden_before_it_connects(driver):
    first = hidhide.ControllerHider()
    first.update(hide=True, guid=GUID)
    _until(lambda: driver.hidden)
    first.close()
    second = hidhide.ControllerHider()
    second.update(hide=True, guid="")
    _until(lambda: driver.hidden == {PAD, BASE})
    second.close()
    assert not driver.hidden


def test_leftovers_from_a_crash_are_shown(driver):
    hidhide._hide(GUID)
    assert driver.hidden
    hider = hidhide.ControllerHider()
    hider.update(hide=False, guid="")
    _until(lambda: not driver.hidden)
    hider.close()


def test_a_busy_driver_is_retried(driver):
    hider = hidhide.ControllerHider()
    driver.fail = 3
    hider.update(hide=True, guid=GUID)
    _until(lambda: driver.hidden == {PAD, BASE})
    hider.close()
    assert not driver.hidden
