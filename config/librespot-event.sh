#!/bin/sh
# librespot --onevent hook for a box that plays both Spotify and local files.
#
# Both reach the headphone jack through ALSA, which mixes them: without this,
# Spotify pushed from a phone plays on top of a local card (toem3,
# 2026-12-17). When Spotify starts playing, pause mpd - the newest source
# wins. The player does the reverse itself, pausing Spotify before it starts
# a local card (TODO 43).
#
# Install as /usr/local/bin/toem-librespot-event and set, for raspotify, in
# /etc/raspotify/conf:
#   LIBRESPOT_ONEVENT=/usr/local/bin/toem-librespot-event
#
# librespot waits for this program, so it must return at once and never fail.

case "$PLAYER_EVENT" in
    playing)
        timeout 3 mpc -q pause >/dev/null 2>&1
        ;;
esac
exit 0
