import logging
import os
import sqlite3
import sys
import threading
import time
from contextlib import closing

from dotenv import load_dotenv

import buttons
import db_setup
import live
import local
import spotify
import status_web
import utils
from remote_sync import schedule_sync
from rfid import RfidReader

try:
    import led
except ImportError:
    led = None


class RFIDMusicPlayer:
    """Main application class for the RFID Music Player."""

    # How often to record the current playback position, in seconds. This is
    # the worst case a reclaim can rewind by, so it trades API calls against
    # how far back a story jumps when another device interrupts it.
    STATE_REFRESH_INTERVAL = 30

    # How often to pull newly registered cards from the sync API. Each poll is
    # a fresh TLS connection (remote_sync uses no Session), so this trades
    # against keeping the wifi radio out of power save on a battery device.
    SYNC_INTERVAL = 60

    # How often to look for a missing card reader, in seconds. A missing
    # reader used to end the program, and with it the buttons, the status page
    # and the idle shutdown - all of which work without one. It also exited 0,
    # so Restart=on-failure left the box silent until a reboot (toem3,
    # 2026-12-17: the reader had not enumerated). Now the program waits for it.
    READER_RETRY_INTERVAL = 5

    def __init__(self):
        self.player = None
        self.log_path = None
        self.player_lock = threading.Lock()
        self.last_activity = time.monotonic()
        self.last_play_check = None
        # The watchdog's last answer to "is this box playing anything",
        # whoever started it. The status page reads it, so the page and the
        # idle shutdown cannot disagree.
        self.box_playing = False
        # Asks the speaker what it is playing, whoever started it; built on
        # first use, once .env is loaded (see live.backend()).
        self.live = None
        self.activity_lock = threading.Lock()
        self.sync_done = threading.Event()
        self.db = None
        self.database_url = None
        self.rfid_reader = None
        self.button_handler = None

    def initialize(self):
        """Initialize the application configuration and logging."""
        load_dotenv()

        try:
            utils.verify_env_file(os.environ)
        except Exception as e:
            print(f"Config error: {e}")
            return False

        if os.getenv("DEVELOPMENT", "").lower() == "true":
            level = logging.DEBUG
        else:
            level = logging.INFO

        app_dir = os.path.dirname(os.path.abspath(__file__))
        app_name = os.getenv("APP_NAME", "rfid_music_player").lower()
        log_path = os.path.join(app_dir, f"{app_name}.log")
        # Remembered so the status page shows the log this run actually
        # writes, rather than guessing at the same name a second time.
        self.log_path = log_path

        logging.basicConfig(
            level=level,
            format='%(asctime)s [%(levelname)s] %(message)s',
            handlers=[
                logging.FileHandler(log_path),
                logging.StreamHandler()
            ]
        )

        # After basicConfig, not in verify_env_file: that runs before logging
        # exists, so the warning went nowhere. Said at every startup because
        # the failure mode of leaving this on is invisible and expensive - a
        # box that cannot power itself off keeps the bank awake all night
        # (item 34), and the symptom looks nothing like a leftover test flag.
        if os.getenv("SHUTDOWN_DRY_RUN", "").lower() == "true":
            logging.warning(
                "SHUTDOWN_DRY_RUN is set: this device will NOT power off. "
                "Remove it from .env when testing is done.")

        idle_time_env = os.environ.get("IDLE_TIME")
        self.idle_time = int(idle_time_env) if idle_time_env else 3600

        if utils.spotify_configured():
            # Surface an approaching refresh-token expiry while it is still
            # cheap to fix, rather than when playback stops.
            spotify.check_refresh_token_age()
        else:
            logging.info("No Spotify configured: local playback only")

        return True

    def setup_database(self):
        """Setup and connect to the database."""
        self.database_url = os.environ.get("DATABASE_URL")

        if not self.database_url:
            logging.error("DATABASE_URL environment variable is not set.")
            raise ValueError("DATABASE_URL environment variable is required.")

        if not os.path.exists(self.database_url):
            db_setup.create_db(self.database_url)
            logging.info("Database created at %s", self.database_url)

        self.db = sqlite3.connect(self.database_url)
        logging.info("Connected to database: %s", self.database_url)

    def setup_sync(self):
        """Setup database synchronization if enabled."""
        sync_enabled = os.environ.get("ENABLE_SYNC", "").lower() == "true"

        if sync_enabled:
            # schedule_sync runs its own thread and repeats. This used to
            # call sync_db directly, which syncs exactly once - so a newly
            # registered card only appeared after a service restart, and with
            # idle-shutdown that meant the next time someone switched the
            # device on.
            schedule_sync(self.database_url, self.sync_done,
                          interval=self.SYNC_INTERVAL)
            logging.info("Database sync enabled (polling every %ds)",
                         self.SYNC_INTERVAL)
        else:
            logging.info("Sync disabled.")

    def setup_hardware(self):
        """Setup hardware components (buttons, RFID reader)."""
        handler_type = os.getenv("BUTTON_HANDLER", "gpio")

        if led is None:
            # Silence here once cost an evening: the LED simply never lit, with
            # nothing in the log to say why. RPi.GPIO is installed system-wide
            # on the Pi, so a venv built without --system-site-packages hides
            # it and the import guard turns that into a no-op.
            logging.warning(
                "LED support unavailable (could not import led). On a Pi this "
                "usually means the venv was created without "
                "--system-site-packages, so the system RPi.GPIO is not visible.")

        # Create button handler
        try:
            self.button_handler = buttons.create_button_handler(
                handler_type,
                self.get_player,
                self.set_player,
                self.database_url,
                self.player_lock,
                self.reset_last_activity
            )
        except ValueError as e:
            # An unrecognised BUTTON_HANDLER is a configuration mistake, not a
            # missing device: say so clearly rather than crashing at startup.
            logging.error("%s. Set BUTTON_HANDLER to 'gpio' or 'ir'.", e)
        except (RuntimeError, FileNotFoundError) as e:
            logging.warning("Input handler setup failed: %s", e)

        # Built here, before the first card or press, so a local card already
        # silences Spotify on a box with both; the buttons share it.
        speaker = self.live_backend()
        logging.info("Sources: %s", ", ".join(speaker.sources))
        if self.button_handler:
            self.button_handler.live = speaker

        # One look only: if the reader is not there yet, next_card() keeps
        # looking, so nothing else has to wait for it.
        if not self.connect_reader():
            logging.error("Card reader not found - cards cannot be read until "
                          "it appears; looking for it every %ds",
                          self.READER_RETRY_INTERVAL)

    def connect_reader(self):
        """Try once to open the card reader; True if it is now open"""
        try:
            self.rfid_reader = RfidReader()
        except (FileNotFoundError, OSError) as e:
            # OSError: a device can vanish, or refuse to open, mid-sweep.
            logging.debug("Card reader not available: %s", e)
            return False
        return True

    def drop_reader(self):
        reader, self.rfid_reader = self.rfid_reader, None
        if reader:
            try:
                reader.close()
            except OSError:
                pass  # already gone with the device

    def next_card(self):
        """Block until a card is scanned, waiting out a missing reader"""
        while True:
            if self.rfid_reader is None:
                if not self.connect_reader():
                    time.sleep(self.READER_RETRY_INTERVAL)
                    continue
                logging.info("Card reader is back")
            try:
                return self.rfid_reader.read_code()
            except OSError as e:
                # Unplugged, or a brownout reset the USB port.
                logging.error("Card reader lost (%s) - looking for it every "
                              "%ds", e, self.READER_RETRY_INTERVAL)
                self.drop_reader()

    def start_status_page(self):
        """Serve the device's own status page, if it can be served

        A failure to bind is a missing page, never a failed startup: the
        player has to keep playing cards on a device where port 8080 is
        already taken.
        """
        try:
            status_web.start(self)
        except Exception as e:
            logging.warning("Status page unavailable: %s", e)

    def get_player(self):
        """Get the current player instance."""
        return self.player

    def set_player(self, new_player):
        """Set the current player instance."""
        self.player = new_player

    def reset_last_activity(self):
        """Reset the last activity timestamp."""
        with self.activity_lock:
            self.last_activity = time.monotonic()
            logging.debug("Last activity reset at %.0f", self.last_activity)

    def check_idle(self, now):
        """Shut down if nothing has happened for idle_time. True if it did."""
        with self.activity_lock:
            inactive_for = now - self.last_activity

        if inactive_for > self.idle_time:
            logging.info(
                "Watchdog: system has been idle for %.0f seconds", inactive_for)
            utils.shutdown(self.player)
            return True
        return False

    def record_playback_activity(self):
        """Record the current position, and treat playback as activity

        Only scans and button presses reset the idle timer, so without this a
        story longer than idle_time was cut off mid-way, and audio pushed to
        the device from a phone was invisible entirely.
        """
        with self.player_lock:
            player = self.player
            if player:
                # Bounds how far a reclaim can rewind: once another device
                # takes the session, our position is no longer visible.
                player.refresh_playback_state()

        live_backend = self.live_backend()
        if player:
            # check_playback_status(), which the refresh just ran, sets
            # `playing` only when this device is the active one - so this
            # covers a scanned card and anything pushed to us alike.
            playing = player.playing
            snap = live_backend.seen_by(player)
        else:
            # No card loaded: ask the speaker itself, or music pushed from a
            # phone, or left running across a restart of this program, would
            # count as idle and the box would switch off mid-album (toem3,
            # 2026-12-17). Costs one request per interval on Spotify boxes,
            # and only while no card is loaded.
            snap = live_backend.snapshot()
            playing = snap.playing

        self.adopt_playing_card(snap)

        self.box_playing = playing
        now = time.monotonic()
        if playing:
            self.reset_last_activity()
            if self.last_play_check is not None:
                self.record_play_time(now - self.last_play_check)
        self.last_play_check = now

    def live_backend(self):
        if self.live is None:
            self.live = live.backend()
            if len(self.live.sources) > 1:
                # Both reach the speaker through ALSA, which mixes them, so a
                # local card must silence Spotify before it starts.
                local.before_play = self.live.silence_spotify
        return self.live

    def adopt_playing_card(self, snap):
        """Load the local card whose music is already playing here (TODO 43)

        A restart of this program under running mpd playback leaves the
        speaker playing a card with no player for it. Loading it - without
        touching the music - lets its position be saved and the buttons treat
        it as that card. Content that is no card is left alone; the buttons
        control it directly. True if it adopted.

        mpd only. Adopting Spotify playback was built and removed on
        2026-12-18:
        - Its first position reading has nothing to be checked against, so
          a clock-jump position that lands inside the track would be saved
          over the card's good one (the poison of item 25 is consistent
          across readings, so waiting for a second one does not help).
        - create_player() falls back to transfer_playback() when the device
          is not ready, so a phone taking the session between the look and
          the build would have had it pulled away by a background thread.
        - Little was gained: a scan or play press already picks up a playing
          card (create_player's is_ready(), toggle_playback's third branch).
        """
        if not snap.here or snap.source != "mpd":
            return False
        backend = self.live_backend()
        with self.player_lock:
            current = self.player
            if current and backend.owned_by(current, snap):
                return False
            rfid = backend.card_for(self.database_url, snap)
            if not rfid or (current and current.rfid == rfid):
                return False
            try:
                with closing(sqlite3.connect(self.database_url)) as db:
                    music_data = utils.get_music_data(db, rfid)
                    player = (utils.create_player(music_data, retries=1)
                              if music_data else None)
                    if not player:
                        return False
                    backend.attach(player, snap)
                    self.player = player
                    utils.save_last_played(db, rfid)
            except Exception:
                # Never let this take the watchdog down: without it the box
                # no longer switches itself off.
                logging.exception("Could not adopt the playing card %s", rfid)
                return False
        logging.info("Card %s was already playing here; now following it",
                     rfid)
        return True

    def record_play_time(self, elapsed):
        """Count the interval since the last check as played

        Sampled, so each start and stop is off by up to one interval in
        opposite directions. Capped because a check delayed by a card scan
        holding player_lock does not mean the music played any longer.
        """
        seconds = min(elapsed, 2 * self.STATE_REFRESH_INTERVAL)
        try:
            utils.add_play_time(self.database_url, seconds)
        except sqlite3.Error as e:
            # Never let bookkeeping take the watchdog thread down with it:
            # without the watchdog the device no longer switches itself off.
            logging.warning("Could not record play time: %s", e)

    def start_watchdog(self):
        """Start the idle watchdog timer."""
        def watchdog_loop():
            # The first check right away rather than after one interval, so a
            # card left playing across a restart is picked up at once.
            last_state_refresh = time.monotonic() - self.STATE_REFRESH_INTERVAL
            while True:
                now = time.monotonic()
                self.check_idle(now)

                if now - last_state_refresh >= self.STATE_REFRESH_INTERVAL:
                    last_state_refresh = now
                    self.record_playback_activity()

                time.sleep(1)

        threading.Thread(target=watchdog_loop, daemon=True).start()

    def handle_rfid_scan(self, rfid):
        """Handle an RFID scan event."""
        logging.info("Scanned RFID: %s", rfid)

        with self.player_lock:
            # Check if RFID is already playing
            if self.player and rfid == self.player.rfid:
                utils.play_sound("confirm")
                utils.handle_already_playing(self.player)
            else:
                music_data = utils.get_music_data(self.db, rfid)

                if music_data:
                    utils.play_sound("confirm")

                    if self.player:
                        self.player.pause_playback()
                        self.player.save_playback_state()

                    # Start LED flashing
                    if led:
                        stop_event, thread = led.start_flashing(23, 0)
                    else:
                        stop_event, thread = None, None

                    try:
                        self.player = utils.create_player(music_data)
                    except Exception as e:
                        logging.exception(
                            f"Failed to create player. Error: {e}")
                        self.player = None
                    finally:
                        if self.player:
                            self.player.play()
                            # No need to hand the player to the input handler:
                            # it reads the live one through get_player().
                        else:
                            # create_player also returns None without raising,
                            # once it has exhausted its retries. That used to
                            # leave a child with silence and no way to tell a
                            # slow start from a broken one.
                            logging.error(
                                "Could not start playback for RFID %s", rfid)
                            utils.play_sound("playback_error")

                        utils.save_last_played(self.db, music_data["rfid"])

                        # Stop LED flashing
                        if led and stop_event and thread:
                            led.stop_flashing(stop_event, thread)
                else:
                    logging.warning("Unknown RFID %s", rfid)
                    utils.play_sound("error")

    def run(self):
        """Main application loop."""
        try:
            if not self.initialize():
                return 1

            self.setup_database()
            self.setup_sync()
            self.setup_hardware()
            self.start_status_page()

            self.start_watchdog()

            utils.play_sound("start")
            if led:
                led.turn_on_led(23)

            self.reset_last_activity()

            while True:
                rfid = self.next_card()
                self.reset_last_activity()
                self.handle_rfid_scan(rfid)

        except KeyboardInterrupt:
            logging.info("Application interrupted by user")
        except Exception as e:
            logging.exception(f"Unexpected error: {e}")
            return 1
        finally:
            self.cleanup()

        return 0

    def cleanup(self):
        """Clean up resources."""
        self.drop_reader()
        if self.db:
            self.db.close()


def main():
    """Entry point for the application."""
    app = RFIDMusicPlayer()
    return app.run()


if __name__ == "__main__":
    sys.exit(main())
