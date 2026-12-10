# Building FFmpeg yourself (only for SRT, VAAPI, CUDA filters or a Raspberry Pi's HEVC decoder)

The `av` wheel from PyPI bundles an FFmpeg (9.0.2 in av 19.0.1 and 19.0.2) with NVENC/NVDEC, Quick Sync (libvpl), AMF, x264/x265/SVT-AV1, libopus and TLS. Build your own only if you need something it lacks:

- the **SRT** protocol (`srt://` input or `-t srt://…` output)
- **VAAPI** on Linux, for decoding and recording on an AMD GPU or on an Intel GPU older than the 11th generation (a newer Intel GPU has Quick Sync through the wheel: [install.md](install.md#linux))
- **VDPAU** (or VAAPI) for an old NVIDIA card that NVIDIA's current driver no longer serves ([install.md](install.md#linux), *An old NVIDIA card*): install `libvdpau-dev` before `./configure`, which then finds it by itself
- CUDA filters (`scale_npp`, `scale_cuda`) or a newer FFmpeg than the wheel ships
- the **HEVC decoder of a Raspberry Pi 5** (`--accel drm`): FFmpeg itself has no part for it, Raspberry Pi's branch of FFmpeg has: [below](#raspberry-pi-5-the-boards-hevc-decoder)

Quick Sync is not a reason: the wheel has it on Linux and Windows, and so does MSYS2's FFmpeg package.

The recipes install into `~/deps`. A PyAV built against it needs `~/deps/lib` at run time: set it in the `[env]` section of `cameras.ini` (`LD_LIBRARY_PATH = /home/you/deps/lib`; `DYLD_LIBRARY_PATH` on macOS; `PATH` on Windows) and the launcher passes it to every camera process. Remove the line to fall back to the wheel.

## What changes for `--ffmpeg`

Nothing has to be edited. The options of the decoders and encoders are read from the PyAV build at run time (`ffparser.py`), so a build with `h264_vaapi` routes `-rc_mode`, `-low_power`, … to it, and a newer nvenc's options are known as soon as the build is. The demuxer, muxer, input-protocol and `ffmpeg`-program tables in `ffopts_tables.py` are generated from FFmpeg 9.0.2; regenerate them when your build's major version differs (the SRT protocol's options, say, are already there):

```bash
python tools/gen_ffopts.py --ffmpeg ~/deps/bin/ffmpeg --source ~/deps/ffmpeg-9.0.2 > ffopts_tables.py
pytest tests/test_ffparser.py          # the table/build comparison skips when the versions differ
```

Output protocol options (SRT `latency`, `passphrase`, …) still go in the URL query: PyAV opens outputs without options whatever the build ([ffmpeg-options.md](ffmpeg-options.md)).

## Lessons learned

- A source-built `av` links against the **system** libx264/libx265/libsrt at build time. A later OS upgrade (libx264.so.164 → .165) breaks both `~/deps/bin/ffmpeg` and the `av` module. Rebuild after distro upgrades, or link those libraries statically. It happens when the old libraries go, which may be later than the upgrade: a build made under Debian 11 ran on through two release upgrades and stopped at `apt autoremove`. Nova and `nova doctor` then say `av (PyAV) is installed but cannot load libx264.so.160: the FFmpeg it was built against has lost a system library …`.
- A venv that already has `av` keeps it: `pip install --no-binary av av` answers `Requirement already satisfied` and the wheel stays, with nothing to show for it but the missing `vaapi` (found on a second machine, November 2026). The recipes therefore say `--force-reinstall`.
- `pip install -r requirements.txt` keeps a source build of 19.0.2 or newer (it asks for `av>=19.0.2`), but `pip install -U av` or a blanket `pip install -U` replaces it with the newest wheel. For a new PyAV release, run the `--no-binary av` command below again.
- Always verify with `ffmpeg -hwaccels`, `ffmpeg -decoders | grep -E "cuvid|vaapi|qsv"` and `ffmpeg -protocols | grep srt` before building `av`.
- PyAV's own installation page names FFmpeg 8.x for source builds; av 19.0.1 and 19.0.2 build and run against 9.0.2 as well (the version their wheels bundle): 19.0.1 checked below, 19.0.2 against MSYS2's FFmpeg 9.0.2.

## Linux (Ubuntu 26.04): NVIDIA + SRT + VAAPI

Checked on 2026-10-14 and twice on 2026-11-12 (Ubuntu 26.04.1, two RTX 4090 and the integrated Intel UHD 770; NVIDIA driver 595 with the 13.0 headers, then driver 615 with the 13.1 headers; the build of that day recorded again on driver 620 on 2026-12-08): FFmpeg 9.0.2 configures and builds in under a minute on 32 cores, `pip install --no-binary av` against it in another; the result has the cuvid/nvenc/vaapi codecs, `hwdevices_available() == ['vdpau', 'cuda', 'vaapi', 'drm']` and the SRT protocol.

The NVENC headers have to fit the driver (`nvidia-smi` shows its version). Each release of `nv-codec-headers` is one version of NVIDIA's Video Codec SDK and names its minimum driver in its README:

| NVIDIA driver (Linux) | `nv-codec-headers` release | run here |
|---|---|---|
| 610 or newer | `n13.1.15.0` | drivers 615 and 620: `h264_nvenc`, `hevc_nvenc`, `av1_nvenc` record |
| 570 to 609 | `n13.0.19.1` | driver 595: `h264_nvenc` records |
| 550 to 569 | `n12.2.72.0` | not run |
| 530 to 549 | `n12.1.14.1` | not run |
| 520 to 529 | `n12.0.16.2` | not run |

A plain `git clone` takes the newest headers (the 13.1 line since June 2026, still the newest release in December), which is right for a current driver and wrong for an older one: the build succeeds either way and only the recording tells (below). FFmpeg 9.0.2 accepts every release in the table.

```bash
sudo apt install -y git curl pkg-config build-essential nasm yasm libx264-dev libx265-dev \
    libva-dev libdrm-dev libnuma-dev libssl-dev libsrt-openssl-dev libopus-dev portaudio19-dev
# CUDA filters only: sudo apt install -y nvidia-cuda-toolkit   (nvcc; add the three cuda lines below)

mkdir -p ~/deps && cd ~/deps
# NVENC/NVDEC headers (header-only): the release for your driver from the table above (here: driver 610 or newer)
git clone --depth 1 --branch n13.1.15.0 https://git.videolan.org/git/ffmpeg/nv-codec-headers.git
make -C nv-codec-headers install PREFIX=$HOME/deps
export PKG_CONFIG_PATH=$HOME/deps/lib/pkgconfig

curl -LO https://ffmpeg.org/releases/ffmpeg-9.0.2.tar.xz && tar xJf ffmpeg-9.0.2.tar.xz && cd ffmpeg-9.0.2
./configure --prefix=$HOME/deps --enable-shared --disable-static --enable-gpl --enable-nonfree \
    --enable-libx264 --enable-libx265 --enable-libopus --enable-openssl --enable-libsrt --enable-vaapi \
    --enable-nvenc --enable-nvdec --enable-cuvid --disable-doc --disable-ffplay
    # CUDA filters (scale_npp, scale_cuda), with nvidia-cuda-toolkit installed:
    #   --enable-cuda-nvcc --enable-libnpp --nvccflags="-gencode arch=compute_89,code=sm_89" \
    #   --extra-cflags="-I/usr/include" --extra-ldflags="-L/usr/lib/x86_64-linux-gnu"   # match arch to your GPU
make -j"$(nproc)" && make install

export PATH=$HOME/deps/bin:$PATH LD_LIBRARY_PATH=$HOME/deps/lib
ffmpeg -hide_banner -decoders | grep cuvid; ffmpeg -hide_banner -hwaccels | grep vaapi; ffmpeg -hide_banner -protocols | grep srt

# av against it (pip fetches Cython and builds the extension; a minute or two). --force-reinstall, because the
# venv of the install guide already holds the av wheel and pip would answer "Requirement already satisfied"
cd ~/nova && . venv/bin/activate
PKG_CONFIG_PATH=$HOME/deps/lib/pkgconfig pip install --force-reinstall --no-binary av av --no-cache-dir
LD_LIBRARY_PATH=$HOME/deps/lib python -c "import av; from av.codec.hwaccel import hwdevices_available as h; print(av.__version__, h())"
```

The last line has to name `vaapi` (`['cuda', 'vaapi', 'drm']` with an NVIDIA card, `vdpau` too where libvdpau is installed). `['cuda', 'qsv', 'drm', 'amf']` is the wheel: both carry FFmpeg 9.0.2, so the library versions do not tell them apart.

Without an NVIDIA GPU drop the `nv-codec-headers` lines and `--enable-nvenc --enable-nvdec --enable-cuvid`.

On **Debian 13** the recipe's package line is right as it is (run in a `debian:13` image, without the NVIDIA lines and with `libvdpau-dev`). On **Debian 11** (run in a `debian:11` image, and used on an Atom nettop with an old NVIDIA card, November 2026) `./configure` stops with `ERROR: srt >= 1.3.0 not found using pkg-config`: the pkg-config file of `libsrt-openssl-dev` names the gnutls build there. Take `libsrt-gnutls-dev libgnutls28-dev` in its place, or leave `--enable-libsrt` out. The Python is the one of the [install guide's older systems](install.md#linux) (from uv). On a machine that would compile for hours, build in a container of the same distribution on a faster one, with the same user name and home folder, and copy `~/deps` and the wheel that `pip wheel --no-binary av --no-deps -w ~/wheel av` writes; `pip install --force-reinstall --no-deps ~/wheel/av-*.whl` on the slow one.

What to expect from the result:

- **NVENC headers newer than the driver** build without a word and fail when a recording starts: `Driver does not support the required nvenc API version. Required: 13.1 Found: 13.0` in the log at `-l DEBUG`, and the recording goes to `libx264` (a 1080p camera at 10 fps: 47 % of a core where NVENC takes 5 %). The log line `[AVWriter] libx264 …` is the sign; install the release for your driver (`make -C nv-codec-headers install PREFIX=$HOME/deps` after `git checkout`), then `make && make install` in the FFmpeg folder again: only the NVENC and NVDEC files are recompiled, a few seconds, and `av` needs no rebuild.
- **VAAPI decodes and records.** `--accel vaapi` attaches the device to the standard decoder (`HW decoder: h264 + vaapi hwaccel`) and records with `h264_vaapi`; `-e hevc_vaapi` works the same way. An Intel GPU needs its VA driver for that (`intel-media-va-driver-non-free` was installed here). A codec the GPU has no encoder for is refused and named: `-e av1_vaapi does not open here (Function not implemented); using h264_vaapi` on a UHD 770. Without a rate option the encoder keeps the quality constant (FFmpeg notes `No quality level set; using default (20)`): 1.8 Mbit/s for an indoor 1080p camera at 10 fps; `-b:v 2M` gives 2.0.
- **Which GPU**: without `--gpu`, the first DRM render node that is not an NVIDIA card (their driver has no VAAPI): `renderD128` on a machine whose integrated GPU comes first, `renderD129` where an NVIDIA card does. `--gpu N` (or the launcher's `NOVA_GPU_DEVICES`) names `/dev/dri/renderD(128+N)` itself, decoder and encoder alike; a node without VAAPI answers `Failed to initialise VAAPI connection`, after which the camera decodes in software and records with the next encoder that opens. `nova doctor` lists which GPU is behind which node and whether VAAPI opens on the one the cameras get.
- **An AV1 camera needs the GPU with this build.** The recipe's FFmpeg has no software AV1 decoder (the wheel has libdav1d): with `--accel vaapi` on a GPU that decodes AV1 the camera is decoded there (`HW decoder: av1 + vaapi hwaccel`, a UHD 770: 3.6 % of a core for a 1080p stream at 25 fps), and without `--accel`, or on a GPU without an AV1 decoder, there is no picture, and the log says so: `❌ no picture from this camera here: it sends AV1, which this FFmpeg build decodes through a GPU only (libdav1d is not in it), and --accel=vaapi does not decode it here; retrying every 10 s` (a Celeron J4125's UHD 600; `and no --accel is given` without the option). `-e copy` is no way around it: a copy recording begins with the camera's first picture. FFmpeg's `--enable-libdav1d` (package `libdav1d-dev`) adds the software decoder; that was not built here.
- **VDPAU decodes only** (`--accel vdpau`, `HW decoder: h264 + vdpau hwaccel`): it has no encoders, needs an X display (not a camera started over ssh without `DISPLAY`), and FFmpeg's VDPAU refuses a full-range stream (`Unsupported sw format: yuvj420p`); Nova says each of these in the log and decodes on the CPU. Run on an NVIDIA ION under `nouveau` and under NVIDIA's 340.108 driver.
- **Access**: the render node belongs to the group `render`. A desktop login is given access to it; over ssh or in a service the user has to be in that group (`sudo usermod -aG render $USER`, then log in again), or VAAPI answers `No VA display found for device /dev/dri/renderD…` and the camera decodes in software.
- Measured on the Intel GPU (UHD 770): a 1080p window with VAAPI decoding at 10 fps 2.4 % of a core, at 20 fps 5.8 %; decoding plus `h264_vaapi` recording 5 % and 200 MB per 10 fps camera, six cameras at once 42 % of a core.
- Measured on an AMD GPU (the Radeon graphics of a Ryzen 9 9955HX, Mesa 26.0, a second machine built by this recipe, with an RTX 4060 as `renderD128` beside it): decoding plus `h264_vaapi` recording 1.9 % of a core at 10 fps and 3.0 % at 20 fps, 240 MB each; `-e hevc_vaapi` the same. At its default quality `h264_vaapi` wrote 2.0 Mbit/s there for the 1080p camera at 10 fps that Intel records in 1.8, and `hevc_vaapi` 1.4; `--ffmpeg "-b:v 2M"` gives 1.9. Run from an ssh login, with the user in the `render` group. `vainfo` lists no AV1 encoder for this GPU.
- Measured on an older AMD GPU (Radeon Vega 8 of a Ryzen 5 3550H, 4 cores, Mesa 26.0, Ubuntu 26.04.1 with a GNOME login on Wayland; built by this recipe without the NVIDIA lines on 2026-12-01: `./configure` 19 s, `make` 5 min 29 s on its 8 threads, `pip install --no-binary av` 2 min 6 s, `['vaapi', 'drm']`). Recording without a window, decoding and `h264_vaapi`: 7.7 % of a core for a 1080p camera at 10 fps, 16 % at 17 fps and for a 25 fps HEVC camera, 235 MB each; `-e hevc_vaapi` the same; `-e copy` 1.8 to 4.8 %. The same three cameras through `libx264` after software decoding: 87 %, 236 % and 107 %. In an `--opengl` window VAAPI saves less than the recording does, since the pictures still come back to memory to be drawn: 9.4 % against 9.6 % at 10 fps, 18.9 against 23.7 at 17 fps, 22.0 against 25.6 for the HEVC camera at 25 fps. The render node needs no group there: the desktop login gives the user access to it, and that holds for a camera started over ssh while that user is logged in.
- Measured on an older Intel GPU (UHD Graphics 600 of a Celeron J4125, 4 cores, 2019; Ubuntu 26.04 with a GNOME login on Wayland; built by this recipe without the NVIDIA lines on 2026-12-05: `./configure` 23 s, `make` 12 min 33 s on its 4 cores, `pip install --no-binary av` 3 min 39 s, `['vaapi', 'drm']`). **The VA driver decides there.** With Intel's current driver (`iHD`, Ubuntu's `intel-media-va-driver-non-free` 26.1.2) the decoder works and costs more than it saves: bringing a 1080p picture from the GPU to memory takes 106 ms of the CPU's time (1 ms while it stays on the GPU), so a camera at 10 fps fills a core and a faster one falls behind (`the GPU's decoder does not keep up …` in the log). With the older driver (`i965`) the same step takes 4 ms: `sudo apt install i965-va-driver-shaders`, and `LIBVA_DRIVER_NAME = i965` in `[env]` of `cameras.ini`; both drivers can be installed, and without the variable the system takes `iHD`. With `i965`, in percent of one Celeron core: three 1080p cameras in `--opengl` windows 13 (H.264 at 10 fps), 25 (H.264 at 20 fps) and 28 to 30 (HEVC at 25 fps), against 21, 48 and 57 with software decoding; recording without a window with `--accel vaapi` 14 % for the 10 fps camera and 31 to 33 % for the HEVC one (`h264_vaapi` and `hevc_vaapi`), 200 MB each, where software decoding and `libx264` take 129 % and 181 %, and `-e copy` 4 % and 3 %. The encoder alone, `-e h264_vaapi` after software decoding, is as quick with either driver: 23 to 25 % and 56 to 61 %. It has to be the `-shaders` build: Ubuntu's `i965-va-driver` decodes the same, and its H.264 encoder ends the camera's process when a recording opens it (`intel_enc_hw_context_init: Assertion 'encoder_context->mfc_context' failed`).

## Raspberry Pi 5: the board's HEVC decoder

A Raspberry Pi 5 decodes HEVC in hardware (H.264 it does not: [install.md](install.md#linux), arm64). Its decoder is driven through V4L2's request API, which FFmpeg does not have and Raspberry Pi's own branch of FFmpeg does: `test/9.0.2/main` of [jc-kynesim/rpi-ffmpeg](https://github.com/jc-kynesim/rpi-ffmpeg) is FFmpeg 9.0.2, the version `av` 19 is made for, with those patches (Raspberry Pi OS's `ffmpeg` package is built from the same repository, at 7.1). Built and run on a Pi 5 with Raspberry Pi OS 13 (kernel 6.18, driver `rpi-hevc-dec`), November 2026; the configure options are those of the system's package (`ffmpeg -buildconf`) and Nova's usual ones.

```bash
sudo apt install -y pkg-config libx264-dev libx265-dev libopus-dev libgnutls28-dev libsrt-gnutls-dev \
    libdrm-dev libudev-dev libepoxy-dev

mkdir -p ~/deps && cd ~/deps
git clone --depth 1 --branch test/9.0.2/main https://github.com/jc-kynesim/rpi-ffmpeg.git && cd rpi-ffmpeg
./configure --prefix=$HOME/deps --enable-shared --disable-static --enable-gpl \
    --enable-libx264 --enable-libx265 --enable-libopus --enable-gnutls --enable-libsrt \
    --arch=arm64 --enable-neon --enable-v4l2-request --enable-libudev --enable-libdrm --enable-epoxy --enable-sand \
    --disable-doc --disable-ffplay
    # its summary has to say:  Enabled hwaccels: hevc_v4l2request
make -j4 && make install                       # ten minutes on the Pi 5

cd ~/nova && . venv/bin/activate
PKG_CONFIG_PATH=$HOME/deps/lib/pkgconfig pip install --force-reinstall --no-binary av av --no-cache-dir     # two and a half minutes
LD_LIBRARY_PATH=$HOME/deps/lib python -c "import av; print([c.device_type.name for c in av.Codec('hevc', 'r').hardware_configs])"
```

The last line has to print `['drm']` (the wheel prints `[]`). Then, in `cameras.ini`:

```ini
[env]
LD_LIBRARY_PATH = /home/you/deps/lib

[driveway]
opts = --accel drm              ; the cameras that send HEVC
```

- The log says `First frame (hevc + drm hwaccel, HW)`. A camera that sends H.264 and is started with `--accel drm` is decoded on the CPU, with one line that says so (`this FFmpeg build decodes hevc through a DRM device, and the camera sends h264`); a camera that is switched to HEVC later gets the decoder at its next connection.
- What it saves, in percent of one core, in a window with `--opengl`: a 2160p stream at 20 fps and 8 Mbit/s 29 % in place of 122 % (which needed two decoder threads); a 1080p camera at 25 fps 12 % in place of 22 % (at night, with next to nothing in the picture). A 2160p picture costs 6.5 ms of CPU, the copy out of the decoder's memory, against 42 ms decoded in software; the pictures are the same, value for value.
- The decoder is one device, and the cameras take turns at it. Three at once (the 2160p stream, the 1080p camera at 25 fps and a 1080p stream at 10 fps, beside five H.264 cameras decoded on the CPU: eight windows, 38 % of the board) were all in time, and the 2160p pictures then took 47 ms of the 50 ms between them, nearly all of it waiting for their turn. More than that has not been tried; when a camera's pictures no longer all come out of the decoder, the log says so (`the GPU's decoder does not keep up with this camera … It stays in use`) and names what helps. Nova does not move the camera to the CPU by itself.
- A camera's H.265+ mode (the same stream with its key pictures 3 to 6 s apart in place of 2) is decoded the same: 420 pictures of one live connection, decoded by the board's decoder and by the software decoder side by side, were equal value for value.
- This build has H.264 and HEVC encoders (`libx264`, `libx265`), Opus, TLS and SRT, and no AV1 decoder; add what you need to the configure line.
- The lines ran again as they are in December 2026, on a fresh Raspberry Pi OS 13 on an NVMe disk: FFmpeg in nine minutes, `av` in two and a quarter, and Nova's tests pass with the build.
- A Raspberry Pi 4 has the same kind of HEVC decoder, and the lines above ran on one as they are (4 GB, November 2026): FFmpeg in 30 minutes, `av` in six. A 1080p HEVC camera at 25 fps took 34 % of a core there in a window with `--opengl`, in place of 47 %. For its H.264 cameras this build changes nothing: its `h264_v4l2m2m` hands out the same pictures in the device's memory as the wheel's ([install.md](install.md#linux), arm64).

## Windows (MSYS2 UCRT64)

Not needed for Quick Sync: the packaged FFmpeg of [Option B](install.md#option-b-msys2-ucrt64) has it (checked on an Intel UHD 620, November 2026). This is the recipe for a newer FFmpeg than MSYS2 packages; it builds with libvpl (Quick Sync) and without NVENC and AMF.

```bash
pacman -S --needed mingw-w64-ucrt-x86_64-{nasm,yasm,cmake,toolchain,x264,x265,onevpl}
pacman -Rdd mingw-w64-ucrt-x86_64-ffmpeg          # remove the packaged one first

mkdir -p ~/deps && cd ~/deps && git clone https://git.ffmpeg.org/ffmpeg.git && cd ffmpeg
export PKG_CONFIG_PATH=$HOME/deps/lib/pkgconfig:/ucrt64/lib/pkgconfig
export CFLAGS="-I$HOME/deps/include -I/ucrt64/include -DMS_WIN64"
export LDFLAGS="-L$HOME/deps/lib -L/ucrt64/lib -lportaudio"
./configure --prefix=$HOME/deps --enable-shared --disable-static --enable-gpl --enable-nonfree \
    --enable-libx264 --enable-libx265 --enable-libvpl --disable-vulkan
make -j"$(nproc)" && make install
export PATH=$HOME/deps/bin:$PATH

# let Python find the DLLs in ~/deps/bin (the venv of the install guide, Option B)
cd ~/nova && . venv/bin/activate
cat > "$(python -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')/sitecustomize.py" << 'PY'
import os
home = os.getenv('HOME')
if home:
    os.add_dll_directory(os.path.join(home, 'deps', 'bin'))
PY
pip install --force-reinstall --no-binary av av --no-cache-dir
```

PyAudio on MSYS2 is built by hand, with the MSVC-only parts of its `setup.py` undone: see [Installation, Option B](install.md#option-b-msys2-ucrt64).

## macOS: VideoToolbox + SRT

```bash
# Xcode's command line tools and MacPorts first, two installs: the install guide's macOS lines (docs/install.md)
sudo port install nasm yasm pkgconfig x264 x265 openssl srt     # MacPorts; Homebrew works too
export PATH=$HOME/deps/bin:/opt/local/bin:/opt/local/sbin:$PATH
export PKG_CONFIG_PATH=$HOME/deps/lib/pkgconfig:/opt/local/lib/pkgconfig
export CFLAGS="-I/opt/local/include" LDFLAGS="-L/opt/local/lib"

mkdir -p ~/deps && cd ~/deps && git clone https://git.ffmpeg.org/ffmpeg.git && cd ffmpeg
./configure --prefix=$HOME/deps --enable-shared --disable-static --enable-gpl --enable-nonfree \
    --enable-libx264 --enable-libx265 --enable-libsrt --enable-openssl \
    --enable-videotoolbox --enable-audiotoolbox --extra-ldflags="-Wl,-rpath,$HOME/deps/lib"
make -j"$(sysctl -n hw.ncpu)" && make install

cd ~/nova && . venv/bin/activate
export CFLAGS="-I$HOME/deps/include -I/opt/local/include" LDFLAGS="-L$HOME/deps/lib -L/opt/local/lib"
pip install --force-reinstall --no-binary av av --no-cache-dir
pip install --no-binary pyaudio pyaudio --no-cache-dir
```
