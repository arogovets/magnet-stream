# magnet-stream

**Movie Night**: watch a film on the TV from a magnet link or a file on your phone, with subtitles
timed line by line to the film's own audio.

- **Phone page** (`http://<computer>:8765/`): paste a magnet link (the computer downloads the torrent
  itself, in order, so playback starts after a few minutes) or send a video file from the phone.
- **TV page** (`http://<computer>:8765/tv`, any TV web browser, e.g. Samsung): plays the film while it
  is still arriving, lets you pick the audio track and the subtitles, remembers where you stopped.
- **Subtitles: Indonesian only** (no Malay). Searched on YIFY Subtitles and Podnapisi, then every line is
  timed to this file's audio by speech detection: while the film arrives (first 3, 10, 25 minutes, …)
  and over the whole film at the end.
- **Audio tracks**: starts with the film's original language (or English). Tracks without a language tag
  are identified by listening (Whisper tiny) and by the release name ("Dub + Original").
- **Series**: a magnet link for a season pack becomes one entry per episode. Only the episode you watch is
  downloaded, plus the next one in the background (the rest waits until you pick it, so a season doesn't eat
  mobile data). The TV groups episodes under their series, shows what's watched and where to go on, and plays
  the next episode by itself (10-second countdown). Subtitles are found per episode. Episode files sent from
  the phone join their series too.
- Converts what the TV can't play (HEVC, AC3/DTS, MKV/AVI) to H.264/AAC on the fly; plays the rest as is.

## Branches

| Branch | Subtitles | Install |
| --- | --- | --- |
| `main` (this one) | Indonesian | Linux (systemd user service) |
| [`mac-mini`](../../tree/mac-mini) | English or Russian, or off | one command on a Mac mini (launchd service) |

## Install on Linux

```bash
git clone https://github.com/arogovets/magnet-stream.git ~/Videos/MovieNight
bash ~/Videos/MovieNight/install.sh
```

No root needed: it installs ffmpeg (Homebrew or a static build) and a private Python 3.12 (uv) into that
folder, adds a user service that starts at login and restarts after a crash, runs a self-test and prints
the phone and TV addresses. Run `install.sh` again after `git pull` to update; films and settings stay.

`scripts/build-installer.sh` makes `dist/install.sh`, a single file with the app inside, for computers
without git.

## Layout

```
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
