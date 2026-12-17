import json
import os
import sqlite3
import subprocess
import sys
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

import pytest

import live


def _payload(device="test_device", playing=True, context="spotify:album:A",
             item="spotify:track:t"):
    return {"device": {"id": device}, "is_playing": playing,
            "context": {"uri": context} if context else None,
            "item": {"uri": item}}


@pytest.fixture
def cards(tmp_path):
    database_url = str(tmp_path / "cards.db")
    db = sqlite3.connect(database_url)
    db.execute("CREATE TABLE music(rfid TEXT, source TEXT, location TEXT)")
    db.executemany("INSERT INTO music VALUES (?, ?, ?)", [
        ("album-card", "spotify", "spotify:album:A"),
        ("series-card", "spotify_series", "spotify:playlist:P"),
        ("local-card", "local", "Hasenkinder"),
    ])
    db.commit()
    db.close()
    return database_url


# --- Spotify -----------------------------------------------------------------

@pytest.mark.parametrize("payload, state, context", [
    (_payload(), "playing", "spotify:album:A"),
    (_payload(playing=False), "paused", "spotify:album:A"),
    (_payload(device="phone"), "idle", None),      # the session is elsewhere
    (None, "idle", None),                          # nothing, or no answer
    (_payload(context=None), "playing", "spotify:track:t"),  # a lone track
])
def test_spotify_snapshot(payload, state, context):
    snap = live.SpotifyLive.from_payload(payload)
    assert (snap.state, snap.context) == (state, context)


def test_a_press_asks_spotify_once():
    """The snapshot's request is handed on to the player's decision"""
    import spotify
    player = spotify.SpotifyPlayer("r", None, "spotify:album:A")
    with patch.object(player, "check_playback_status",
                      wraps=player.check_playback_status) as check, \
            patch("spotify._session.get", return_value=MagicMock(
                status_code=200, json=MagicMock(return_value=_payload()))):
        live.SpotifyLive().snapshot(player)
        assert player._fresh_playback() == _payload()
    assert check.call_count == 1


def test_the_handed_on_status_is_used_only_once():
    import spotify
    player = spotify.SpotifyPlayer("r", None, "spotify:album:A")
    player.last_playback = _payload()
    player.reuse_status_once()
    player._fresh_playback()
    with patch.object(player, "check_playback_status") as check:
        player._fresh_playback()
    check.assert_called_once()


def test_an_album_card_is_recognised(cards):
    snap = live.Snapshot("playing", "spotify:album:A")
    assert live.SpotifyLive().card_for(cards, snap) == "album-card"


def test_a_series_card_is_recognised_by_any_of_its_episodes(cards):
    snap = live.Snapshot("paused", "spotify:album:E2")
    cache = {"episodes": [{"uri": "spotify:album:E1"},
                          {"uri": "spotify:album:E2"}]}
    with patch("live.utils.read_series_cache", return_value=cache):
        assert live.SpotifyLive().card_for(cards, snap) == "series-card"


def test_a_podcast_is_no_card(cards):
    snap = live.Snapshot("playing", "spotify:show:podcast")
    with patch("live.utils.read_series_cache", return_value=None):
        assert live.SpotifyLive().card_for(cards, snap) is None


def test_attaching_a_series_follows_the_playing_episode():
    player = MagicMock(is_series=True, episode_index=0,
                       episodes=[{"uri": "spotify:album:E1"},
                                 {"uri": "spotify:album:E2"}])
    live.SpotifyLive().attach(player,
                              live.Snapshot("playing", "spotify:album:E2"))
    assert player.episode_index == 1
    assert player.playback_started is True


def test_attaching_a_paused_album_does_not_claim_it_is_loaded():
    """spotifyd may have lost it; the next press must name the context"""
    player = MagicMock(is_series=False)
    live.SpotifyLive().attach(player,
                              live.Snapshot("paused", "spotify:album:A"))
    assert player.playback_started is False


# --- mpd -----------------------------------------------------------------------

def _mpd(status, queue=()):
    def run(argv, **kwargs):
        args = argv[1:]
        out = ""
        if args == ["status"]:
            out = status
        elif args[-1:] == ["playlist"]:
            out = "".join(f + "\n" for f in queue)
        return subprocess.CompletedProcess(argv, 0, out, "")
    return patch("local.subprocess.run", run)


@pytest.mark.parametrize("status, state", [
    ("T\n[playing] #1/2   0:01/3:00 (0%)\nvolume: 84%\n", "playing"),
    ("T\n[paused]  #1/2   0:01/3:00 (0%)\nvolume: 84%\n", "paused"),
    ("volume: 84%   repeat: off\n", "idle"),       # stopped
    ("", "idle"),                                  # mpd unreachable
])
def test_mpd_snapshot(status, state):
    with _mpd(status, ["Album/01.mp3"]):
        assert live.MpdLive().snapshot().state == state


def test_a_local_card_is_recognised_only_by_its_whole_queue(cards):
    mpd = live.MpdLive()
    own = live.Snapshot("playing", ("Hasenkinder/01.mp3",
                                    "Hasenkinder/02.mp3"))
    mixed = live.Snapshot("playing", ("Library/x.mp3", "Hasenkinder/01.mp3"))
    assert mpd.card_for(cards, own) == "local-card"
    assert mpd.card_for(cards, mixed) is None


def test_backend_asks_the_sources_the_box_has(monkeypatch):
    with patch("live.shutil.which", return_value=None):
        assert list(live.backend().sources) == ["spotify"]
    with patch("live.shutil.which", return_value="/usr/bin/mpc"):
        assert list(live.backend().sources) == ["spotify", "mpd"]
    monkeypatch.delenv("SPOTIFY_DEVICE_ID")
    with patch("live.shutil.which", return_value=None):
        assert list(live.backend().sources) == ["mpd"]   # say so, loudly


# --- a box with both (toem3 since 2026-12-18) ----------------------------------

class _Source:
    def __init__(self, snap):
        self.snap, self.commands = snap, []

    def snapshot(self, player=None):
        return self.snap

    def seen_by(self, player):
        return self.snap

    def pause(self):
        self.commands.append("pause")
        return True

    resume = next = previous = pause


def _speaker(spotify_snap, mpd_snap):
    return live.Speaker({"spotify": _Source(spotify_snap),
                         "mpd": _Source(mpd_snap)})


def test_the_playing_source_wins():
    paused = live.Snapshot("paused", "spotify:album:A", "spotify")
    playing = live.Snapshot("playing", ("x/1.mp3",), "mpd")
    assert _speaker(paused, playing).snapshot() == playing


def test_a_paused_source_beats_an_idle_one():
    paused = live.Snapshot("paused", ("x/1.mp3",), "mpd")
    assert _speaker(live.IDLE, paused).snapshot() == paused


def test_commands_go_to_the_source_that_answered():
    phone = live.Snapshot("playing", "spotify:show:p", "spotify")
    speaker = _speaker(phone, live.IDLE)
    speaker.pause(phone)
    assert speaker.sources["spotify"].commands == ["pause"]
    assert speaker.sources["mpd"].commands == []


def test_a_local_player_never_owns_spotify_playback():
    from local import AudioPlayer
    player = AudioPlayer("r", None, "Album")
    speaker = _speaker(live.IDLE, live.IDLE)
    snap = live.Snapshot("playing", "spotify:album:A", "spotify")
    assert speaker.owned_by(player, snap) is False


def test_resuming_mpd_silences_spotify_first():
    phone = live.Snapshot("playing", "spotify:show:p", "spotify")
    queue = live.Snapshot("paused", ("x/1.mp3",), "mpd")
    speaker = _speaker(phone, queue)
    speaker.resume(queue)
    assert speaker.sources["spotify"].commands == ["pause"]
    assert speaker.sources["mpd"].commands == ["pause"]   # i.e. resume


def test_a_local_card_silences_spotify_before_playing():
    import subprocess
    from local import AudioPlayer
    import local
    silenced = []
    with patch("local.before_play", lambda: silenced.append(True)), \
            patch("local.subprocess.run", return_value=subprocess.CompletedProcess(
                [], 0, "", "")):
        AudioPlayer("r", None, "Album").play()
    assert silenced == [True]


def test_a_failing_silence_never_stops_the_card():
    import subprocess
    from local import AudioPlayer

    def boom():
        raise RuntimeError("spotify down")

    calls = []
    with patch("local.before_play", boom), \
            patch("local.subprocess.run", side_effect=lambda argv, **kw: (
                calls.append(argv[1:]),
                subprocess.CompletedProcess(argv, 0, "", ""))[1]):
        AudioPlayer("r", None, "Album").play()
    assert ["-q", "add", "Album"] in calls
