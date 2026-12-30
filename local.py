import json
import logging
import re
import subprocess


def mpc(*args, timeout=5, quiet=False):
    """Run one mpc command, returning its stdout, or None if it failed

    An argument list, never a shell string: card locations are folder names
    like "Barenaked Ladies - Snacktime!", which a shell split into words - so
    the album never got added - and which could carry anything else a shell
    would act on.
    """
    try:
        result = subprocess.run(["mpc", *args], capture_output=True,
                                text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        logging.log(logging.DEBUG if quiet else logging.ERROR,
                    "mpc %s failed: %s", " ".join(args), e)
        return None
    if result.returncode != 0:
        logging.log(logging.DEBUG if quiet else logging.ERROR,
                    "mpc %s failed: %s", " ".join(args),
                    result.stderr.strip() or "exit %d" % result.returncode)
        return None
    return result.stdout


def status_line(quiet=False):
    """The "[playing] #3/12   0:07/3:21 (3%)" line, or None when stopped

    `mpc status` prints three lines while a track is loaded and only the
    "volume: ..." line once playback has stopped, e.g. at the end of an album.
    """
    lines = (mpc("status", quiet=quiet) or "").splitlines()
    return lines[1] if len(lines) > 1 else None


def mpd_is_ready():
    """Whether mpd answers at all - at boot it comes up after the player does"""
    return mpc("status", quiet=True) is not None


def mpd_is_playing():
    """Whether mpd is playing anything, card or not

    For the idle watchdog: a player restart leaves mpd playing with nothing in
    this process to ask, and the box used to switch off mid-album (toem3,
    2026-12-17). Paused, stopped, no mpc and mpd unreachable all count as not
    playing, as with spotify.device_is_playing().
    """
    return (status_line(quiet=True) or "").startswith("[playing]")


def _silence_spotify():
    """Pause Spotify on this box before mpd starts: ALSA would mix the two

    The reverse is librespot's own hook (config/librespot-event.sh). Never
    allowed to stop the card from playing.
    """
    try:
        # Lazy import to avoid circular dependency: spotify imports utils,
        # which imports AudioPlayer
        import spotify
        spotify.pause_if_playing_here()
    except Exception:
        logging.exception("Could not silence Spotify")


def queue_files():
    """The files in mpd's queue, in order"""
    return [f for f in (mpc("-f", "%file%", "playlist") or "").splitlines()
            if f]


def queue_belongs_to(files, location):
    """Whether a queue is exactly what a card at `location` loads

    A card loads one folder (or one file), so its queue is that and nothing
    else. A queue with anything else in it was put together by hand - on
    2026-12-17 toem3's held the whole library, and the card playing its
    folder's 4th track saved "track 17", which its own 10-track album does
    not have.
    """
    prefix = location.rstrip("/") + "/"
    return bool(files) and all(f == location or f.startswith(prefix)
                               for f in files)


class AudioPlayer:
    # See SpotifyPlayer.RESTART_THRESHOLD_MS.
    RESTART_THRESHOLD_SECONDS = 3

    def __init__(self, rfid, playback_state, location):
        self.rfid = rfid
        self.playback_state = (
            json.loads(playback_state)
            if playback_state
            else {"track": 1, "position": "0%"}
        )
        self.location = location
        self.playing = False
        # The button handler asks this to choose between toggling and a fresh
        # play() from the stored position - see SpotifyPlayer. Without it every
        # pause press on a local-only box raised AttributeError.
        self.playback_started = False
        logging.info("AudioPlayer initialized for RFID %s", self.rfid)

    def check_playback_status(self):
        line = status_line()
        # No state line means stopped, which has to count as not playing:
        # leaving `playing` as it was kept a finished album "playing" forever,
        # so the idle watchdog never powered the box off.
        match = re.search(r"\[(\w+)\]", line) if line else None
        self.playing = bool(match) and match.group(1) == "playing"

    def play(self):
        logging.info("Playing: %s", self.location)
        _silence_spotify()
        if (mpc("-q", "clear") is None
                or mpc("-q", "add", self.location) is None):
            # Usually a location that is not in mpd's library: a typo at
            # registration, or files copied without an `mpc update`.
            self.playing = False
            # Lazy import to avoid circular dependency: utils imports AudioPlayer
            import utils
            utils.play_sound("playback_error")
            return

        track = str(self.playback_state.get("track") or "").strip()
        # A track number saved while mpd was stopped is empty; start at 1.
        track = track if track.isdigit() else "1"
        if mpc("-q", "play", track) is None and track != "1":
            # A stored track the album does not have - the files changed, or
            # a foreign queue's position was saved before TODO 43. Silence
            # would be the alternative.
            logging.warning("Track %s is not in %s; starting at track 1",
                            track, self.location)
            self.playback_state = {"track": 1, "position": "0%"}
            mpc("-q", "play", "1")

        position = str(self.playback_state.get("position") or "").strip()
        if position and position != "0%":
            mpc("-q", "seek", position)
        self.playing = True
        self.playback_started = True

    def owns_playback(self, playback=None):
        """Whether mpd's queue is this card's album

        `playback` is accepted for SpotifyPlayer's signature and ignored:
        mpd is asked directly, which is local and cheap.
        """
        return queue_belongs_to(queue_files(), self.location)

    def toggle_playback(self):
        # Look first. A blind `mpc toggle` acted on whatever mpd held and
        # flipped our flag regardless, so on a queue started elsewhere the flag
        # ended up inverted and the card saved the other queue's position.
        line = status_line()
        if not self.owns_playback():
            logging.info("Reclaiming playback for RFID %s (mpd's queue is "
                         "not ours)", self.rfid)
            self.play()
            return
        if line is None:
            # Our album ran out: start it over from the saved state.
            self.play()
            return
        if line.startswith("[playing]"):
            mpc("-q", "pause")
            self.playing = False
        else:
            _silence_spotify()
            mpc("-q", "play")
            self.playing = True
        self.playback_started = True
        logging.info("Toggled playback: %s",
                     "Playing" if self.playing else "Paused")

    def pause_playback(self):
        mpc("-q", "pause")
        self.playing = False
        logging.info("Playback paused")

    def next_track(self):
        if not self.owns_playback():
            logging.info("Reclaiming playback for RFID %s instead of skipping",
                         self.rfid)
            self.play()
            return
        self._silence_spotify_if_paused()
        mpc("-q", "next")
        self.playing = True
        logging.info("Next track")

    def previous_track(self):
        if not self.owns_playback():
            logging.info("Reclaiming playback for RFID %s instead of going "
                         "back", self.rfid)
            self.play()
            return
        # Same rule as SpotifyPlayer: past the first few seconds, restart the
        # current track instead of skipping back.
        if self._elapsed_seconds() > self.RESTART_THRESHOLD_SECONDS:
            mpc("-q", "seek", "0")
            self.playing = True
            logging.info("Restarted the current track")
            return

        self._silence_spotify_if_paused()
        mpc("-q", "prev")
        self.playing = True
        logging.info("Previous track")

    @staticmethod
    def _silence_spotify_if_paused():
        """A skip on a paused card starts it, perhaps under a phone's music

        Only then: while the card plays, Spotify was silenced already, and
        asking again would cost every skip a round trip.
        """
        if not mpd_is_playing():
            _silence_spotify()

    def _elapsed_seconds(self):
        """Seconds into the current track, or 0 if it cannot be read"""
        line = status_line()
        match = re.search(r"(\d+):(\d\d)/", line) if line else None
        return int(match.group(1)) * 60 + int(match.group(2)) if match else 0

    def restart_playback(self):
        self.playback_state = {"track": 1, "position": "0%"}
        self.play()
        logging.info("Restarting playback")

    def refresh_playback_state(self):
        """Periodically record position; mpc queries are local and cheap

        Re-reads mpd first. The idle watchdog takes `playing` from here, and
        nothing else updates it when an album simply runs out.
        """
        self.check_playback_status()
        if self.playing:
            self.save_playback_state()

    def save_playback_state(self):
        # Lazy import to avoid circular dependency: utils imports AudioPlayer
        import utils

        try:
            if not self.owns_playback():
                # Another queue's position would be nonsense for this card;
                # keep the last one we recorded from our own.
                logging.info("mpd's queue is not ours; keeping the last known "
                             "position for RFID %s", self.rfid)
                return
            line = status_line()
            if line is None:
                # Stopped. The player only ever pauses, so mpd stops on its
                # own only when the album has run out: the next scan should
                # start it over, not replay the last seconds of its end.
                self.playback_state = {"track": 1, "position": "0%"}
            else:
                track = (mpc("current", "-f", "%position%") or "").strip()
                match = re.search(r"\((\d+)%\)", line)
                self.playback_state = {
                    "track": track or self.playback_state.get("track", 1),
                    "position": match.group(1) + "%" if match else "0%",
                }
            utils.persist_playback_state(self.rfid, self.playback_state)
            logging.info("Playback state saved for RFID %s", self.rfid)
        except Exception as e:
            logging.error("Error saving playback state: %s", e, exc_info=True)
