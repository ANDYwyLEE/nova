# Nova on macOS 10.15 Catalina

For an Intel Mac whose last macOS is 10.15 Catalina (Macs of 2012 and 2013: MacBook Pro, MacBook Air, iMac, Mac mini).
The [install guide](install.md#macos) starts at macOS 11; on 10.15 its lines cannot work, and this page is outside
it: **one script builds what is missing from source, in your home folder, without `sudo`**. It was run on two Macs
(below). If it stops with an error, the error is in the build of someone else's library on a macOS nobody
supports any more: a bug report with the script's last lines and `./nova doctor` is welcome, a fix is not promised.

## Why the install guide's lines fail here

- **Qt.** PySide6 6.5 and later carry Qt 6.5 or later, which cannot run on 10.15: QtCore refuses to start below
  macOS 11, and past that check Catalina's Objective-C runtime aborts on the way Qt 6.5+ is built ("small method
  list … is not in immutable memory"). Qt 6.4.3 (PySide6 6.4.3) is the last Qt that runs on 10.15, and PySide6
  6.4.3 crashes on Python 3.12 (its wheels say Python < 3.12), while Nova and PyAV need 3.12.
- **PyAV.** The `av` wheel is built for macOS 11 (it uses a VideoToolbox call that 10.15 does not have).

## What the script does

`tools/catalina/macos-catalina.sh`, in Nova's folder with Nova's venv active:

1. builds NASM, x264, PortAudio 19.7 and **FFmpeg 9.0.2** (VideoToolbox, AudioToolbox, x264; https and rtmps through
   macOS's own TLS) into `~/nova-deps` (`NOVA_DEPS=...` for another place), with pkg-config from its wheel;
2. installs Nova's packages as `requirements.txt` pins them, with **PyAV and PyAudio built from source** against the
   libraries of step 1, and **PySide6 6.4.3**;
3. builds PySide 6.4.3's two runtime libraries (`libshiboken6`, `libpyside6`) again from Qt's source with
   `tools/catalina/pyside-6.4.3-python-3.12.patch`: Qt's own Python 3.12 fixes from PySide 6.6, backported (the
   patch's head lists the commits). Qt 6.4.3's headers come from Qt's archive through aqtinstall. The two libraries
   take the place of the wheel's; everything else of the wheel stays as it is.

Running it again skips what is already built.

```bash
xcode-select --install                                   # Xcode's command line tools (the compiler), downloaded from Apple
xcode-select -p                                          # when that is done: /Library/Developer/CommandLineTools
curl -LsSf https://astral.sh/uv/install.sh | sh          # uv: Python 3.12 without sudo (python.org's or MacPorts' 3.12: not tried)
~/.local/bin/uv python install 3.12
git clone https://github.com/ANDYwyLEE/nova.git && cd nova
~/.local/bin/python3.12 -m venv venv && . venv/bin/activate
tools/catalina/macos-catalina.sh                         # 10 to 14 minutes on the Macs below, 650 MB in ~/nova-deps
python nova.py --opengl --accel videotoolbox -i rtsp://...
./nova find                                              # writes cameras.ini, with the macOS preset in use
./nova start
```

The tests: `pip install pytest`, then `python -m pytest`. `pip install -r requirements-dev.txt` stops with `No matching
distribution found for PySide6_Essentials==6.12.0`: it names `requirements.txt`, whose PySide6 has no wheel for 10.15.

`xcode-select --install` has macOS's installer of the tools (Install Command Line Developer Tools) download Command
Line Tools for Xcode 12.4 (440 MB) from Apple's Software Update and install them (on the iMac below: under three
minutes). Where they are already there it says `command line tools are already installed`, and the next line goes on.
**No MacPorts on this page.** The [install guide](install.md#macos) takes two things from MacPorts, Python 3.12 and
PortAudio; here Python comes from uv and the script builds PortAudio (with FFmpeg and the rest) into `~/nova-deps`, so
nothing is taken from `/opt/local`. Run on the iMac below with MacPorts removed and no `/opt/local` at all. A MacPorts
that is there for something else does no harm.

After a `git pull` that changes `requirements.txt` (a new pin of any package), run the script again: it installs the
pins as they are now and skips what it has built.

## Run on

MacBook Pro (Retina, 15-inch, Early 2013; MacBookPro10,1): Core i7-3635QM (four cores, 2012), Intel HD Graphics 4000
and NVIDIA GeForce GT 650M, 8 GB, macOS 10.15.8; 2026-12-06: the script from a fresh clone into a fresh venv
(9 min 46 s, FFmpeg's build 6 of them), `nova doctor` (clean), the tests, cameras in windows, recording.

iMac (21.5-inch, Late 2012): Core i5 at 2.7 GHz (four cores), NVIDIA GeForce GT 640M, 16 GB, macOS 10.15.8;
2026-12-07, the lines above typed as they stand: the script took 13 min 48 s (FFmpeg's build 8 of them) and ended
with `Nova can start: Qt 6.4.3 / FFmpeg 9.0.2`; `nova find` listed the cameras of the network, one was added by it
and `nova start` showed it in a window. The same evening again from nothing, with MacPorts, uv, Nova, `~/nova-deps`
and pip's cache removed and the Xcode tools kept: the lines as they stand in a new login shell, with macOS's own
`curl` (7.64.1) and uv 0.13.13; the script took 13 min 9 s, `nova doctor` was clean, the tests passed (739, 48
skipped, in 2.5 minutes) and a camera played in a window.

macOS's firewall, where it is on, may ask once whether `python3.12` may accept incoming connections: either answer
does, see the [install guide](install.md#macos).

Two things the lines print there that need nothing done: uv says `~/.local/bin` is not on your `PATH` (the lines name
that folder in full), and NASM's `configure` warns twice that it cannot build its man pages (`No asciidoc package
found`, `No xmlto package found`).

What a camera costs there, in percent of one core:

- **A 1080p H.264 camera at 10 fps** in a window with `--opengl`: 5 to 6 with `--accel videotoolbox`, 7 with FFmpeg's
  own decoder, 9 without `--opengl`. Recording it without a window: 6 with `h264_videotoolbox`, 2 with `-e copy`.
- **A 1080p H.265 camera at 25 fps**: this Mac has no hardware for H.265 (Intel's came with its 6th generation,
  2015). VideoToolbox takes such a camera all the same and decodes it on the CPU, in a process of macOS's own
  (`VTDecoderXPCService` in Activity Monitor) that is not counted as Nova's. Measured side by side on the same
  pictures (what such a camera costs changes with what it sees, so both ran at once), a window with `--opengl`
  took 16 in Nova and 27 in that process with `--accel videotoolbox`, and 47 with FFmpeg's own decoder: about the
  same. `-e copy` records it at 5.5, without decoding it.

On a Mac with two GPUs, a window with `--opengl` switches macOS to the NVIDIA GPU (`nova doctor`'s OpenGL line says
which one renders); that costs battery.
