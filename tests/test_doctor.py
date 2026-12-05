"""`nova doctor`: a machine summary for bug reports, with every secret masked."""
import os
import subprocess
import sys

import pytest

import cams
import doctor
from util import find_secrets

INI = """\
[defaults]
opts = -t rtmp://a.rtmp.youtube.com/live2/abcd-efgh-ijkl-mnop --accel cuda

[env]
NOVA_TIMEOUT = 5000000
SECRET_TOKEN = hunter2

[front]
url = rtsp://admin:S3cretA@10.0.0.1:554/s
opts = -r

[yard]
url = rtsp://10.0.0.2:554/user=x&password=S3cretB&channel=1
enabled = no
"""


@pytest.fixture
def ini(tmp_path):
    p = tmp_path / "cameras.ini"
    p.write_text(INI)
    if os.name != "nt":
        os.chmod(p, 0o600)
    return str(p)


def test_report_masks_every_secret(ini):
    out = doctor.report(config=ini, gl=False)
    for s in ("S3cretA", "S3cretB", "abcd-efgh-ijkl-mnop", "hunter2"):
        assert s not in out
    assert all(s == "***" for s in find_secrets(out))      # the finder matches the mask itself
    for label in ("Nova", "Python", "OS", "Qt", "PyAV", "FFmpeg", "HW devices", "Audio", "Config", "Settings",
                  "Storage", "Checks"):
        assert label in out, label
    assert "2 cameras (1 enabled)" in out
    assert "[front] -r" in out                               # per-camera options, masked
    assert "live2/***" in out                                # the stream key in [defaults]
    assert "NOVA_TIMEOUT=5000000" in out and "SECRET_TOKEN=" in out


def test_report_without_cameras_ini(tmp_path):
    out = doctor.report(config=str(tmp_path / "none.ini"), gl=False)
    assert "not found" in out and "Checks" in out


def test_gl_probe_runs_in_a_child():
    """The OpenGL probe is a separate process: it must exit 0 and say something on any platform plugin."""
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    p = subprocess.run([sys.executable, doctor.__file__, "--gl"], capture_output=True, text=True, timeout=120, env=env)
    assert p.returncode == 0, p.stderr
    assert p.stdout.strip()


def test_launcher_verb(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(cams, "INI", str(tmp_path / "cameras.ini"))
    monkeypatch.setattr(doctor, "gl_line", lambda python=None: "n/a (test)")
    assert (cams.main(["doctor"]) or 0) == 0
    out = capsys.readouterr().out
    assert "Nova doctor" in out and "not found" in out and "n/a (test)" in out


def test_doctor_runs_as_a_camera_would(tmp_path, monkeypatch):
    """`nova doctor` looked at the machine with its own environment, not the cameras': with a PyAV built
    against a private FFmpeg (LD_LIBRARY_PATH in [env]) or GALLIUM_DRIVER = d3d12 under WSL it reported
    a wheel-less PyAV and llvmpipe for cameras that ran on the GPU."""
    ini = tmp_path / "cameras.ini"
    ini.write_text("[defaults]\nopts = -l ERROR\n\n[a]\nurl = rtsp://10.0.0.1/s\n")
    monkeypatch.setattr(cams, "python_exe", lambda defaults: sys.executable)
    assert cams.doctor_child(str(ini), {}) is None                       # nothing to apply: this process will do
    assert cams.doctor_child(str(tmp_path / "none.ini"), {}) is None
    ini.write_text("[defaults]\nopts = -l ERROR\n\n[env]\nGALLIUM_DRIVER = d3d12\n\n[a]\nurl = rtsp://10.0.0.1/s\n")
    argv, env = cams.doctor_child(str(ini), {})
    assert argv[0] == sys.executable and argv[1].endswith("doctor.py") and argv[-2:] == ["-c", str(ini)]
    assert env["GALLIUM_DRIVER"] == "d3d12"
    assert cams.doctor_child(str(ini), {"GALLIUM_DRIVER": "d3d12"}) is None       # already there
    monkeypatch.setattr(cams, "python_exe", lambda defaults: os.path.join(os.sep, "opt", "py", "python"))
    assert cams.doctor_child(str(ini), {"GALLIUM_DRIVER": "d3d12"})[0][0].endswith("python")   # another Python
    ini.write_text("[a]\nurl = rtsp://h/x\nenabled = nope\n")                    # does not parse: doctor reports it
    assert cams.doctor_child(str(ini), {}) is None


def test_doctor_with_a_python_that_is_not_there_still_reports(tmp_path, monkeypatch, capsys):
    ini = tmp_path / "cameras.ini"
    ini.write_text("[defaults]\npython = /no/such/python\n\n[a]\nurl = rtsp://10.0.0.1/s\n")
    if os.name != "nt":
        os.chmod(ini, 0o600)
    monkeypatch.setattr(doctor, "gl_line", lambda python=None: "n/a (test)")
    assert (cams.main(["-c", str(ini), "doctor"]) or 0) == 0
    out = capsys.readouterr().out
    assert "cannot run" in out and "no" in out and "Nova doctor" in out


def test_xmeye_cameras_need_python_dvr(tmp_path, monkeypatch):
    p = tmp_path / "cameras.ini"
    p.write_text(INI + "\n[gate]\nurl = xmeye://admin:S3cretC@10.0.0.3\n")
    if os.name != "nt":
        os.chmod(p, 0o600)
    monkeypatch.setattr(doctor, "_can_import", lambda python, name: False)
    out = doctor.report(config=str(p), gl=False)
    assert "⚠ 1 xmeye:// camera(s) but python-dvr is not installed" in out and "S3cretC" not in out
    monkeypatch.setattr(doctor, "_can_import", lambda python, name: True)
    assert "✓ python-dvr is installed for the 1 xmeye:// camera(s)" in doctor.report(config=str(p), gl=False)


def test_opengl_pyopengl_cannot_reach(monkeypatch, tmp_path):
    """A Windows machine without a GPU driver (a CI runner, a VM): Qt falls back to its opengl32sw.dll and
    PyOpenGL, on the system opengl32.dll, has no context. The report said "OpenGL )" (the last line of a
    multi-line GLError) and "✓ OpenGL comes from a GPU driver", and every --opengl window closed at start."""
    line = ("windows: VMware, Inc. / Gallium 0.4 on llvmpipe (LLVM 3.6, 128 bits) / 3.0 Mesa 11.2.2 "
            "(context 3.0, Qt's software opengl32sw.dll), PyOpenGL cannot use it (GLError 1282)")
    monkeypatch.setattr(doctor, "gl_line", lambda python=None: line)
    monkeypatch.setattr(doctor, "windows_service_session", lambda: False)
    out = doctor.report(config=str(tmp_path / "none.ini"))
    assert "--opengl cannot work here" in out
    assert "OpenGL comes from a GPU driver" not in out and "rendered in software" not in out
    assert "session 0" not in out


def test_opengl_in_windows_session_0_is_not_blamed_on_the_driver(monkeypatch, tmp_path):
    """nova doctor over ssh (Windows session 0, no GPU) on a PC whose AMD driver works: Qt falls back to
    opengl32sw.dll there, and the report told the user to install the GPU driver (2026-11-11)."""
    line = ("windows: VMware, Inc. / Gallium 0.4 on llvmpipe (LLVM 3.6, 128 bits) / 3.0 Mesa 11.2.2 "
            "(context 3.0, Qt's software opengl32sw.dll), PyOpenGL cannot use it (GLError 1282)")
    monkeypatch.setattr(doctor, "gl_line", lambda python=None: line)
    monkeypatch.setattr(doctor, "windows_service_session", lambda: True)
    out = doctor.report(config=str(tmp_path / "none.ini"))
    assert "session 0" in out and "from the desktop" in out
    assert "--opengl cannot work here" not in out and "install the GPU driver" not in out


def test_software_opengl_under_wsl_names_the_direct3d_driver(monkeypatch, tmp_path):
    """A fresh Ubuntu 26.04 under WSL2 drew Nova's windows with llvmpipe, 38 % of a core where Mesa's
    Direct3D 12 driver takes 15: Mesa has the driver and did not choose it."""
    line = "xcb: Mesa / llvmpipe (LLVM 21.1.8, 256 bits) / 4.5 (Core Profile) Mesa 26.0.8 (context 4.5)"
    monkeypatch.setattr(doctor, "gl_line", lambda python=None: line)
    monkeypatch.setattr(doctor, "windows_service_session", lambda: False)
    monkeypatch.setattr(doctor, "WSL", True)
    monkeypatch.setattr(doctor.os.path, "exists", lambda p, real=os.path.exists: True if p == "/dev/dxg" else real(p))
    assert "GALLIUM_DRIVER = d3d12" in doctor.report(config=str(tmp_path / "none.ini"))
    monkeypatch.setattr(doctor, "WSL", False)
    out = doctor.report(config=str(tmp_path / "none.ini"))
    assert "GALLIUM_DRIVER" not in out and "rendered in software (no GPU driver in use)" in out


def test_no_opengl_context_says_windows_need_one(monkeypatch, tmp_path):
    """Both renderers are a QOpenGLWindow: without a context no window opens (MSYS2's Qt on a Windows machine
    without a GPU driver crashed at the first window), so "falls back to QPainter" was wrong."""
    monkeypatch.setattr(doctor, "gl_line", lambda python=None: "windows: no OpenGL context at all")
    out = doctor.report(config=str(tmp_path / "none.ini"))
    assert "Nova windows need one with or without --opengl" in out and "falls back to QPainter" not in out


def test_a_board_without_a_v4l2_decoder_is_told_what_its_codec_list_means(monkeypatch, tmp_path):
    """A Raspberry Pi 5: the report lists h264_v4l2m2m and hevc_v4l2m2m (they are in the wheel), and the
    board has no device for either."""
    ffmpeg = "HW decoders h264_v4l2m2m hevc_v4l2m2m"
    said = lambda: [t for _, t in doctor.checks("skipped", ffmpeg, "", None, None, str(tmp_path / "none.ini"))]
    monkeypatch.setattr(doctor, "IS_PI", True)
    monkeypatch.setattr(doctor, "board_model", lambda: "Raspberry Pi 5 Model B Rev 1.1")
    monkeypatch.setattr(doctor, "v4l2_decoders", lambda: [])
    line = [t for t in said() if "V4L2" in t]
    assert len(line) == 1 and "a Raspberry Pi 5 has no H.264 decoder" in line[0] and "decoded on the CPU" in line[0], line
    monkeypatch.setattr(doctor, "v4l2_decoders", lambda: ["h264"])             # a Raspberry Pi 4
    assert not [t for t in said() if "V4L2" in t]
    monkeypatch.setattr(doctor, "v4l2_decoders", lambda: [])
    monkeypatch.setattr(doctor, "IS_PI", False)                                 # a PC: the same wheel lists them too
    assert not [t for t in said() if "V4L2" in t]


def test_an_opengl_context_below_2_1_is_named(monkeypatch, tmp_path):
    """A driver that stops below what an --opengl window draws in: the report said `✓ OpenGL comes from a GPU
    driver`, and an --opengl window did not open.  A Raspberry Pi 5's 3.1 is enough, and so is a Raspberry
    Pi 3's 2.1 (since 2026-11-19); OpenGL 2.0 and OpenGL ES are not."""
    pi5 = "xcb: Broadcom / V3D 7.1.10.2 / 3.1 Mesa 26.2.7-1~bpo13+0~rpt1 (context 3.1)"
    pi3 = "xcb: Broadcom / VC4 V3D 2.1 / 2.1 Mesa 25.0.7 (context 2.1)"
    old = "xcb: Intel / Mesa DRI Intel(R) 945GM / 2.0 Mesa 21.3.5 (context 2.0)"
    assert doctor.opengl_too_old(pi5) is None and doctor.opengl_too_old(pi3) is None
    assert doctor.opengl_too_old(old) == "OpenGL 2.0"
    assert doctor.opengl_too_old("xcb: Broadcom / V3D 7.1.7 / OpenGL ES 3.1 Mesa 25.0.7 (context 3.1 OpenGL ES)") == "OpenGL ES 3.1"
    assert doctor.opengl_too_old("xcb: NVIDIA / ION / 3.3.0 NVIDIA 340.108 (context 3.3)") is None
    assert doctor.opengl_too_old("windows: no OpenGL context at all") is None and doctor.opengl_too_old("") is None
    monkeypatch.setattr(doctor, "windows_service_session", lambda: False)
    monkeypatch.setattr(doctor, "gl_line", lambda python=None: old)
    out = doctor.report(config=str(tmp_path / "none.ini"))
    assert "--opengl needs OpenGL 2.1, and the GPU's driver here offers OpenGL 2.0" in out
    assert "is drawn without it" in out and "OpenGL comes from a GPU driver" not in out
    for enough in (pi5, pi3):
        monkeypatch.setattr(doctor, "gl_line", lambda python=None, line=enough: line)
        out = doctor.report(config=str(tmp_path / "none.ini"))
        assert "OpenGL comes from a GPU driver" in out and "--opengl needs" not in out
    monkeypatch.setattr(doctor, "gl_line", lambda python=None: "xcb: NVIDIA / ION / 3.3.0 NVIDIA 340.108 (context 3.3)")
    out = doctor.report(config=str(tmp_path / "none.ini"))
    assert "OpenGL comes from a GPU driver" in out and "--opengl needs" not in out


def test_pyav_newer_than_the_minimum_is_fine(monkeypatch, tmp_path):
    """requirements.txt names the oldest PyAV Nova supports (19.0.2: protocol options reach avio_open2, PyAV
    PR #2437); a newer one is no reason to warn, an older one is."""
    import av
    assert doctor.av_minimum() == "19.0.2"
    assert doctor._release("19.0.2") == (19, 0, 2) and doctor._release("20.1.0rc1") == (20, 1, 0)
    for version, mark in (("19.0.2", "✓"), ("19.1.0", "✓"), ("20.0.0", "✓"), ("19.0.1", "⚠"), ("18.2.0", "⚠")):
        monkeypatch.setattr(av, "__version__", version)
        marks = [m for m, t in doctor.checks("", "", "", None, None, str(tmp_path / "none.ini")) if t.startswith(f"PyAV {version} ")]
        assert marks == [mark], version


def test_tls_from_the_system_is_not_listed_as_missing(monkeypatch):
    """The macOS wheel has neither gnutls nor openssl: FFmpeg uses the system's TLS there, which its configure line
    does not name. The report said "not in this build: … gnutls openssl", which reads as no https and no rtmps."""
    import av
    import av._core as core
    monkeypatch.setattr(core, "library_meta", {"libavcodec": {"configuration": "--enable-videotoolbox --enable-libx264 --disable-gnutls"}})
    monkeypatch.setattr(doctor, "_tls_works", lambda: True)
    line = dict(doctor.ffmpeg_lines())["FFmpeg"]
    assert "TLS from the system" in line and "gnutls" not in line.replace("--disable-gnutls", "") and "openssl" not in line
    monkeypatch.setattr(doctor, "_tls_works", lambda: False)
    line = dict(doctor.ffmpeg_lines())["FFmpeg"]
    assert "TLS from the system" not in line and "gnutls openssl" in line
    monkeypatch.setattr(core, "library_meta", {"libavcodec": {"configuration": "--enable-gnutls --enable-libx264"}})
    monkeypatch.setattr(doctor, "_tls_works", lambda: 1 / 0)          # a TLS library is named: FFmpeg is not asked
    line = dict(doctor.ffmpeg_lines())["FFmpeg"]
    assert "TLS from the system" not in line and "built with: libx264 gnutls" in line
    monkeypatch.undo()

    def refused(*a, **k):
        raise ConnectionRefusedError(111, "Connection refused")

    def no_protocol(*a, **k):
        raise av.error.ProtocolNotFoundError(1, "Protocol not found")
    monkeypatch.setattr(av, "open", refused)
    assert doctor._tls_works() is True
    monkeypatch.setattr(av, "open", no_protocol)
    assert doctor._tls_works() is False


def _drm_tree(root, cards):
    """A /sys/class/drm look-alike: cards = [(name, vendor, device, driver, render node)]."""
    for name, vendor, device, driver, node in cards:
        dev = root / name / "device"
        (dev / "drm" / node).mkdir(parents=True)
        (dev / "vendor").write_text(vendor + "\n")
        (dev / "device").write_text(device + "\n")
        (root / "drivers" / driver).mkdir(parents=True, exist_ok=True)
        os.symlink(root / "drivers" / driver, dev / "driver")
    (root / "card1-HDMI-A-1").mkdir()                     # a connector, not a GPU


def test_the_integrated_gpu_next_to_nvidia_cards_is_listed(tmp_path):
    _drm_tree(tmp_path, [("card0", "0x10de", "0x2684", "nvidia", "renderD130"),
                         ("card1", "0x8086", "0xa780", "i915", "renderD128"),
                         ("card2", "0x10de", "0x2684", "nvidia", "renderD129")])
    assert doctor.drm_gpus(str(tmp_path)) == [("NVIDIA", "10de:2684", "nvidia", "renderD130"),
                                              ("Intel", "8086:a780", "i915", "renderD128"),
                                              ("NVIDIA", "10de:2684", "nvidia", "renderD129")]
    assert doctor.drm_gpus(str(tmp_path / "nothing")) == []


def test_quick_sync_check_says_what_is_missing(monkeypatch):
    monkeypatch.setattr(doctor, "LINUX", True)
    intel, nvidia = ("Intel", "8086:a780", "i915", "renderD128"), ("NVIDIA", "10de:2684", "nvidia", "renderD129")
    err = "[Errno 1313558101] Unknown error occurred; last error log: [h264_qsv] Error creating a MFX session: -9."
    check = doctor.quick_sync_check
    monkeypatch.setattr(doctor.shutil, "which", lambda tool: "/usr/bin/" + tool)       # a system with apt
    assert check(set(), [nvidia], err) is None                        # no Intel GPU, not asked for: no line
    assert check({"cuda"}, [nvidia, intel], None)[0] == "✓"
    mark, text = check({"cuda"}, [nvidia, intel], err)                # an unused Intel GPU: good to know
    assert mark == "ℹ" and "intel-media-va-driver-non-free libmfx-gen1.2" in text and "MFX session: -9" in text
    mark, text = check({"qsv"}, [intel], err)                         # asked for and not working: worth fixing
    assert mark == "⚠" and "software decoding" in text and "apt install" in text
    # both packages are there and no session starts (a UHD Graphics 600 of 2019): not the packages again
    mark, text = check(set(), [intel], err, installed=True)
    assert mark == "ℹ" and "apt install" not in text and "11th generation" in text and "--accel vaapi" in text
    mark, text = check({"qsv"}, [intel], err, installed=True)
    assert mark == "⚠" and "apt install" not in text and "docs/custom-ffmpeg.md" in text
    assert check({"qsv"}, [intel], None, installed=True)[0] == "✓"
    monkeypatch.setattr(doctor.shutil, "which", lambda tool: None)    # no package manager Nova knows
    assert "apt" not in check({"qsv"}, [intel], err)[1] and "Quick Sync runtime" in check({"qsv"}, [intel], err)[1]
    for tool, word in (("dnf", "RPM Fusion"), ("zypper", "libmfx-gen1_2"), ("pacman", "vpl-gpu-rt")):
        monkeypatch.setattr(doctor.shutil, "which", lambda t, tool=tool: "/usr/bin/" + t if t == tool else None)
        assert word in check({"qsv"}, [intel], err)[1] and "apt install" not in check({"qsv"}, [intel], err)[1]
    monkeypatch.setattr(doctor.shutil, "which", lambda tool: "/usr/bin/" + tool)
    assert check({"qsv"}, [], "")[0] == "⚠" and check(set(), [intel], "") is None      # a build without h264_qsv
    monkeypatch.setattr(doctor, "LINUX", False)
    assert "Intel graphics driver" in check({"qsv"}, [], err)[1]


@pytest.mark.skipif(os.name == "nt", reason="VA driver folders are Linux's (a list with colons)")
def test_the_intel_runtime_is_found_with_its_driver(monkeypatch, tmp_path):
    import ctypes.util
    monkeypatch.setenv("LIBVA_DRIVERS_PATH", str(tmp_path))
    monkeypatch.setattr(doctor.os.path, "exists", lambda p: p == str(tmp_path / "iHD_drv_video.so") and (tmp_path / "iHD_drv_video.so").is_file())
    monkeypatch.setattr(ctypes.util, "find_library", lambda name: "libmfx-gen.so.1.2" if name == "mfx-gen" else None)
    assert not doctor.intel_runtime_installed()                       # the runtime without the driver
    (tmp_path / "iHD_drv_video.so").write_bytes(b"")
    assert doctor.intel_runtime_installed()
    monkeypatch.setattr(ctypes.util, "find_library", lambda name: None)
    assert not doctor.intel_runtime_installed()                       # the driver without the runtime


def test_vaapi_check_names_the_gpu_without_vaapi():
    """--gpu N is /dev/dri/renderD(128+N) for VAAPI. With NOVA_GPU_DEVICES = 0,1 on a machine whose second
    node is an NVIDIA card, every other camera decoded in software and only its own log said so."""
    gpus = [("NVIDIA", "10de:2684", "nvidia", "renderD130"), ("Intel", "8086:a780", "i915", "renderD128"),
            ("NVIDIA", "10de:2684", "nvidia", "renderD129")]
    probe = lambda node: None if node.endswith("renderD128") else "OSError: Input/output error; last error log: Failed to initialise VAAPI connection: -1"
    lines = doctor.vaapi_check({0, 1}, gpus, probe)
    assert [m for m, _ in lines] == ["✓", "⚠"]
    assert "renderD128 (Intel 8086:a780, --gpu 0)" in lines[0][1]
    assert "GPU 1 is /dev/dri/renderD129 (NVIDIA 10de:2684)" in lines[1][1] and "Failed to initialise VAAPI" in lines[1][1]
    assert "VAAPI answers on renderD128 (--gpu 0)" in lines[1][1]
    only_bad = doctor.vaapi_check({1}, gpus, probe)                    # nothing configured works: say where it would
    assert [m for m, _ in only_bad] == ["⚠"] and "VAAPI answers on renderD128 (--gpu 0)" in only_bad[0][1]
    assert doctor.vaapi_check({0}, gpus, probe)[0][0] == "✓" and len(doctor.vaapi_check({0}, gpus, probe)) == 1
    assert doctor.vaapi_check({0}, gpus, lambda node: "") == []        # a build without VAAPI
    # no --gpu anywhere: the node Nova looks for itself (here an AMD GPU behind an NVIDIA card)
    gpus = [("NVIDIA", "10de:2882", "nvidia", "renderD128"), ("AMD", "1002:13c0", "amdgpu", "renderD129")]
    probe = lambda node: None if node.endswith("renderD129") else "OSError: Failed to initialise VAAPI connection"
    lines = doctor.vaapi_check({None}, gpus, probe, auto="renderD129")
    assert [m for m, _ in lines] == ["✓"] and "renderD129 (AMD 1002:13c0, found without --gpu)" in lines[0][1]
    lines = doctor.vaapi_check({None, 0}, gpus, probe, auto="renderD129")
    assert [m for m, _ in lines] == ["✓", "⚠"] and "GPU 0 is /dev/dri/renderD128 (NVIDIA 10de:2882)" in lines[1][1]
    assert "VAAPI answers on renderD129 (found without --gpu)" in lines[1][1]
    lines = doctor.vaapi_check({None}, gpus, lambda node: "the node is closed to this user", auto="renderD129")
    assert lines[0][0] == "⚠" and "without --gpu the node is /dev/dri/renderD129" in lines[0][1]


def test_the_gpu_indexes_of_a_configuration():
    from types import SimpleNamespace as C
    cams = [C(opts="--gpu 2", enabled=True), C(opts="--gpu 5", enabled=False), C(opts="-r", enabled=True)]
    assert doctor.config_gpus({"opts": "--opengl --accel vaapi"}, {"NOVA_GPU_DEVICES": "0,1"}, cams) == {0, 1, 2}
    assert doctor.config_gpus({"opts": "--accel vaapi --gpu=3"}, {}, []) == {3}
    assert doctor.config_gpus({}, {}, []) == {None}                    # nothing named: VAAPI looks, cuda takes 0
    assert doctor.config_gpus({"opts": "--accel vaapi"}, {}, cams) == {None, 2}


def test_a_render_node_closed_to_the_user_is_said(monkeypatch):
    """Over ssh on a machine without a desktop login the user had no access to /dev/dri/renderD129 (group
    render): --accel vaapi answered "No VA display found" and decoded in software, doctor said nothing."""
    gpus = [("NVIDIA", "10de:2882", "nvidia", "renderD128"), ("AMD", "1002:13c0", "amdgpu", "renderD129"),
            ("Intel", "8086:a780", "i915", "no render node")]
    assert doctor.node_access(gpus, can=lambda path, mode: True) == []
    blocked = doctor.node_access(gpus, can=lambda path, mode: False)
    assert [(b[0], b[2]) for b in blocked] == [("AMD", "renderD129")]         # NVIDIA does not go through the node
    blocked = [("AMD", "1002:13c0", "renderD129", "render")]
    (mark, text), = doctor.node_access_check(blocked, {"vaapi"}, user="cam")
    assert mark == "⚠" and "/dev/dri/renderD129 (AMD 1002:13c0) is closed to cam" in text
    assert "sudo usermod -aG render cam" in text
    assert doctor.node_access_check(blocked, {"cuda"}, user="cam")[0][0] == "ℹ"
    assert doctor.node_access_check([], {"vaapi"}) == []


def test_an_nvidia_index_beyond_the_cards_is_said():
    check = doctor.nvidia_index_check
    (mark, text), = check({0, 1}, 1, {"cuda"})
    assert mark == "⚠" and "name GPU 1, but this machine has 1 NVIDIA card (0)" in text and "GPU 0" in text
    assert "2 NVIDIA cards (0-1)" in check({0, 3}, 2, {"cuda"})[0][1]
    assert check({0, 1}, 2, {"cuda"}) == [] and check({None, 0}, 1, {"cuda"}) == []
    assert check({1}, 1, {"vaapi"}) == [] and check({1}, 0, {"cuda"}) == []    # render nodes; no NVIDIA card at all


def test_a_windows_pc_whose_nvidia_card_was_taken_out(monkeypatch):
    """The RTX 4090 left the Windows test PC and its driver stayed (November 2026).  nvidia-smi was still in
    System32, and the report's GPU line was its sentence: "you do not have sufficient permissions" for a
    user, "couldn't communicate with the NVIDIA driver" for an administrator.  Windows' own list says what
    is the matter: it has no NVIDIA card."""
    radeon = [("AMD Radeon(TM) Graphics", 0x1002)]
    said = "NVIDIA-SMI has failed because you do not have sufficient permissions. Please try running as an administrator.\r\n"
    monkeypatch.setattr(doctor, "LINUX", False)
    monkeypatch.setattr(doctor.shutil, "which", lambda name: r"C:\WINDOWS\system32\nvidia-smi.exe")
    monkeypatch.setattr(doctor, "_run", lambda cmd, timeout=10: "")
    monkeypatch.setattr(doctor, "_said", lambda cmd, timeout=10: said.strip())
    monkeypatch.setattr(doctor, "dxgi_adapters", lambda: radeon)
    (_, first), (_, second) = doctor.gpu_lines()
    assert first.startswith("no NVIDIA card in Windows' list") and "permissions" not in first
    assert second.startswith("Windows lists 0 AMD Radeon(TM) Graphics")
    assert not doctor.NVIDIA_SMI_FAILED.search(first)             # no finding about a kernel driver from it
    # a card Windows does list, and an nvidia-smi that fails all the same: its own sentence, as before
    monkeypatch.setattr(doctor, "dxgi_adapters", lambda: [("NVIDIA GeForce RTX 4090", 0x10DE)] + radeon)
    assert doctor.gpu_lines()[0][1] == "nvidia-smi: NVIDIA-SMI has failed because you do not have sufficient permissions"
    # Windows gave no list (and another system has none): nothing to tell it from
    monkeypatch.setattr(doctor, "dxgi_adapters", lambda: [])
    assert doctor.gpu_lines() == [("GPU", "nvidia-smi: NVIDIA-SMI has failed because you do not have sufficient permissions")]


def test_the_report_where_an_accel_is_of_a_maker_the_machine_has_no_gpu_of(tmp_path, monkeypatch):
    """A Windows PC with a Radeon alone and `--accel cuda` in cameras.ini had `✓ --accel cuda has a decoder
    in this FFmpeg build`; for `--accel qsv` a machine without an Intel GPU was told to update Intel's
    driver (on Linux: to install Intel's packages) in a second line."""
    import util
    import videoworker
    ini = tmp_path / "cameras.ini"
    ini.write_text("[defaults]\nopts = --accel cuda\n[a]\nurl = rtsp://192.0.2.1/x\n"
                   "[b]\nurl = rtsp://192.0.2.2/x\nopts = --accel qsv\n[c]\nurl = rtsp://192.0.2.3/x\nopts = --accel amf\n")
    os.chmod(ini, 0o600)
    radeon = [("AMD", "1002:1638", "amdwddmg")]
    monkeypatch.setattr(util, "pci_gpus", lambda root=None: radeon)
    monkeypatch.setattr(util, "windows_gpus", lambda: radeon)
    monkeypatch.setattr(util, "WSL", False)
    monkeypatch.setattr(videoworker, "accel_in_build", lambda a: True)
    monkeypatch.setattr(doctor, "drm_gpus", lambda: [])
    monkeypatch.setattr(doctor, "nvidia_driver_missing", lambda: None)
    asked = []
    monkeypatch.setattr(doctor, "quick_sync_error", lambda: asked.append(1) or "ExternalError: …")
    out = doctor.report(config=str(ini), gl=False)
    assert "⚠ --accel cuda is in cameras.ini but this machine has no NVIDIA GPU: software decoding" in out
    assert "⚠ --accel qsv is in cameras.ini but this machine has no Intel GPU, and Quick Sync is Intel's: software decoding" in out
    assert "✓ --accel amf has a decoder in this FFmpeg build" in out
    assert "Quick Sync does not start" not in out and not asked
    assert "--accel cuda has a decoder" not in out


def test_windows_gpus_and_what_d3d11va_costs_on_an_nvidia_card(monkeypatch):
    """A Windows PC with an RTX 4090 beside the processor's Radeon (November 2026): the report listed the
    NVIDIA card only, and nothing said that d3d11va, which the guide offers for any GPU, costs four times
    the CPU of cuda on that card."""
    two = [("NVIDIA GeForce RTX 4090", 0x10DE), ("AMD Radeon(TM) Graphics", 0x1002)]
    monkeypatch.setattr(doctor, "dxgi_adapters", lambda: two)
    monkeypatch.setattr(doctor.shutil, "which", lambda name: None)
    monkeypatch.setattr(doctor, "LINUX", False)
    assert doctor.gpu_lines() == [("GPU", "Windows lists 0 NVIDIA GeForce RTX 4090; 1 AMD Radeon(TM) Graphics "
                                          "(--gpu N for d3d11va and d3d12va; 0 has the main display)")]
    monkeypatch.setattr(doctor, "dxgi_adapters", lambda: [])
    assert doctor.gpu_lines()[0][1].startswith("no nvidia-smi")

    hint = doctor.d3d11va_on_nvidia_check
    (mark, text), = hint({None}, two, {"d3d11va"})
    assert mark == "ℹ" and "--accel cuda (or dxva2)" in text and "NVIDIA card" in text
    assert hint({0, 5}, two, {"d3d11va"}) and hint(set(), two, {"d3d11va"})      # 5 is answered with GPU 0
    assert hint({1}, two, {"d3d11va"}) == []                                     # every camera on the Radeon
    assert hint({None}, two, {"cuda", "dxva2"}) == [] and hint({None}, [], {"d3d11va"}) == []
    assert hint({None}, two[1:], {"d3d11va"}) == []                              # no NVIDIA card

    beyond = doctor.adapter_index_check
    (mark, text), = beyond({0, 1}, two[1:], {"d3d11va"})
    assert mark == "⚠" and "name GPU 1, but Windows lists 1 GPU (0) for --accel d3d11va" in text
    assert "2 GPUs (0-1) for --accel d3d12va" in beyond({2}, two, {"d3d12va"})[0][1]
    assert beyond({0, 1}, two, {"d3d11va"}) == [] and beyond({None}, two, {"d3d11va"}) == []
    assert beyond({3}, two, {"cuda", "dxva2"}) == [] and beyond({3}, [], {"d3d11va"}) == []


def test_an_nvidia_card_without_its_kernel_driver_is_explained(tmp_path):
    """A PC on a new mainboard: Secure Boot refused NVIDIA's module, whose key the firmware did not hold.
    The report said `nvidia-smi present but gave no answer`, did not list the card, and had
    `✓ --accel cuda has a decoder in this FFmpeg build` under Checks."""
    check, missing, kernel = doctor.nvidia_driver_check, "the NVIDIA card has no kernel driver: …", "7.0.0-43-generic"
    (mark, text), = check({"cuda"}, missing, True, True, True, kernel)
    assert mark == "⚠" and text.startswith("--accel cuda is in cameras.ini but the NVIDIA card has no kernel driver: ")
    assert "NVIDIA's module for this kernel (7.0.0-43-generic) is on the disk and is not loaded; Secure Boot is on" in text
    assert "cameras decode in software and record without NVENC" in text
    (mark, text), = check({"vaapi"}, missing, True, True, False, kernel)
    assert mark == "ℹ" and "Secure Boot" not in text and "is not loaded (the kernel's log says why)" in text
    assert "--accel cuda and the NVENC encoders need it" in text
    (mark, text), = check(set(), missing, False, False, None, kernel)       # no module: said without nvidia-smi too
    assert mark == "ℹ" and "has no module for this kernel (7.0.0-43-generic): it is not installed, or was not built for it" in text
    assert "NVIDIA's driver is not installed, or its module is not loaded" in check({"nvdec"}, missing, True, None, None, kernel)[0][1]
    # a module that is there and that nothing has asked for: the first program that needs the card loads it
    assert check({"cuda"}, missing, False, True, True, kernel) == []
    assert check({"cuda"}, None, True, True, True, kernel) == []            # the card has its driver

    dep = tmp_path / kernel / "modules.dep"
    dep.parent.mkdir()
    dep.write_text("kernel/drivers/video/fbdev/nvidia/nvidiafb.ko.zst: kernel/drivers/video/fbdev/core/fb.ko.zst\n"
                   "kernel/drivers/platform/x86/nvidia-wmi-ec-backlight.ko.zst:\nkernel/drivers/i2c/busses/i2c-nvidia-gpu.ko.zst:\n")
    assert doctor.nvidia_module(kernel, str(tmp_path)) is False             # the kernel's own modules of that name
    for name in ("updates/dkms/nvidia.ko.zst", "kernel/nvidia-615/nvidia.ko", "updates/dkms/nvidia-current.ko",
                 "extra/nvidia-legacy-340xx.ko.xz", "updates/dkms/nvidia-tesla-470.ko"):
        dep.write_text(f"updates/dkms/nvidia-modeset.ko.zst: {name}\n{name}:\n")
        assert doctor.nvidia_module(kernel, str(tmp_path)) is True, name
    assert doctor.nvidia_module("6.1.0-none", str(tmp_path)) is None

    var = tmp_path / "SecureBoot-8be4df61-93ca-11d2-aa0d-00e098032b8c"
    var.write_bytes(bytes([6, 0, 0, 0, 1]))
    assert doctor.secure_boot(str(tmp_path / "SecureBoot-*")) is True
    var.write_bytes(bytes([6, 0, 0, 0, 0]))
    assert doctor.secure_boot(str(tmp_path / "SecureBoot-*")) is False
    assert doctor.secure_boot(str(tmp_path / "nothing-*")) is None

    failed = doctor.nvidia_smi_failure("NVIDIA-SMI has failed because it couldn't communicate with the NVIDIA driver. "
                                       "Make sure that the latest NVIDIA driver is installed and running.\n\n")
    assert failed == "nvidia-smi: NVIDIA-SMI has failed because it couldn't communicate with the NVIDIA driver"
    assert doctor.nvidia_smi_failure("") == "nvidia-smi present but gave no answer"
    asked = doctor.NVIDIA_SMI_FAILED.search
    assert asked(failed) and asked("nvidia-smi present but gave no answer")
    assert not asked("no nvidia-smi; the platform decoder (VideoToolbox, D3D11VA, QSV) uses the system GPU")
    assert not asked("NVIDIA driver 615.71.09: 0 NVIDIA GeForce RTX 4090, 24564 MiB (711 MiB used)")


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the PCI bus and the module index are Linux's")
def test_the_report_of_a_machine_whose_nvidia_card_has_no_driver(tmp_path, monkeypatch):
    ini = tmp_path / "cameras.ini"
    ini.write_text("[defaults]\nopts = --accel cuda\n[cam]\nurl = rtsp://user:secret@192.0.2.1/x\n")
    os.chmod(ini, 0o600)
    monkeypatch.setattr(doctor, "nvidia_driver_missing", lambda: "the NVIDIA card has no kernel driver: …")
    monkeypatch.setattr(doctor, "nvidia_module", lambda: True)
    monkeypatch.setattr(doctor, "secure_boot", lambda: True)
    monkeypatch.setattr(doctor, "gpu_lines", lambda: [("GPU", doctor.nvidia_smi_failure("NVIDIA-SMI has failed because …")),
                                                      ("GPU", "NVIDIA 10de:2684 (no kernel driver)")])
    out = doctor.report(config=str(ini), gl=False)
    assert "⚠ --accel cuda is in cameras.ini but the NVIDIA card has no kernel driver: NVIDIA's module for this kernel" in out
    assert "Secure Boot is on" in out and "--accel cuda has a decoder in this FFmpeg build" not in out
    # a machine without nvidia-smi: FFmpeg asks for the card, as a camera would, and that loads a module
    # nothing had needed yet
    monkeypatch.setattr(doctor, "gpu_lines", lambda: [("GPU", "NVIDIA 10de:2684 (no kernel driver)")])
    monkeypatch.setattr(doctor, "cuda_error", lambda: "ExternalError: Generic error in an external library")
    assert "⚠ --accel cuda is in cameras.ini but the NVIDIA card has no kernel driver" in doctor.report(config=str(ini), gl=False)
    monkeypatch.setattr(doctor, "cuda_error", lambda: "")                   # a build without cuda does not ask
    assert "is in cameras.ini but the NVIDIA card" not in doctor.report(config=str(ini), gl=False)
    loaded = []
    monkeypatch.setattr(doctor, "cuda_error", lambda: loaded.append(1))     # it opened: the module is loaded now
    monkeypatch.setattr(doctor, "nvidia_driver_missing", lambda: None if loaded else "the NVIDIA card has no kernel driver: …")
    out = doctor.report(config=str(ini), gl=False)
    assert loaded and "is in cameras.ini but the NVIDIA card" not in out


def test_qt_modules_that_do_not_load_are_named():
    """openSUSE's minimal system has no libgssapi_krb5: QtNetwork did not load, and `nova start` started
    cameras that died at once; nova.py by hand ran fine, so nothing pointed at the library."""
    assert doctor.qt_module_errors(("QtCore",)) == []
    (m, why), = doctor.qt_module_errors(("QtNoSuchModule",))
    assert m == "QtNoSuchModule" and "QtNoSuchModule" in why
    (mark, text), = doctor.qt_modules_check([("QtNetwork", "libgssapi_krb5.so.2: cannot open shared object file")])
    assert mark == "⚠" and "PySide6.QtNetwork does not load (libgssapi_krb5.so.2" in text and "nova start" in text
    assert doctor.qt_modules_check([("QtGui", "No module named 'PySide6'")]) == []     # the Qt line says that
    assert doctor.qt_modules_check([]) == []


def test_modules_refused_by_windows_application_control_get_one_line(monkeypatch, tmp_path):
    """Smart App Control went from evaluation to on, and the report of the MSYS2 install had five lines:
    numpy with half a sentence, PyAV `build it again`, three Qt modules `a system library Qt needs is
    missing` (they fail for want of QtCore, which Windows had refused)."""
    policy = "DLL load failed while importing {}: An Application Control policy has blocked this file."
    monkeypatch.setattr(doctor, "numpy_check", lambda python=None: [
        ("⚠", "numpy does not import in py, and no camera starts without it: Original error was: " + policy.format("_multiarray_umath"))])
    monkeypatch.setattr(doctor, "qt_module_errors", lambda modules=(): [
        ("QtCore", policy.format("QtCore")), ("QtGui", "libshiboken: could not import module 'PySide6.QtCore'"),
        ("QtNetwork", "libshiboken: could not import module 'PySide6.QtCore'")])
    monkeypatch.setitem(sys.modules, "av", None)                    # `import av` raises ImportError, not the policy's
    out = doctor.checks("n/a", "", "", None, None, str(tmp_path / "none.ini"))
    line, = [t for m, t in out if "Smart App Control" in t]
    assert line.startswith("numpy, PySide6: Windows refused the file") and "Option A" in line and "no camera starts" in line
    assert not any("system library Qt needs" in t or "numpy does not import" in t for _, t in out), out
    assert any("av (PyAV)" in t for _, t in out)                    # what failed for another reason keeps its own line
    # nothing refused: Qt modules that lack a library are named as before, and QtCore is the Qt line's
    monkeypatch.setattr(doctor, "numpy_check", lambda python=None: [])
    monkeypatch.setattr(doctor, "qt_module_errors", lambda modules=(): [
        ("QtCore", "libEGL.so.1: cannot open shared object file"), ("QtNetwork", "libgssapi_krb5.so.2: cannot open shared object file")])
    out = [t for _, t in doctor.checks("n/a", "", "", None, None, str(tmp_path / "none.ini"))]
    assert any("PySide6.QtNetwork does not load" in t for t in out) and not any("PySide6.QtCore does not load" in t for t in out)
    assert not any("Smart App Control" in t for t in out)
    # MSYS2 while Windows is still making up its mind
    assert doctor.policy_check([], state="on", msys=True) == [] and doctor.policy_check([], state="evaluation", msys=False) == []
    (mark, text), = doctor.policy_check([], state="evaluation", msys=True)
    assert mark == "ℹ" and "evaluation mode" in text and "MSYS2" in text
    (mark, text), = doctor.policy_check(["PySide6", "av (PyAV)"], state="evaluation", msys=True)
    assert mark == "⚠" and text.startswith("PySide6, av (PyAV): Windows refused the file")


# ---------------------------------------------------------------- an old CPU
ATOM = ("processor\t: 0\nmodel name\t: Intel(R) Atom(TM) CPU D525   @ 1.80GHz\n"
        "flags\t\t: fpu sse sse2 ht pni ssse3 cx16 movbe lahf_lm\n")
CORE = ("processor\t: 0\nmodel name\t: 13th Gen Intel(R) Core(TM) i9-13900K\n"
        "flags\t\t: fpu sse sse2 pni ssse3 cx16 sse4_1 sse4_2 movbe popcnt avx avx2\n")
PI = "processor\t: 0\nBogoMIPS\t: 108.00\nFeatures\t: fp asimd\nModel\t\t: Raspberry Pi 4 Model B Rev 1.4\n"


@pytest.mark.skipif(not doctor.LINUX, reason="/proc/cpuinfo is Linux's")
def test_the_cpu_line_names_the_processor_and_a_missing_sse4_2(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor.os, "cpu_count", lambda: 4)
    f = tmp_path / "cpuinfo"
    f.write_text(ATOM)
    assert doctor.cpu_line(str(f)) == "Intel(R) Atom(TM) CPU D525 @ 1.80GHz, 4 threads, no SSE4.2"
    f.write_text(CORE)
    assert doctor.cpu_line(str(f)) == "13th Gen Intel(R) Core(TM) i9-13900K, 4 threads"
    f.write_text(PI)
    assert doctor.cpu_line(str(f)) == "Raspberry Pi 4 Model B Rev 1.4, 4 threads"
    assert doctor.cpu_line(str(tmp_path / "none")).endswith(", 4 threads")      # unreadable: the machine type


def test_a_cpu_line_is_in_the_report(tmp_path):
    out = doctor.report(config=str(tmp_path / "none.ini"), gl=False)
    assert any(line.startswith("CPU ") and " thread" in line for line in out.splitlines()), out


def test_numpy_built_for_a_newer_cpu_is_said(monkeypatch, tmp_path):
    """On a CPU without SSE4.2 the numpy of requirements.txt ended every camera with an illegal
    instruction: an empty log, `exited with code -4`, and a doctor that had nothing to say."""
    def ends(code, stderr=""):
        return lambda cmd, **kw: subprocess.CompletedProcess(cmd, code, "", stderr)
    assert doctor.numpy_check("py", run=ends(0)) == []
    (mark, text), = doctor.numpy_check("py", run=ends(-4))
    assert mark == "⚠" and "Illegal instruction" in text and 'py -m pip install "numpy<2.4"' in text and "SSE4.2" in text
    assert "Illegal instruction" in doctor.numpy_check("py", run=ends(0xC000001D))[0][1]         # Windows' code for it
    (mark, text), = doctor.numpy_check("py", run=ends(1, "Traceback ...\nModuleNotFoundError: No module named 'numpy'\n"))
    assert mark == "⚠" and "No module named 'numpy'" in text and "no camera starts without it" in text

    # the report goes on to its end: it does not import what would end it the same way
    ini = tmp_path / "cameras.ini"
    ini.write_text("[defaults]\nopts = --accel cuda\n[cam]\nurl = rtsp://user:secret@192.0.2.1/x\n")
    os.chmod(ini, 0o600)
    monkeypatch.setattr(doctor, "numpy_check", lambda python=None: [("⚠", "numpy ends with `Illegal instruction`")])
    monkeypatch.setitem(sys.modules, "videoworker", None)              # importing it now would raise
    out = doctor.report(config=str(ini), gl=False)
    assert "numpy ends with `Illegal instruction`" in out and "could not check" not in out
    assert "free for recordings" in out


def test_an_nvidia_card_on_nouveau_is_told_what_can_decode(tmp_path):
    nouveau = [("NVIDIA", "10de:0a64", "nouveau", "renderD128")]
    (mark, text), = doctor.nouveau_check(nouveau, str(tmp_path / "none"))
    assert mark == "ℹ" and "--accel cuda needs NVIDIA's own driver" in text and "(there is none)" in text
    assert "--accel vaapi or vdpau of a custom FFmpeg build" in text and "docs/install.md" in text
    fw = tmp_path / "nouveau"
    fw.mkdir()
    (fw / "nva3_bsp").write_bytes(b"x")
    assert "(there is none)" not in doctor.nouveau_check(nouveau, str(fw))[0][1]
    assert doctor.nouveau_check([("NVIDIA", "10de:2684", "nvidia", "renderD129"), ("Intel", "8086:a780", "i915", "renderD128")]) == []


def test_the_nvidia_driver_verdict_fits_the_build(monkeypatch, tmp_path):
    """A source build without NVENC on NVIDIA's legacy 340 driver was told `NVIDIA driver 340 is recent
    enough for NVENC`."""
    def verdicts(ffmpeg, gpu):
        monkeypatch.setattr(doctor, "numpy_check", lambda python=None: [])
        monkeypatch.setattr(doctor, "qt_module_errors", lambda *a: {})
        return [t for _, t in doctor.checks("xcb: NVIDIA / ION / 3.3.0", ffmpeg, gpu, None, None, str(tmp_path / "none.ini"))]
    old = verdicts("19.0.2 (PyPI wheel), FFmpeg 9.0.2", "NVIDIA driver 340.108: 0 ION, 511 MiB")
    assert any("older than 570" in t and "does not load with a driver this old either" in t for t in old), old
    mid = verdicts("19.0.2 (PyPI wheel), FFmpeg 9.0.2", "NVIDIA driver 535.183: 0 RTX 3060")
    assert any("older than 570" in t and "either" not in t for t in mid), mid
    new = verdicts("19.0.2 (PyPI wheel), FFmpeg 9.0.2", "NVIDIA driver 615.71: 0 RTX 4090")
    assert any("NVIDIA driver 615 is recent enough for NVENC" in t for t in new), new
    built = verdicts("19.0.2 (built from source), FFmpeg 9.0.2", "NVIDIA driver 340.108: 0 ION, 511 MiB")
    assert not any("recent enough" in t for t in built) and any("legacy" in t and "--accel vdpau" in t for t in built), built
    assert not any("NVIDIA driver" in t for t in verdicts("19.0.2 (built from source)", "NVIDIA driver 615.71: 0 RTX 4090"))


def test_the_report_does_not_import_what_the_cpu_cannot_run(monkeypatch, tmp_path):
    """With PySide6 6.12 on a CPU without SSE4.2, `nova doctor` itself ended with an illegal instruction."""
    wheels = [("PySide6", "6.12.0", "6.9.3"), ("numpy", "2.5.4", "2.3.5")]
    monkeypatch.setattr(doctor, "blocked_wheels", lambda: wheels)
    monkeypatch.setattr(doctor, "cpu_message", lambda w=None: "this CPU has no SSE4.2, and PySide6 6.12.0 and numpy 2.5.4 are built for it")
    for name in [m for m in sys.modules if m == "PySide6" or m.startswith("PySide6.")] + ["PySide6", "numpy", "videoworker"]:
        monkeypatch.setitem(sys.modules, name, None)                 # importing any of them now raises
    monkeypatch.setattr(doctor, "gl_line", lambda python=None: pytest.fail("the OpenGL probe imports PySide6"))
    monkeypatch.setattr(doctor, "numpy_check", lambda python=None: pytest.fail("said already"))
    out = doctor.report(config=str(tmp_path / "none.ini"))
    assert "Qt          PySide6 6.12.0 (not loaded: this CPU cannot run it)" in out
    assert "⚠ this CPU has no SSE4.2, and PySide6 6.12.0 and numpy 2.5.4 are built for it: no camera starts until then" in out
    assert "OpenGL      skipped (PySide6 cannot be loaded)" in out and "OpenGL comes from a GPU driver" not in out
    assert "free for recordings" in out                               # the report goes on to its end
