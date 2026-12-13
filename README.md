# magnet-stream · Mac mini edition

**Movie Night** on a Mac mini: paste a magnet link on your phone, watch the film in the TV's web browser
a few minutes later, with **English or Russian subtitles, or none**, timed line by line to the film's own
audio.

## Install (one command)

Open Terminal on the Mac mini and run:

```bash
curl -fsSL https://raw.githubusercontent.com/arogovets/magnet-stream/mac-mini/install-mac.sh | bash
```

It puts everything in `~/Movies/MovieNight` (the app, a private Python 3.12, ffmpeg, your films), installs
a **launchd service** that starts when you log in and restarts the app if it ever stops, runs a self-test,
and prints two addresses:

- **phone**: `http://<mac-mini>:8765/`: paste a magnet link (or send a video file)
- **TV**: `http://<mac-mini>:8765/tv`: open it once in the TV's web browser and bookmark it

No admin password is needed, except once if the macOS firewall is on (so the TV can connect).
Run the same command again to **update**; films and settings stay.
Remove the service: `bash ~/Movies/MovieNight/install-mac.sh --uninstall`.

Needs **macOS 14 or newer on Apple Silicon** (13 on Intel) for magnet links; everything else also works on
older versions.

### Starting by itself

The service (a launchd agent) starts whenever this Mac's user is logged in and restarts the app if it
ever stops. After a restart or a power cut, the installer tells you which case applies to your Mac:
- **FileVault on** (the default on new Macs): the Mac waits at the start screen for the password; type it
  once and Movie Night starts by itself.
- **FileVault off**: turn on *System Settings > Users & Groups > Automatically log in as*, and the Mac
  logs in and starts Movie Night with nobody there.
- Also turn on *System Settings > Energy > Start up automatically after a power failure*, and
  *Prevent automatic sleeping when the display is off* (Movie Night keeps the Mac awake while a film plays
  or downloads, but the TV can't wake a sleeping Mac).

### Local network

Movie Night listens on all of the Mac's networks (port 8765), so the phone and the TV on the same Wi-Fi or
cable network open `http://<the Mac's address>:8765`. macOS 15's *Local Network* privacy setting only limits
connections a program opens to other devices, not connections coming in like these
([Apple TN3179](https://developer.apple.com/documentation/technotes/tn3179-understanding-local-network-privacy)).
The installer checks the address from Terminal and, if the macOS firewall is on, allows Movie Night through
it. Tip: reserve the Mac's address in the router (DHCP reservation) so the TV's bookmark keeps working;
iPhones can also use `http://<mac-name>.local:8765/`.

## Subtitles: English, Russian or off

- English and Russian subtitles are taken from the file itself or found online (YIFY Subtitles, Podnapisi;
  OpenSubtitles too with an account in `config.json`), matched to the release name.
- Every line is then timed to the film's audio by speech detection: while the film is still arriving
  (first 3, 10, 25 minutes…) and over the whole film at the end.
- On the TV, the **Subtitles** button switches **English → Russian → Off** (with a second version of a
  language if one was found). The choice is remembered: the next film starts the same way (with the
  other language if the chosen one isn't found). The very first film starts with English.
- Settings in `~/Movies/MovieNight/config.json`: `"subtitle_languages": ["en", "ru"]` and
  `"subtitle_default": "en"`, `"ru"` or `"off"`.

## Series

A magnet link for a season pack becomes one entry per episode. Only the episode you watch is downloaded,
plus the next one in the background; the rest waits until you pick it. The TV groups episodes under their
series, shows what's watched and where to go on, and plays the next episode by itself (10-second countdown,
or *Cancel*). Subtitles are found for each episode. Episode files sent from the phone join their series.

## Also

- Plays the film while it downloads (sequential download, jumps ahead when you seek).
- Audio: starts with the film's original language (or English); the Audio button switches tracks.
  Tracks without a language tag are recognised by listening (Whisper tiny) and by the release name.
- Converts what the TV can't play (HEVC, AC3/DTS, MKV/AVI) to H.264/AAC on the fly.

## Branches

| Branch | Subtitles | Install |
| --- | --- | --- |
| [`main`](../../tree/main) | Indonesian | Linux (systemd user service) |
| `mac-mini` (this one) | English or Russian, or off | macOS: `install-mac.sh` (launchd). `install.sh` still works on Linux. |

## Layout

```
install-mac.sh     one-command Mac installer (launchd service)
install.sh         Linux installer (systemd user service)
app/server.py      web server: phone + TV pages, API, conversion, subtitle timing
app/torrent.py     magnet links with libtorrent (sequential download, seek-aware piece deadlines)
app/subs.py        subtitle search (YIFY, subliminal), title lookup (IMDb, Wikidata)
app/sync.py        line-by-line timing of subtitles to the audio (WebRTC voice detection)
app/langid.py      spoken language of each audio track (faster-whisper)
app/media.py       ffprobe / ffmpeg plans: direct play, remux, HLS transcode, audio tracks
app/selftest.py    end-to-end self-test run after each install or update
app/static/        phone page, TV page, hls.js
```

Third-party: `app/static/hls.min.js` is [hls.js](https://github.com/video-dev/hls.js) 1.7.5, Apache License 2.0.
ffmpeg for macOS comes from Homebrew when installed, otherwise from the static builds at
[ffmpeg.martin-riedl.de](https://ffmpeg.martin-riedl.de) (checksum-verified).
