# Recording

- [Starting and stopping](#starting-and-stopping)
- [Files and segments](#files-and-segments)
- [Why fragmented MP4](#why-fragmented-mp4)
- [Timestamps and A/V sync](#timestamps-and-av-sync)
- [Which encoder is used](#which-encoder-is-used)
- [Recording without an encoder](#recording-without-an-encoder)
- [Tuning](#tuning)
- [Disk usage and housekeeping](#disk-usage-and-housekeeping)

## Starting and stopping

- **R** (or F7, or the camera icon in the control strip) toggles recording.
- `-r` starts recording as soon as the first frame arrives; put it in a camera's `opts` in `cameras.ini` to record that camera permanently.
- `--headless -r` records without a window (servers, cron jobs); `nova record [ID ...]` is the shorthand for every enabled camera in `cameras.ini`.
- Stopping Nova (window close, Ctrl-C, `nova stop`) closes the current segment cleanly.
- **A failure does not end recording.** When the disk is full, the folder becomes unwritable or the encoder fails, the segment is closed and recording starts again after 5, 10, 20, 40 s and then every 60 s for as long as it is switched on; meanwhile the camera icon is gray and `nova status` shows `record waiting`. Free the space and the next attempt picks it up.
- **Sound that stops is fetched again.** Some cameras stop sending the audio of a connection after minutes or hours while the video goes on, and send it again to a new connection. When audio that was flowing has been missing for 30 s, Nova reconnects (`no audio for 31 s while video keeps flowing; reconnecting` in the log; the picture pauses for a few seconds and the segment continues). A camera that drops its audio again soon after every connect is asked less and less often, up to once an hour; `NOVA_AUDIO_STALL` sets the wait in seconds, `0` leaves such recordings silent. A segment that got no sound at all is named in the log (`this segment has no sound`). One make of camera does this by the clock: it counts time in 1/360000 s in a 32-bit number, which starts again every 3 h 18 min 50 s (2^32 / 360000 s) after the camera was switched on; at that moment its video timestamps go back by 2^30 and it sends no more audio to the connections that exist (four such cameras here, each at its own moment, predicted to the second and captured). Nova sees the timestamps go back and does not wait the 30 s: it reconnects after 5 (`no audio for 5 s since the video timestamps went back N s`), so each of these cameras is without sound for about 11 s and without picture for about 6 s, seven times a day. Some connections come through that moment: on two of the four, in a day's recording, the camera sent 15 to 19 audio packets fewer (its sequence numbers say so), 2.4 to 3.7 s without sound, and went on with the new timestamps on the same connection; the file has a hole of that length in its sound, the log one line (`the video timestamps went back 11930 s while the stream goes on (the camera's clock started again)`; about `35791 s` on a connection younger than 3 h 19 min, where FFmpeg reads the restart as a jump ahead and back) and no reconnect. A second connection to the same camera, made minutes before, lost its sound for good at the same moment.
- **A computer that records or streams does not go to sleep by itself.** While a recording or a stream is switched on, Nova asks the system to hold off the sleep it falls into when nobody has touched it for a while, and gives that back when the last of them is switched off, with a line in the log each time. Nothing else is asked for: the lid, the menu's Sleep and the power button sleep the computer as before (and the recording has a hole, see [Troubleshooting](troubleshooting.md#connection-and-decoding)), the display goes dark and the screen locks when the system says so (Xfce is the exception, below), and it is the same on a battery. A window that only shows a camera asks for nothing. What is asked: on macOS an assertion of the kind `caffeinate -i` holds (`pmset -g assertions` lists `Nova: NAME is recording or streaming`); on Windows a power request (`powercfg /requests`, as administrator); on Linux logind's `idle` inhibitor (`systemd-inhibit --list`) and the desktop's own word on its automatic suspend, which GNOME, Cinnamon and MATE keep in the session manager and KDE and Xfce in `org.freedesktop.PowerManagement`. `NOVA_KEEP_AWAKE=0`, in the environment or under `[env]`, leaves the system alone. Three desktops make something of their own of that request:
  - **KDE** keeps the display on for logind's lock (Plasma 6.6 lists it among its own requests), so on a KDE desktop only the desktop is asked: the display goes dark when it is set to, and the sleep is held off. After the recording stops, Plasma 6.6 mostly does not go back to its automatic suspend by itself when its display went dark meanwhile: it sleeps a minute after the next key press or mouse movement. Its own `kde-inhibit --power` does the same, so this is KDE's way and not Nova's (8 of 11 times in a virtual machine, requests of 2 to 5½ minutes and a recording; the other three slept three minutes later; with the display set to stay on it slept a minute after every time).
  - **Xfce**'s power manager has one switch for both: for as long as a camera records or streams, the display stays on as well (`xset q` says `DPMS is Disabled` in that time). There is no narrower request to make there.
  - **Cinnamon 6.4 where systemd is 257 or later** answers by locking Suspend and Shut Down themselves: the menu's Shut Down would ask for an administrator's password while a camera records. It gets its request back three seconds later, with a line in the log, and its automatic suspend stays its own setting: on a computer with that desktop that is to record, switch "suspend when inactive" off in its power settings. (GNOME 50 takes a lock that leaves the menu alone.)

  Left alone with the automatic suspend set to a minute (virtual machines with Ubuntu 26.04, December 2026), KDE Plasma 6.6, Xfce 4.20, MATE 1.26 and GNOME 50 slept a minute after the last key press (MATE after two), stayed awake for as long as a camera recorded, and slept a minute after the recording was stopped or the camera's process was killed (KDE: with its display lit, see above); Suspend asked for while a camera recorded slept them at once. A computer without a desktop that logind suspends when idle (`IdleAction=suspend`) did the same with Nova recording as a service.
- One process records into a camera's folder at a time (a lock file, `.nova-recording.lock`): a second Nova for the same camera (e.g. `nova run X` while `nova start` runs X) logs `not recording: … another Nova process (pid N)` and waits instead of writing into the same file.

## Files and segments

```
videos/<camera name>/YYYYMMDD_HHMM_HHMM.mp4      start and end time, local clock
videos/<camera name>/<camera name>_output.mp4    the segment being written right now
videos/<camera name>/YYYYMMDD_HHMM_recovered.mp4 a segment left by a crash (power loss, kill -9), kept
videos/<camera name>/<camera name>_output_1.mp4  only while an earlier segment could not be renamed
videos/<camera name>/.nova-recording.lock        held by the process that records this camera
```

- `--record-interval` (default `30m`; `10m`, `1h`, `3600s`) sets the segment length. Segments are aligned to the local clock: with 30 minutes, files start at :00 and :30, so the first segment after starting is shorter; intervals of a day or more start at local midnight, and daylight-saving changes are followed (on the night clocks go back, `1h` segments start at 02:00 twice). A segment cut by an outage is named by its last frame.
- The folder is `--recording-dir`, else `--output-dir`, else `./videos`; the camera name comes from `-n` / `name` in `cameras.ini`, else the host (and port) of the URL.
- A segment nothing was written to (camera never connected, or the file could not be started) is deleted instead of being renamed; a segment that only got audio is kept. A name collision (two segments ending in the same minute) gets a `_1` suffix rather than overwriting.

## Why fragmented MP4

Segments are written with `movflags +frag_keyframe+empty_moov`: the index is written per fragment (every key picture, 2 s on most cameras) instead of once at the end, and each fragment is handed to the system as soon as it is complete (`flush_packets 1`; without it FFmpeg holds up to 512 KiB, which is two seconds of a busy camera and minutes of a quiet one: an H.265 camera at night sends 5 KB a second). If Nova is killed or crashes, everything up to the last complete fragment plays, and the next start keeps that file as `YYYYMMDD_HHMM_recovered.mp4` (named after its last write) instead of overwriting it: only the current fragment is lost (killed 25 s after its start, a segment kept 24 s with `-e copy` and 22 s encoded). If the machine loses power, what the system had not yet written to the disk is lost as well: Linux writes it within about half a minute. VLC, ffmpeg, browsers and current players handle fragmented MP4; a very old player that needs a classic index can be served with

```bash
ffmpeg -i 20261011_1500_1530.mp4 -c copy -movflags +faststart classic.mp4
```

or record classic files from the start with `--ffmpeg "-movflags +faststart"` (then a crash loses the whole segment).

## Timestamps and A/V sync

Nova stamps every frame from the camera's own clock (RTP timestamps), not by counting frames. The consequences:

- A camera that announces 25 fps but delivers 12 produces a file that plays at the right speed, with audio in sync.
- Dropped or missing frames become short freezes, not a sped-up timeline.
- A reconnect (network outage, camera reboot) re-anchors the stream to wall time (or to the point the file has reached, where that is later): the gap is preserved in the file and audio/video stay aligned. The new connection's audio arrives ahead of its first keyframe and goes into the segment whose time it falls in: past a boundary it waits for the video frame that opens the next segment.
- **Timestamps that step are not written as gaps.** Some cameras send RTCP sender reports that do not fit their own RTP timestamps (four cameras of one make here: a report per stream every 7 s, each placing the stream up to a second away from where the last one had it). FFmpeg places every stream by those reports, so the timestamps of such a camera step forward and back every few seconds, sound and picture at their own moments, while its frames and samples arrive complete and on time. Written as they came, every step forward was a gap and every step back was lost (a file cannot go back): a 30-minute segment of these cameras was 2 to 22 s longer than half an hour, had as many seconds of holes in its sound, and sound and picture were up to 5 s apart inside it. Now timestamps that step back while packets keep arriving are not taken for a new connection, and from then on that camera gets a gap in the file only where the arrival of its packets shows one: nothing for 2 s, or a step of whole frame intervals with the next frame late by at least half of it. Between the steps the camera's own timing is written as before, and a camera that never steps back is not touched. The log names such a camera once (`the source's timestamps step back and forth while its stream goes on`); `NOVA_TIMESTAMP_STEPS=keep` writes every step as it comes. Timestamps that jump far ahead while the stream goes on are treated the same way. A camera whose clock starts again (see "Sound that stops is fetched again" above) sends timestamps 11930 s back and, from its next sender report on, where they were; on a connection younger than 3 h 19 min FFmpeg reads the same moment as 35791 s ahead and back again. Stream that was left out takes time: a jump ahead between two packets that came one behind the other is a gap only as far as the file is behind the clock, which it is while a camera sends late. A jump of more than that is one of the timestamps, and the stream goes on by its own step. Taken for a new connection, such a jump had put the picture at the clock: a camera on Wi-Fi was sending its pictures 4.3 s late at that moment (its sound on time), and the file, which had every picture, showed the same one for 4.3 s and had the picture that much behind the sound up to the segment's end (a Raspberry Pi 5's recording; the capture of that minute, sent again to both versions, gave a 4.0 s step with the old one and none with this). A file that is read is not treated this way: there is no arrival to hold against its timestamps. At the same moment such a camera leaves out two to four seconds of sound, and the next audio packet's timestamp says nothing about the pause: a stream that comes back after 2 s while the other kept arriving is put as far on as the other has got in the file meanwhile, wherever the file is against the clock (put at the clock, the sound was 2.3 s early in a file that was ahead of it, as the first segment of a connection is by the seconds read while the stream was opened).
- Audio and video from the same camera share one clock inside each segment; the camera's audio is resampled when the encoder needs a different rate, and when its format changes after a reconnect.
- Whether a file gets an audio track is decided by the camera's first audio frame: the writer holds up to 2 s of video for it (not at all for a camera without an audio stream).

## Which encoder is used

Encoders are probed once per process, in this order, and the first that opens is used:

| output | preferred families |
|---|---|
| `.mp4` / `.mov` / `.mkv` | the camera's own codec family first (H.264 camera → H.264 file), then H.264, HEVC, AV1 |
| RTMP (`flv`) | H.264 only |
| HLS / MPEG-TS | H.264, HEVC |

`-e copy` is no encoder at all: [the next section](#recording-without-an-encoder). Order otherwise: `-e` / `-c:v` (only if the output can carry that codec: `-e hevc_nvenc` is ignored with a warning for RTMP), then with `--accel` the matching hardware encoders (`cuda` → NVENC, `qsv` → Quick Sync, `vaapi` → the VAAPI encoders of a custom FFmpeg build, `videotoolbox`, AMF, and on Windows last the GPU's Media Foundation encoder: `h264_mf` with `hw_encoding=1`, at 0.1 bit per pixel and frame unless you give `-b:v`) for each allowed family, then `libx264` and the other software encoders (`libx265`, `libsvtav1`). Without `--accel` only software encoders are used. An encoder that passed the probe but does not open at the real size (NVENC's session limit, a GPU fault) is skipped for an hour and the writer continues with the next one, so no frame is lost (`X does not open at WxH; using Y`); an audio encoder that cannot open leaves the audio track out. A hardware encoder that rejects your `--ffmpeg` options is skipped with a warning (`h264_nvenc rejects your --ffmpeg options …`). An encoder you asked for with `-e` that does not open on this machine is named too (`-e hevc_nvenc does not open here (…); using libx264`): without that line a recording could go to the CPU unnoticed.

The recording keeps the camera's colours: its range (limited, or full as with `yuvj420p` cameras) and, where the camera names them, its matrix, primaries and transfer are written into the file, and the sample values are not rescaled. `--ffmpeg "-color_range tv"` and the like override that.

Defaults applied unless you override them: keyframe interval 2 s (`-g`), `hvc1` tag for HEVC in MP4, pixel format `nv12` for hardware encoders and `yuv420p` for software ones, and no B-frames for Quick Sync (`-bf 0`): its encoders work out each packet's decode time from the nominal frame rate, which does not fit a camera's real frame times. With `-bf 2` they still record (a decode time that would run backwards is moved, with one warning), at the price of a frame shown a few milliseconds off now and then.

## Recording without an encoder

`-e copy` (or `--ffmpeg "-c:v copy"`: it is FFmpeg's word) writes the camera's video into the file as it comes. No encoder runs, and the pictures in the file are the camera's own, bit for bit: what the file is like is then set in the camera, its resolution, frame rate, bit rate and codec.

```bash
python nova.py -i rtsp://... -r -e copy            # watched in a window, recorded as the camera sends it
nova record cam1 cam2 -e copy                      # recorders without a window: read and written, nothing more
```

- **What it costs.** Encoding is the expensive half of a recording, and it is gone. Without a window (`--headless -r`, `nova record`) decoding is gone as well: nothing shows the pictures and nothing encodes them, so the camera is read and written, and no decoder is held for it, a GPU's or a board's least of all. The log says so once per connection: `From here on (h264 1920x1080) not decoded: -e copy writes the camera's packets, and no window shows its pictures` after the first picture (which starts the recording), and `First packet (…) not decoded` for every connection after that. Measured with 1080p cameras, in percent of one core:

  | machine | camera | `-e copy`, no window | encoded, no window |
  |---|---|---|---|
  | Raspberry Pi 4 | 10 fps H.264, with sound | 3.8 % (2.1 % with `-an`) | 22 % with the board's encoder, 235 % with `libx264` |
  | Raspberry Pi 4 | 25 fps HEVC, no sound | 2.8 % | |
  | Raspberry Pi 4 | six cameras (four at 10 fps, one at 20, the HEVC one) | 28 % together, a fourteenth of the board | the board's encoder has room for two |
  | Raspberry Pi 3 B+ | 10 fps H.264, with sound | 6.1 % | 47 % with the board's encoder |
  | Raspberry Pi 3 B+ | four cameras at 10 fps | 26 % together | |
  | Raspberry Pi 5 | 10 fps H.264, with sound | 1.0 % (2.4 % at 20 fps) | |
  | Raspberry Pi 5 | five cameras (four at 10 fps, one at 20) | 6.4 % together, 147 MB each | |
  | MacBook Pro, Apple M6 | 10 fps H.264, with sound | 1.1 % | 2.4 % with `h264_videotoolbox`, 41 % with `libx264` |
  | MacBook Pro, Apple M6 | 25 fps HEVC, no sound | 2.3 % | 6 % with `hevc_videotoolbox`, 144 % with `libx264` |

  In a window the camera is decoded for the window as ever, and the recording adds little to it: on the Pi 4 a camera at 10 fps took 22 % of a core shown with `--opengl` and recorded with `-e copy`, 20.5 % shown alone and 36 % recorded through the board's encoder; on the Pi 3 B+ 41 %, 39 % and 57 %, in a window as at full screen.
- **The sound is encoded as ever**, to AAC (an MP4 does not carry a camera's G.711), and on a small board that is most of what such a recorder costs. Nova gives FFmpeg's AAC encoder its fast coder for that (since November 2026): FFmpeg's own default, `twoloop`, took 6 % of a Pi 4's core and 11 % of a Pi 3's for one 8 kHz camera, the fast one a third of it, and of the kinds of sound tried (two cameras at four loudnesses, noise, alarm tones, a hum, 8 to 48 kHz) none cost it more. It was as close to the cameras' sound (38.6 and 42.1 dB above the difference, `twoloop` 38.7 and 43.0) and writes more bits for it, 43 kbit/s where `twoloop` writes 28. `--ffmpeg "-aac_coder twoloop"` brings FFmpeg's default back; `--ffmpeg "-an"` records no sound.
- **A file begins with a key picture.** Recording that is switched on begins with the camera's next key picture (the cameras here send one every 2 s); one switched on before the connection's second key picture came, as `-r` and `nova record` switch it on a moment after the first picture, begins with the connection's first (Nova keeps its packets until the second comes). A segment ends with the picture before the first key picture past its boundary: `…_1000_1030.mp4` runs a moment past 10:30:00, and no picture is missing between it and the next file.
- **What the camera changes, changes the file.** A new connection of the same stream goes on in the same file, with its gap, as in every recording. A camera that sends another codec, another size or other parameter sets gets a new file from that key picture on.
- **An encoder's options have nothing to act on**: `-b:v`, `-g`, `-preset`, `-vf`, `-s`, `-r` and the like are named once in the log (`-e copy writes the camera's pictures as they come: -b 4M is not used`) and left out. The audio options, `-movflags`, `-metadata` and `-tag:v` work as ever, and so do the segments, their names and the timestamps of the section above.
- **Where it cannot be done, the recording is encoded, and says so.** A container that does not carry what the camera sends (an RTMP server takes H.264, a file `.mp4` H.264, HEVC and AV1 and what FFmpeg's MP4 writer takes besides), or a source that sends no compressed stream (a webcam's raw pictures): one line in the log, `-e copy is not possible here: flv carries h264 only, and the camera sends hevc. The stream is encoded in its place`, and a `!` line under the camera in `nova status` for as long as it lasts (`! streaming with libx264 on the CPU in place of -e copy (…)`). That is decided where a file or a stream begins, for the codec the camera sends then: a recording that runs is never moved from one way to the other, and it is asked again when the camera sends another codec or recording is switched on again.
- **What the encoder did besides.** A decoder repairs what it can of a damaged picture, and an encoded recording holds the repaired one. With `-e copy` the file holds what came: a packet lost on the way (RTSP over UDP, a machine too busy to read its network in time) is a damaged stretch up to the next key picture, as it is in the camera's own stream. Packets the recorder itself could not take in time (`recorder cannot keep up: N frame(s) dropped`, a disk that stalls) are not written half: the file goes on with the next key picture, and the log says `N packet(s) of the camera's video left out`.

## Tuning

All of these go into `--ffmpeg "…"` (details and the full table: [ffmpeg-options.md](ffmpeg-options.md)):

```bash
-b:v 4M -maxrate 4M -bufsize 8M     # capped bitrate (every encoder)
-crf 23 -preset veryfast            # libx264 quality mode
-rc vbr -cq 28 -preset p5           # NVENC quality mode
-global_quality 28                  # Quick Sync quality mode (a higher number: smaller file)
-g 50 -bf 0                         # keyframe every 50 frames, no B-frames
-r 10                               # keep 10 frames per second (drops frames, audio untouched)
-s 1280x720                         # downscale before encoding
-vf transpose=1                     # rotate a camera mounted sideways
-pix_fmt yuv444p                    # 4:4:4 if the encoder supports it
-ac 1 -ar 16000 -b:a 32k            # small mono audio track
-an                                 # no audio track
-metadata title=Lounge              # container metadata
```

Examples:

```bash
# everyday archive at 10 fps, 1 Mbit/s, 1-hour files
python nova.py -i rtsp://... -r --record-interval 1h --ffmpeg "-r 10 -b:v 1M"
# HEVC with NVENC
python nova.py -i rtsp://... -r -e hevc_nvenc
# Intel Quick Sync at about 2 Mbit/s, whatever the scene
python nova.py -i rtsp://... --accel qsv -r --ffmpeg "-b:v 2M"
```

### Quick Sync: how large the files get

Without a rate option the Quick Sync encoders keep the quantizer constant (FFmpeg says so at every start: `Using the constant quantization parameter (CQP) by default`). The quality is then fixed and the size follows the scene: one outdoor 1080p25 camera wrote 12.6 Mbit/s in the afternoon and 0.9 Mbit/s after dark, a quiet indoor 1080p10 camera 1.3 to 1.8 Mbit/s. For a size you can plan with, give a bitrate; for a constant but lower quality, a quality number. The same pictures through each setting at once (Intel UHD 620, November 2026):

| `--ffmpeg "…"` | Quick Sync mode | indoor 1080p10 | outdoor 1080p25, at night |
|---|---|---|---|
| nothing | constant quantizer (CQP) | 1.29 Mbit/s | 0.85 Mbit/s |
| `-global_quality 23` | constant quality (ICQ) | 1.11 | 3.06 |
| `-global_quality 26` | ICQ | 0.89 | 1.46 |
| `-global_quality 30` | ICQ | 0.67 | 0.63 |
| `-b:v 2M` | variable bitrate | 1.95 | 1.84 |
| `-b:v 4M` | variable bitrate | 3.94 | 3.77 |
| `-b:v 4M -maxrate 4M -bufsize 8M` | constant bitrate | 3.99 | 3.96 |
| `-e hevc_qsv` | CQP | 1.48 | 1.00 |
| `-e hevc_qsv --ffmpeg "-global_quality 26"` | ICQ | 0.98 | 0.71 |

A bitrate is used up even where the scene needs less (the indoor camera's own stream is 0.5 Mbit/s), so pick it per camera: `opts = --ffmpeg "-b:v 1M"` in that camera's section of `cameras.ini`, or in `[defaults]` for all of them.

## Disk usage and housekeeping

Size ≈ bitrate × time: 4 Mbit/s is about 1.8 GB per hour and 43 GB per day per camera; `-b:v`/`-cq`/`-global_quality` and `-r` are the levers. What you get without any of them depends on the encoder, by an order of magnitude. The same indoor 1080p camera at 10 fps, recorded with each one's defaults (November 2026):

| encoder | writes | CPU, decoding included |
|---|---|---|
| `h264_nvenc` (RTX 4090) | 11 to 12 Mbit/s | 5 % of a core |
| `h264_qsv` (Intel UHD 770 / 620) | 1.3 to 1.8 Mbit/s | 4 % / 8 % |
| `h264_vaapi` (Intel UHD 770, custom FFmpeg build) | 1.8 Mbit/s | 5 % |
| `h264_vaapi` (AMD Radeon of a Ryzen 9 9955HX, custom FFmpeg build) | 2.0 Mbit/s | 2 % |
| `libx264` | 2.0 Mbit/s | 47 % |
| `h264_amf` (AMD Radeon, Ryzen 5900HX) | 7.3 Mbit/s | 4 % |
| `h264_mf` (Windows Media Foundation) | 2.1 Mbit/s: Nova asks for 0.1 bit per pixel and frame, the encoder has no default | |
| `-e copy` ([no encoder](#recording-without-an-encoder)) | what the camera sends: 0.1 to 0.5 Mbit/s for these cameras, by the scene | 2 % without a window (nothing is decoded then) |

So on an NVIDIA machine `--ffmpeg "-b:v 2M"` cuts the disk use to a sixth (on an AMD one to a quarter), and `libx264` wants `-preset veryfast` when many cameras record on the CPU. Nova does not delete old recordings. A daily cron job keeps a rolling window:

```bash
# keep 14 days
0 3 * * * find /path/to/nova/videos -name '*.mp4' -mtime +14 -delete
```

On Windows, a scheduled task running `forfiles /P videos /S /M *.mp4 /D -14 /C "cmd /c del @path"` does the same.
