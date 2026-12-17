import json
import queue
import re
from pathlib import Path

# Season parsing is shared with main.py (season_range.py,
# the bugs 1-6 fix, 2026-12-01): digits and word numbers
# ("season 3", "season three"), Young Sheldon = 7 seasons.
# If the file is missing, fall back to a local parser below.
try:
    from season_range import (
        parse_single_season as _parse_single_season,
        strip_season_clause as _strip_season_clause,
        parse_season_range as _parse_season_range,
    )
except ImportError:
    _parse_single_season = _strip_season_clause = None
    _parse_season_range = None

_SEASON_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18,
    "nineteen": 19, "twenty": 20,
}


def _season_token_number(token):
    """A season token ("3", "03", "three") as an int, or None."""
    if token is None:
        return None
    token = str(token).strip().lower()
    if token.isdigit():
        return int(token)
    return _SEASON_WORDS.get(token)


def _parse_season_command(text):
    """A season-switch request, or None.

    Ashley, 2026-12-01: "Can we make it so that I can
    switch to the season I want?" — "play Young Sheldon
    season 3", "play Classic Doctor Who season 8", "play
    season 3", and "switch to season 5" while a show is
    playing. Returns ('play_season', (show, season)) when a
    show is named, or ('switch_season', season) for the show
    that is already playing. A season range ("season 2
    through 6") is NOT a switch — ranges are for downloads —
    so it is left for the play/download handlers. A bare
    "season 2" is also left alone: after a voice search it
    is a download choice, not a switch (see main.py).
    """
    if not text:
        return None
    text = str(text).strip().lower()
    # A season switch is always asked for with a verb — "play
    # ... season 3", "switch to season 5". A bare "season 2"
    # is NOT a switch: after a voice search it is a download
    # choice (see main.py), so it must reach the fall-through.
    if not re.match(r"^(?:play|watch|switch|change|go)\b", text):
        return None
    season = None
    rest = None
    if _parse_single_season is not None:
        if _parse_season_range is not None and \
                _parse_season_range(text) is not None:
            return None
        season = _parse_single_season(text)
        if season is not None and _strip_season_clause is not None:
            rest = _strip_season_clause(text)
    if season is None:
        # Fallback when season_range.py is missing.
        if re.search(r"\bseasons?\s+(?:\w+)\s+"
                     r"(?:through|thru|to|and|-)\s+(?:\w+)\b", text):
            return None
        m = re.search(
            r"\bseasons?\s+(\d{1,2}|one|two|three|four|five|six"
            r"|seven|eight|nine|ten|eleven|twelve|thirteen"
            r"|fourteen|fifteen|sixteen|seventeen|eighteen"
            r"|nineteen|twenty)\b", text)
        if not m:
            return None
        season = _season_token_number(m.group(1))
        if season is None:
            return None
        rest = re.sub(
            r"\bseasons?\s+(?:\d{1,2}|one|two|three|four|five"
            r"|six|seven|eight|nine|ten|eleven|twelve|thirteen"
            r"|fourteen|fifteen|sixteen|seventeen|eighteen"
            r"|nineteen|twenty)\b", " ", text)
        rest = re.sub(r"\s+", " ", rest).strip(" .,")
    rest = re.sub(
        r"^(?:play|watch|switch to|change to|go to)(?:\s+|$)", "",
        rest or "")
    rest = re.sub(r"^of\s+", "", rest).strip()
    rest = re.sub(r"\s+channel\s*$", "", rest).strip()
    rest = re.sub(r"\s+(?:for me|now|please)\s*$", "", rest).strip()
    if not rest or rest in ("play", "watch", "switch", "switch to",
                            "change", "change to", "go", "go to", "to"):
        return ('switch_season', season)
    return ('play_season', (rest, season))


# Ashley, 2026-11-27: voice_control used to import sounddevice and
# vosk at the top level, so `import voice_control` failed with
# ImportError whenever either library was missing on her PC — and
# listening stayed off until the background pip install of both
# succeeded. Now both are loaded lazily, only when they are
# actually needed: vosk (Model / KaldiRecognizer) inside
# VoiceControl.__init__, only when the model folder exists, and
# sounddevice inside listen() / listen_for_wake_word(), only when
# actually listening. Importing this file now always succeeds,
# parsing is pure text and never needs either library, and
# VoiceControl() fails cleanly — FileNotFoundError for a missing
# model folder, ImportError with a plain reason for a missing
# library — instead of failing at import time.
_sd = None
_Model = None
_KaldiRecognizer = None


def _load_vosk():
    """Import vosk lazily; return (Model, KaldiRecognizer).

    Raises ImportError with a plain reason when vosk is not
    installed yet, so the caller can say so instead of crashing.
    """
    global _Model, _KaldiRecognizer
    if _Model is not None and _KaldiRecognizer is not None:
        return _Model, _KaldiRecognizer
    from vosk import Model as _M, KaldiRecognizer as _K
    _Model, _KaldiRecognizer = _M, _K
    return _Model, _KaldiRecognizer


def _load_sounddevice():
    """Import sounddevice lazily; return the module.

    Raises ImportError with a plain reason when sounddevice is
    not installed yet, so the caller can say so instead of
    crashing.
    """
    global _sd
    if _sd is not None:
        return _sd
    import sounddevice as _module
    _sd = _module
    return _sd


def __getattr__(name):
    """Keep `voice_control.sd` / `.Model` / `.KaldiRecognizer`
    working for anything that still reaches for them (for
    example the test suite, which patches
    `voice_control.sd.RawInputStream` to simulate a microphone
    failure) — but load them lazily, only when actually asked
    for, so merely importing this file never fails. A missing
    library raises ImportError here, exactly as the old
    top-level import did, but only for the code that asked.
    """
    if name == "sd":
        return _load_sounddevice()
    if name in ("Model", "KaldiRecognizer"):
        _model, _recognizer = _load_vosk()
        return _model if name == "Model" else _recognizer
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _clean_query(query):
    """Tidy a spoken search/download phrase into a show or movie name."""
    if not query:
        return ""
    query = query.lower().strip()
    # Drop trailing "and download it / and download" left over from
    # "search for X and download it".
    query = re.sub(r"\s+and\s+download(?:\s+it|\s+that|\s+this)?\s*$", "", query)
    # Drop a trailing "on audiovault / on audio vault / from audiovault".
    query = re.sub(r"\s+(?:on|from)\s+(?:audio\s*?vault|audiovault)\s*$", "", query)
    # Drop a trailing "on youtube / from youtube".
    query = re.sub(r"\s+(?:on|from)\s+(?:you\s*?tube|youtube)\s*$", "", query)
    query = re.sub(r"\s+please\s*$", "", query)
    # Honey, 2026-11-23: "search for Friends the sitcom new
    # description" returned nothing on AudioVault, because the site
    # search matches the show title, not those extra words.
    # "friends new description" -> 0 results, "friends the sitcom"
    # -> 0 results, but "friends" -> 54 results, including the exact
    # "Friends - Season 01 (1994) [US New Description]". So drop
    # those descriptive words here; main.py then picks the exact
    # show, preferring a New Description version, instead of
    # taking the first alphabetical result ("A Killer Among
    # Friends").
    # Drop "new description" first, then "the sitcom", then
    # "new description" again, so "friends the sitcom new
    # description" cleans all the way down to "friends".
    query = re.sub(r"\s+(?:us\s+)?new\s+description\s*$", "", query)
    query = re.sub(
        r"\s+(?:the\s+)?(?:sitcom|tv\s+show|tv\s+series|television\s+show)\s*$",
        "", query)
    query = re.sub(r"\s+(?:us\s+)?new\s+description\s*$", "", query)
    query = query.strip(" .,")
    # Drop a leading "for / a / an / the" left over from a split.
    query = re.sub(r"^(?:for|a|an|the)\s+", "", query)
    return re.sub(r"\s+", " ", query).strip()


def _normalise_heard(text):
    """Fold the ways Vosk (small model) commonly mishears Ashley
    back into the words she meant, before any command matching.

    Ashley, 2026-11-27: Samantha kept saying "Excuse me, I didn't
    understand" for plain commands. Two of them were mishearings
    the parser never allowed: "list me shows" (Vosk hears "my"
    as "me") and "list my shows" — the list pattern only allowed
    "list shows" / "list all shows" / "list the shows", so both
    fell through to "Excuse me". "doctor hugh / hue / hoo" is
    Vosk for "doctor who". None of this changes the words she
    actually said anywhere else: it only runs inside parsing,
    and only on these small, safe swaps.
    """
    if not text:
        return ""
    text = re.sub(r"\s+", " ", text.lower().strip())
    # "list me shows" / "list my shows" -> "list shows".
    text = re.sub(r"\blist (?:me|my)\b", "list", text)
    # "least shows" is Vosk for "list shows". Ashley, 2026-11-28:
    # "less the shows" is the same mishearing in wake-word mode
    # ("Sammy, list the shows I have" came through as "less the
    # shows i have"), so it folds back the same way.
    text = re.sub(r"\b(?:least|less) (?:the |all )?(shows?|channels?)\b",
                  r"list \1", text)
    # "doctor hugh / hue / hoo" -> "doctor who".
    text = re.sub(r"\bdoctor (?:hugh|hue|hoo|whoo)\b", "doctor who", text)
    # Filler at the edges: "please list shows", "list shows please".
    text = re.sub(r"^please\s+", "", text)
    text = re.sub(r"\s+please\s*$", "", text)
    text = re.sub(r"\s+(?:thank you|thanks)\s*$", "", text)
    return text.strip()


def _kind_from_text(text):
    """'movies' when the phrase names a movie/film, otherwise 'shows'."""
    if "movie" in text or "film" in text:
        return "movies"
    return "shows"


def _clean_name(name):
    """Tidy a spoken name into a short display name, or '' if unusable."""
    if not name:
        return ""
    name = name.lower().strip()
    name = re.sub(r"\s+please\s*$", "", name)
    name = name.strip(" .,!")
    # A name is one or two words; anything longer is probably a
    # sentence Vosk misheard, not a name.
    words = [w for w in re.split(r"\s+", name) if w]
    words = [w for w in words if re.fullmatch(r"[a-z][a-z'\-]*", w)]
    if not words:
        return ""
    words = words[:2]
    return " ".join(w.capitalize() for w in words)


class VoiceControl:
    # Honey asked for more time to speak, 2026-11-23. These used to be
    # 5 seconds for a one-time command and only 3 seconds after "Samantha",
    # which cut off slow speech and long show names. Raised again
    # 2026-11-23 evening, when she said the voice feature was broken
    # and asked for more time to speak and for it to hear her:
    # 20 seconds for a one-time command, 15 seconds after "Samantha".
    ONE_TIME_LISTEN_SECONDS = 20
    WAKE_WORD_COMMAND_SECONDS = 15
    # After the first words are heard, keep listening this long for
    # more words, so a pause between words does not cut her off.
    # Ashley, 2026-11-26: "make it so that it listens to every
    # word I say" — she speaks slowly and pauses between words,
    # and 2.5 seconds cut her off mid-sentence, so the rest of
    # her words were lost and Samantha said "Excuse me".
    PAUSE_GRACE_SECONDS = 4.0

    def __init__(self, model_path="vosk-model-small-en-us-0.15"):
        """Initialize voice recognition"""
        self.model_path = Path(model_path)
        self.model = None
        self.recognizer = None
        # Plain reason the microphone stream last failed with,
        # if it did (see listen): main.py reads this and says
        # it as a voice error, instead of silence.
        self.last_error = None
        self.is_listening = False
        self.wake_word_active = False
        self.audio_queue = queue.Queue()
        self.wake_word = "samantha"
        # Ashley, 2026-11-26: Samantha answers to more than one
        # name — Samantha, Sam, Sammy, Guide, and Metro. Longest
        # first, so "samantha" wins over "sam" inside it, and
        # "sammy" wins over "sam". wake_word stays "samantha"
        # for anything that only knows the one name.
        self.wake_words = ("samantha", "sammy", "sam",
                           "guide", "metro")
        # Load the Vosk model now, so a missing model fails here
        # — main.py then says "Voice control not available" —
        # instead of listening and silently returning nothing.
        # (This block used to sit after a `return` in
        # _strip_wake_word, where it could never run at all, so
        # the model was never loaded and listen() always
        # returned None. The typed-command parser in main.py
        # builds a bare parser when VoiceControl() raises, so
        # typing still works with no model.)
        # Ashley, 2026-11-27: vosk is imported lazily, only
        # when the model folder exists — a missing folder still
        # raises FileNotFoundError exactly as before, and a
        # missing vosk library raises ImportError with a plain
        # reason instead of failing at import time.
        if not self.model_path.exists():
            raise FileNotFoundError(f"Vosk model not found at {model_path}")
        try:
            _Model, _KaldiRecognizer = _load_vosk()
        except ImportError as e:
            raise ImportError(
                "Vosk is not installed yet, so Samantha cannot "
                "listen yet") from e
        self.model = _Model(str(self.model_path))
        self.recognizer = _KaldiRecognizer(self.model, 16000)

    def _find_wake_word(self, text):
        """Which wake word is in this text, or None.

        Word boundaries only, so "sam" does not fire inside
        "samantha" or inside another word, and "guide" does
        not fire inside "guided".
        """
        m = re.search(r"\b(samantha|sammy|sam|guide|metro)\b", text)
        return m.group(1) if m else None

    def _strip_wake_word(self, text):
        """Strip a leading wake word ("Samantha, ..." / "Hey Sam, ...")."""
        return re.sub(
            r"^(?:hey\s+)?(?:samantha|sammy|sam|guide|metro)[,\s]+",
            "", text.strip())

    def audio_callback(self, indata, frames, time, status):
        """Callback for audio stream"""
        if status:
            print(f"Audio status: {status}")
        self.audio_queue.put(bytes(indata))

    def listen(self, duration=ONE_TIME_LISTEN_SECONDS):
        """Listen for speech for specified duration (seconds)"""
        if not self.model:
            return None

        self.is_listening = True
        self.recognizer.Reset()

        try:
            # Ashley, 2026-11-27: sounddevice is loaded lazily,
            # only when actually listening. A missing library is
            # caught by the except below, recorded in last_error,
            # and returns None — it never crashes the app.
            _sd_module = _load_sounddevice()
            with _sd_module.RawInputStream(samplerate=16000, blocksize=8000, dtype='int16',
                                 channels=1, callback=self.audio_callback):

                import time
                start_time = time.time()
                # Honey, 2026-11-23: "make it so that it can hear me".
                # Do not return on the very first words. Keep
                # collecting words, and only stop after a short
                # pause with no new words, or when time runs out.
                # queue.get() has a timeout now, so a silent mic
                # cannot block here forever past the duration.
                heard = ""
                last_heard_time = None

                while time.time() - start_time < duration and self.is_listening:
                    try:
                        data = self.audio_queue.get(timeout=0.5)
                    except queue.Empty:
                        if heard and last_heard_time is not None and (
                                time.time() - last_heard_time
                                > self.PAUSE_GRACE_SECONDS):
                            break
                        continue

                    if self.recognizer.AcceptWaveform(data):
                        result = json.loads(self.recognizer.Result())
                        text = result.get('text', '').strip()
                        if text:
                            heard = (heard + " " + text).strip() if heard else text
                            last_heard_time = time.time()
                    if heard and last_heard_time is not None and (
                            time.time() - last_heard_time
                            > self.PAUSE_GRACE_SECONDS):
                        break

                # Get final result, and add any trailing words to
                # what was already heard.
                result = json.loads(self.recognizer.FinalResult())
                text = result.get('text', '').strip()
                if text and text not in heard:
                    heard = (heard + " " + text).strip() if heard else text
                return heard if heard else None

        except Exception as e:
            # The microphone stream itself failed (no mic,
            # mic in use, sounddevice error): record the
            # plain reason so main.py can say it in
            # Samantha's voice, instead of returning None
            # silently and being treated as "she said nothing".
            self.last_error = str(e)[:200]
            print(f"Voice recognition error: {e}")
            return None
        finally:
            self.is_listening = False

    def listen_for_wake_word(self, callback):
        """Continuously listen for wake word, then command"""
        if not self.model:
            return

        self.wake_word_active = True
        self.recognizer.Reset()

        try:
            # Ashley, 2026-11-27: sounddevice is loaded lazily,
            # only when actually listening (see listen()).
            _sd_module = _load_sounddevice()
            with _sd_module.RawInputStream(samplerate=16000, blocksize=8000, dtype='int16',
                                 channels=1, callback=self.audio_callback):

                while self.wake_word_active:
                    try:
                        data = self.audio_queue.get(timeout=0.5)
                    except queue.Empty:
                        continue

                    if self.recognizer.AcceptWaveform(data):
                        result = json.loads(self.recognizer.Result())
                        text = result.get('text', '').strip().lower()

                        if text:
                            # Check for wake word — any of Samantha,
                            # Sam, Sammy, Guide, Metro (Ashley, 2026-11-26).
                            heard = self._find_wake_word(text)
                            if heard:
                                # Wake word detected, notify callback
                                callback('wake_word_detected')

                                # "Samantha, play" often arrives as one
                                # utterance, so keep anything said after
                                # the wake word in that same breath as the
                                # command instead of throwing it away and
                                # waiting for a second utterance.
                                remainder = re.split(
                                    r"\b" + re.escape(heard) + r"\b",
                                    text, maxsplit=1)[1]
                                remainder = remainder.strip(" ,").strip()
                                if remainder:
                                    callback('command', remainder)
                                    self.recognizer.Reset()
                                    continue

                                # Listen for command after wake word.
                                # Honey asked for more time here too:
                                # 15 seconds instead of 8, and keep
                                # collecting words through a pause,
                                # so slow speech is heard in full.
                                self.recognizer.Reset()
                                import time
                                start_time = time.time()
                                command_text = ""
                                last_heard_time = None

                                while time.time() - start_time < self.WAKE_WORD_COMMAND_SECONDS and self.wake_word_active:
                                    try:
                                        data = self.audio_queue.get(timeout=0.5)
                                    except queue.Empty:
                                        if command_text and last_heard_time is not None and (
                                                time.time() - last_heard_time
                                                > self.PAUSE_GRACE_SECONDS):
                                            break
                                        continue

                                    if self.recognizer.AcceptWaveform(data):
                                        result = json.loads(self.recognizer.Result())
                                        text = result.get('text', '').strip()
                                        if text:
                                            command_text = (
                                                (command_text + " " + text).strip()
                                                if command_text else text)
                                            last_heard_time = time.time()
                                    if command_text and last_heard_time is not None and (
                                            time.time() - last_heard_time
                                            > self.PAUSE_GRACE_SECONDS):
                                        break

                                # Get final result if nothing yet
                                if not command_text:
                                    result = json.loads(self.recognizer.FinalResult())
                                    command_text = result.get('text', '').strip()
                                else:
                                    result = json.loads(self.recognizer.FinalResult())
                                    tail = result.get('text', '').strip()
                                    if tail and tail not in command_text:
                                        command_text = (command_text + " " + tail).strip()

                                # Send command to callback
                                if command_text:
                                    callback('command', command_text)
                                else:
                                    callback('no_command')

                                # Reset for next wake word
                                self.recognizer.Reset()

        except Exception as e:
            print(f"Wake word listening error: {e}")
            callback('error', str(e))
        finally:
            self.wake_word_active = False

    def stop_listening(self):
        """Stop listening"""
        self.is_listening = False
        self.wake_word_active = False

    def parse_command(self, text):
        """Parse recognized text into a command"""
        if not text:
            return None

        text = text.lower().strip()

        # Honey, 2026-11-23 evening: she does not have to say
        # Samantha's name all the time. In one-time mode
        # (Ctrl+Shift+B, the push button) she just says the
        # command, for example "search for Young Sheldon".
        # Strip a leading wake word — Samantha, Sam, Sammy,
        # Guide, or Metro (Ashley, 2026-11-26) — here, so
        # it is optional and never becomes part of the show name.
        # The wake-word path already strips it; this covers the
        # push-button path too.
        text = self._strip_wake_word(text)
        # Ashley, 2026-11-27: fold Vosk mishearings ("list me
        # shows", "doctor hugh") back into the words she meant,
        # before any command matching (see _normalise_heard).
        text = _normalise_heard(text)

        # --- "I'm leaving" / "I'm back": Ashley, 2026-12-17.
        # Pause while she is away, play from the same spot when
        # she is back. Checked first: "I'll be right back" has
        # "back" in it, which the rewind check below would
        # otherwise take, and "hi, I'm back" would be a greeting.
        if re.search(
                r"\b(?:i'm|i am|im)\s+(?:leaving|heading out|stepping out"
                r"|going out|going away|going to leave|gonna leave)\b"
                r"|\b(?:be|i'll be|ill be|i will be)\s+right back\b"
                r"|\bi(?:'ll| will|ll) be back\b|\bbrb\b"
                r"|\bpause (?:it )?(?:until|till|while) i\b",
                text):
            return 'im_leaving'
        if re.search(r"\b(?:i'm|i am|im)\s+(?:back|home)\b", text):
            return 'im_back'
        # "start over" / "play it from the beginning" (Ashley,
        # 2026-12-17). Checked before rewind and play below.
        if re.search(
                r"\bstart (?:it |this |the episode |the show )?over\b"
                r"|^(?:play |start |go to |go )?(?:it |this |the episode "
                r"|this episode |the show )?(?:from|at|back to) the "
                r"(?:very )?(?:beginning|start)(?: please)?$"
                r"|\brestart (?:it|this|the episode|the show|episode)\b"
                r"|\bstart (?:it |this |the episode )?again\b",
                text):
            return 'restart_episode'

        # --- Name: Honey asked 2026-11-23 that Samantha learn her
        # name when she tells it to her, and remember it. Checked
        # before search/download/play, so "my name is Honey" is not
        # swallowed by another command.
        name_command = self._parse_name_command(text)
        if name_command is not None:
            return name_command

        # --- "I'm good": Ashley, 2026-11-26. Samantha asks
        # "How are you doing?" in the greeting, and Ashley
        # answers "I am good". Checked before search/play, so
        # "good" is not swallowed by another command, and
        # before the TV guide, so "I'm doing good" is not
        # treated as a guide request. main.py answers in
        # Samantha's own voice, then reads her channels and
        # what comes up next, without her having to ask.
        if re.search(
                r"\b(?:i am|i'm|im|i feel|i'm doing|i am doing"
                r"|i'm feeling|i am feeling|doing|feeling)\s+"
                r"(?:good|great|fine|okay|ok|well|wonderful"
                r"|fantastic|awesome|happy|better|alright"
                r"|pretty good|really good)\b", text):
            return 'feeling_good'
        if text in ("good", "i'm good", "i am good", "all good",
                    "doing good", "feeling good", "i feel good",
                    "i'm doing good", "i am doing good"):
            return 'feeling_good'

        # --- "Can you hear me?": Ashley, 2026-11-26. When she
        # asks if Samantha can hear her, Samantha answers
        # "Yes, I can hear you" in her own voice. Checked
        # before search/play, so it is not treated as a
        # search for a show called that.
        if re.search(
                r"\bcan you hear me\b|\bdo you hear me\b"
                r"|\bdid you hear me\b|\bcan you hear\b"
                r"|\bare you listening\b|\bcan you hear us\b",
                text):
            return 'can_you_hear_me'

        # --- "Why can't you hear me?": Ashley, 2026-11-27.
        # "can you hear me" is checked above and answers
        # "Yes, I can" — but only honestly, in main.py, when
        # listening is really available. This is the
        # diagnostic version: Samantha tells her whether she
        # can hear, and if not, why (model installing /
        # missing / failed). Checked before the install
        # check below, or "hear me" in the question would be
        # read as "install the listening model".
        if re.search(
                r"\bwhy\b.*\b(?:can'?t|cannot|can not|don'?t)\b.*"
                r"\bhear\b"
                r"|\bwhy\b.*\bhear\b.*\bme\b",
                text):
            return 'listening_status'

        # --- Install the listening model: Ashley, 2026-11-27.
        # "install the listening model" / "get Samantha
        # listening" / "make Samantha listen" — the one
        # checkable step in the app for listening, like
        # "install my reading voice" is for the reading
        # voice. Checked before search/play so it is not
        # treated as a show search, and after "can you hear
        # me" / "why can't you hear me" above so those
        # questions are not read as install requests.
        if re.search(
                r"\b(?:install|get|set up|setup|fix)\b.*"
                r"\b(?:listening|listen|hearing)\b"
                r"|\bget samantha listening\b"
                r"|\bmake samantha (?:listen|hear)\b"
                r"|\bsamantha (?:listen|hear me)\b"
                r"|\binstall (?:the )?listening model\b"
                r"|\bstart listening\b"
                # "Samantha, listen" arrives here with the wake
                # word already stripped, as just "listen".
                r"|^\s*listen\s*(?:to me)?\s*$",
                text):
            return 'install_listening_model'

        # --- Reading-voice diagnostic: Ashley, 2026-11-27.
        # "why is my reading voice not ready" / "what happened
        # to my reading voice" — Samantha tells her the last
        # install reason and state, so nobody has to guess.
        # Checked BEFORE the install check below, or "reading
        # voice ... ready" in the question would be read as
        # "install my reading voice".
        if re.search(
                r"\bwhy\b.*\breading voice\b"
                r"|\bwhat happened to my reading voice\b"
                r"|\bwhat(?:'s|s| is) wrong with (?:my )?reading voice\b"
                r"|\breading voice\b.*\bnot ready\b",
                text):
            return 'reading_voice_status'

        # --- Install the reading voice: Ashley, 2026-11-26.
        # "install my reading voice" / "get my reading voice
        # ready" — the one checkable step in the app for the
        # Edge TTS reading voice. Checked before search/play so
        # it is not treated as a show search.
        if re.search(
                r"\b(?:install|get|set up|setup|fix)\b.*\breading voice\b"
                r"|\breading voice\b.*\b(?:ready|install|set up|setup)\b",
                text):
            return 'install_reading_voice'

        # --- Install everything: Ashley, 2026-11-27.
        # "install everything I need" / "get everything ready"
        # — get every library the app needs, not just the
        # reading voice, so nothing needs Command Prompt.
        # Checked before search/play so it is not treated as
        # a show search, and after the reading-voice check so
        # "install my reading voice" still wins.
        if re.search(
                r"\b(?:install|get|set up|setup|fix)\b.*"
                r"\b(?:everything|all (?:the )?things?|all of it)\b"
                r"|\bget everything ready\b"
                r"|\binstall (?:all|every) (?:requirement|update)s?\b",
                text):
            return 'install_requirements'

        # --- List shows: Ashley, 2026-11-26. "What are my
        # options?" / "tell me the list of shows I have so I
        # can choose a channel". Checked before live-TV search
        # and before the TV guide, so "what shows do I have"
        # is not treated as a guide or a show search.
        if re.search(
                r"\bwhat are my (?:options|choices)\b"
                r"|\bwhat can i (?:watch|choose)\b"
                r"|\bwhat shows? (?:do i have|have i got|are there)"
                r"|\blist (?:all )?(?:the )?shows?\b"
                # Ashley, 2026-11-27: "list me shows" / "list my
                # shows" is what Vosk hears for "list my shows",
                # and it fell through to "Excuse me" because the
                # pattern above only allowed "list shows" /
                # "list all shows" / "list the shows". _normalise_
                # heard() already folds "list me/my" to "list",
                # and this also catches it directly, so either
                # path works. Same for "what do I have to watch"
                # and "show me what shows I have", which also
                # fell through to "Excuse me" before.
                r"|\blist (?:me|my)\b.*\bshows?\b"
                r"|\bwhat (?:do i|can i|should i|have i) (?:have to )?watch\b"
                r"|\bwhat do i have to watch\b"
                r"|\bshow me (?:what )?(?:shows?|options|choices)\b"
                r"|\bshow me what shows? (?:i have|do i have)\b"
                r"|\btell me what shows? (?:i have|do i have)\b"
                r"|\bwhat shows? (?:can i watch|do you have)\b"
                r"|\blist (?:what|the) shows? (?:i have|do i have)\b"
                r"|\bwhat are my shows?\b", text):
            return 'list_shows'
        if re.search(
                r"\b(?:list|show|tell me|read|name)\b.*\bchannels?\b",
                text) and ("list" in text or "what" in text
                           or "show" in text or "tell" in text
                           or "read" in text or "name" in text):
            return 'list_channels'
        if re.search(r"\bwhat channels? (?:do i|have i|are there)"
                     r"|\bwhat are my channels?\b", text):
            return 'list_channels'

        # --- Game Show Network guide: Honey asked 2026-11-23
        # for another guide for the Game Show Network, so she
        # knows what is coming up next there. Checked before the
        # general TV guide, so "on Game Show Network" is not
        # swallowed by it.
        if "game show network" in text and ("next" in text or "guide" in text or "coming up" in text or "what" in text):
            m = re.search(r"(?:on|for)\s+(?:the\s+)?game show network", text)
            return ('livetv_guide', 'game show network')
        if re.search(r"\bwhat(?:'s| is) (?:on|coming up)(?: next)? on\b", text):
            m = re.search(r"\bon\s+(.+)$", text)
            if m:
                return ('livetv_guide', m.group(1).strip())

        # --- Next episode: Ashley, 2026-12-17. "next file" and
        # "next episode" were taken by the TV guide check below
        # (it matches any "next"), so they read the guide
        # instead of going to the next episode. A command with
        # "next episode/file/track" in it goes to the next file,
        # unless it is a question ("what's the next episode"),
        # which is still the guide.
        if (re.search(r"\bnext\s+(?:episode|file|track)\b", text)
                and not re.search(r"\bwhat|\bwhich|\btell me|\bguide\b",
                                  text)):
            return 'next_file'
        # "next channel" and "next season" had the same problem
        # ("previous channel" / "previous season" always worked).
        if (re.search(r"\bnext\s+channel\b", text)
                and not re.search(r"\bwhat|\bwhich|\btell me|\bguide\b",
                                  text)):
            return 'next_channel'
        if (re.search(r"\bnext\s+(?:season|folder)\b", text)
                and not re.search(r"\bwhat|\bwhich|\btell me|\bguide\b",
                                  text)):
            return 'next_folder'

        # --- TV guide: Honey asked 2026-11-23 for the whole
        # TV guide of what is coming up next, read by Samantha.
        # Checked before search, so "what's next" is not
        # swallowed by a show search.
        if re.search(
                r"\b(?:what(?:'s| is)|tell me|give me|samantha,?\s+)?"
                r"(?:what(?:'s| is)\s+)?(?:coming up|on|next|up next)\b",
                text) and ("next" in text or "guide" in text or "coming up" in text):
            return 'whats_next'
        if "tv guide" in text or "television guide" in text:
            return 'whats_next'

        # --- Fix mixed-up shows: Honey asked 2026-11-23 that
        # shows she already has are still mixed up with other
        # shows. Checked before search/download, so "fix the
        # mixed up shows" is not swallowed by a show search.
        if re.search(
                r"\b(?:fix|unmix|un-mix|sort out|straighten out)\b.*"
                r"\b(?:mixed|mix|mixed up|mix up|mixed-up)\b",
                text):
            return 'fix_mixed_channels'
        if re.search(r"\bshows? (?:are|is) mixed up\b", text):
            return 'fix_mixed_channels'
        if re.search(r"\bunmix\b", text):
            return 'fix_mixed_channels'

        # --- Live TV: Honey asked 2026-11-23 that Samantha also
        # play live channels, like Game Show Network and other
        # channels. Checked before YouTube/AudioVault search and
        # before generic "play", so "play Game Show Network live"
        # is not swallowed by play/pause or by a show search.
        live = self._parse_live_tv(text)
        if live is not None:
            return live

        # --- Delete a channel's downloads: Honey asked 2026-11-23
        # to get rid of the downloads for "A Killer Among Friends"
        # (the wrong Friends download). Checked before the generic
        # download handlers, so "delete ... downloads" is not
        # treated as a download request.
        delete_dl = self._parse_delete_downloads(text)
        if delete_dl is not None:
            return delete_dl

        # --- Stop listening: bug 4 fix, 2026-12-01. "Samantha,
        # stop listening" turns every listening mode off. Checked
        # before play/pause below, so the word "stop" in it does
        # not fire play/pause instead.
        if re.search(r"\bstop listening\b", text) or re.search(
                r"\bturn off listening\b", text):
            return 'stop_listening'
        # --- Download everything missing: Ashley, 2026-12-14.
        # "download everything I'm missing", "get all my missing
        # episodes", "fill in the missing episodes". Checked
        # before the generic download handlers below, so it is
        # not taken as a search for a show called "everything".
        if re.search(
                r"\b(?:download|get|fetch|fill in)\b.*"
                r"\b(?:everything|all)\b.*\bmissing\b"
                r"|\b(?:download|get|fetch|fill in)\b.*"
                r"\bmissing (?:episodes?|seasons?|shows?)\b",
                text):
            return 'download_everything_missing'
        # --- Download all: bug 5 fix, 2026-12-01. "download all"
        # (or "download them all") after a voice search means
        # download every result she just heard. Only the bare
        # phrase, checked before the generic download handlers
        # below — "download all seasons of Young Sheldon" names
        # a show and is a fresh download command, not this.
        if re.search(
                r"^download (?:them )?all(?: of them)?\s*(?:please)?$",
                text.strip()):
            return 'download_all'

        # Download status / cancel: check before the generic "download".
        if 'download status' in text or 'downloads status' in text or 'what is downloading' in text:
            return 'download_status'
        if 'cancel download' in text or 'stop download' in text:
            return 'cancel_downloads'
        # "download it" / "download the first one" means the last search
        # result. Skip this when the sentence is "search for X and
        # download it", which names X and is handled below.
        if 'and download' not in text and re.search(
                r"\bdownload\s+(?:it|that|this|the first(?: one| result)?)\b", text):
            return 'download_first'

        # --- YouTube search and download ---
        # Checked before AudioVault, so "search for X on YouTube" is
        # not swallowed by the plain AudioVault "search for X" pattern.
        # Honey asked for the same voice search and download for
        # YouTube as for AudioVault, 2026-11-23.
        yt_download = self._parse_youtube_download(text)
        if yt_download is not None:
            return yt_download
        yt_search = self._parse_youtube_search(text)
        if yt_search is not None:
            return yt_search

        # --- AudioVault search and download ---
        # These are checked before play/pause/navigation, so a show name
        # containing one of those words (for example "play") does not
        # swallow the search or download.
        download = self._parse_download(text)
        if download is not None:
            return download
        search = self._parse_search(text)
        if search is not None:
            return search

        # --- Switch season: Ashley, 2026-12-01. "play Young
        # Sheldon season 3", "switch to season 5" while a show
        # is playing. Checked before the generic play_channel
        # below, so "play Young Sheldon season 3" is not
        # swallowed as a channel called "young sheldon season
        # 3", which does not exist. Download and search above
        # already claimed "download ... season 2" and "search
        # for ... season 2", so those are untouched.
        season_cmd = _parse_season_command(text)
        if season_cmd is not None:
            return season_cmd

        # --- Previous episode: Ashley, 2026-12-17. Only "previous
        # file" / "previous track" / "last file" went back one
        # episode. "previous episode", "play the previous
        # episode" and "go back an episode" did something else:
        # nothing, a search for a show called "previous episode",
        # and a 10 second rewind. Checked before the play-a-named-
        # channel and rewind handlers below, so those phrases
        # reach the previous file instead.
        if re.search(
                r"\b(?:previous|last|prior)\s+(?:episode|file|track)\b"
                r"|\b(?:go\s+)?back\s+(?:an|one|1)\s+episode\b"
                r"|\bepisode\s+before\b",
                text):
            return 'prev_file'
        # --- Play a named channel/show: Ashley, 2026-11-26.
        # After Samantha reads the list of shows, Ashley picks
        # one by name: "play Friends", "watch Classic Doctor
        # Who", "play the Frasier channel". Checked before the
        # generic play/pause below, so "play Friends" switches
        # to that channel instead of just toggling play/pause.
        # Live TV is already handled above.
        m = re.search(
            r"^(?:play|watch|switch to|go to)\s+(?:the\s+)?"
            r"(.+?)(?:\s+channel)?\s*$", text)
        if m:
            # Ashley, 2026-11-27: "play Classic Doctor Who
            # please" used to keep "please" in the name, so
            # the channel lookup for "classic doctor who
            # please" found nothing and Samantha said she
            # does not have it. Clean the name the same way
            # searches are cleaned (trailing "please" out,
            # "doctor hugh" back to "doctor who").
            name = _clean_query(m.group(1))
            name = _normalise_heard(name)
            name = re.sub(r"\s+(?:for me|now)\s*$", "", name).strip()
            if name and name not in (
                    "it", "that", "this", "live tv",
                    "live television", "tv", "television",
                    "music", "something", "the"):
                return ('play_channel', name)

        # Play/Pause commands.
        # Ashley, 2026-11-27: this used to be a substring
        # test ("play" in text, "stop" in text), so any word
        # containing them fired it — "playing", "stopped",
        # "playback", and, worst, words from the show itself
        # while Samantha was listening during playback, which
        # paused the show in the middle. Whole words only now.
        if re.search(r"\b(?:play|pause|resume|stop)\b", text):
            return 'play_pause'

        # Channel commands
        if 'next channel' in text:
            return 'next_channel'
        if 'previous channel' in text or 'last channel' in text:
            return 'prev_channel'

        # Navigation commands
        if 'next file' in text or 'next track' in text:
            return 'next_file'
        if 'previous file' in text or 'previous track' in text or 'last file' in text:
            return 'prev_file'
        if 'next folder' in text or 'next season' in text:
            return 'next_folder'
        if 'previous folder' in text or 'previous season' in text or 'last folder' in text:
            return 'prev_folder'

        # Seek commands. "back" used to be a substring test too,
        # so "playback" / "background" fired rewind; whole words
        # only now (see the play/pause note above).
        if re.search(r"\b(?:rewind|back)\b", text) or 'go back' in text:
            return 'rewind'
        if re.search(r"\b(?:forward|skip|fast forward)\b", text):
            return 'fastforward'

        # A bare "download" with no show named: keep the old behaviour
        # (show recent additions to pick from).
        if 'download' in text:
            return 'download'

        return None

    def _parse_name_command(self, text):
        """Name commands. Returns ('set_name', name), 'what_is_my_name',
        'forget_name', 'what_is_your_name' or 'greet', or None.

        Samantha learns the name only when Honey tells it to her, by
        voice — "my name is Honey" / "call me Honey" — and main.py
        saves it with _set_user_name, so she remembers it after a
        restart. She never guesses a name she has not been told.
        """
        # In one-time mode the whole utterance can start with
        # a wake word ("Samantha, ..." / "Sam, ..."); in
        # wake-word mode it is already stripped.
        text = self._strip_wake_word(text)

        if re.search(r"\bforget my name\b|\bforget what my name is\b",
                     text):
            return 'forget_name'
        if re.search(r"\bwhat(?:'s| is) my name\b"
                     r"|\bdo you know my name\b"
                     r"|\bwho am i\b"
                     r"|\bwhat do you call me\b", text):
            return 'what_is_my_name'
        if re.search(r"\bwhat(?:'s| is) your name\b|\bwho are you\b",
                     text):
            return 'what_is_your_name'
        if re.search(r"^(?:hello|hi|hey|good morning|good afternoon"
                     r"|good evening)\b", text):
            return 'greet'

        match = re.search(
            r"(?:my name is|my name's|call me|remember my name is"
            r"|remember my name's|please call me|you can call me)"
            r"\s+([a-z][a-z' \-]{0,30})",
            text)
        if match:
            name = _clean_name(match.group(1))
            if name and name.lower() not in (
                    "samantha", "sam", "sammy", "guide", "metro",
                    "you", "me"):
                return ('set_name', name)
        return None

    def _parse_live_tv(self, text):
        """Return a live-TV command, or None.

        'play_live_tv' | ('play_live_channel', name) |
        ('search_live_channels', name) | 'stop_live_tv'
        """
        if 'live' not in text and 'game show network' not in text:
            return None
        if re.search(r"\bstop\s+(?:the\s+)?live\s+(?:tv|television|channel)\b", text):
            return 'stop_live_tv'
        # Honey, 2026-11-23: voice search should do live shows too,
        # as well as AudioVault search and download. So "search live
        # for Game Show Network", "search for Game Show Network
        # live", "search for live shows" and "search for Game Show
        # Network" all go to the live-channel search, not to an
        # AudioVault show search for a show called that.
        if re.search(r"\b(?:search|find|look for|look up)\b", text):
            if "live" in text or "game show network" in text:
                m = re.search(
                    r"(?:search|find|look for|look up)\s+(?:for\s+)?(.+)", text)
                q = ""
                if m:
                    q = _clean_query(m.group(1))
                    # Strip leading filler words, in any order:
                    # "live for", "for live", "live channels for",
                    # "live tv shows for", and so on.
                    while True:
                        q2 = re.sub(
                            r"^(?:live|for|tv|television|shows?|channels?|channel)\s+",
                            "", q)
                        if q2 == q:
                            break
                        q = q2
                    q = re.sub(
                        r"\s+(?:live|channel|channels|tv|television|shows?|show)\s*$",
                        "", q)
                    q = q.strip()
                    # "search for live shows" / "find live tv" name
                    # no channel at all, so search all live channels.
                    if q in ("live", "tv", "television", "shows", "show",
                             "channels", "channel", "for"):
                        q = ""
                if q:
                    return ('search_live_channels', q)
                return 'search_live_channels'
        # "search live channels for Game Show Network"
        m = re.search(r"(?:search|find)\s+(?:live\s+)?(?:tv\s+)?channels?\s+(?:for\s+)?(.+)", text)
        if m and 'live' in text:
            q = _clean_query(m.group(1))
            q = re.sub(r"\s+(?:live|channel|channels|tv|television)\s*$", "", q)
            if q:
                return ('search_live_channels', q)
            return 'search_live_channels'
        # "play Game Show Network live" / "play live channel Game
        # Show Network" / "watch Game Show Network live"
        m = re.search(
            r"(?:play|watch|tune\s+(?:in\s+)?to)\s+(?:a\s+|an\s+|the\s+)?"
            r"(?:live\s+)?(?:tv\s+)?(?:channel\s+)?(.+?)\s+live\b", text)
        if m:
            q = _clean_query(m.group(1))
            if q:
                return ('play_live_channel', q)
        m = re.search(
            r"(?:play|watch|tune\s+(?:in\s+)?to)\s+(?:a\s+|an\s+|the\s+)?"
            r"live\s+(?:tv\s+|television\s+)?(?:channel\s+)?(.+)", text)
        if m:
            q = _clean_query(m.group(1))
            if q in ("tv", "television", "channel", "channels"):
                return 'play_live_tv'
            if q:
                return ('play_live_channel', q)
            return 'play_live_tv'
        if re.search(r"\bplay\s+(?:the\s+)?live\s+(?:tv|television|channels?)\b", text):
            return 'play_live_tv'
        if 'game show network' in text and re.search(r"\b(?:play|watch)\b", text):
            return ('play_live_channel', 'game show network')
        return None

    def _parse_delete_downloads(self, text):
        """Return ('delete_channel_downloads', name),
        'delete_channel_downloads' (current channel), or None.

        Honey, 2026-11-23: "whenever I tell it to delete the
        show, it deletes it." So this must catch every way she
        says it, not only "delete ... downloads":
        "delete Friends", "delete the show", "delete this show",
        "delete A Killer Among Friends", "get rid of this show".
        "delete the show" / "delete this show" / "delete it"
        means the channel playing right now, so main.py deletes
        the current channel. Vosk may hear "amongst" for "among",
        so normalise it here; main.py matches "killer among
        friends" either way.
        """
        if not re.search(r"\b(?:delete|remove|get rid of)\b", text):
            return None
        text = text.replace('amongst', 'among')
        # "delete the show" / "delete this show" / "delete this
        # channel" / "delete it" - the current show.
        if re.search(
                r"(?:delete|remove|get rid of)\s+(?:the\s+|this\s+)?"
                r"(?:show|channel|episode|movie|it|that|them)\s*$", text):
            return 'delete_channel_downloads'
        m = re.search(
            r"(?:delete|remove|get rid of)\s+(?:the\s+)?(.+?)\s+downloads?\b", text)
        if m:
            q = _clean_query(m.group(1))
            q = re.sub(r"^(?:the\s+)?channel\s+", "", q)
            if q and q not in ('them', 'it', 'those', 'these'):
                return ('delete_channel_downloads', q)
            return 'delete_channel_downloads'
        m = re.search(
            r"(?:delete|remove|get rid of)\s+(?:the\s+)?downloads?\s+(?:for|of)\s+(?:the\s+)?(.+)", text)
        if m:
            q = _clean_query(m.group(1))
            if q:
                return ('delete_channel_downloads', q)
        # "delete Friends" / "delete A Killer Among Friends" /
        # "delete the show Friends" - a named show, no "downloads"
        # word needed.
        m = re.search(
            r"(?:delete|remove|get rid of)\s+(?:the\s+)?"
            r"(?:show\s+|channel\s+)?(.+)", text)
        if m:
            q = _clean_query(m.group(1))
            q = re.sub(r"\s+(?:show|channel|downloads?)\s*$", "", q)
            if q and q not in ('them', 'it', 'those', 'these', 'show',
                               'channel', 'episode', 'movie'):
                return ('delete_channel_downloads', q)
            return 'delete_channel_downloads'
        if re.search(r"\bdelete\s+(?:the\s+)?channel\b", text):
            return 'delete_channel_downloads'
        return None

    def _parse_youtube_search(self, text):
        """Return ('search_youtube', query) or 'search_youtube', or
        None when this is not a YouTube search."""
        if "youtube" not in text and "you tube" not in text:
            return None
        text = text.replace("you tube", "youtube")

        patterns = [
            # "search for a TV show Close Enough on YouTube"
            r"(?:search|find|look for|look up)\s+(?:for\s+)?(?:a\s+|an\s+|the\s+)?"
            r"(.+?)\s+(?:on|from)\s+youtube\b",
            # "search YouTube for Close Enough" / "find YouTube Close Enough"
            r"(?:search|find)\s+youtube\s+(?:for\s+)?(.+)",
            # "search on YouTube for Close Enough"
            r"(?:search|find)\s+(?:on\s+)?youtube\s+(?:for\s+)?(.+)",
            # "search Close Enough on YouTube" is caught by the first
            # pattern; "search Close Enough YouTube" by this one.
            r"(?:search|find)\s+(?:for\s+)?(.+?)\s+youtube\s*$",
            # "get Young Sheldon Who Wants to Be a Millionaire on
            # YouTube" - Honey, 2026-11-23: "get" means find it
            # for her on YouTube, so this is a YouTube search,
            # not a download. She picks from the results, or
            # says "download it" after.
            r"(?:get|fetch|bring(?:\s+me)?|show\s+me)\s+(?:me\s+)?"
            r"(?:a\s+|an\s+|the\s+)?(.+?)\s+(?:on|from)\s+youtube\b",
        ]
        for pattern in patterns:
            match = re.search(pattern, text)
            if match:
                query = _clean_query(match.group(1))
                query = re.sub(
                    r"^(?:tv\s+shows?|shows?|movies?|films?|videos?|songs?|music)\s+",
                    "", query)
                if query and query not in ("youtube",):
                    return ("search_youtube", query)
                return "search_youtube"

        if re.search(r"\b(?:search|find)\s+youtube\b", text):
            return "search_youtube"
        return None

    def _parse_youtube_download(self, text):
        """Return ('download_youtube', query) when Honey names
        something to download from YouTube, or None otherwise."""
        if "download" not in text:
            return None
        if "youtube" not in text and "you tube" not in text:
            return None
        text = text.replace("you tube", "youtube")

        patterns = [
            # "search and download Close Enough on YouTube"
            r"(?:search|find)\s+(?:for\s+)?(?:a\s+|an\s+|the\s+)?"
            r"(.+?)\s+and\s+download(?:\s+it|\s+that|\s+this)?\s*"
            r"(?:(?:on|from)\s+youtube)?\s*$",
            # "download from YouTube Close Enough"
            r"download\s+(?:from\s+)?youtube\s+(?:for\s+)?(.+)",
            # "download YouTube Close Enough"
            r"download\s+youtube\s+(?:a\s+|an\s+|the\s+)?(.+)",
            # "download Close Enough from YouTube"
            r"download\s+(?:a\s+|an\s+|the\s+)?(.+?)\s+(?:on|from)\s+youtube\b",
        ]
        for pattern in patterns:
            match = re.search(pattern, text)
            if match:
                query = _clean_query(match.group(1))
                # "search youtube for X and download it" leaves a
                # leading "youtube for" in the captured name.
                query = re.sub(r"^youtube\s+(?:for\s+)?", "", query)
                query = re.sub(
                    r"^(?:tv\s+shows?|shows?|movies?|films?|videos?|songs?|music)\s+",
                    "", query)
                if query and query not in ("status", "it", "that", "this",
                                           "youtube"):
                    return ("download_youtube", query)
        return None

    def _parse_search(self, text):
        """Return ('search_shows'|'search_movies', query) or a plain
        search command, or None when this is not a search."""
        kind = _kind_from_text(text)

        patterns = [
            # "search for a TV show Close Enough"
            # "find a movie Ghostbusters"
            r"(?:search|find|look for|look up)\s+(?:for\s+)?(?:a\s+|an\s+|the\s+)?"
            r"(?:tv\s+shows?|shows?|movies?|films?)\s+(?:called\s+|named\s+)?(.+)",
            # "search audiovault for Close Enough"
            r"search\s+(?:audio\s*?vault|audiovault)\s+(?:for\s+)?(.+)",
            r"find\s+(?:audio\s*?vault|audiovault)\s+(?:for\s+)?(.+)",
            # "search for Close Enough on audiovault"
            r"(?:search|find)\s+(?:for\s+)?(.+?)\s+on\s+(?:audio\s*?vault|audiovault)\b",
            # "search for Close Enough" / "find Close Enough"
            r"(?:search|find)\s+(?:for\s+)?(.+)",
        ]
        for pattern in patterns:
            match = re.search(pattern, text)
            if match:
                query = _clean_query(match.group(1))
                # "search movies" / "search tv" with no name is a plain
                # search, not a search for a show called "movies".
                if query in ("movie", "movies", "film", "films",
                             "show", "shows", "tv", "tv show", "tv shows"):
                    return f"search_{kind}"
                if query:
                    return (f"search_{kind}", query)
                return f"search_{kind}"

        # Old exact phrases, kept for compatibility.
        if 'search movie' in text or 'find movie' in text:
            return 'search_movies'
        if 'search show' in text or 'find show' in text or 'search tv' in text:
            return 'search_shows'
        return None

    def _parse_download(self, text):
        """Return ('download_shows'|'download_movies', query) when Honey
        names something to download, or None when this is not a
        named download."""
        if 'download' not in text:
            return None

        kind = _kind_from_text(text)

        # "search and download Close Enough" / "find and download it"
        match = re.search(
            r"(?:search|find)\s+(?:for\s+)?(?:a\s+|an\s+|the\s+)?"
            r"(?:tv\s+shows?|shows?|movies?|films?)?\s*(?:called\s+|named\s+)?"
            r"(.+?)\s+and\s+download(?:\s+it|\s+that|\s+this)?\s*$",
            text)
        if match:
            query = _clean_query(match.group(1))
            if query:
                return (f"download_{kind}", query)

        # "download a TV show Close Enough" / "download Close Enough"
        match = re.search(
            r"download\s+(?:a\s+|an\s+|the\s+)?"
            r"(?:tv\s+shows?|shows?|movies?|films?)?\s*(?:called\s+|named\s+)?(.+)",
            text)
        if match:
            query = _clean_query(match.group(1))
            # "download status" and "download it" are handled above;
            # anything left here is a named download.
            if query and query not in ("status", "it", "that", "this"):
                return (f"download_{kind}", query)
        return None
