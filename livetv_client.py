"""
Live TV client for AudioVault TV.

Uses the free, public iptv-org API (static JSON files, no key required) to
browse live TV channels and play their audio: ffmpeg downloads and decodes,
a ~20 second Python buffer absorbs network hiccups, and sounddevice plays
(see the playback section at the bottom of this file).

Only channels that have a working (non-DRM) HLS stream are offered. We skip
Pluto redirect URLs (jmp2.uk/plu-...), which serve DRM/takedown-slate content
that cannot be played outside a browser.
"""

import os
import json
import re
import difflib
import time
import queue
import subprocess
import threading
import urllib.request
from pathlib import Path

TOOLS_DIR = Path(__file__).parent / "tools"
CACHE_DIR = Path(__file__).parent / ".livetv_cache"
CACHE_TTL_SECONDS = 24 * 60 * 60  # refresh the channel list once a day

API_CHANNELS = "https://iptv-org.github.io/api/channels.json"
API_STREAMS = "https://iptv-org.github.io/api/streams.json"
API_FEEDS = "https://iptv-org.github.io/api/feeds.json"

# In-memory cache for this session
_catalog = None  # list of channel dicts (merged channel + best stream)


def _fetch_json(url, dest):
    """Download a JSON file to dest. Returns parsed JSON."""
    req = urllib.request.Request(url, headers={"User-Agent": "AudioVaultTV-LiveTV"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = resp.read()
    dest.parent.mkdir(parents=True, exist_ok=True)
    with open(dest, "wb") as f:
        f.write(data)
    return json.loads(data)


def _load_cached_or_fetch(url, filename):
    """Load a cached API file if fresh, otherwise re-download it."""
    path = CACHE_DIR / filename
    if path.exists() and (time.time() - path.stat().st_mtime) < CACHE_TTL_SECONDS:
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return _fetch_json(url, path)


def _is_bad_stream_url(url):
    """True for stream URLs we know don't work for us (Pluto DRM redirects)."""
    if not url:
        return True
    lowered = url.lower()
    # Pluto redirects (jmp2.uk/plu-...) serve DRM/takedown slates -> unusable.
    if "jmp2.uk/plu-" in lowered or "pluto.tv" in lowered:
        return True
    return False


def refresh_catalog(force=False):
    """Build (or rebuild) the catalog of playable US channels.
    Returns the number of channels available."""
    global _catalog
    if _catalog is not None and not force:
        return len(_catalog)

    channels = _load_cached_or_fetch(API_CHANNELS, "channels.json")
    streams = _load_cached_or_fetch(API_STREAMS, "streams.json")

    chan_by_id = {c["id"]: c for c in channels if c.get("id")}

    # Pick the best usable stream per channel (skip bad URLs)
    best_stream = {}
    for s in streams:
        cid = s.get("channel")
        url = s.get("url")
        if not cid or not url or _is_bad_stream_url(url):
            continue
        # First good stream wins; prefer https over http if we see one later
        if cid not in best_stream:
            best_stream[cid] = url
        elif best_stream[cid].startswith("http://") and url.startswith("https://"):
            best_stream[cid] = url

    catalog = []
    for cid, url in best_stream.items():
        c = chan_by_id.get(cid)
        if not c:
            continue
        if c.get("country") != "US":
            continue
        if c.get("is_nsfw"):
            continue
        catalog.append({
            "id": cid,
            "name": c.get("name", cid),
            "categories": c.get("categories") or [],
            "network": c.get("network") or "",
            "url": url,
        })

    catalog.sort(key=lambda x: x["name"].lower())
    _catalog = catalog
    return len(_catalog)


def get_categories():
    """Return a sorted dict of {category: channel_count} for the catalog."""
    if _catalog is None:
        refresh_catalog()
    counts = {}
    for c in _catalog:
        cats = c["categories"] or ["other"]
        for cat in cats:
            counts[cat] = counts.get(cat, 0) + 1
    return dict(sorted(counts.items()))


def get_channels_by_category(category):
    """Return channels in a given category, sorted by name."""
    if _catalog is None:
        refresh_catalog()
    return [c for c in _catalog if category in (c["categories"] or ["other"])]


def _normalize_live_name(name):
    """Normalize a channel name for voice matching.

    Ashley, 2026-11-26: Samantha kept hearing live channel names
    wrong — "p b s kids" for PBS Kids, "game show net work" for
    Game Show Network — and the old exact / startswith / contains
    match then found nothing, so she had to try six times. This
    folds those mishearings back together: lower case, "&" -> "and",
    punctuation out, single-letter runs joined ("p b s" -> "pbs").
    """
    text = str(name or "").lower().replace("&", " and ")
    text = re.sub(r"[^a-z0-9 ]+", " ", text)
    words = [w for w in text.split() if w]
    merged = []
    run = []
    for w in words:
        if len(w) == 1:
            run.append(w)
        else:
            if run:
                merged.append("".join(run))
                run = []
            merged.append(w)
    if run:
        merged.append("".join(run))
    return " ".join(merged)


def _live_match_score(query, name):
    """How close a heard name is to a real channel name, 0 to 1."""
    q = _normalize_live_name(query)
    n = _normalize_live_name(name)
    if not q or not n:
        return 0.0
    if q == n:
        return 1.0
    q_words = q.split()
    n_words = n.split()
    # A channel whose whole name is inside what she said ("history
    # channel" -> History) wins over a longer name that only shares
    # a word ("Discovery Channel"), and vice versa.
    if set(n_words) <= set(q_words):
        return 0.95
    if set(q_words) <= set(n_words):
        return 0.9
    score = difflib.SequenceMatcher(None, q, n).ratio()
    # Spaceless comparison catches "gameshow network" / "game show
    # net work" and similar word-split mishearings.
    score = max(score, difflib.SequenceMatcher(
        None, q.replace(" ", ""), n.replace(" ", "")).ratio())
    # Every heard word present in the channel name is a strong hint,
    # even if Vosk added or dropped a word around it.
    n_set = set(n_words)
    if q_words:
        overlap = sum(1 for w in q_words if w in n_set) / len(q_words)
        score = max(score, 0.55 + 0.45 * overlap if overlap >= 0.5 else score)
    return score


def best_live_match(query, channels, threshold=0.6):
    """Best channel for a heard name, or None if nothing is close.

    Used by voice play: after exact / startswith / contains fail,
    this lets a slightly misheard name still find its channel
    instead of Samantha saying she could not find it.
    """
    best = None
    best_score = 0.0
    for c in channels or []:
        score = _live_match_score(query, c.get("name", ""))
        if score > best_score:
            best_score = score
            best = c
    return best if best_score >= threshold else None


def search_channels(query):
    """Search channels by name (case-insensitive).

    Exact substring matches come first, then close (fuzzy) matches,
    so a misheard name still shows its channel instead of nothing.
    """
    if _catalog is None:
        refresh_catalog()
    q = query.lower().strip()
    exact = [c for c in _catalog if q in c["name"].lower()]
    scored = []
    for c in _catalog:
        if c in exact:
            continue
        score = _live_match_score(query, c.get("name", ""))
        if score >= 0.55:
            scored.append((score, c))
    scored.sort(key=lambda item: item[0], reverse=True)
    return exact + [c for _, c in scored]


def get_all_channels():
    if _catalog is None:
        refresh_catalog()
    return list(_catalog)


# ---- Favorites (stored in config.ini) ----

CONFIG_FILE = Path(__file__).parent / "config.ini"


def get_favorites():
    import configparser
    config = configparser.ConfigParser()
    try:
        config.read(CONFIG_FILE)
        raw = config.get("livetv", "favorites", fallback="")
        return [x for x in raw.split("|") if x]
    except Exception:
        return []


def save_favorites(fav_ids):
    import configparser
    config = configparser.ConfigParser()
    config.read(CONFIG_FILE)
    if "livetv" not in config:
        config["livetv"] = {}
    config["livetv"]["favorites"] = "|".join(fav_ids)
    with open(CONFIG_FILE, "w") as f:
        config.write(f)


def toggle_favorite(channel_id):
    favs = get_favorites()
    if channel_id in favs:
        favs.remove(channel_id)
        result = False
    else:
        favs.append(channel_id)
        result = True
    save_favorites(favs)
    return result


def get_favorite_channels():
    if _catalog is None:
        refresh_catalog()
    favs = set(get_favorites())
    return [c for c in _catalog if c["id"] in favs]


# ---- Audio playback: ffmpeg downloads, Python buffers, sounddevice plays ----

# WHY THIS EXISTED AS A FIX (2026-11-30, Ashley's buffering complaint):
# ffplay only held about a quarter second of audio in its queue, so ANY
# network hiccup became an audible stutter, and every start cost a ~5s
# pre-buffer. The stream log proved it: the audio queue sat at ~24KB all
# session and emptied 69 times. Now ffmpeg downloads and decodes the stream
# to raw PCM on a pipe, a reader thread fills a ~20 second Python buffer,
# and sounddevice plays it. A hiccup shorter than the buffer is silent,
# and a dead download restarts itself without touching the UI.
#
# Diagnostics (what happened, when, underruns, restarts) still go to
# livetv_stream.log so "Upload Log" carries them.
LIVETV_STREAM_LOG = Path(__file__).parent / "livetv_stream.log"

FFMPEG = TOOLS_DIR / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
FFPLAY = TOOLS_DIR / ("ffplay.exe" if os.name == "nt" else "ffplay")

SAMPLE_RATE = 48000          # streams are 48kHz; ffmpeg resamples anything else
CHANNELS = 2
BITS = 2                     # 16-bit PCM
BYTES_PER_SECOND = SAMPLE_RATE * CHANNELS * BITS   # 192,000 bytes = 1s of audio
CHUNK_SECONDS = 1            # one buffer chunk = 1 second of audio
BUFFER_TARGET_SECONDS = 20   # how much audio to keep on hand; hiccups under
                             # this many seconds never reach the speaker
PREROLL_SECONDS = 5        # how much audio must be buffered BEFORE the
                           # speaker starts. The old code started the
                           # sounddevice stream the moment ffmpeg was
                           # spawned, with an empty queue, so the first
                           # seconds of a channel — and any slow start —
                           # played as silence / stutter even though the
                           # 20s buffer existed. It was a cap, not a
                           # pre-roll: nothing ever waited for it to fill.
PREROLL_TIMEOUT_SECONDS = 10  # longest to wait for the pre-roll, then
                              # start anyway with whatever is queued
DEAD_NETWORK_SECONDS = 15    # no data at all for this long -> restart download
QUEUE_MAX_CHUNKS = BUFFER_TARGET_SECONDS * 2       # hard cap (7.7 MB max)


def _creation_flags():
    if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        return subprocess.CREATE_NO_WINDOW
    return 0


def _legacy_ffplay_cmd(stream_url):
    """The old ffplay command line, kept only as a last-resort fallback
    for machines where sounddevice cannot open an output device."""
    return [
        str(FFPLAY),
        "-nodisp",
        "-vn",
        "-autoexit",
        "-loglevel", "info",
        "-stats",
        "-reconnect", "1",
        "-reconnect_streamed", "1",
        "-reconnect_delay_max", "2",
        "-fflags", "nobuffer",
        "-probesize", "500000",
        "-analyzeduration", "500000",
        stream_url,
    ]


class LiveStreamPlayer:
    """Plays a live stream's audio through a big in-memory buffer.

    Threads:
      reader   - pulls raw PCM from ffmpeg's stdout into the queue
      monitor  - notices a dead download and forces a restart
      output   - opens the sounddevice stream (or falls back to ffplay)

    The sounddevice callback pulls from the queue on the audio thread.
    When the queue is empty it plays silence instead of stalling, so a
    hiccup only costs silence; the buffer refills as data trickles in.
    """

    def __init__(self, stream_url):
        self.url = stream_url
        self._running = False
        self._proc = None            # ffmpeg download/decode subprocess
        self._legacy_proc = None     # ffplay fallback, if sounddevice fails
        self._feed_disabled = False  # set when the ffplay fallback takes over
        self._queue = queue.Queue(maxsize=QUEUE_MAX_CHUNKS)
        self._carry = b""            # partial chunk not yet played
        self._last_data_at = 0.0
        self._t0 = 0.0
        self._restart_count = 0
        self._underrun_start = None
        self._underrun_episodes = 0
        self._underrun_seconds = 0.0
        self._log_f = None
        self._lock = threading.Lock()
        self._threads = []
        self._sd_stream = None

    # ---------------- public API ----------------

    def start(self):
        self._t0 = time.time()
        self._running = True
        self._open_log()
        self._log_line(f"engine: ffmpeg -> {BUFFER_TARGET_SECONDS}s python "
                       f"buffer -> sounddevice")
        try:
            self._spawn_ffmpeg()
        except FileNotFoundError as e:
            self.stop()
            raise
        self._start_thread(self._reader_loop, "livetv-reader")
        self._start_thread(self._monitor_loop, "livetv-monitor")
        self._start_thread(self._output_loop, "livetv-output")
        return self

    def stop(self):
        """Stop everything and close the diagnostics log. Idempotent."""
        if not self._running and self._log_f is None:
            return
        self._running = False
        self._close_output()
        self._kill_ffmpeg()
        for t in self._threads:
            t.join(timeout=3)
        self._threads = []
        self._log_line(f"stopped: {self._restart_count} download restart(s), "
                       f"{self._underrun_episodes} underrun episode(s) "
                       f"totaling {self._underrun_seconds:.1f}s of silence")
        self._close_log()

    def poll(self):
        """Subprocess-compat: None while running, -1 after stop()."""
        return None if self._running else -1

    # ---------------- output ----------------

    def _output_loop(self):
        # Wait for the pre-roll before the speaker starts, so a
        # channel never opens with silence while ffmpeg is still
        # connecting. The reader thread keeps filling the queue
        # while we wait; a slow start delays the audio a little
        # instead of stuttering it.
        deadline = time.monotonic() + PREROLL_TIMEOUT_SECONDS
        while self._running and not self._feed_disabled:
            queued_seconds = self._queue.qsize() * CHUNK_SECONDS
            if queued_seconds >= PREROLL_SECONDS:
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(0.1)
        if not self._running:
            return
        self._log_line(f"pre-roll: {self._queue.qsize() * CHUNK_SECONDS}s "
                       "buffered before audio started")
        try:
            self._start_sounddevice()
            self._log_line("audio output started (sounddevice)")
        except Exception as e:
            if not self._running:
                return
            self._log_line(f"sounddevice output failed ({e}); "
                           "falling back to ffplay")
            self._start_legacy_ffplay()

    def _start_sounddevice(self):
        import sounddevice as sd
        self._sd_stream = sd.OutputStream(
            samplerate=SAMPLE_RATE,
            channels=CHANNELS,
            dtype="int16",
            blocksize=4096,
            latency="high",
            callback=self._sd_callback,
        )
        self._sd_stream.start()

    def _sd_callback(self, outdata, frames, time_info, status):
        # Audio thread: must be fast, never raise, never block.
        try:
            total = frames * CHANNELS * BITS
            mv = memoryview(outdata).cast("B")
            filled = 0
            while filled < total:
                if self._carry:
                    n = min(len(self._carry), total - filled)
                    mv[filled:filled + n] = self._carry[:n]
                    self._carry = self._carry[n:]
                    filled += n
                    continue
                try:
                    chunk = self._queue.get_nowait()
                except queue.Empty:
                    chunk = None
                if chunk is None:
                    break
                n = min(len(chunk), total - filled)
                mv[filled:filled + n] = chunk[:n]
                self._carry = chunk[n:] if n < len(chunk) else b""
                filled += n
            if filled < total:
                mv[filled:] = b"\x00" * (total - filled)
                self._note_silence((total - filled) / BYTES_PER_SECOND)
            else:
                self._note_data()
        except Exception:
            try:
                outdata[:] = 0
            except Exception:
                pass

    def _note_silence(self, seconds):
        if self._underrun_start is None:
            self._underrun_start = time.monotonic()
            self._log_line("buffer drained; playing silence while the "
                           "network catches up")
        else:
            self._underrun_seconds += seconds

    def _note_data(self):
        if self._underrun_start is not None:
            dur = time.monotonic() - self._underrun_start
            self._underrun_start = None
            self._underrun_episodes += 1
            self._log_line(f"buffer refilled after {dur:.1f}s of silence")

    def _start_legacy_ffplay(self):
        # The buffered feed is off; ffplay plays directly to the device
        # with its own reconnect flags, same as before the fix.
        self._feed_disabled = True
        self._kill_ffmpeg()
        if not FFPLAY.exists():
            self._log_line("no ffplay.exe for the fallback either; "
                           "stream is not audible")
            return
        self._legacy_proc = subprocess.Popen(
            _legacy_ffplay_cmd(self.url),
            stdout=subprocess.DEVNULL,
            stderr=self._log_f if self._log_f is not None else subprocess.DEVNULL,
            creationflags=_creation_flags(),
        )

    def _close_output(self):
        if self._sd_stream is not None:
            try:
                self._sd_stream.stop()
                self._sd_stream.close()
            except Exception:
                pass
            self._sd_stream = None
        if self._legacy_proc is not None:
            if self._legacy_proc.poll() is None:
                try:
                    self._legacy_proc.terminate()
                    self._legacy_proc.wait(timeout=3)
                except Exception:
                    try:
                        self._legacy_proc.kill()
                    except Exception:
                        pass
            self._legacy_proc = None

    # ---------------- download ----------------

    def _spawn_ffmpeg(self):
        if not FFMPEG.exists():
            raise FileNotFoundError(
                "ffmpeg.exe not found in tools/ folder. Place it next to "
                "ffplay.exe.")
        cmd = [
            str(FFMPEG),
            "-hide_banner",
            "-loglevel", "warning",
            # Auto-reconnect if the live feed hiccups, instead of dying.
            "-reconnect", "1",
            "-reconnect_streamed", "1",
            "-reconnect_delay_max", "2",
            "-i", self.url,
            # Audio only: decode the audio track and write raw 16-bit PCM
            # to stdout; the reader thread buffers it.
            "-vn", "-sn", "-dn",
            "-acodec", "pcm_s16le",
            "-ar", str(SAMPLE_RATE),
            "-ac", str(CHANNELS),
            "-f", "s16le",
            "pipe:1",
        ]
        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=self._log_f if self._log_f is not None else subprocess.DEVNULL,
            bufsize=0,
            creationflags=_creation_flags(),
        )
        # Grace period after every (re)start before the monitor worries.
        self._last_data_at = time.time()
        if self._restart_count:
            self._log_line(f"restarted download (attempt #{self._restart_count})")

    def _kill_ffmpeg(self):
        proc, self._proc = self._proc, None
        if proc is None:
            return
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def _reader_loop(self):
        while self._running:
            proc = self._proc
            if proc is None:
                time.sleep(0.5)
                continue
            fd = proc.stdout.fileno()
            try:
                while self._running:
                    want = BYTES_PER_SECOND * CHUNK_SECONDS
                    buf = b""
                    while len(buf) < want:
                        r = os.read(fd, min(65536, want - len(buf)))
                        if not r:
                            break
                        buf += r
                    if not buf:
                        break  # EOF: ffmpeg stopped writing
                    self._last_data_at = time.time()
                    self._queue_put(buf)
            except (OSError, ValueError):
                pass  # pipe closed (we killed the process) or gone
            if not self._running:
                break
            if self._feed_disabled:
                self._log_line("switched to ffplay fallback; buffered feed "
                               "stopped")
                break
            code = proc.poll()
            if code is None:
                self._kill_ffmpeg()  # alive but pipe is gone
            self._log_line(f"download stopped (ffmpeg exit {code}); "
                           "will restart")
            time.sleep(1.0)
            if self._running and not self._feed_disabled:
                self._restart_count += 1
                try:
                    self._spawn_ffmpeg()
                except Exception as e:
                    self._log_line(f"restart failed: {e}")
                    time.sleep(2.0)

    def _queue_put(self, data):
        try:
            self._queue.put(data, block=False)
        except queue.Full:
            # Playback is behind (audio device stuck). Drop the oldest
            # chunk to stay live instead of piling up latency.
            try:
                self._queue.get_nowait()
                self._queue.put(data, block=False)
            except queue.Empty:
                pass

    def _monitor_loop(self):
        while self._running:
            time.sleep(1.0)
            if not self._running or self._feed_disabled:
                break
            if self._proc is None:
                continue
            idle = time.time() - self._last_data_at
            # Only restart a dead download when the buffer is
            # nearly empty too: if several seconds are still
            # queued, the show keeps playing while the network
            # catches up, and killing ffmpeg would throw away a
            # stream that was only slow, not dead.
            queued_seconds = self._queue.qsize() * CHUNK_SECONDS
            if idle >= DEAD_NETWORK_SECONDS and queued_seconds < 2:
                self._log_line(f"no audio data for {idle:.0f}s and only "
                               f"{queued_seconds}s buffered; restarting "
                               "download")
                self._kill_ffmpeg()  # reader sees EOF and respawns

    # ---------------- helpers ----------------

    def _start_thread(self, target, name):
        t = threading.Thread(target=target, daemon=True, name=name)
        t.start()
        self._threads.append(t)

    def _open_log(self):
        try:
            self._log_f = open(LIVETV_STREAM_LOG, "w",
                               encoding="utf-8", errors="replace")
            self._log_line(f"=== Live TV stream started "
                           f"{time.strftime('%Y-%m-%d %H:%M:%S')} ===")
            self._log_line(f"URL: {self.url}")
        except Exception:
            self._log_f = None

    def _log_line(self, text):
        f = self._log_f
        if f is None:
            return
        try:
            stamp = time.time() - self._t0
        except Exception:
            stamp = 0.0
        with self._lock:
            try:
                f.write(f"t+{stamp:8.1f}s {text}\n")
                f.flush()
            except Exception:
                pass

    def _close_log(self):
        with self._lock:
            if self._log_f is not None:
                try:
                    self._log_f.close()
                except Exception:
                    pass
                self._log_f = None


def start_stream(stream_url):
    """Start playing a stream's audio. Returns the LiveStreamPlayer handle.

    Audio flows ffmpeg -> ~20s python buffer -> sounddevice, so network
    hiccups stop being audible (see LiveStreamPlayer). Diagnostics are
    written to livetv_stream.log, fresh for each stream.
    """
    return LiveStreamPlayer(stream_url).start()


def stop_stream(handle):
    """Stop a running stream. Accepts a LiveStreamPlayer or an old-style
    subprocess (defensive, in case of a stale handle)."""
    if handle is None:
        return
    if isinstance(handle, LiveStreamPlayer):
        handle.stop()
        return
    if hasattr(handle, "poll") and handle.poll() is None:
        try:
            handle.terminate()
            handle.wait(timeout=3)
        except Exception:
            try:
                handle.kill()
            except Exception:
                pass
    try:
        lf = getattr(handle, "_livetv_logfile", None)
        if lf:
            lf.close()
    except Exception:
        pass
