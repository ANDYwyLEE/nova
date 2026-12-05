#!/usr/bin/env python3
"""doctor.py - `nova doctor`: what this machine runs Nova with, on one screen, for a bug report.

Nova, Python, Qt and PyAV versions and the FFmpeg build inside PyAV; the desktop session and the
OpenGL driver Nova's windows get; hardware decoders and encoders, GPUs, audio devices; a summary of
cameras.ini with passwords and stream keys masked; settings and recording folders with the space
left; the last warnings in logs/; and a few checks with a verdict.

    nova doctor            through the launcher (nova.bat on Windows)
    python doctor.py       the same without it
    python doctor.py --gl  only the OpenGL probe: run as a child process by the report, so that a
                           broken driver cannot take the report down with it

Everything printed passes through the secret masker once more before it leaves.
"""
import os
import re
import sys
import glob
import shutil
import platform
import datetime
import subprocess
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from util import (opengl_shortfall, opengl_needs, mask_url, find_secrets, vaapi_node, drm_gpus, pci_gpus, accel_obstacle, DRM_VENDORS,    # noqa: E402,F401
                  NVIDIA_ACCELS, ADAPTER_ACCELS, NVIDIA_VENDOR, dxgi_adapters, nvidia_driver_missing,
                  wheels_too_new_for_cpu, cpu_message, av_import_help, policy_block, POLICY_HELP, smart_app_control, v4l2_decoders, v4l2_obstacle, board_model,
                  LINUX, WINDOWS, MAC, WSL, MSYS, IS_PI)

NVIDIA_MIN_DRIVER = 570          # the PyPI wheel's NVENC needs this (string in its libavcodec)
NVIDIA_LEGACY = 350              # below: the 340 series, whose libnvcuvid lacks what FFmpeg loads (seen with 340.108)
LOW_DISK_GB = 20
GL_TIMEOUT = 30
# what to look for in FFmpeg's configure line
FFMPEG_FEATURES = ("nvenc", "nvdec", "libvpl", "amf", "vaapi", "videotoolbox", "libx264", "libx265",
                   "libsvtav1", "libaom", "libdav1d", "libopus", "libsrt", "gnutls", "openssl", "libfreetype")
TLS_LIBRARIES = ("gnutls", "openssl")
HW_SUFFIXES = ("cuvid", "nvenc", "qsv", "amf", "vaapi", "videotoolbox", "v4l2m2m", "rkmpp", "mediacodec", "mf",
               "d3d12va", "vulkan")
ENV_SHOWN = ("NOVA_", "QT_", "LD_", "DYLD_", "PATH")      # [env] values printed; others are hidden


def _run(cmd, timeout=10):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return ""
    return (p.stdout or "").strip() if p.returncode == 0 else ""


def _said(cmd, timeout=10):
    """What a command that failed had to say (stdout, else stderr); '' when it ran or could not be run."""
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return ""
    return "" if p.returncode == 0 else (p.stdout or p.stderr or "").strip()


def _gb(n):
    return f"{n / 1e9:.0f} GB"


def _tls_works():
    """Can this FFmpeg open TLS URLs (https, rtmps)? Asked of FFmpeg itself, for builds whose configure line names
    no TLS library: only "protocol not found" means no; the refused connection to this machine's discard port
    means the protocol is there."""
    import av
    try:
        av.open("https://127.0.0.1:9/", timeout=2).close()
    except av.error.ProtocolNotFoundError:
        return False
    except Exception:
        return True
    return True


class _QuietStderr:
    """PortAudio prints ALSA chatter on fd 2 while it starts; keep it out of the report."""
    def __enter__(self):
        try:
            self.old = os.dup(2)
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, 2)
            os.close(devnull)
        except OSError:
            self.old = None
        return self

    def __exit__(self, *a):
        if self.old is not None:
            os.dup2(self.old, 2)
            os.close(self.old)


# ------------------------------------------------------------------ the lines
def nova_version():
    if os.path.exists(os.path.join(HERE, ".git")):
        v = _run(["git", "-C", HERE, "describe", "--tags", "--always", "--dirty"])
        b = _run(["git", "-C", HERE, "rev-parse", "--abbrev-ref", "HEAD"])
        if v:
            return f"{v} ({b})" if b else v
    return "unknown (not a git checkout)"


def os_line():
    if LINUX:
        try:
            name = platform.freedesktop_os_release().get("PRETTY_NAME", "Linux")
        except (OSError, AttributeError):
            name = "Linux"
        tags = [t for t, on in (("WSL", WSL), ("Raspberry Pi", IS_PI)) if on]
        return f"{name}, kernel {platform.release()}, {platform.machine()}" + (f" [{', '.join(tags)}]" if tags else "")
    if MAC:
        return f"macOS {platform.mac_ver()[0]}, {platform.machine()}"
    if WINDOWS:
        sac = smart_app_control()
        return (f"Windows {platform.version()}, {platform.machine()}" + (" [MSYS2]" if MSYS else "")
                + (f", Smart App Control {sac}" if sac in ("on", "evaluation") else ""))
    return platform.platform()


def blocked_wheels():
    """util.wheels_too_new_for_cpu(): the packages this report must not import, or it ends as a camera does."""
    return wheels_too_new_for_cpu()


def cpu_line(cpuinfo="/proc/cpuinfo"):
    """The processor's name and thread count; on x86 Linux also when it lacks SSE4.2, which the numpy
    wheels of today are built for (numpy_check says what follows from that)."""
    name, note = "", ""
    if LINUX:
        try:
            text = open(cpuinfo, encoding="utf-8", errors="replace").read()
        except OSError:
            text = ""
        m = re.search(r"^model name\s*:\s*(.+)$", text, re.M) or re.search(r"^(?:Model|Hardware)\s*:\s*(.+)$", text, re.M)
        name = m.group(1).strip() if m else ""
        flags = re.search(r"^flags\s*:\s*(.+)$", text, re.M)
        if flags and not {"sse4_2", "popcnt"} <= set(flags.group(1).split()):
            note = ", no SSE4.2"
    elif MAC:
        name = _run(["sysctl", "-n", "machdep.cpu.brand_string"])
    elif WINDOWS:
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k:
                name = str(winreg.QueryValueEx(k, "ProcessorNameString")[0]).strip()
        except (ImportError, OSError):
            name = ""
    n = os.cpu_count() or 1
    return f"{' '.join(name.split()) or platform.machine()}, {n} thread{'s' if n != 1 else ''}{note}"


def desktop_line():
    if WINDOWS or MAC:
        return "-"
    e = os.environ
    session = e.get("XDG_SESSION_TYPE") or ("wayland" if e.get("WAYLAND_DISPLAY") else "x11" if e.get("DISPLAY") else "none")
    parts = [f"{session} session", e.get("XDG_CURRENT_DESKTOP") or e.get("DESKTOP_SESSION") or "unknown desktop",
             f"DISPLAY={e.get('DISPLAY') or '-'}", f"WAYLAND_DISPLAY={e.get('WAYLAND_DISPLAY') or '-'}",
             f"QT_QPA_PLATFORM={e.get('QT_QPA_PLATFORM') or '-'}"]
    if e.get("NOVA_QT_PLATFORM"):
        parts.append(f"NOVA_QT_PLATFORM={e['NOVA_QT_PLATFORM']}")
    return ", ".join(parts)


def qt_line(blocked=()):
    if "PySide6" in blocked:
        return f"PySide6 {dict((n, v) for n, v, _ in blocked_wheels())['PySide6']} (not loaded: this CPU cannot run it)"
    try:
        import PySide6
        from PySide6.QtCore import qVersion
        return f"PySide6 {PySide6.__version__}, Qt {qVersion()}"
    except Exception as e:
        return f"PySide6 not importable ({e})"


QT_MODULES = ("QtGui", "QtOpenGL", "QtNetwork")       # what Nova imports besides QtCore


def qt_module_errors(modules=QT_MODULES):
    """[(module, why)] for the Qt modules that do not load: each one needs system libraries the PySide6 wheel
    does not bring (QtNetwork wants libgssapi_krb5, QtGui libEGL and libfontconfig, ...), and a minimal
    system lacks some.  QtNetwork is the launcher's control channel: without it `nova start` starts nothing."""
    import importlib
    out = []
    for m in modules:
        try:
            importlib.import_module("PySide6." + m)
        except Exception as e:
            out.append((m, " ".join(str(e).split())))
    return out


def qt_modules_check(errors):
    """Check lines for Qt modules that do not load; none when PySide6 itself is missing (the Qt line says so)."""
    out = []
    for m, why in errors:
        if "No module named 'PySide6'" in why:
            return []
        what = {"QtNetwork": "`nova start` and `nova record` cannot start cameras (their control channel)",
                "QtGui": "no camera can start", "QtOpenGL": "no window can open"}.get(m, "Nova cannot start")
        out.append(("⚠", f"PySide6.{m} does not load ({why[:110]}): {what}; a system library Qt needs is missing, "
                         f"the packages are in docs/install.md"))
    return out


def gl_probe():
    """The platform plugin and the OpenGL driver a Nova window would get, with the format nova.py
    asks for (OpenGL 3.3 core).  Run as a child process (python doctor.py --gl)."""
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY") or WINDOWS or MAC):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    try:
        from PySide6.QtGui import QGuiApplication, QOpenGLContext, QOffscreenSurface, QSurfaceFormat
    except Exception as e:
        return f"n/a (PySide6: {e})"
    app = QGuiApplication.instance() or QGuiApplication([sys.argv[0]])
    plat = app.platformName()
    fmt = QSurfaceFormat()
    fmt.setRenderableType(QSurfaceFormat.OpenGL)
    fmt.setVersion(3, 3)
    fmt.setProfile(QSurfaceFormat.CoreProfile)
    ctx = QOpenGLContext()
    ctx.setFormat(fmt)
    if not ctx.create():
        ctx = QOpenGLContext()                        # whatever the platform offers
        if not ctx.create():
            return f"{plat}: no OpenGL context at all"
    surf = QOffscreenSurface()
    surf.setFormat(ctx.format())
    surf.create()
    if not ctx.makeCurrent(surf):
        return f"{plat}: the context cannot be made current"
    got = f"{ctx.format().majorVersion()}.{ctx.format().minorVersion()}" + (" OpenGL ES" if ctx.isOpenGLES() else "")
    try:
        try:
            from OpenGL.GL import glGetString, GL_VENDOR, GL_RENDERER, GL_VERSION
            vendor, renderer, version = ((glGetString(x) or b"?").decode(errors="replace")
                                         for x in (GL_VENDOR, GL_RENDERER, GL_VERSION))
        except Exception as e:
            # Windows without a GPU driver: Qt falls back to its own opengl32sw.dll (Mesa), while
            # PyOpenGL calls the system opengl32.dll, which has no context current; every GL call of a
            # Nova window then fails. Qt can still name what it got. One line: the report shows the last.
            f = ctx.functions()
            qt = " / ".join(str(f.glGetString(x) or "?") for x in (0x1F00, 0x1F01, 0x1F02))
            why = type(e).__name__ + (f" {e.err}" if getattr(e, "err", None) is not None else "")
            return f"{plat}: {qt} (context {got}{_qt_software_gl()}), PyOpenGL cannot use it ({why})"
        return f"{plat}: {vendor} / {renderer} / {version} (context {got})"
    finally:
        ctx.doneCurrent()


def opengl_too_old(gl):
    """'OpenGL 2.1' / 'OpenGL ES 3.1' when the context in the report's OpenGL line is not one an
    --opengl window can draw in (util.OPENGL_NEEDED), else None (also for a line without a context)."""
    m = re.search(r"\(context (\d+)\.(\d+)( OpenGL ES)?", gl or "")
    return opengl_shortfall(int(m.group(1)), int(m.group(2)), bool(m.group(3))) if m else None


def _qt_software_gl():
    """', Qt's software opengl32sw.dll' when this Windows process loaded it, else ''."""
    if not WINDOWS:
        return ""
    try:
        import ctypes
        k32 = ctypes.WinDLL("kernel32")
        k32.GetModuleHandleW.restype = ctypes.c_void_p
        k32.GetModuleHandleW.argtypes = [ctypes.c_wchar_p]
        return ", Qt's software opengl32sw.dll" if k32.GetModuleHandleW("opengl32sw.dll") else ""
    except (OSError, AttributeError):
        return ""


def windows_service_session():
    """True in Windows session 0, where services and ssh logins run: it has no display and no GPU, so Qt
    falls back to its software opengl32sw.dll there whatever the driver; windows on the desktop are not
    affected. (Seen 2026-11-11: doctor over ssh blamed a missing GPU driver on a PC with a working one.)"""
    if not WINDOWS:
        return False
    try:
        import ctypes
        k32 = ctypes.WinDLL("kernel32")
        sid = ctypes.c_ulong()
        return bool(k32.ProcessIdToSessionId(k32.GetCurrentProcessId(), ctypes.byref(sid))) and sid.value == 0
    except (OSError, AttributeError):
        return False


def gl_line(python=None):
    """gl_probe() in a child process: a crashing driver or a hung display connection must not
    take the report with it."""
    try:
        p = subprocess.run([python or sys.executable, os.path.abspath(__file__), "--gl"], capture_output=True,
                           text=True, timeout=GL_TIMEOUT, env=dict(os.environ, PYTHONPATH=HERE))
    except subprocess.TimeoutExpired:
        return f"n/a (the OpenGL probe did not answer within {GL_TIMEOUT} s)"
    except OSError as e:
        return f"n/a ({e})"
    out = (p.stdout or "").strip().splitlines()
    if p.returncode != 0 or not out:
        err = (p.stderr or "").strip().splitlines()
        return f"n/a (the probe failed: {err[-1] if err else f'exit {p.returncode}'})"
    return out[-1]


def ffmpeg_lines():
    """[(label, text)] for PyAV and the FFmpeg inside it."""
    try:
        import av
        import av._core as core
    except Exception as e:
        return [("PyAV", f"not importable ({e})")]
    meta = getattr(core, "library_meta", None) or {}
    conf = (meta.get("libavcodec") or {}).get("configuration", "") or ""
    ffver = getattr(core, "ffmpeg_version_info", None) or ".".join(str(x) for x in av.library_versions.get("libavcodec", ()))
    pkg = os.path.dirname(av.__file__)
    wheel = (os.path.isdir(os.path.join(os.path.dirname(pkg), "av.libs")) or os.path.isdir(os.path.join(pkg, ".dylibs"))
             or "--prefix=/tmp/vendor" in conf)
    flags = set(re.findall(r"--enable-([\w-]+)", conf))
    on = [f for f in FFMPEG_FEATURES if f in flags]
    off = [f for f in FFMPEG_FEATURES if f not in flags]
    tls = ""
    if conf and not flags & set(TLS_LIBRARIES) and _tls_works():
        # the macOS wheel: TLS (https, rtmps) from the system, which FFmpeg detects without a configure switch
        off = [f for f in off if f not in TLS_LIBRARIES]
        tls = f"; TLS from the system ({'SecureTransport' if MAC else 'Schannel' if WINDOWS else 'not named in the configure line'})"
    lines = [("PyAV", f"{av.__version__} ({'PyPI wheel' if wheel else 'built from source'}), FFmpeg {ffver}, "
                      f"libavcodec {'.'.join(str(x) for x in av.library_versions.get('libavcodec', ()))}"),
             ("FFmpeg", f"built with: {' '.join(on) or '?'}{tls}" + (f"; not in this build: {' '.join(off)}" if off else ""))]
    if not conf:
        lines[-1] = ("FFmpeg", "configure line not available from this PyAV")
    try:
        from av.codec.hwaccel import hwdevices_available
        lines.append(("HW devices", ", ".join(str(x) for x in hwdevices_available()) or "none"))
    except Exception as e:
        lines.append(("HW devices", f"n/a ({e})"))
    try:
        names = sorted(n for n in av.codecs_available if any(n.endswith("_" + s) for s in HW_SUFFIXES))

        def has(n, mode):
            try:
                av.Codec(n, mode); return True
            except Exception:
                return False
        dec = [n for n in names if has(n, "r")]
        enc = [n for n in names if has(n, "w")]
        lines.append(("HW decoders", " ".join(dec) or "none"))
        lines.append(("HW encoders", " ".join(enc) or "none"))
    except Exception as e:
        lines.append(("HW codecs", f"n/a ({e})"))
    return lines


INTEL_PACKAGES = (        # package manager -> Intel's VA driver (the build with encoders) and Quick Sync runtime;
    # each line opened h264_qsv and hevc_qsv in that distribution's image on a UHD 770 (November 2026)
    ("apt-get", "sudo apt install intel-media-va-driver-non-free libmfx-gen1.2"),
    ("pacman", "sudo pacman -S intel-media-driver vpl-gpu-rt"),
    ("zypper", "sudo zypper install intel-media-driver libmfx-gen1_2"),
    ("dnf", "sudo dnf install intel-media-driver intel-vpl-gpu-rt, the driver from RPM Fusion "
            "(Fedora's own libva-intel-media-driver has no H.264/HEVC encoder)"),
)


def intel_packages_hint():
    """What to install for Quick Sync, in this distribution's words where they have been tried."""
    for tool, line in INTEL_PACKAGES:
        if shutil.which(tool):
            return f"{line} (docs/install.md)"
    return "install Intel's media driver (iHD, the build with encoders) and its Quick Sync runtime (docs/install.md)"


def intel_runtime_installed():
    """True when Intel's Quick Sync runtime (libmfx-gen) and its VA driver (iHD) are both on this Linux
    system: a session that does not start then is not a missing package."""
    import ctypes.util
    import glob
    try:
        runtime = ctypes.util.find_library("mfx-gen")
    except Exception:                                # no ldconfig, no compiler: not known
        return False
    dirs = [d for d in os.environ.get("LIBVA_DRIVERS_PATH", "").split(":") if d]
    dirs += glob.glob("/usr/lib/*/dri") + ["/usr/lib64/dri", "/usr/lib/dri", "/usr/lib64/dri-nonfree", "/usr/lib/dri-nonfree"]
    return bool(runtime) and any(os.path.exists(os.path.join(d, "iHD_drv_video.so")) for d in dirs)


OLDER_INTEL = ("Intel's runtime and driver are installed: the runtime is for Intel graphics from the 11th generation "
               "(2020) on, and an older GPU decodes and records with --accel vaapi and a custom FFmpeg "
               "(docs/custom-ffmpeg.md)")


def node_access(gpus, can=os.access):
    """[(vendor, ids, node, group)] of the Intel/AMD GPUs whose render node this user cannot open.  A desktop
    login is given the access (an ACL of the seat); over ssh, in a service or in a container it takes the
    node's group, and without it VAAPI says only `No VA display found` and Quick Sync `Unknown error`."""
    out = []
    for vendor, ids, _driver, node in gpus:
        path = f"/dev/dri/{node}"
        if vendor == "NVIDIA" or not node.startswith("renderD") or can(path, os.R_OK | os.W_OK):
            continue
        try:
            import grp
            group = grp.getgrgid(os.stat(path).st_gid).gr_name
        except (ImportError, KeyError, OSError):
            group = "render"
        out.append((vendor, ids, node, group))
    return out


def node_access_check(blocked, accels, user=None):
    """Check lines for render nodes that are closed to the user: ⚠ when --accel asks for that GPU."""
    if user is None:
        try:
            import getpass
            user = getpass.getuser()
        except Exception:
            user = "you"
    mark = "⚠" if accels & {"vaapi", "qsv"} else "ℹ"
    return [(mark, f"/dev/dri/{node} ({vendor} {ids}) is closed to {user}: --accel vaapi and qsv cannot use that GPU "
                   f"and decode in software. A desktop login is given the access; over ssh or in a service: "
                   f"sudo usermod -aG {group} {user}, then log in again")
            for vendor, ids, node, group in blocked]


def nouveau_check(gpus, firmware="/lib/firmware/nouveau"):
    """An NVIDIA card on the nouveau driver (an old card NVIDIA's driver no longer serves, or a system
    without it): what can decode there and what cannot, since `--accel cuda` is what one reaches for."""
    if not any(g[0] == "NVIDIA" and g[2] == "nouveau" for g in gpus):
        return []
    try:
        has_fw = bool(os.listdir(firmware))
    except OSError:
        has_fw = False
    return [("ℹ", "the NVIDIA card runs on the nouveau driver: --accel cuda needs NVIDIA's own driver. nouveau "
                  "decodes H.264 through --accel vaapi or vdpau of a custom FFmpeg build, with the card's "
                  "firmware in " + firmware + (" (there is none)" if not has_fw else "")
                  + "; docs/install.md, An old NVIDIA card")]


_NVIDIA_MODULE = re.compile(r"nvidia(-current|-legacy-\w+|-tesla(-\w+)?)?\.ko")      # Debian's names beside nvidia.ko


def nvidia_module(release=None, root="/lib/modules"):
    """Has NVIDIA's driver a module for the running kernel?  True or False from the kernel's own index of
    its modules (modules.dep), None where there is none to read."""
    try:
        with open(os.path.join(root, release or platform.release(), "modules.dep"), encoding="utf-8", errors="replace") as f:
            return any(_NVIDIA_MODULE.match(os.path.basename(line.split(":", 1)[0])) for line in f)
    except OSError:
        return None


def secure_boot(pattern="/sys/firmware/efi/efivars/SecureBoot-*"):
    """True or False: the firmware's Secure Boot is on.  None where it does not say (no UEFI, a container)."""
    for path in glob.glob(pattern):
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError:
            return None
        return bool(data) and data[-1] == 1         # four bytes of attributes, then the value
    return None


def cuda_error():
    """None when FFmpeg makes a CUDA device on this machine, else why not ("" when this build has no cuda).
    Trying is what loads NVIDIA's module where nothing has needed the card yet."""
    try:
        import av
        from av.codec.hwaccel import HWAccel, hwdevices_available
        if "cuda" not in [str(d) for d in hwdevices_available()]:
            return ""
        import logsync
        with logsync.av_quiet():
            av.CodecContext.create("h264", "r", hwaccel=HWAccel(device_type="cuda", allow_software_fallback=False))
        return None
    except Exception as e:
        return f"{type(e).__name__}: {e}"


def nvidia_driver_check(accels, missing, asked, module, secure, release):
    """A check line for NVIDIA cards that sit on the bus with no kernel driver (`missing`:
    util.nvidia_driver_missing()), with what the machine shows of the reason: no module for the running
    kernel (`module`: nvidia_module()), or one that is on the disk and not loaded, which is what Secure Boot
    (`secure`) does to a module whose key the firmware does not hold.  nvidia-smi only says that it could
    not talk to the driver, and FFmpeg "Generic error in an external library".  `asked`: nvidia-smi ran
    and failed, or FFmpeg did (cuda_error).  Where nothing asked for the driver, a module that is not
    loaded is no finding: the first program that needs the card loads it."""
    if not missing:
        return []
    if module is False:
        why = f"NVIDIA's driver has no module for this kernel ({release}): it is not installed, or was not built for it"
    elif not asked:
        return []
    elif module:
        why = (f"NVIDIA's module for this kernel ({release}) is on the disk and is not loaded"
               + ("; Secure Boot is on, and the kernel then loads only modules signed with a key the firmware holds "
                  "(its log names a module it refused)" if secure else " (the kernel's log says why)"))
    else:
        why = "NVIDIA's driver is not installed, or its module is not loaded"
    named = sorted(accels & set(NVIDIA_ACCELS))
    if named:
        return [("⚠", f"--accel {named[0]} is in cameras.ini but the NVIDIA card has no kernel driver: {why}. Until the "
                      f"driver is there cameras decode in software and record without NVENC")]
    return [("ℹ", f"the NVIDIA card has no kernel driver: {why}. --accel cuda and the NVENC encoders need it")]


def nvidia_index_check(indexes, count, accels):
    """A check line when --gpu / NOVA_GPU_DEVICES name an NVIDIA card this machine does not have (a
    cameras.ini carried over from a machine with more cards): those cameras are moved to GPU 0."""
    beyond = sorted(i for i in indexes if i is not None and i >= count)
    if not count or not beyond or not accels & {"cuda", "nvdec"}:
        return []
    return [("⚠", f"--gpu / NOVA_GPU_DEVICES name GPU {', '.join(map(str, beyond))}, but this machine has {count} NVIDIA "
                  f"card{'s' if count != 1 else ''} (0{'-' + str(count - 1) if count > 1 else ''}): those cameras use "
                  f"GPU 0 and say so in their log")]


def adapter_index_check(indexes, adapters, accels):
    """The same for Windows' decoders, whose --gpu N is one of the GPUs Windows lists (util.dxgi_adapters):
    with one GPU, index 1 is Windows' software adapter, which decodes nothing."""
    beyond = sorted(i for i in indexes if i is not None and i >= len(adapters))
    named = sorted(accels & {"d3d11va", "d3d12va"})
    if not adapters or not beyond or not named:
        return []
    n = len(adapters)
    return [("⚠", f"--gpu / NOVA_GPU_DEVICES name GPU {', '.join(map(str, beyond))}, but Windows lists {n} "
                  f"GPU{'s' if n != 1 else ''} (0{'-' + str(n - 1) if n > 1 else ''}) for --accel {named[0]}: those "
                  f"cameras use GPU 0")]


def d3d11va_on_nvidia_check(indexes, adapters, accels):
    """A line where --accel d3d11va decodes on an NVIDIA card.  Its Direct3D 11 driver waits for each
    picture's copy to system memory with a busy CPU: 18 ms of CPU a picture on an RTX 4090 (driver 621.24,
    November 2026) where cuda took 3 and dxva2 0.4 for the same pictures; six live windows cost 143 % of a
    core with d3d11va, 34 % with cuda, 42 % with dxva2."""
    if "d3d11va" not in accels or not adapters:
        return []
    used = {i if i is not None and i < len(adapters) else 0 for i in indexes} or {0}
    if not any(adapters[i][1] == NVIDIA_VENDOR for i in used):
        return []
    return [("ℹ", "--accel d3d11va decodes on the NVIDIA card here, whose driver keeps the CPU busy while it waits "
                  "for each picture: --accel cuda (or dxva2) decodes on the same card for a third of the CPU or "
                  "less (docs/install.md)")]


def quick_sync_error():
    """None when h264_qsv opens on this machine, else why not ("" when the FFmpeg build has no h264_qsv).
    Opening it starts a Quick Sync session, which needs the Intel runtime and driver, not just FFmpeg."""
    try:
        import av
        if "h264_qsv" not in av.codecs_available:
            return ""
        import logsync
        from avwriter import EncoderManager
        os.environ.setdefault("LIBVA_MESSAGING_LEVEL", "0")       # libva prints to stderr by itself
        with logsync.av_quiet():
            return EncoderManager._try_open("h264_qsv", {})
    except Exception as e:
        return f"{type(e).__name__}: {e}"


def quick_sync_check(accels, gpus, error, installed=False):
    """The check line for Quick Sync, or None when it is of no interest here: asked for with --accel qsv,
    or an Intel GPU is in the machine (Linux, where the runtime is two packages away).  installed: the
    two packages are there already (intel_runtime_installed), so naming them again would send the user in
    a circle: a Celeron J4125 (UHD Graphics 600) had both and no session."""
    wanted = "qsv" in accels
    intel = [g for g in gpus if g[0] == "Intel"]
    if not wanted and not intel:
        return None
    if error == "":
        return ("⚠", "--accel qsv is in cameras.ini but this FFmpeg build has no h264_qsv") if wanted else None
    if error is None:
        return ("✓", "Quick Sync starts on this machine: --accel qsv decodes and records on the Intel GPU")
    fix = ((OLDER_INTEL if installed else intel_packages_hint()) if LINUX else "update the Intel graphics driver")
    short = " ".join(str(error).split("last error log:")[-1].split())[:90]      # FFmpeg's own words, when it has any
    if wanted:
        return ("⚠", f"--accel qsv is in cameras.ini but Quick Sync does not start ({short}): software decoding; {fix}")
    if installed and LINUX:
        return ("ℹ", f"Quick Sync does not start on the Intel GPU ({short}); {fix}")
    return ("ℹ", f"the Intel GPU could decode and record with --accel qsv, but Quick Sync does not start ({short}): {fix}")


def vaapi_error(node):
    """None when a VAAPI device opens on this DRM render node, else why not ("" when the FFmpeg build has
    no VAAPI at all)."""
    try:
        import av
        from av.codec.hwaccel import HWAccel, hwdevices_available
        if "vaapi" not in [str(d) for d in hwdevices_available()]:
            return ""
        import logsync
        os.environ.setdefault("LIBVA_MESSAGING_LEVEL", "0")
        with logsync.av_quiet():
            av.CodecContext.create("h264", "r", hwaccel=HWAccel(device_type="vaapi", device=node,
                                                               allow_software_fallback=False))
        return None
    except Exception as e:
        return f"{type(e).__name__}: {e}"


def config_gpus(defaults, env, cameras):
    """The GPU indexes the cameras are given: NOVA_GPU_DEVICES and every --gpu in an opts line.  None is
    among them when cameras get no index at all (no NOVA_GPU_DEVICES, no --gpu in [defaults]): VAAPI then
    looks for its node (util.vaapi_node) and cuda takes GPU 0."""
    found = set()
    for text in [env.get("NOVA_GPU_DEVICES", "")] + [m for t in [defaults.get("opts", "")] + [c.opts for c in cameras if c.enabled]
                                                     for m in re.findall(r"--gpu[= ]+([\d,]+)", t)]:
        found |= {int(x) for x in re.findall(r"\d+", text)}
    if not env.get("NOVA_GPU_DEVICES") and not re.search(r"--gpu[= ]+[\d,]+", defaults.get("opts", "")):
        found.add(None)
    return found


def vaapi_check(indexes, gpus, probe, auto=None):
    """Check lines for --accel vaapi: --gpu N means /dev/dri/renderD(128+N), no --gpu (None among the
    indexes) the first node that is not an NVIDIA card (`auto`), and on a machine with several GPUs not
    every node has VAAPI. A camera on a node without it decodes in software and says so only in its own log."""
    name = {g[3]: f"{g[0]} {g[1]}" for g in gpus}
    auto = auto or os.path.basename(vaapi_node(None))
    how = lambda i: "found without --gpu" if i is None else f"--gpu {i}"
    tried = {}
    for i in sorted(indexes, key=lambda i: (i is not None, i or 0)):
        n = auto if i is None else f"renderD{128 + i}"
        tried[i] = (n, probe(f"/dev/dri/{n}"))
    if any(err == "" for _, err in tried.values()):
        return []                                         # a build without VAAPI: the --accel check says so
    good = [(i, n) for i, (n, err) in tried.items() if err is None]
    out = []
    if good:
        out.append(("✓", "VAAPI opens on " + ", ".join(f"{n} ({name.get(n, 'GPU')}, {how(i)})" for i, n in good)
                    + ": --accel vaapi decodes and records there"))
    bad = [(i, n, err) for i, (n, err) in tried.items() if err is not None]
    if bad:
        elsewhere = [f"{g[3]} (--gpu {int(g[3][7:]) - 128})" for g in gpus
                     if g[3].startswith("renderD") and g[3] not in {n for n, _ in tried.values()}
                     and probe(f"/dev/dri/{g[3]}") is None]
        works = [f"{n} ({how(i)})" for i, n in good] + elsewhere
        for i, n, err in bad:
            short = " ".join(str(err).split("last error log:")[-1].split())[:70]
            which = f"GPU {i} is" if i is not None else "without --gpu the node is"
            out.append(("⚠", f"--accel vaapi: {which} /dev/dri/{n} ({name.get(n, 'no GPU there')}), where VAAPI does not "
                             f"start ({short}): cameras given that GPU decode in software"
                             + (f"; VAAPI answers on {', '.join(works)}" if works else "")))
    return out


NVIDIA_SMI_FAILED = re.compile(r"(?<!no )nvidia-smi(: | present but gave no answer)")     # nvidia_smi_failure's lines


def nvidia_smi_failure(said):
    """The GPU line for an nvidia-smi that did not list the cards: its own first sentence ("NVIDIA-SMI has
    failed because it couldn't communicate with the NVIDIA driver"), which names the trouble."""
    first = re.split(r"(?<=[a-z])\.\s", " ".join((said or "").split()), maxsplit=1)[0].rstrip(".")
    return f"nvidia-smi: {first[:160]}" if first else "nvidia-smi present but gave no answer"


# A Windows PC whose NVIDIA card was taken out while its driver stayed installed (November 2026): nvidia-smi
# is still in System32, and its sentence was "…you do not have sufficient permissions" for a user and
# "…couldn't communicate with the NVIDIA driver" for an administrator.  Neither is what is the matter.
NO_NVIDIA_CARD = ("no NVIDIA card in Windows' list (nvidia-smi is installed and reaches none: the driver of a card "
                  "that was taken out, or that Windows has disabled)")


def gpu_lines():
    lines = []
    answered = False                                      # nvidia-smi listed the NVIDIA cards
    adapters = dxgi_adapters()
    if shutil.which("nvidia-smi"):
        query = ["nvidia-smi", "--query-gpu=index,name,driver_version,memory.total,memory.used", "--format=csv,noheader"]
        out = _run(query)
        if out:
            answered = True
            gpus = [[c.strip() for c in row.split(",")] for row in out.splitlines()]
            drv = gpus[0][2] if gpus and len(gpus[0]) > 2 else "?"
            lines.append(("GPU", f"NVIDIA driver {drv}: " + "; ".join(f"{g[0]} {g[1]}, {g[3]} ({g[4]} used)" for g in gpus if len(g) >= 5)))
        elif adapters and not any(vendor == NVIDIA_VENDOR for _, vendor in adapters):
            lines.append(("GPU", NO_NVIDIA_CARD))         # Windows answered, and its list has none
        else:
            lines.append(("GPU", nvidia_smi_failure(_said(query))))
    if LINUX:
        for vendor, ids, driver, node in drm_gpus():
            if vendor != "NVIDIA" or not answered:        # else the NVIDIA cards are listed above, with their memory
                lines.append(("GPU", f"{vendor} {ids} ({driver}), {node}"))
        for vendor, ids, driver in pci_gpus():
            if driver == "no driver":                     # on the bus, and nothing in the kernel has taken it
                lines.append(("GPU", f"{vendor} {ids} (no kernel driver)"))
        nodes = sorted(os.path.basename(p) for p in glob.glob("/dev/dri/renderD*"))
        lines.append(("DRM nodes", " ".join(nodes) if nodes else "none (/dev/dri: no render node, VAAPI impossible)"))
    if adapters and (len(adapters) > 1 or not answered):  # one NVIDIA card alone is in the line above
        lines.append(("GPU", "Windows lists " + "; ".join(f"{i} {name}" for i, (name, _) in enumerate(adapters))
                      + " (--gpu N for d3d11va and d3d12va; 0 has the main display)"))
    if not lines:
        lines.append(("GPU", "no nvidia-smi; the platform decoder (VideoToolbox, D3D11VA, QSV) uses the system GPU"))
    return lines


def audio_line():
    try:
        import pyaudio
    except ImportError:
        return "PyAudio not installed: no audio playback"
    try:
        with _QuietStderr():
            pa = pyaudio.PyAudio()
    except Exception as e:
        return f"PyAudio {pyaudio.__version__}: PortAudio failed to start ({e})"
    try:
        n = pa.get_device_count()
        try:
            d = pa.get_default_output_device_info()
            dflt = f'default output "{d["name"]}" ({d["maxOutputChannels"]} ch, {int(d["defaultSampleRate"])} Hz)'
        except Exception:
            dflt = "no default output device"
        return f"PyAudio {pyaudio.__version__}, {pyaudio.get_portaudio_version_text()}, {n} devices, {dflt}"
    finally:
        pa.terminate()


def config_lines(config):
    """[(label, text)], plus the parsed (defaults, env, cams) or None, with every value masked."""
    import cams
    path = config or cams.INI
    base = os.path.basename(path)
    if not os.path.exists(path):
        return [("Config", f"{base}: not found (single-camera use, or another file with -c)")], None
    mode = "-" if WINDOWS else oct(os.stat(path).st_mode & 0o777)[2:]
    try:
        defaults, env, cs = cams.load(path, quiet=True)
    except SystemExit as e:
        return [("Config", f"{base}: {mask_url(str(e))}")], None
    by = Counter(("device" if c.url.isdigit() else c.url.split("://", 1)[0].lower() if "://" in c.url else "other") for c in cs)
    lines = [("Config", f"{base}: {len(cs)} cameras ({sum(c.enabled for c in cs)} enabled), mode {mode}: "
                        + ", ".join(f"{k}×{v}" for k, v in sorted(by.items())))]
    if defaults.get("opts"):
        lines.append(("", f"[defaults] opts = {mask_url(defaults['opts'])}"))
    if defaults.get("python"):
        lines.append(("", f"[defaults] python = {defaults['python']}"))
    if env:
        shown = [f"{k}={v if k.startswith(ENV_SHOWN) or k in ENV_SHOWN else '…'}" for k, v in env.items()]
        lines.append(("", "[env] " + "  ".join(shown)))
    opts = [c for c in cs if c.opts]
    for c in opts[:20]:
        lines.append(("", f"[{c.id}] {mask_url(c.opts)}" + ("" if c.enabled else " (disabled)")))
    if len(opts) > 20:
        lines.append(("", f"… and {len(opts) - 20} more cameras with options"))
    try:
        pids = cams.read_pids()
        running = sum(1 for st in pids.values() if cams.alive(int(st.get("pid", 0))))
        lines.append(("Launched", f"{running} camera(s) running now, {len(pids)} in the pid file"))
    except SystemExit as e:
        lines.append(("Launched", str(e)))
    return lines, (defaults, env, cs)


def settings_lines():
    lines = []
    try:
        import cams
        qs = cams.window_settings()
        if qs is not None:
            n = len(qs.hashes())
            lines.append(("Settings", f"{qs.dir}: {n} window file(s)" if n else f"{qs.dir}: none written yet"))
        lines.append(("Layouts", f"{len(cams.layout_names())} in {os.path.relpath(cams.LAYOUTS, HERE)}/"))
    except Exception as e:
        lines.append(("Settings", f"n/a ({e})"))
    return lines


def _tree_size(path):
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.stat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def storage_line():
    videos = os.path.join(HERE, "videos")
    target = videos if os.path.isdir(videos) else HERE
    try:
        u = shutil.disk_usage(target)
    except OSError as e:
        return f"n/a ({e})", None
    used = f"videos/ {_gb(_tree_size(videos))}, " if os.path.isdir(videos) else ""
    return f"{used}{_gb(u.free)} free of {_gb(u.total)} on the volume of {os.path.relpath(target, HERE) or '.'}", u.free


def log_lines(limit=5):
    logdir = os.path.join(HERE, "logs")
    files = sorted(glob.glob(os.path.join(logdir, "*.log")), key=os.path.getmtime, reverse=True)
    if not files:
        return [("Logs", "logs/: none")]
    found = []
    for f in files[:3]:
        try:
            with open(f, encoding="utf-8", errors="replace") as fh:
                tail = fh.readlines()[-2000:]
        except OSError:
            continue
        for line in tail:
            if re.search(r" - (WARN|ERROR|CRIT)", line):
                found.append((os.path.basename(f), line.rstrip()))
    lines = [("Logs", f"logs/: {len(files)} files, newest {os.path.basename(files[0])}; last warnings:")]
    for name, line in found[-limit:]:
        lines.append(("", f"{name}: {line[:160]}"))
    if not found:
        lines.append(("", "no WARN/ERROR lines in the three newest logs"))
    return lines


# ------------------------------------------------------------------ the checks
def av_minimum():
    """The oldest PyAV requirements.txt accepts (`av>=X`), or None."""
    try:
        m = re.search(r"^av\s*>=\s*([\w.]+)", open(os.path.join(HERE, "requirements.txt"), encoding="utf-8").read(), re.M)
    except OSError:
        return None
    return m.group(1) if m else None


def _release(v):
    """'19.0.2' -> (19, 0, 2); pre-release and local suffixes are ignored."""
    return tuple(int(x) for x in re.findall(r"\d+", v.split("+")[0])[:3])


def _can_import(python, name):
    """Can the camera interpreter import `name`?"""
    try:
        return subprocess.run([python or sys.executable, "-c", f"import {name}"], capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


ILLEGAL_INSTRUCTION = (-4, 0xC000001D)      # ended by SIGILL; Windows' exit code for the same


def numpy_check(python=None, run=subprocess.run):
    """[] when the camera interpreter imports numpy, else one line.  A numpy built for a newer CPU than
    this one (2.4 and newer need SSE4.2) ends the process before Python can say a word: every camera
    is gone right after its start, with nothing in its log."""
    py = python or sys.executable
    try:
        r = run([py, "-c", "import numpy"], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return []
    if r.returncode == 0:
        return []
    if r.returncode in ILLEGAL_INSTRUCTION:
        return [("⚠", "numpy ends with `Illegal instruction` on this CPU, and every camera with it: numpy 2.4 and "
                      "newer are built for SSE4.2 (Intel Core i and newer, Atoms from 2013, AMD FX and newer); "
                      f"{py} -m pip install \"numpy<2.4\" (docs/install.md, A CPU without SSE4.2)")]
    last = [l.strip() for l in (r.stderr or "").splitlines() if l.strip()][-1:] or [f"exit code {r.returncode}"]
    return [("⚠", f"numpy does not import in {py}, and no camera starts without it: {last[0]}")]


def policy_check(refused, state=None, msys=MSYS):
    """One line for the modules Windows' application control refused, instead of one each with advice that
    does not fit (a missing system library, building PyAV again); and a word in time on MSYS2 while
    Smart App Control is still in evaluation mode."""
    if refused:
        return [("⚠", f"{', '.join(refused)}: {POLICY_HELP}; no camera starts until then")]
    if msys and (state or smart_app_control()) == "evaluation":
        return [("ℹ", "Smart App Control is in evaluation mode: Windows may switch it on by itself, and from then on "
                      "it refuses the modules and programs of MSYS2, which are not signed (seen nine days after a "
                      "fresh install of Windows 11); Option A of docs/install.md runs with it on")]
    return []


def checks(gl, ffmpeg, gpu, cfg, free, config_path, python=None):
    """[(mark, text)]: ✓ fine, ⚠ worth fixing, ℹ good to know."""
    wheels = blocked_wheels()
    blocked = {n for n, _, _ in wheels}
    out = [("⚠", cpu_message(wheels) + ": no camera starts until then")] if wheels else []
    refused = []                                 # what Windows' application control did not let load
    if "numpy" not in blocked:
        said = numpy_check(python)
        if said and policy_block(said[0][1]):
            refused.append("numpy")
        else:
            out.extend(said)
    no_numpy = bool(out or refused)
    # PyAV against the oldest release requirements.txt accepts (newer ones are welcome)
    try:
        import av
        need = av_minimum()
        if need and _release(av.__version__) < _release(need):
            out.append(("⚠", f"PyAV {av.__version__} is older than {need}, the oldest Nova supports: RTMP streams cannot hand "
                             f"rtmp_flush_interval to the protocol (pip install -r requirements.txt)"))
        elif need:
            out.append(("✓", f"PyAV {av.__version__} ({need} or newer is needed)"))
    except ImportError as e:
        if policy_block(e):
            refused.append("av (PyAV)")
        else:
            out.append(("⚠", av_import_help(e) + ": no camera starts until then"))
    except Exception:
        pass
    # NVIDIA driver for the wheel's NVENC
    m = re.search(r"NVIDIA driver (\d+)", gpu)
    if m:
        d = int(m.group(1))
        if "PyPI wheel" in ffmpeg and d < NVIDIA_MIN_DRIVER:
            out.append(("⚠", f"NVIDIA driver {d} is older than {NVIDIA_MIN_DRIVER}, the first the wheel's NVENC works with: "
                             f"encoding falls back to libx264"
                             + ("; the wheel's decoder does not load with a driver this old either (--accel cuda "
                                "decodes in software): docs/install.md, An old NVIDIA card" if d < NVIDIA_LEGACY else "")))
        elif "PyPI wheel" in ffmpeg:
            out.append(("✓", f"NVIDIA driver {d} is recent enough for NVENC"))
        elif d < NVIDIA_LEGACY:
            out.append(("ℹ", f"NVIDIA driver {d} is a legacy one, from before NVDEC and NVENC as FFmpeg uses them: "
                             f"it decodes through --accel vdpau (docs/install.md, An old NVIDIA card)"))
    if "PySide6" not in blocked:
        qt = qt_module_errors(("QtCore",) + QT_MODULES)
        if any(policy_block(why) for _, why in qt):
            refused.append("PySide6")            # the other modules fail for want of the refused one
        else:
            out.extend(qt_modules_check([e for e in qt if e[0] != "QtCore"]))
    out.extend(policy_check(refused))
    # OpenGL
    if windows_service_session() and ("PyOpenGL cannot use it" in gl or re.search(r"llvmpipe|softpipe", gl, re.I)):
        out.append(("ℹ", "this runs in Windows session 0 (ssh or a service), which has no GPU: the OpenGL above is not "
                         "what windows on the desktop get; run nova doctor from the desktop to check --opengl"))
    elif "PyOpenGL cannot use it" in gl:
        out.append(("⚠", "--opengl cannot work here: Nova draws through PyOpenGL, which cannot reach this OpenGL "
                         "(on Windows: no GPU driver, Qt fell back to its software opengl32sw.dll), and an --opengl "
                         "window closes at start; leave --opengl out of opts, or install the GPU driver"))
    elif opengl_too_old(gl):
        # a Raspberry Pi 3 (OpenGL 2.1), Intel graphics of 2010 and before, OpenGL ES alone: said before the
        # software renderer below, which a remote desktop of that kind is as well
        out.append(("⚠", f"{opengl_needs(opengl_too_old(gl))}: a camera started with --opengl is drawn without it "
                         f"(the CPU converts the pictures, and the log says so); leave --opengl out of opts"))
    elif re.search(r"llvmpipe|softpipe|swrast|Software Rasterizer", gl, re.I):
        if WSL and os.path.exists("/dev/dxg"):
            # Mesa has a Direct3D 12 driver for WSL's GPU and does not always choose it by itself
            out.append(("⚠", "OpenGL is rendered in software: under WSL, Mesa draws on the GPU when told to; "
                             "put GALLIUM_DRIVER = d3d12 into [env] of cameras.ini (or export it) and run nova doctor again"))
        else:
            out.append(("⚠", "OpenGL is rendered in software (no GPU driver in use): --opengl will cost CPU; check the driver"))
    elif gl.startswith("skipped"):
        pass                                            # not probed: nothing to say about it
    elif "PySide6" in refused:
        pass                                            # no Qt, so no probe: the line above says why
    elif gl.startswith("n/a") or "no OpenGL" in gl:
        # both renderers draw into a QOpenGLWindow (QPainter on OpenGL without --opengl)
        out.append(("ℹ", "no OpenGL context here: Nova windows need one with or without --opengl; "
                         "`nova record` (no window) still works"))
    else:
        out.append(("✓", "OpenGL comes from a GPU driver"))
    # a board whose FFmpeg lists V4L2 codecs and whose kernel has no device for them (a Raspberry Pi 5)
    if IS_PI and "_v4l2m2m" in ffmpeg:
        missing = v4l2_obstacle(v4l2_decoders(), board_model())
        if missing:
            try:
                from videoworker import listed_codecs
                drm = listed_codecs("drm")
            except Exception:
                drm = []
            how = (f"--accel drm decodes {' and '.join(drm)} on the board's decoder with this FFmpeg build, anything "
                   f"else is decoded on the CPU") if drm else "cameras are decoded on the CPU"
            out.append(("ℹ", f"{missing}: the ..._v4l2m2m codecs listed above have no device here; {how}, and "
                             f"recorded with libx264"))
    # desktop
    if LINUX and (os.environ.get("XDG_SESSION_TYPE") == "wayland" or os.environ.get("WAYLAND_DISPLAY")):
        out.append(("ℹ", "Wayland session: windows run through XWayland, whatever QT_QPA_PLATFORM the desktop exports "
                         "(QT_QPA_PLATFORM = wayland in [env] for native windows); placement differs per compositor "
                         "(docs/user-guide.md, Layouts)"))
        import cams
        if not cams.desktop_installed():
            out.append(("ℹ", "the task bar of a Wayland desktop takes a window's icon from a desktop entry, and "
                             "Nova has none here: `nova desktop install` writes one, with the icon, into "
                             "~/.local/share"))
    gpus = drm_gpus() if LINUX else []
    blocked = node_access(gpus) if LINUX else []
    closed = {b[2] for b in blocked}
    # an NVIDIA card no kernel driver has, and what is to be said of it (nothing where the module is there
    # and nvidia-smi was not there to ask for it)
    missing = nvidia_driver_missing() if LINUX else None
    nv = None
    if missing:
        module = nvidia_module()
        asked = bool(NVIDIA_SMI_FAILED.search(gpu))
        if module and not asked:                 # no nvidia-smi on this machine: FFmpeg asks, as a camera would
            asked = bool(cuda_error())
            missing = nvidia_driver_missing()
        nv = (missing, asked, module, secure_boot(), platform.release())
    no_nvidia_driver = bool(nv and nvidia_driver_check(set(), *nv))
    accels = set()
    # cameras.ini
    if cfg is not None:
        if not WINDOWS and config_path and os.path.exists(config_path) and os.stat(config_path).st_mode & 0o077:
            out.append(("⚠", f"{os.path.basename(config_path)} holds passwords but other users can read it: chmod 600"))
        else:
            out.append(("✓", f"{os.path.basename(config_path)} is readable by you only" if not WINDOWS else
                        f"{os.path.basename(config_path)} found"))
        defaults, env, cs = cfg
        for text in [defaults.get("opts", "")] + [c.opts for c in cs if c.enabled]:
            for m in re.finditer(r"--accel[= ]+(\S+)", text):
                accels.add(m.group(1).lower())
        if accels and not no_numpy:              # videoworker imports numpy, and would end this report with it
            try:
                from videoworker import accel_in_build, listed_codecs, HWACCEL_WHERE_LISTED
                for a in sorted(accels):
                    obstacle = accel_obstacle(a)
                    listed = listed_codecs(a) if a in HWACCEL_WHERE_LISTED else None
                    if not accel_in_build(a):
                        out.append(("⚠", f"--accel {a} is in cameras.ini but this FFmpeg build has no {a} decoder: "
                                         f"software decoding (docs/install.md)"))
                    elif listed is not None and not listed:
                        out.append(("⚠", f"--accel {a} is in cameras.ini but no decoder of this FFmpeg build works "
                                         f"through a {a.upper()} device: software decoding (docs/custom-ffmpeg.md "
                                         f"builds the one for a Raspberry Pi's HEVC decoder)"))
                    elif listed:
                        out.append(("✓", f"--accel {a} decodes {' and '.join(listed)} in this FFmpeg build; "
                                         f"a camera that sends another codec is decoded in software"))
                    elif obstacle:
                        out.append(("⚠", f"--accel {a} is in cameras.ini but {obstacle}: software decoding"))
                    elif a in NVIDIA_ACCELS and no_nvidia_driver:
                        pass                                # nvidia_driver_check, below, has more to say
                    else:
                        out.append(("✓", f"--accel {a} has a decoder in this FFmpeg build"))
            except Exception as e:
                out.append(("ℹ", f"--accel {' '.join(sorted(accels))}: could not check ({e})"))
        indexes = config_gpus(defaults, env, cs)
        out.extend(nvidia_index_check(indexes, len(re.findall(r"\d+ [^,;]+, \d+ MiB", gpu)), accels))
        if accels & set(ADAPTER_ACCELS):
            adapters = dxgi_adapters()
            out.extend(adapter_index_check(indexes, adapters, accels))
            out.extend(d3d11va_on_nvidia_check(indexes, adapters, accels))
        if LINUX and "vaapi" in accels:
            out.extend(vaapi_check(indexes, gpus, lambda node: "the node is closed to this user"
                                   if os.path.basename(node) in closed else vaapi_error(node)))
        if (("qsv" in accels and not accel_obstacle("qsv")) or any(g[0] == "Intel" for g in gpus)) \
                and not any(b[0] == "Intel" for b in blocked):      # no Intel GPU: said above, and no driver to advise
            error = quick_sync_error()
            line = quick_sync_check(accels, gpus, error, bool(error) and LINUX and intel_runtime_installed())
            if line:
                out.append(line)
        xm = [c for c in cs if c.enabled and c.url.lower().startswith("xmeye://")]
        if xm:
            if _can_import(python, "dvrip"):
                out.append(("✓", f"python-dvr is installed for the {len(xm)} xmeye:// camera(s)"))
            else:
                out.append(("⚠", f"{len(xm)} xmeye:// camera(s) but python-dvr is not installed: "
                                 f"{python or sys.executable} -m pip install python-dvr"))
    out.extend(nouveau_check(gpus))
    if no_nvidia_driver:
        out.extend(nvidia_driver_check(accels, *nv))
    out.extend(node_access_check(blocked, accels))
    # disk
    if free is not None:
        if free < LOW_DISK_GB * 1e9:
            out.append(("⚠", f"only {_gb(free)} free for recordings (below {LOW_DISK_GB} GB)"))
        else:
            out.append(("✓", f"{_gb(free)} free for recordings"))
    return out


# ------------------------------------------------------------------ the report
def report(config=None, gl=True, python=None):
    rows = []
    rows.append(("Nova", f"{nova_version()}, {HERE}"))
    rows.append(("Python", f"{platform.python_version()} ({sys.executable})"))
    rows.append(("OS", os_line()))
    rows.append(("CPU", cpu_line()))
    rows.append(("Desktop", desktop_line()))
    blocked = {n for n, _, _ in blocked_wheels()}
    rows.append(("Qt", qt_line(blocked)))
    gl_text = "skipped (PySide6 cannot be loaded)" if "PySide6" in blocked else gl_line(python) if gl else "skipped"
    rows.append(("OpenGL", gl_text))
    ff = ffmpeg_lines()
    rows.extend(ff)
    gpu = gpu_lines()
    rows.extend(gpu)
    rows.append(("Audio", audio_line()))
    cfg_rows, cfg = config_lines(config)
    rows.extend(cfg_rows)
    if "PySide6" not in blocked:
        rows.extend(settings_lines())
    storage, free = storage_line()
    rows.append(("Storage", storage))
    rows.extend(log_lines())
    import cams
    config_path = config or cams.INI
    verdicts = checks(gl_text, " ".join(t for _, t in ff), " ".join(t for _, t in gpu), cfg, free, config_path, python)

    width = 11
    lines = [f"Nova doctor, {datetime.datetime.now():%Y-%m-%d %H:%M} (paste this into a bug report; passwords and stream keys are masked)", ""]
    for label, text in rows:
        lines.append(f"{label:<{width}} {text}" if label else f"{'':<{width}} {text}")
    lines += ["", "Checks"]
    for mark, text in verdicts:
        lines.append(f"  {mark} {text}")
    text = "\n".join(lines)
    text = mask_url(text)                      # once more, for anything a line assembled itself
    for s in find_secrets(text):               # the finder matches the masker's own '***' too
        if s != "***":
            text = text.replace(s, "***")
    return text + "\n"


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["--gl"]:
        print(gl_probe())
        return 0
    config = None
    while argv and argv[0] in ("-c", "--config"):
        if len(argv) < 2:
            sys.exit("-c needs a file")
        config = argv[1]
        argv = argv[2:]
    if argv:
        sys.exit("usage: python doctor.py [-c cameras.ini] [--gl]")
    import util
    util.utf8_stdio()                 # check marks and emoji, also into a pipe or a Windows console
    sys.stdout.write(report(config))
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
