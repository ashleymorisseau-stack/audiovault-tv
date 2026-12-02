"""Tests for the "Stay on this channel" toggle (Ashley, 2026-12-02).

The toggle stops Audio Vault TV switching channels by itself —
when a channel finishes, when an auto-advance was already
scheduled, when an auto-advanced channel turns out empty, and
when the Live TV fallback would have started because nothing
local was available. It must NOT stop the series playing in
order inside the channel, and it must NOT stop Ashley changing
channels herself.

main.py needs wx, which is not installed on this machine, so the
test stubs wx and the three unconditional local imports, then
builds a PlayerFrame without running __init__ (no window, no
NVDA, no sound) and calls the real methods on it with fake
labels, buttons, player, playlist, channels and logger.

Run: python3 test_stay_toggle.py
"""
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))


class _Dummy:
    """Anything-attribute object: returns itself, is callable."""

    def __init__(self, *args, **kwargs):
        pass

    def __call__(self, *args, **kwargs):
        return _Dummy()

    def __getattr__(self, name):
        return _Dummy()

    def __bool__(self):
        return True


def _install_stubs():
    wx = types.ModuleType("wx")
    wx.Frame = object

    def _module_getattr(name):
        return _Dummy()

    wx.__getattr__ = _module_getattr
    sys.modules["wx"] = wx
    for name in ("playlist_manager", "channel_manager", "player_logger"):
        mod = types.ModuleType(name)
        setattr(mod, "PlaylistManager", _Dummy)
        setattr(mod, "ChannelManager", _Dummy)
        setattr(mod, "PlayerLogger", _Dummy)
        sys.modules[name] = mod


_install_stubs()
import main  # noqa: E402


class _Label:
    def __init__(self):
        self.text = ""

    def SetLabel(self, text):
        self.text = text


class _Button:
    def __init__(self, label=""):
        self.label = label

    def SetLabel(self, label):
        self.label = label


class _MenuItem:
    def __init__(self, label=""):
        self.label = label

    def SetItemLabel(self, label):
        self.label = label


class _Logger:
    def __init__(self):
        self.entries = []

    def __getattr__(self, name):
        def _log(*args, **kwargs):
            self.entries.append((name, args))

        return _log


class _FakePlayer:
    def __init__(self):
        self.is_playing = True

    def get_position(self):
        return 120

    def is_busy(self):
        return False

    def music_ended(self):
        return True

    def stop(self):
        self.is_playing = False


class _FakePlaylist:
    def __init__(self, current="S07E01.mp3"):
        self._current = current
        self.next_file_calls = 0

    def get_current(self):
        return self._current

    def get_current_file_name(self):
        return "S07E01.mp3"

    def get_current_folder_name(self):
        return "Young Sheldon"

    def next_file(self):
        self.next_file_calls += 1
        return False  # last file in the channel


class _FakeChannels:
    def __init__(self):
        self.current_channel = "Young Sheldon"
        self.channels = {"Young Sheldon": {}, "Classic Doctor Who": {}}
        self.next_channel_calls = 0

    def next_channel(self):
        self.next_channel_calls += 1
        self.current_channel = "Classic Doctor Who"
        return "Classic Doctor Who"

    def get_channel_list(self):
        return sorted(self.channels.keys())


def _make_frame(tmpdir=None):
    """A PlayerFrame with no window: real toggle methods, fake UI."""
    frame = object.__new__(main.PlayerFrame)
    frame._stay_on_channel = False
    frame._samantha_off = False
    frame.status_label = _Label()
    frame.position_label = _Label()
    frame.stay_button = _Button("Stay on this channel: off")
    frame._stay_menu_item = _MenuItem("Stay on This Channel: Off")
    frame.logger = _Logger()
    frame.spoken = []
    frame._answer_in_samantha_voice = lambda text, *a, **k: frame.spoken.append(text)
    frame._save_current_channel_state = lambda *a, **k: None
    frame.is_switching_channels = False
    frame._advance_attempts = 0
    frame._livetv_fallback_in_progress = False
    frame.livetv_process = None
    if tmpdir is not None:
        main.__file__ = str(Path(tmpdir) / "main.py")
    return frame


class TestStayToggle(unittest.TestCase):
    def setUp(self):
        self._orig_file = main.__file__
        self._orig_livetv = main.LIVETV_AVAILABLE

    def tearDown(self):
        main.__file__ = self._orig_file
        main.LIVETV_AVAILABLE = self._orig_livetv

    def test_default_is_off(self):
        """No config.ini at all: the toggle starts off, so the app
        behaves exactly as it does now until Ashley turns it on."""
        with tempfile.TemporaryDirectory() as tmp:
            frame = _make_frame(tmp)
            self.assertFalse(frame._stay_on_channel_saved())

    def test_toggle_flips_and_persists(self):
        """Pressing the toggle turns it on, saves it to config.ini,
        and the label says on; pressing again turns it off."""
        with tempfile.TemporaryDirectory() as tmp:
            frame = _make_frame(tmp)
            frame._toggle_stay_on_channel()
            self.assertTrue(frame._stay_on_channel)
            self.assertEqual(frame.stay_button.label,
                             "Stay on this channel: on")
            self.assertEqual(frame._stay_menu_item.label,
                             "Stay on This Channel: On\tCtrl+Shift+C")
            self.assertIn("Staying on this channel, Ashley",
                          frame.spoken[-1])
            # A fresh read of the same config.ini sees "on".
            self.assertTrue(frame._stay_on_channel_saved())
            self.assertIn("stay_on_channel = True",
                          Path(tmp, "config.ini").read_text())
            frame._toggle_stay_on_channel()
            self.assertFalse(frame._stay_on_channel)
            self.assertEqual(frame.stay_button.label,
                             "Stay on this channel: off")
            self.assertTrue(frame._stay_on_channel_saved() is False)
            self.assertIn("Stay on this channel is off, Ashley",
                          frame.spoken[-1])

    def test_update_stay_button_before_ui_exists(self):
        """Syncing labels must not crash if the button/menu do not
        exist yet (called from __init__ after the UI is built, but
        the guards are the safety net)."""
        frame = object.__new__(main.PlayerFrame)
        frame._stay_on_channel = True
        frame.stay_button = None
        frame._stay_menu_item = None
        frame._update_stay_button()  # no exception

    def test_timer_end_of_channel_stays_put(self):
        """Last file of the channel ends with the toggle on: no
        auto-advance is scheduled and the channel is not left."""
        frame = _make_frame()
        frame._stay_on_channel = True
        frame.player = _FakePlayer()
        frame.playlist = _FakePlaylist()
        frame.channels = _FakeChannels()
        frame._timer_playing_file = "S07E01.mp3"
        frame._last_music_pos_s = 120
        frame._backup_end_ticks = 0
        scheduled = []
        main.wx.CallLater = lambda ms, fn, *a: scheduled.append((ms, fn))
        frame._on_timer(None)
        self.assertEqual(scheduled, [])
        self.assertEqual(frame.channels.next_channel_calls, 0)
        self.assertFalse(frame.player.is_playing)
        self.assertFalse(frame.is_switching_channels)
        self.assertIn("Staying on this channel", frame.status_label.text)
        self.assertIn("Channel finished, Ashley", frame.spoken[-1])

    def test_timer_end_of_channel_still_advances_when_off(self):
        """Same ending with the toggle off: the auto-advance IS
        scheduled, as before — the toggle changes nothing by
        default."""
        frame = _make_frame()
        frame._stay_on_channel = False
        frame.player = _FakePlayer()
        frame.playlist = _FakePlaylist()
        frame.channels = _FakeChannels()
        frame._timer_playing_file = "S07E01.mp3"
        frame._last_music_pos_s = 120
        frame._backup_end_ticks = 0
        scheduled = []
        main.wx.CallLater = lambda ms, fn, *a: scheduled.append((ms, fn))
        frame._on_timer(None)
        self.assertEqual(len(scheduled), 1)
        self.assertEqual(scheduled[0][0], 500)
        self.assertIn("Coming up next", frame.status_label.text)

    def test_auto_advance_blocked_when_on(self):
        """A switch already scheduled 500 ms earlier must not fire
        if the toggle was switched on in that half second."""
        frame = _make_frame()
        frame._stay_on_channel = True
        frame.player = _FakePlayer()
        frame.player.is_playing = False
        frame.channels = _FakeChannels()
        frame.is_switching_channels = True
        frame._auto_advance_to_next_channel("Young Sheldon")
        self.assertEqual(frame.channels.next_channel_calls, 0)
        self.assertFalse(frame.is_switching_channels)
        self.assertIn("will not switch channels", frame.spoken[-1])

    def test_auto_advance_still_works_when_off(self):
        """With the toggle off, the scheduled auto-advance runs and
        loads the next channel, as before."""
        frame = _make_frame()
        frame._stay_on_channel = False
        frame.player = _FakePlayer()
        frame.player.is_playing = False
        frame.playlist = _FakePlaylist()
        frame.channels = _FakeChannels()
        frame.is_switching_channels = True
        frame._load_current_channel = lambda: None
        frame._update_title = lambda: None
        frame._play_sound_effect = lambda *a, **k: None
        scheduled = []
        main.wx.CallLater = lambda ms, fn, *a: scheduled.append((ms, fn))
        frame._auto_advance_to_next_channel("Young Sheldon")
        self.assertEqual(frame.channels.next_channel_calls, 1)
        self.assertEqual(frame.channels.current_channel,
                         "Classic Doctor Who")

    def test_empty_channel_after_advance_stays_put(self):
        """An auto-advanced channel with no files must not hop to
        the next one while the toggle is on."""
        frame = _make_frame()
        frame._stay_on_channel = True
        frame.playlist = _FakePlaylist(current=None)
        frame.channels = _FakeChannels()
        frame.is_switching_channels = True
        scheduled = []
        main.wx.CallLater = lambda ms, fn, *a: scheduled.append((ms, fn))
        frame._auto_start_playback()
        self.assertEqual(scheduled, [])
        self.assertFalse(frame.is_switching_channels)
        self.assertIn("Staying on this channel", frame.spoken[-1])

    def test_livetv_fallback_blocked_when_on(self):
        """Nothing local to play and the toggle on: Live TV must
        not start by itself, and the fallback must report that
        staying put handled it."""
        frame = _make_frame()
        frame._stay_on_channel = True
        main.LIVETV_AVAILABLE = True
        result = frame._livetv_fallback("No shows are available")
        self.assertTrue(result)
        self.assertFalse(frame._livetv_fallback_in_progress)
        self.assertIn("Staying on this channel", frame.spoken[-1])

    def test_livetv_fallback_still_runs_when_off(self):
        """Nothing local to play and the toggle off: the fallback
        starts a live stream attempt, as before."""
        frame = _make_frame()
        frame._stay_on_channel = False
        main.LIVETV_AVAILABLE = True
        frame._livetv_fallback_thread = lambda: None
        started = []
        real_thread = __import__("threading").Thread
        import threading

        class _RecordingThread:
            def __init__(self, *a, **k):
                pass

            def start(self):
                started.append(True)

        threading.Thread = _RecordingThread
        try:
            result = frame._livetv_fallback("No shows are available")
        finally:
            threading.Thread = real_thread
        self.assertTrue(result)
        self.assertTrue(started)
        self.assertIn("live tv instead", frame.spoken[-1].lower())

    def test_no_honey_or_sweetie_in_new_messages(self):
        """Every new spoken message uses Ashley, never Honey/Sweetie."""
        frame = _make_frame()
        frame._stay_on_channel = False
        frame._toggle_stay_on_channel()
        frame._toggle_stay_on_channel()
        for text in frame.spoken:
            self.assertNotIn("honey", text.lower())
            self.assertNotIn("sweetie", text.lower())
            self.assertIn("ashley", text.lower())


if __name__ == "__main__":
    unittest.main(verbosity=2)
