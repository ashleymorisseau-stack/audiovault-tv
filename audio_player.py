"""Audio playback engine: soundfile (decode) + sounddevice (output).

Replaces the old pygame.mixer engine. pygame had no wheels for
current Python on macOS (and needed SDL headers to build), while
sounddevice was already a dependency for the microphone, and
soundfile decodes MP3 and WAV the same way on every platform.

The public AudioPlayer interface is unchanged from the pygame
version, so main.py's auto-advance logic keeps working:

- music_ended() is the end-of-file signal. The soundfile read
  itself reports it when the stream runs out of data — the same
  trust model as pygame's end event: a quiet passage mid-file
  never reports an ending, and a stream stopped for pause/seek
  clears the flag (see clear_music_end()).
- music_position_ms() mirrors pygame's music.get_pos():
  milliseconds since the last play(), or -1 when nothing plays.
- Files are streamed in blocks, never decoded whole into
  memory, so an hour-long episode costs no RAM.

WHY THE PRODUCER THREAD EXISTS (2026-12-02, Ashley's buffering
complaint — Young Sheldon and every other local show stuttered):
the old callback read straight from the file on the sounddevice
audio thread, with sounddevice's small default block (about
12-23 ms of audio per callback). Any disk stall longer than
that — an external USB drive waking up, a slow seek, Windows
checking the file — left the callback with nothing to play, so
the show went silent for a moment. That is what Ashley heard
as buffering, even though the files are already downloaded.
Now a producer thread reads ahead from the disk into a queue
of decoded blocks, and playback only starts once about 2
seconds are already in the queue. The audio callback never
touches the disk at all: it only pulls from the queue. A disk
stall shorter than the queued audio is silent, and the
producer catches up while the show keeps playing. The output
block is also larger now (4096 frames, about 93 ms at 44.1 kHz)
with high latency, so one late callback cannot starve the
speaker either. A short queue (not end of file) never reports
the track as finished — it only plays silence until the
producer refills it.
"""

import os
import queue
import threading
import time

import sounddevice as sd
import soundfile as sf

# How much decoded audio one producer read / one output block is.
_BLOCK_FRAMES = 4096
# How much audio must already be queued before a show starts
# playing (or before it resumes after pause / seek). Two
# seconds covers a drive waking up; a whole file is never
# waited for, so a show still starts promptly.
_PREROLL_SECONDS = 2.0
# Longest we wait for the pre-roll before starting anyway with
# whatever is queued (a very slow drive should delay the start
# a little, not hang the app).
_PREROLL_TIMEOUT_SECONDS = 5.0
# Hard cap on queued audio: about 8 seconds. The producer
# stops reading when the queue is full, so memory stays small
# and a pause does not leave a huge backlog.
_QUEUE_MAX_SECONDS = 8.0


def _drive_missing(filepath):
    """True when the drive (e.g. D:\\) that holds filepath is not
    connected at all, as opposed to the file itself being gone."""
    drive = os.path.splitdrive(str(filepath))[0]
    return bool(drive) and not os.path.exists(drive + os.sep)


class AudioPlayer:
    """Streams one audio file at a time through the default output."""

    def __init__(self):
        self.current_file = None
        self.is_playing = False
        self.paused_position = 0
        self.start_position = 0
        self._sound_file = None
        self._stream = None
        self._samplerate = 44100
        self._frames_done = 0
        self._music_end_seen = False
        self._lock = threading.Lock()
        # Read-ahead queue: the producer fills it, the audio
        # callback drains it. Items are decoded blocks; None
        # means end of file (only the producer ever puts it in).
        self._queue = queue.Queue()
        self._producer_thread = None
        self._producer_stop = threading.Event()
        self._producer_eof = False
        self._queued_frames = 0
        self._queue_lock = threading.Lock()
        # Underrun accounting: silence played because the queue
        # was empty mid-file (not end of file). Kept for the
        # log / tests; never treated as the track finishing.
        self._underrun_episodes = 0
        self._underrun_seconds = 0.0
        self._in_underrun = False
        # Leftover of a block bigger than one callback asked for;
        # played first next callback, so audio stays in order.
        self._carry = None
        # Bumped whenever a stream stops, so a producer thread
        # from the old stream can never feed the new one.
        self._generation = 0

    # ---------------- producer thread ----------------

    def _producer_loop(self):
        """Read decoded blocks from disk into the queue, ahead
        of playback. Runs on its own thread; never on the audio
        callback, and never while holding _lock."""
        generation = self._generation
        read_errors = 0
        # Frame the next read starts at. Tracked here rather than
        # asked from the file, because tell() itself fails once
        # the drive has dropped off.
        try:
            pos_before = self._sound_file.tell()
        except Exception:
            pos_before = 0
        try:
            while not self._producer_stop.is_set():
                if generation != self._generation:
                    return
                try:
                    data = self._sound_file.read(
                        _BLOCK_FRAMES, dtype="float32", always_2d=True)
                    pos_before += len(data)
                    read_errors = 0
                except Exception:
                    # A read error is NOT the end of the episode.
                    # The old code fell through to the end-of-file
                    # signal here, so one hiccup from the external
                    # drive made the app jump to the next episode
                    # in the middle of a show.
                    read_errors += 1
                    # 2026-12-28: the Seagate drive drops off and
                    # comes back many times an hour. When the file
                    # is gone, wait (silently) for the drive to
                    # return, then reopen the file and carry on
                    # from the same spot. A stop/pause/seek ends
                    # the wait at once.
                    if not os.path.exists(str(self.current_file)):
                        if not self._wait_for_file(generation):
                            return
                        if not self._reopen_at(pos_before, generation):
                            return
                        read_errors = 0
                        continue
                    if read_errors > 50:
                        break
                    if self._producer_stop.wait(0.1):
                        break
                    if read_errors % 3 == 0:
                        # The drive came back under a new handle:
                        # the old one keeps failing. Reopen.
                        if self._reopen_at(pos_before, generation):
                            continue
                    try:
                        if read_errors > 5:
                            # Still failing at this spot: skip one
                            # small block (a fraction of a second).
                            pos_before = min(len(self._sound_file),
                                             pos_before + _BLOCK_FRAMES)
                        self._sound_file.seek(pos_before)
                    except Exception:
                        pass
                    continue
                if len(data) == 0:
                    break
                with self._queue_lock:
                    self._queued_frames += len(data)
                # Block here (up to a short wait) when the queue
                # is full, so the producer does not pile up
                # memory while playback is paused or slow.
                while not self._producer_stop.is_set():
                    if generation != self._generation:
                        return
                    try:
                        self._queue.put(data, timeout=0.1)
                        break
                    except queue.Full:
                        continue
                # Queue cap: wait until the callback has drained
                # below the cap before reading more.
                while not self._producer_stop.is_set():
                    with self._queue_lock:
                        queued = self._queued_frames
                    if queued < _QUEUE_MAX_SECONDS * self._samplerate:
                        break
                    time.sleep(0.02)
            # Only a clean read to the end of the file is EOF.
            # A stop request or a read error is not.
            if not self._producer_stop.is_set() and generation == self._generation:
                self._producer_eof = True
                try:
                    self._queue.put(None, timeout=1.0)
                except queue.Full:
                    pass
        except Exception:
            pass

    def _wait_for_file(self, generation):
        """Wait until the current file exists again (the drive
        reconnected). False if playback was stopped, paused,
        seeked or switched meanwhile."""
        self._waiting_for_drive = True
        try:
            while True:
                if self._producer_stop.is_set() or generation != self._generation:
                    return False
                if self.current_file and os.path.exists(str(self.current_file)):
                    # Give Windows a moment to finish mounting.
                    return not self._producer_stop.wait(2.0)
                if self._producer_stop.wait(0.5):
                    return False
        finally:
            self._waiting_for_drive = False

    def _reopen_at(self, frame, generation):
        """Open the current file again and seek to `frame`.
        True on success. Used after the drive reconnects."""
        for _ in range(10):
            if self._producer_stop.is_set() or generation != self._generation:
                return False
            try:
                new = sf.SoundFile(str(self.current_file))
                new.seek(min(frame, len(new)))
            except Exception:
                if self._producer_stop.wait(1.0):
                    return False
                continue
            old = self._sound_file
            self._sound_file = new
            if old is not None:
                try:
                    old.close()
                except Exception:
                    pass
            return True
        return False

    def waiting_for_drive(self):
        """True while playback is paused waiting for the drive
        holding the current file to reconnect."""
        return bool(getattr(self, "_waiting_for_drive", False))

    def _start_producer(self):
        self._producer_stop.clear()
        self._producer_eof = False
        self._producer_thread = threading.Thread(
            target=self._producer_loop, daemon=True,
            name="audiovault-producer")
        self._producer_thread.start()

    def _stop_producer(self):
        """Stop the producer and drain the queue. Must be called
        before the sound file is closed or re-opened."""
        self._generation += 1
        self._waiting_for_drive = False
        self._carry = None
        self._producer_stop.set()
        thread = self._producer_thread
        self._producer_thread = None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break
        with self._queue_lock:
            self._queued_frames = 0
        self._producer_eof = False

    def _queued_seconds(self):
        with self._queue_lock:
            return self._queued_frames / float(self._samplerate or 44100)

    def _wait_for_preroll(self):
        """Wait until about 2 seconds are queued, the file ends,
        or the timeout runs out. Returns True when playback can
        start with audio already in hand."""
        deadline = time.monotonic() + _PREROLL_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            if self._producer_eof or self._queued_seconds() >= _PREROLL_SECONDS:
                return True
            if self._producer_thread is not None and not self._producer_thread.is_alive():
                return self._queued_seconds() > 0 or self._producer_eof
            time.sleep(0.02)
        return self._queued_seconds() > 0 or self._producer_eof

    # ---------------- file / stream plumbing ----------------

    def _open_sound_file(self):
        """(Re)open the current file for reading, positioned at 0."""
        self._close_sound_file()
        self._sound_file = sf.SoundFile(str(self.current_file))
        self._samplerate = self._sound_file.samplerate

    def _close_sound_file(self):
        if self._sound_file is not None:
            try:
                self._sound_file.close()
            except Exception:
                pass
            self._sound_file = None

    def _close_stream(self):
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None

    def _callback(self, outdata, frames, _time, _status):
        """Feed the output stream from the read-ahead queue.

        Never touches the disk or the file: only the producer
        reads, so a slow drive cannot stall this callback.
        An empty queue mid-file is silence, not the end — the
        end is only the producer's None sentinel, drained
        after every queued block has played.
        """
        try:
            filled = 0
            while filled < frames:
                if self._carry is not None:
                    block = self._carry
                    self._carry = None
                else:
                    try:
                        block = self._queue.get_nowait()
                    except queue.Empty:
                        block = None
                    if block is None:
                        # Either the queue is empty right now, or
                        # the producer said end of file. Tell them
                        # apart: end of file only counts once the
                        # producer has actually finished.
                        break
                n = min(len(block), frames - filled)
                outdata[filled:filled + n] = block[:n]
                with self._queue_lock:
                    self._queued_frames -= n
                self._frames_done += n
                filled += n
                if n < len(block):
                    # Block was bigger than the callback asked
                    # for: keep the rest for the next callback,
                    # in order, instead of re-queueing it behind
                    # blocks that come later.
                    self._carry = block[n:]
            if filled < frames:
                outdata[filled:] = 0.0
                if (self._carry is None and self._producer_eof
                        and self._queue.empty()):
                    # The file really ran out: this is the
                    # end-of-file signal. is_playing stays True
                    # (same as the pygame engine: main.py's
                    # auto-advance runs inside its "playing"
                    # timer branch and needs the flag still set
                    # when the end signal arrives).
                    self._music_end_seen = True
                    self._in_underrun = False
                    raise sd.CallbackStop()
                # Silence because the disk is behind, not because
                # the show ended. Count it, but never end here.
                if not self._in_underrun:
                    self._in_underrun = True
                    self._underrun_episodes += 1
                self._underrun_seconds += (frames - filled) / float(
                    self._samplerate or 44100)
            else:
                self._in_underrun = False
        except sd.CallbackStop:
            raise
        except Exception:
            try:
                outdata[:] = 0.0
            except Exception:
                pass

    def _start_stream(self, start_seconds):
        self._stop_producer()
        self._close_stream()
        if self.current_file and not os.path.exists(str(self.current_file)):
            # The drive is not connected right now: wait for it in
            # the background instead of failing with "System error".
            self._start_when_drive_returns(start_seconds)
            return
        self._open_sound_file()
        start_frame = int(max(0.0, start_seconds) * self._samplerate)
        # Never seek past the end: libsndfile refuses it, and the
        # right behavior at the end is the immediate end signal.
        start_frame = min(start_frame, max(0, len(self._sound_file)))
        if start_frame > 0:
            self._sound_file.seek(start_frame)
        self._frames_done = 0
        self._music_end_seen = False
        self._in_underrun = False
        self._underrun_episodes = 0
        self._underrun_seconds = 0.0
        channels = self._sound_file.channels
        # Start the producer and wait for the pre-roll: the
        # first seconds are already queued before the speaker
        # ever starts, so a slow drive cannot make the opening
        # stutter.
        self._start_producer()
        self._wait_for_preroll()
        self._stream = sd.OutputStream(
            samplerate=self._samplerate,
            channels=channels,
            dtype="float32",
            blocksize=_BLOCK_FRAMES,
            latency="high",
            callback=self._callback,
        )
        self._stream.start()
        self.is_playing = True

    def _start_when_drive_returns(self, start_seconds):
        """Called with _lock held, drive missing. Act as playing
        (position held at start_seconds, no end signal) and start
        the real stream once the file is back. stop/pause/seek
        bump _generation, which cancels the wait."""
        generation = self._generation
        self._frames_done = 0
        self._music_end_seen = False
        self.start_position = start_seconds
        self.is_playing = True
        self._waiting_for_drive = True

        def waiter():
            try:
                while generation == self._generation:
                    if self.current_file and os.path.exists(str(self.current_file)):
                        time.sleep(2.0)  # let Windows finish mounting
                        with self._lock:
                            if generation != self._generation:
                                return
                            self._waiting_for_drive = False
                            try:
                                self._start_stream(start_seconds)
                            except Exception:
                                self.is_playing = False
                        return
                    time.sleep(0.5)
            finally:
                if generation == self._generation:
                    self._waiting_for_drive = False

        threading.Thread(target=waiter, daemon=True,
                         name="audiovault-drive-wait").start()

    def music_ended(self):
        """True once the current file really ran out of data.

        Stays True until clear_music_end() (a new track starts).
        """
        return self._music_end_seen

    def clear_music_end(self):
        """Forget any end signal, e.g. a new track starts."""
        self._music_end_seen = False

    def underrun_episodes(self):
        """How many times playback went silent mid-file because
        the disk was behind the speaker (not end of file)."""
        return self._underrun_episodes

    def underrun_seconds(self):
        """Total seconds of mid-file silence from an empty queue."""
        return self._underrun_seconds

    def music_position_ms(self):
        """Milliseconds since the last play(), or -1 when stopped.

        Backup end check only (see main.py _on_timer): -1 plus
        not busy, well into a file, means the music really
        stopped. Never trusted on its own.
        """
        if not self.is_playing or self._music_end_seen:
            return -1
        return int(self._frames_done / float(self._samplerate) * 1000)

    def load(self, filepath):
        """Load an audio file.

        2026-12-28: if the whole drive is missing (the external
        drive dropped off), still load it: play() then waits for
        the drive to come back instead of failing. A file that is
        missing while its drive IS there was really moved or
        deleted, so that still returns False.
        """
        if os.path.exists(filepath) or _drive_missing(filepath):
            with self._lock:
                self._stop_producer()
                self._close_stream()
                self.current_file = filepath
                self.paused_position = 0
                self.clear_music_end()
            return True
        return False

    def play(self):
        """Start or resume playback"""
        if not self.current_file:
            return
        with self._lock:
            start = self.paused_position
            self.paused_position = 0
            self.start_position = start
            self._start_stream(start)

    def pause(self):
        """Pause playback"""
        if self.is_playing:
            position = self.get_position()
            with self._lock:
                self._stop_producer()
                self._close_stream()
                self._close_sound_file()
                self.paused_position = position
                self.is_playing = False
            # Stopping for a pause is not the track finishing.
            self.clear_music_end()

    def unpause(self):
        """Resume from pause"""
        if self.current_file and not self.is_playing:
            with self._lock:
                self.start_position = self.paused_position
                self._start_stream(self.paused_position)
                self.paused_position = 0

    def toggle_pause(self):
        """Toggle play/pause"""
        if self.is_playing:
            self.pause()
        else:
            self.unpause()

    def stop(self):
        """Stop playback"""
        with self._lock:
            self._stop_producer()
            self._close_stream()
            self._close_sound_file()
            self.is_playing = False
            self.paused_position = 0
            self.start_position = 0
        # Stopping is not the track finishing (see pause()).
        self.clear_music_end()

    def unload(self):
        """Release the current file (e.g. so it can be deleted)."""
        self.stop()
        self.current_file = None

    def get_position(self):
        """Get current position in seconds"""
        if self.is_playing:
            elapsed = self._frames_done / float(self._samplerate)
            return max(0.0, self.start_position + elapsed)
        return self.paused_position

    def set_position(self, seconds):
        """Seek to position in seconds"""
        if not self.current_file:
            return
        was_playing = self.is_playing
        with self._lock:
            self._stop_producer()
            self._close_stream()
            self.paused_position = seconds
            # Seeking restarts the stream, so any end signal
            # from before the seek must not carry over.
            self.clear_music_end()
            if was_playing:
                self.start_position = seconds
                self._start_stream(seconds)
                self.paused_position = 0

    def rewind(self, seconds=10):
        """Rewind by specified seconds"""
        pos = self.get_position()
        new_pos = max(0, pos - seconds)
        self.set_position(new_pos)

    def fastforward(self, seconds=10):
        """Fast forward by specified seconds"""
        pos = self.get_position()
        self.set_position(pos + seconds)

    def is_busy(self):
        """True only while sound is actually flowing: a finished
        file (end seen) and a stopped stream are both not busy,
        the way pygame's music.get_busy() behaved."""
        return (self.is_playing and not self._music_end_seen
                and self._stream is not None)


class ClipPlayer:
    """Plays short clips (voice answers, chimes) one at a time.

    Replaces the single pygame mixer channel Samantha's voice
    used: one clip at a time, a new clip cuts the old one off,
    and a show playing through AudioPlayer is never touched —
    clips use their own stream, not the show's.
    """

    def __init__(self):
        self._stream = None
        self._data = None
        self._pos = 0
        self._busy = False
        self._generation = 0
        self._lock = threading.Lock()

    def _callback(self, outdata, frames, _time, _status):
        remaining = 0 if self._data is None else len(self._data) - self._pos
        n = min(frames, remaining)
        if n:
            outdata[:n] = self._data[self._pos:self._pos + n]
            self._pos += n
        if n < frames:
            outdata[n:] = 0.0
        if self._data is not None and self._pos >= len(self._data):
            raise sd.CallbackStop()

    def _on_stopped(self, generation):
        # Runs on PortAudio's thread right after the stream
        # stops — must NOT take any lock here: stop() may be
        # waiting on this callback while holding the lock.
        # Plain int/bool reads and writes are atomic under the
        # GIL, which is all this needs. A newer clip may
        # already own the player when this (older) stream's
        # callback fires, so only the current generation may
        # clear the busy flag.
        if generation == self._generation:
            self._busy = False

    def play_file(self, path):
        """Play a clip now, cutting off any clip still playing."""
        data, samplerate = sf.read(str(path), dtype="float32",
                                   always_2d=True)
        with self._lock:
            self._stop_locked()
            self._data = data
            self._pos = 0
            self._generation += 1
            generation = self._generation
            try:
                self._stream = sd.OutputStream(
                    samplerate=samplerate,
                    channels=data.shape[1],
                    dtype="float32",
                    callback=self._callback,
                    finished_callback=lambda: self._on_stopped(generation),
                )
                self._stream.start()
                self._busy = True
            except Exception:
                self._busy = False
                self._stop_locked()
                raise

    def busy(self):
        return self._busy

    def stop(self):
        with self._lock:
            self._stop_locked()
            self._busy = False

    def _stop_locked(self):
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None
        self._data = None
        self._pos = 0


_clip_player = None
_clip_player_lock = threading.Lock()


def clip_player():
    """The one ClipPlayer every Samantha clip plays through."""
    global _clip_player
    with _clip_player_lock:
        if _clip_player is None:
            _clip_player = ClipPlayer()
        return _clip_player
