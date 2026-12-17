"""What this box is playing right now, whoever started it (TODO 43)

A card's player only knows what it put on the speaker itself. Music also
arrives in other ways: pushed from a phone (regular on the Spotify boxes),
started from the command line, or left running in spotifyd or mpd across a
restart of this program. This module answers "what is playing here" for the
idle watchdog and the status page, and for the buttons, which control what
plays rather than replacing it. It never turns such playback into a card:
only a scan or a play press loads one (TODO 43, 2026-12-18).

A box can have both: create_player() plays local cards on a Spotify box too,
and toem3 has run both since 2026-12-18. Speaker asks every source the box has
and sends each command to the one that answered.
"""
import logging
import shutil
from dataclasses import dataclass

import local
import spotify
import utils


@dataclass(frozen=True)
class Snapshot:
    """One look at the speaker

    state: "playing" or "paused" on this box, or "idle" - nothing loaded here,
        the session is on another device, or the backend could not be asked.
    context: what is loaded, comparable between two snapshots. Spotify: the
        context URI (an album or playlist), or the track URI when there is no
        context. mpd: the queue, as a tuple of file paths.
    source: "spotify" or "mpd", whichever answered; None when idle.
    """
    state: str
    context: object = None
    source: str = None

    @property
    def playing(self):
        return self.state == "playing"

    @property
    def here(self):
        return self.state != "idle"


IDLE = Snapshot("idle")


class SpotifyLive:
    """This box's Spotify Connect device"""

    def snapshot(self, player=None):
        """Ask Spotify; through the player when there is one

        Through the player, the same request also refreshes the player's own
        state, and the player's next decision can reuse it rather than asking
        again - a press should cost one round trip, not two.
        """
        if player is not None:
            player.check_playback_status()
            player.reuse_status_once()
            return self.from_payload(player.last_playback)
        return self.from_payload(spotify.current_playback())

    def seen_by(self, player):
        """What the player's last status check saw, at no extra request"""
        return self.from_payload(player.last_playback)

    @staticmethod
    def from_payload(payload):
        if not payload:
            return IDLE
        device_id = (payload.get("device") or {}).get("id")
        if not device_id or device_id != spotify.configured_device_id():
            return IDLE
        context = ((payload.get("context") or {}).get("uri")
                   or (payload.get("item") or {}).get("uri"))
        return Snapshot("playing" if payload.get("is_playing") else "paused",
                        context, "spotify")

    def owned_by(self, player, snap):
        return snap.here and snap.context in player._owned_contexts()

    def pause(self):
        return spotify.device_command("put", "pause")

    def resume(self):
        return spotify.device_command("put", "play")

    def next(self):
        return spotify.device_command("post", "next")

    def previous(self):
        return spotify.device_command("post", "previous")


class MpdLive:
    """mpd, the player for local cards"""

    def snapshot(self, player=None):
        line = local.status_line(quiet=True)
        if line is None:
            # Stopped: the queue may still be there, but nothing plays or
            # will continue on a bare resume, so it counts as nothing here.
            return IDLE
        state = ("playing" if line.startswith("[playing]")
                 else "paused" if line.startswith("[paused]") else "idle")
        if state == "idle":
            return IDLE
        return Snapshot(state, tuple(local.queue_files()), "mpd")

    def seen_by(self, player):
        return self.snapshot()  # mpc is local and cheap

    def owned_by(self, player, snap):
        return snap.here and local.queue_belongs_to(snap.context,
                                                    player.location)

    def pause(self):
        return local.mpc("-q", "pause") is not None

    def resume(self):
        return local.mpc("-q", "play") is not None

    def next(self):
        return local.mpc("-q", "next") is not None

    def previous(self):
        return local.mpc("-q", "prev") is not None


class Speaker:
    """Every source this box plays, asked together

    Answers with the source that is playing, else one that is paused, else
    idle. Asked through a player, its own source goes first and costs no
    extra Spotify request (see SpotifyLive.snapshot()).
    """

    def __init__(self, sources):
        self.sources = sources      # {"spotify": SpotifyLive(), "mpd": ...}

    @staticmethod
    def source_of(player):
        if player is None:
            return None
        return "mpd" if isinstance(player, local.AudioPlayer) else "spotify"

    def _ask(self, player, look):
        own = self.source_of(player)
        snaps = []
        for name, source in self.sources.items():
            snap = look(source, player if name == own else None)
            if snap.playing:
                return snap
            snaps.append(snap)
        return next((snap for snap in snaps if snap.here), IDLE)

    def snapshot(self, player=None):
        """One answer: the playing source, else the first paused, else idle

        Enough for "is anything playing". Not for deciding what a press acts
        on: with two sources paused, "the first" is just list order - on
        toem3 a play press found Spotify's paused playlist ahead of the mpd
        queue it had itself paused, and started the card (2026-12-18). Use
        snapshots() for that.
        """
        return self._ask(player, lambda source, p: source.snapshot(p))

    def snapshots(self, player=None):
        """Every source's own answer, in the order the sources are listed"""
        own = self.source_of(player)
        return [source.snapshot(player if name == own else None)
                for name, source in self.sources.items()]

    def seen_by(self, player):
        """After the player's own refresh, at no extra Spotify request"""
        return self._ask(player, lambda source, p:
                         source.seen_by(p) if p is not None
                         else source.snapshot())

    def owned_by(self, player, snap):
        return (player is not None and snap.source == self.source_of(player)
                and self.sources[snap.source].owned_by(player, snap))

    def _command(self, snap, name):
        source = self.sources.get(snap.source)
        return bool(source) and getattr(source, name)()

    def pause(self, snap):
        return self._command(snap, "pause")

    def resume(self, snap):
        if snap.source == "mpd":
            self.silence_spotify()
        return self._command(snap, "resume")

    def next(self, snap):
        return self._command(snap, "next")

    def previous(self, snap):
        return self._command(snap, "previous")

    def silence_spotify(self):
        """Pause Spotify if it is playing here, before a local card starts

        The reverse is librespot's own hook (config/librespot-event.sh).
        Asks first: pausing what is not playing is an error to Spotify.
        """
        spotify_live = self.sources.get("spotify")
        if spotify_live and spotify_live.snapshot().playing:
            logging.info("Pausing Spotify for a local card")
            spotify_live.pause()


def backend():
    """The sources this box has: Spotify if configured, mpd if installed

    On a box without Spotify, mpd is asked even if mpc is missing, so the
    failure shows in the log rather than the box going quietly deaf.
    """
    sources = {}
    if utils.spotify_configured():
        sources["spotify"] = SpotifyLive()
    if not sources or shutil.which("mpc"):
        sources["mpd"] = MpdLive()
    return Speaker(sources)
