"""Tests for the no-buffering fix (2026-12-02, Ashley).

Local shows (Young Sheldon and the rest) stuttered because the
audio callback read straight from the disk on the sounddevice
thread. Live TV started its speaker with an empty queue even
though a 20-second buffer existed. These tests use fake
sounddevice / soundfile modules (no sound card here) and check:

- playback pre-rolls about 2 seconds before the stream starts
- a slow disk reader does not stall playback once pre-rolled
- an empty queue mid-file is silence, never "track finished"
- end of file is only reported when the file really ran out
- pause / seek re-buffer before resuming
- Live TV waits for its pre-roll, plays silence (not a stall)
  through a hiccup, and restarts a dead stream — but not a
  slow one that still has audio buffered

Run: python3 test_no_buffer.py
"""
import os
import sys
import tempfile
import threading
import time
import unittest

import numpy as np

# ---- Fake sounddevice / soundfile, installed before importing
# audio_player (which imports them at module level). ----

FAKE_STREAMS = []          # every FakeOutputStream created
FAKE_FILES = {}            # path -> dict(total_seconds, read_delay, value)


class FakeCallbackStop(Exception):
    pass


class FakeOutputStream:
    def __init__(self, samplerate=None, channels=None, dtype=None,
                 callback=None, blocksize=None, latency=None,
                 finished_callback=None):
        self.samplerate = samplerate
        self.channels = channels
        self.callback = callback
        self.blocksize = blocksize
        self.latency = latency
        self.finished_callback = finished_callback
        self.started = False
        self.stopped = False
        FAKE_STREAMS.append(self)

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True
        if self.finished_callback:
            self.finished_callback()

    def close(self):
        pass


class FakeSoundDevice:
    CallbackStop = FakeCallbackStop
    OutputStream = FakeOutputStream


class FakeSoundFile:
    def __init__(self, path):
        cfg = FAKE_FILES.get(str(path)) or FAKE_FILES.get(path)
        if cfg is None:
            raise FileNotFoundError(str(path))
        self.samplerate = cfg.get("samplerate", 44100)
        self.channels = cfg.get("channels", 2)
        self._total = int(cfg.get("total_seconds", 10) * self.samplerate)
        self._pos = 0
        self._delay = cfg.get("read_delay", 0.0)
        self._value = cfg.get("value", 0.5)
        self.read_calls = 0

    def read(self, frames, dtype="float32", always_2d=True):
        self.read_calls += 1
        if self._delay:
            time.sleep(self._delay)
        n = min(frames, self._total - self._pos)
        if n <= 0:
            return np.zeros((0, self.channels), dtype=np.float32)
        self._pos += n
        return np.full((n, self.channels), self._value, dtype=np.float32)

    def seek(self, frame):
        self._pos = max(0, min(int(frame), self._total))

    def close(self):
        pass

    def __len__(self):
        return self._total


class FakeSoundFileModule:
    SoundFile = FakeSoundFile

    @staticmethod
    def read(path, dtype="float32", always_2d=True):
        return np.zeros((100, 2), dtype=np.float32), 44100


sys.modules["sounddevice"] = FakeSoundDevice()
sys.modules["soundfile"] = FakeSoundFileModule()

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from audio_player import AudioPlayer, _BLOCK_FRAMES, _PREROLL_SECONDS
import livetv_client as livetv


def make_temp_file():
    fd, path = tempfile.mkstemp(suffix=".mp3")
    os.close(fd)
    return path


def drive(player, seconds, frames=_BLOCK_FRAMES, pace=False):
    """Drive the audio callback by hand for `seconds` of audio,
    the way sounddevice would. Returns (frames_played, out).
    With pace=True, wait in real time between callbacks, the
    way a real sound card paces them — otherwise the test loop
    runs far faster than realtime and outruns any producer."""
    total_frames = int(seconds * player._samplerate)
    played = 0
    last = None
    while played < total_frames:
        want = min(frames, total_frames - played)
        out = np.zeros((want, 2), dtype=np.float32)
        try:
            player._callback(out, want, None, None)
        except FakeCallbackStop:
            break
        played += want
        last = out
        if player.music_ended():
            break
        if pace:
            time.sleep(want / float(player._samplerate))
    return played, last


class LocalPlaybackTests(unittest.TestCase):
    def setUp(self):
        FAKE_STREAMS.clear()
        FAKE_FILES.clear()
        self._tmp = []

    def tearDown(self):
        for p in self._tmp:
            try:
                os.unlink(p)
            except OSError:
                pass

    def _player_for(self, total_seconds=10, read_delay=0.0, value=0.5):
        path = make_temp_file()
        self._tmp.append(path)
        FAKE_FILES[path] = {"total_seconds": total_seconds,
                            "read_delay": read_delay, "value": value}
        player = AudioPlayer()
        self.assertTrue(player.load(path))
        return player, path

    def test_stream_uses_large_block_and_high_latency(self):
        player, _ = self._player_for(total_seconds=5)
        player.play()
        try:
            self.assertEqual(len(FAKE_STREAMS), 1)
            stream = FAKE_STREAMS[0]
            self.assertEqual(stream.blocksize, 4096)
            self.assertEqual(stream.latency, "high")
            self.assertTrue(stream.started)
        finally:
            player.stop()

    def test_preroll_fills_before_playback_starts(self):
        # A slow disk: 0.05s per 4096-frame read (~0.09s of audio).
        player, _ = self._player_for(total_seconds=10, read_delay=0.05)
        queued_at_start = []
        orig_start = FakeOutputStream.start

        def start_hook(self):
            queued_at_start.append(player._queued_seconds())
            orig_start(self)
        FakeOutputStream.start = start_hook
        try:
            player.play()
            self.assertTrue(queued_at_start,
                            "stream never started")
            # About 2 seconds should already be queued when the
            # speaker starts (allow a little slack for timing).
            self.assertGreaterEqual(queued_at_start[0], 1.5)
        finally:
            FakeOutputStream.start = orig_start
            player.stop()

    def test_slow_reader_does_not_stall_playback(self):
        # Disk reads take 0.05s for 0.093s of audio: slower than
        # an instant read, but the producer stays ahead of the
        # speaker once pre-rolled.
        player, _ = self._player_for(total_seconds=10, read_delay=0.05)
        player.play()
        try:
            played, _ = drive(player, 5.0, pace=True)
            self.assertGreaterEqual(played, int(4.5 * 44100))
            self.assertFalse(player.music_ended())
            self.assertEqual(player.underrun_episodes(), 0)
        finally:
            player.stop()

    def test_empty_queue_midfile_is_silence_not_end(self):
        # Producer stalls after the pre-roll: reads block
        # forever (simulated by a huge delay on later reads).
        path = make_temp_file()
        self._tmp.append(path)
        FAKE_FILES[path] = {"total_seconds": 30, "read_delay": 0.0,
                            "value": 0.5}
        player = AudioPlayer()
        player.load(path)
        player.play()
        try:
            # Play the pre-rolled audio, then stop the producer
            # so the queue drains with the file far from over.
            drive(player, 1.0)
            player._stop_producer()
            # Drain what is left, then keep calling: silence,
            # underruns counted, but never "finished".
            for _ in range(5):
                out = np.zeros((_BLOCK_FRAMES, 2), dtype=np.float32)
                player._callback(out, _BLOCK_FRAMES, None, None)
            self.assertFalse(player.music_ended())
            self.assertGreaterEqual(player.underrun_episodes(), 1)
            self.assertGreater(player.underrun_seconds(), 0)
        finally:
            player.stop()

    def test_end_of_file_only_at_real_end(self):
        player, _ = self._player_for(total_seconds=0.5, value=0.5)
        player.play()
        try:
            played, _ = drive(player, 2.0)
            self.assertTrue(player.music_ended())
            # 0.5s at 44100 Hz, give or take one block.
            self.assertGreaterEqual(played, int(0.4 * 44100))
            self.assertLessEqual(played, int(0.6 * 44100) + _BLOCK_FRAMES)
        finally:
            player.stop()

    def test_pause_and_resume_rebuffers(self):
        player, _ = self._player_for(total_seconds=10, read_delay=0.02)
        player.play()
        try:
            drive(player, 1.0)
            pos_before = player.get_position()
            player.pause()
            self.assertFalse(player.is_playing)
            self.assertGreater(pos_before, 0.5)
            self.assertAlmostEqual(player.paused_position, pos_before,
                                  delta=0.2)
            player.unpause()
            # After resume, audio is already queued again.
            self.assertGreaterEqual(player._queued_seconds(), 0.5)
            played, _ = drive(player, 1.0)
            self.assertGreater(played, 0)
            self.assertFalse(player.music_ended())
        finally:
            player.stop()

    def test_seek_rebuffers_before_resuming(self):
        player, _ = self._player_for(total_seconds=30, read_delay=0.02)
        player.play()
        try:
            drive(player, 1.0)
            player.set_position(10.0)
            self.assertGreaterEqual(player._queued_seconds(), 0.5)
            self.assertAlmostEqual(player.get_position(), 10.0, delta=0.3)
            played, _ = drive(player, 1.0)
            self.assertGreater(played, 0)
            self.assertFalse(player.music_ended())
        finally:
            player.stop()


class LiveTvTests(unittest.TestCase):
    def setUp(self):
        FAKE_STREAMS.clear()

    def _player(self):
        p = livetv.LiveStreamPlayer("http://example.test/stream.m3u8")
        p._running = True
        p._log_f = None
        return p

    def _fill(self, player, seconds):
        chunk = b"\x01" * livetv.BYTES_PER_SECOND
        for _ in range(seconds):
            player._queue.put(chunk)

    def test_livetv_waits_for_preroll_before_starting_audio(self):
        player = self._player()
        try:
            thread = threading.Thread(target=player._output_loop,
                                      daemon=True)
            thread.start()
            time.sleep(0.5)
            # Only 3s queued: the speaker must not have started.
            self._fill(player, 3)
            time.sleep(0.5)
            self.assertEqual(len(FAKE_STREAMS), 0)
            # Fill to the 5s pre-roll: now it may start.
            self._fill(player, 2)
            thread.join(timeout=5)
            self.assertEqual(len(FAKE_STREAMS), 1)
            self.assertTrue(FAKE_STREAMS[0].started)
        finally:
            player._running = False

    def test_livetv_preroll_timeout_starts_anyway(self):
        player = self._player()
        try:
            # Only 1s ever arrives: the output must still start
            # after the timeout instead of waiting forever.
            self._fill(player, 1)
            t0 = time.monotonic()
            player._output_loop()
            self.assertLess(time.monotonic() - t0, 15)
            self.assertEqual(len(FAKE_STREAMS), 1)
        finally:
            player._running = False

    def test_livetv_hiccup_is_silence_not_a_stall(self):
        player = self._player()
        try:
            self._fill(player, 2)
            out = np.zeros((4096, 2), dtype=np.int16)
            # Play the buffered audio, then drain the queue:
            # the callback must return silence, not raise.
            player._sd_callback(out, 4096, None, None)
            player._carry = b""
            while not player._queue.empty():
                player._queue.get_nowait()
            out2 = np.zeros((4096, 2), dtype=np.int16)
            player._sd_callback(out2, 4096, None, None)
            self.assertTrue(np.all(out2 == 0))
            # An underrun episode is only counted once audio
            # comes back (see _note_data): refill and play.
            self._fill(player, 1)
            out3 = np.zeros((4096, 2), dtype=np.int16)
            player._sd_callback(out3, 4096, None, None)
            self.assertGreaterEqual(player._underrun_episodes, 1)
        finally:
            player._running = False

    def test_livetv_dead_stream_restarts(self):
        player = self._player()
        killed = []

        class FakeProc:
            def poll(self):
                return None

            def terminate(self):
                killed.append(True)

            def wait(self, timeout=None):
                return 0

        player._proc = FakeProc()
        player._last_data_at = time.time() - 20  # dead for 20s
        # Queue empty: nothing buffered to protect.
        thread = threading.Thread(target=player._monitor_loop, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not killed:
                time.sleep(0.1)
            self.assertTrue(killed, "dead stream was not restarted")
        finally:
            player._running = False
            thread.join(timeout=3)

    def test_livetv_slow_stream_with_buffer_is_not_restarted(self):
        player = self._player()
        killed = []

        class FakeProc:
            def poll(self):
                return None

            def terminate(self):
                killed.append(True)

            def wait(self, timeout=None):
                return 0

        player._proc = FakeProc()
        player._last_data_at = time.time() - 20  # no new data for 20s
        self._fill(player, 5)  # but 5s still buffered: keep playing
        thread = threading.Thread(target=player._monitor_loop, daemon=True)
        thread.start()
        try:
            time.sleep(2.5)
            self.assertEqual(killed, [],
                             "stream restarted while audio was buffered")
        finally:
            player._running = False
            thread.join(timeout=3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
