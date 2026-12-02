"""Platform checks, password and stream-key masking for logs and terminals, small parsers shared by the
launcher and the camera (geometry, zoom, intervals), and short forms of FFmpeg's error texts."""
import glob
import os
import re
import sys
import platform


_system = platform.system().lower()
_machine = platform.machine().lower()

LINUX = (_system == "linux")
WINDOWS = (_system == "windows")
MAC = (_system == "darwin")
X86 = _machine in ("x86_64", "amd64", "i386", "i686", "x86")
SOLARIS = (_system in ["sunos", "solaris"])
AIX = (_system == "aix")
HPUX = (_system == "hp-ux")

def utf8_stdio():
    """stdout and stderr in UTF-8 when they go to a file or a pipe (and on Windows always). Windows
    writes those in the ANSI code page (cp1252, cp949), which has no emoji: under `nova start` every
    log line with one was lost behind a "--- Logging error ---" traceback in logs/ID.log, and
    `nova doctor > report.txt` died at its first check mark. A Windows console is UTF-8 already."""
    for s in (sys.stdout, sys.stderr):
        if s is None or not hasattr(s, "reconfigure"):
            continue
        enc = (s.encoding or "").lower().replace("-", "").replace("_", "")
        try:
            if enc != "utf8" and (os.name == "nt" or not s.isatty()):
                s.reconfigure(encoding="utf-8", errors="backslashreplace")
        except (OSError, ValueError):
            pass


def is_wsl():
    if "WSL_DISTRO_NAME" in os.environ or "WSL_INTEROP" in os.environ: return True
    try:
        if os.path.exists("/proc/sys/kernel/osrelease"):
            with open("/proc/sys/kernel/osrelease") as f:
                if "microsoft" in f.read().lower(): return True
    except: pass
    try:
        if os.path.exists("/proc/version"):
            with open("/proc/version") as f:
                if "microsoft" in f.read().lower(): return True
    except: pass
    return False
WSL = is_wsl()

# The app id of a native Wayland window. Distinct from the XWayland window's class ("nova") so that
# window rules from `nova layout export NAME kwin` place native windows only: XWayland windows place
# themselves (their remembered place, or the layout's with --layout) and a rule would override that.
NATIVE_APP_ID = "nova.wayland"


def window_platform(env):
    """(the Qt platform for a camera window, a line for the log) on a Linux Wayland session that has XWayland;
    (None, None) anywhere else, where QT_QPA_PLATFORM is left as it is.

    A Wayland compositor does not let a window place itself; under XWayland GNOME, KDE and labwc (Xfce) put it
    where Nova asks, and on sway and Hyprland Nova places it through their IPC. So the platform is Nova's
    choice: XWayland. A QT_QPA_PLATFORM the desktop exports for every application (startxfce4 --wayland sets
    "wayland") is ignored, or every camera opened native, wherever the compositor liked. Another platform is
    asked for with NOVA_QT_PLATFORM, which the launcher sets from QT_QPA_PLATFORM in cameras.ini [env]."""
    if not LINUX or not env.get("WAYLAND_DISPLAY") or not env.get("DISPLAY"):
        return None, None
    want = env.get("NOVA_QT_PLATFORM", "").strip()
    if want:
        return want, f"Wayland session: Qt platform {want} (NOVA_QT_PLATFORM)"
    session = env.get("QT_QPA_PLATFORM", "").strip()
    note = (f"; the desktop's QT_QPA_PLATFORM={session} is for other applications" if session and session != "xcb"
            else "")
    return "xcb", f"Wayland session: running under XWayland{note} (QT_QPA_PLATFORM = wayland in [env] for a native window)"

def no_display(env):
    """True when a camera window cannot open in this environment: Linux with neither DISPLAY nor
    WAYLAND_DISPLAY (an ssh login, a service, cron) and no Qt platform asked for that draws without them
    (eglfs, linuxfb, vnc, offscreen). Qt then aborts with advice about libxcb-cursor0 and reinstalling."""
    if not LINUX or env.get("DISPLAY") or env.get("WAYLAND_DISPLAY"):
        return False
    platform = (env.get("NOVA_QT_PLATFORM") or env.get("QT_QPA_PLATFORM") or "").split(":")[0].strip()
    return platform in ("", "xcb", "wayland", "wayland-egl")


NO_DISPLAY = ("no display in this session (DISPLAY and WAYLAND_DISPLAY are not set): a camera window cannot open. "
              "`nova record` (nova.py --headless) runs cameras without windows; a window on the machine's own "
              "screen is started from its desktop session, or with that session's DISPLAY")


def is_msys():
    # MSYS2, Cygwin, Git Bash 등을 탐지
    term = os.environ.get("MSYSTEM", "").lower()
    if term: return True
    if "cygwin" in _system or "msys" in _system: return True
    return False
MSYS = is_msys()

def is_pi_series():
    if not LINUX: return False
    try:
        with open("/proc/device-tree/model", "r") as f:
            model = f.read().lower()
            return any(p in model for p in ["raspberry pi", "orange pi", "banana pi", "rockchip", "sunxi"])
    except OSError:
        pass
    return False          # not every ARM Linux is a Pi: Jetson boards and ARM servers have other encoders

IS_PI = is_pi_series()


def get_os_type():
    if IS_PI: return "SBC(Pi/Rockchip)"
    if WSL: return "Linux(WSL)"
    if MSYS: return "Windows(MSYS2)"
    if WINDOWS: return "Windows"
    if MAC: return "macOS"
    if LINUX: return "Linux"
    if SOLARIS: return "Solaris"
    if AIX: return "AIX"
    if HPUX: return "HP-UX"
    return "Unknown"


# --record-interval, Recording segment length (e.g. 10m, 1h, 3600s; default: 30m)
# FFmpeg's scaler (libswscale) converts a picture on as many threads as the machine has cores unless it is
# told a number.  Measured for 1080p to RGBA, the conversion of every picture of a window without --opengl:
# a Raspberry Pi 5 (four cores) takes 2.5 ms and 8.0 ms of CPU for it that way, 2.2 ms and 2.2 ms on one
# thread (its memory is what limits it; at 4K 8.6 ms / 28.7 ms against 8.4 / 8.4); a 32-thread x86 0.1 to
# 0.5 ms and 0.9 to 5.0 ms of CPU against 1.3 to 2.1 ms on one.  A wall is many cameras side by side: what
# counts is the CPU they take together, and a millisecond more for a picture is not seen.
# One thread is also what gives the right picture everywhere.  The scaler cuts a picture into a strip for
# every thread, and FFmpeg 9.0.2's arm64 converter for nv12 (what VideoToolbox delivers) gives every second
# row of a strip that begins on an odd row the colours of the wrong line: with a thread per core an Apple
# M6 (13 strips) shows that at 1440 rows (strips of 111) and not at 1080 (strips of 84).  FFmpeg 9.0.3 and 9.1
# have it right (its ticket 24266: the strips are cut at the chroma rows); PyAV 19.0.2's wheel has 9.0.2.
CONV_THREADS = 1


def cpu_idle(stat="/proc/stat"):
    """Seconds of CPU time this machine's cores have had nothing to do since it started, all cores
    together (Linux: idle and iowait of the first line of /proc/stat).  None where that cannot be read."""
    if not LINUX:
        return None
    try:
        with open(stat) as f:
            fields = f.readline().split()
        return (int(fields[4]) + int(fields[5])) / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError):
        return None


def parse_time(value):
    if isinstance(value, int): return value
    if not isinstance(value, str):
        raise ValueError(f"invalid interval: {value}")
    s = value.strip().lower()
    if s.isdigit(): return int(s)
    m = re.fullmatch(r"(\d+)([smh])", s)
    if not m:
        raise ValueError(f"invalid interval format: {value}")
    n, unit = int(m.group(1)), m.group(2)
    if unit == "s": return n
    if unit == "m": return n * 60
    if unit == "h": return n * 3600
    raise ValueError(f"unsupported interval unit: {unit}")


_ERR_HEAD = re.compile(r'^\[[^\]]+\]\s*([^:]+)')

def short_err(e) -> str:
    """The first clause of an FFmpeg / PyAV error ('[Errno 5] Input/output error: ...' -> 'Input/output
    error'), for one-line log messages."""
    m = _ERR_HEAD.search(str(e))
    return m.group(1).strip() if m else str(e)


_SECRET_KEYS = r'(?:password|passwd|passphrase|passwort|pwd|psw|pass|streamid|secret|token)'
# userinfo up to the LAST '@' of the authority, as FFmpeg reads it: 'admin:Admin@123@host' is user
# 'admin' with password 'Admin@123'
_RE_USERINFO = re.compile(r'://([^/:\s?#]*):([^/\s?#]*)@')
_RE_SRT_SECRET = re.compile(r'(?i)(?<![a-z0-9_])(streamid|passphrase)=([^&\s\'"]*)')   # SRT: streamid=#!::r=x,m=publish
_RE_QUERY_PWD = re.compile(r'(?i)(?<![a-z0-9_])(' + _SECRET_KEYS + r')=([^&/?#\s\'"]*)')
_RE_XM_PWD = re.compile(r'(?i)(_' + _SECRET_KEYS + r')=([^_&/?#\s\'"]*)')    # XM: user=admin_password=X_channel=1
_RE_DICT_PWD = re.compile(r'(?i)([\'"]-?' + _SECRET_KEYS + r'[\'"]\s*[:,]\s*[\'"])([^\'"]*)')  # {'password': 'x'}, ['-passphrase', 'x']
_RE_OPT_PWD = re.compile(r'(?i)((?<![\w-])-' + _SECRET_KEYS + r'\s+)([^\s\'"]+)')   # --ffmpeg "-passphrase x"
_RE_RTMP_KEY = re.compile(r'(?i)(rtmps?://[^/\s\'"]+(?:/[^/\s\'"?#]+)+/)([^/\s\'"?#]+)')   # rtmp://host/app/KEY
_RE_STREAM_KEY = re.compile(r'(/live2(?:\?[^/\s\'"]*)?/)([^\s\'"?#]+)')   # rtmp://host/live2/KEY, live2?backup=1/KEY
_RE_HLS_CID = re.compile(r'([?&]cid=)([^&\s\'"]+)')              # YouTube HLS ingest key
# applied in this order; group 2 of each is the secret (also what the pre-commit hook looks for)
_SECRET_PATTERNS = (_RE_USERINFO, _RE_SRT_SECRET, _RE_QUERY_PWD, _RE_XM_PWD, _RE_DICT_PWD, _RE_OPT_PWD,
                    _RE_STREAM_KEY, _RE_RTMP_KEY, _RE_HLS_CID)

_RE_URL = re.compile(r'([a-z][a-z0-9+.-]*://)([^\s\'"<>]+)', re.I)

def _mask_userinfo(m):
    """user:password@ up to the LAST '@' of a URL: a password with '@' or '/' in it (unencoded, as
    typed in cameras.ini) has no other visible end."""
    scheme, rest = m.group(1), m.group(2)
    at = rest.rfind("@")
    if at < 0:
        return m.group(0)
    user, colon, pwd = rest[:at].partition(":")
    if not colon or pwd == "***" or "/" in user:
        return m.group(0)
    return f"{scheme}{user}:***{rest[at:]}"

def _star(m):
    s, a, b = m.group(0), m.start(2) - m.start(0), m.end(2) - m.start(0)
    return s[:a] + "***" + s[b:]

def find_secrets(text):
    """The passwords and stream keys mask_url would hide in text (used by .githooks/pre-commit)."""
    return [m.group(2) for pat in _SECRET_PATTERNS for m in pat.finditer(str(text)) if m.group(2)]

def mask_url(url) -> str:
    """Hide passwords and stream keys for logs/overlays; works on whole log lines, not only on bare URLs.
    Handles 'scheme://user:pwd@host' (an '@' inside the password included), password=/pwd=/psw=/
    passphrase=/streamid= in queries and XM-style paths ('&' or '_' separated), dict and argv forms
    ('password': 'x', '-passphrase', 'x'), the last path element of rtmp(s) URLs (the stream key on
    YouTube, Twitch, Facebook, Kick, Restream ...) and YouTube HLS ?cid=."""
    if not url: return url or ""
    s = _RE_URL.sub(_mask_userinfo, str(url))
    for pat in _SECRET_PATTERNS:
        s = pat.sub(_star, s)
    return s

def display_url(url) -> str:
    """Short, credential-free form for the on-screen status overlay."""
    if not url: return ""
    s = str(url)
    if s.isdigit(): return f"camera {s}"
    tail = s.split("@")[-1] if "://" in s else s
    return mask_url(tail)



_ANSI_SEQ = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|\x1b[ -/]*[0-~]")   # CSI, OSC, other ESC
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]")

def printable(text, limit=200):
    """A name as it may appear in a window title, a terminal or a log: terminal escape sequences and
    control characters (newlines included) removed, at most `limit` characters."""
    return _CONTROL_CHARS.sub("", _ANSI_SEQ.sub("", str(text or "")))[:limit].strip()

DRM_ROOT = "/sys/class/drm"


# hardware decoding APIs FFmpeg knows by name, whether the build in use was made with them or not
# An --opengl window asks for OpenGL 3.3 core ('#version 330 core' shaders) and draws from 2.1 on, with the
# same shaders in GLSL 1.40 (novagl.glsl_140: a Raspberry Pi 4 and 5 offer OpenGL 3.1) or in GLSL 1.20
# (novagl.glsl_120: a Raspberry Pi 3 offers 2.1).
# A window hands its picture over without waiting for the screen's vertical sync.  Qt waits for it inside the
# buffer swap, on the window's thread, and that swap is reached through Nova's own event handler: Python's
# interpreter lock is held for as long as it waits, and the decoder's thread, which needs the lock after
# every picture, waits with it.  Measured inside a camera on a Raspberry Pi 3 B+ (its desktop puts the
# screen together on the CPU, and a window that fills it waited 140 ms a picture): the window's thread
# stood in its event handler for 97 % of the time, a decode call took 85 ms by the clock for 25 ms of work,
# and with a recorder beside it the decoder fell behind for good (a reconnection, 6 to 15 s missing in the
# file, six runs of six).  Without the wait: 24 ms a decode call, every picture, five runs of five.  On a
# Raspberry Pi 4, an NVIDIA desktop and an iMac the swap did not wait, and nothing changed.  A desktop's
# compositor shows whole pictures either way; an X server without one may show a picture's upper and lower
# part a refresh apart.
SWAP_INTERVAL = 0

OPENGL_NEEDED = (2, 1)


def opengl_shortfall(major, minor, es=False):
    """What an OpenGL context of this version is called when it is not enough for an --opengl window
    ('OpenGL 2.0', 'OpenGL ES 3.1': a GPU from before 2006, a driver that offers OpenGL ES only), else
    None."""
    if es:
        return f"OpenGL ES {major}.{minor}"
    if (major, minor) < OPENGL_NEEDED:
        return f"OpenGL {major}.{minor}"
    return None


def opaque_windows(gl=None, environ=None):
    """Should a camera's window do without an alpha channel?  It asks for one (what the picture does not
    cover is black at 80 %), and a compositor that draws the screen on the CPU then blends every pixel of
    the window for every picture.  On a Raspberry Pi 3 B+, whose desktop Raspberry Pi OS starts with
    WLR_RENDERER=pixman, labwc took 97 % of a core for one 1080p camera at full screen and the pictures
    came late; a window without alpha goes to the screen as it is, and labwc took under 2 %.  True where
    the environment names that renderer, and for an OpenGL 2.x context (`gl`: the version it has), the
    GPUs desktops do not composite with.  A Raspberry Pi 4's compositor uses the GPU: no difference there."""
    env = os.environ if environ is None else environ
    return env.get("WLR_RENDERER", "").strip().lower() == "pixman" or (gl is not None and tuple(gl) < (3, 0))


def opengl_needs(have):
    """The sentence for `have` (opengl_shortfall), the same in the log and in nova doctor."""
    return (f"--opengl needs OpenGL {OPENGL_NEEDED[0]}.{OPENGL_NEEDED[1]}, and the GPU's driver here offers "
            f"{have}")


KNOWN_HWACCELS = ("cuda", "vaapi", "vdpau", "qsv", "d3d11va", "dxva2", "d3d12va", "videotoolbox", "drm",
                  "opencl", "mediacodec", "vulkan", "amf")
DRM_VENDORS = {"0x8086": "Intel", "0x1002": "AMD", "0x10de": "NVIDIA"}
NVIDIA_ACCELS = ("cuda", "cuvid", "nvdec")      # --accel values that decode through NVIDIA's driver
ADAPTER_ACCELS = ("d3d11va", "d3d12va", "dxva2")    # Windows' decoders: --gpu N is one of Windows' adapters
NVIDIA_VENDOR = 0x10DE


def dxgi_adapters():
    """[(name, PCI vendor id)] of the GPUs Windows has, in the order DXGI lists them: the order --gpu N
    counts with --accel d3d11va and d3d12va (FFmpeg hands N to EnumAdapters), the one that drives the main
    display first.  Without the "Microsoft Basic Render Driver", which is a software adapter and always
    the last.  [] on another system, or when DXGI does not answer."""
    if not (WINDOWS or MSYS):
        return []
    try:
        import ctypes
        from ctypes import wintypes as W

        class GUID(ctypes.Structure):
            _fields_ = [("d1", W.DWORD), ("d2", W.WORD), ("d3", W.WORD), ("d4", ctypes.c_ubyte * 8)]

        class DESC1(ctypes.Structure):                       # DXGI_ADAPTER_DESC1
            _fields_ = [("Description", W.WCHAR * 128), ("VendorId", W.UINT), ("DeviceId", W.UINT),
                        ("SubSysId", W.UINT), ("Revision", W.UINT), ("DedicatedVideoMemory", ctypes.c_size_t),
                        ("DedicatedSystemMemory", ctypes.c_size_t), ("SharedSystemMemory", ctypes.c_size_t),
                        ("LuidLow", W.DWORD), ("LuidHigh", W.LONG), ("Flags", W.UINT)]

        def method(obj, index, restype, *argtypes):          # a COM object's method by its place in the vtable
            vtbl = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
            return ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(vtbl[index])

        iid = GUID(0x770aae78, 0xf26f, 0x4dba, (ctypes.c_ubyte * 8)(0xa8, 0x29, 0x25, 0x3c, 0x83, 0xd1, 0xb3, 0x87))
        create = ctypes.WinDLL("dxgi").CreateDXGIFactory1    # IDXGIFactory1
        create.argtypes, create.restype = [ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)], ctypes.c_long
        factory = ctypes.c_void_p()
        if create(ctypes.byref(iid), ctypes.byref(factory)) < 0 or not factory:
            return []
        found = []
        try:
            for i in range(16):
                adapter = ctypes.c_void_p()
                enum = method(factory, 12, ctypes.c_long, W.UINT, ctypes.POINTER(ctypes.c_void_p))     # EnumAdapters1
                if enum(factory, i, ctypes.byref(adapter)) < 0 or not adapter:
                    break
                try:
                    d = DESC1()
                    if method(adapter, 10, ctypes.c_long, ctypes.POINTER(DESC1))(adapter, ctypes.byref(d)) >= 0 \
                            and not d.Flags & 2:             # GetDesc1; DXGI_ADAPTER_FLAG_SOFTWARE
                        found.append((d.Description.strip(), int(d.VendorId)))
                finally:
                    method(adapter, 2, W.ULONG)(adapter)     # Release
        finally:
            method(factory, 2, W.ULONG)(factory)
        return found
    except Exception:
        return []


def drm_gpus(root="/sys/class/drm"):
    """[(vendor, 'vvvv:dddd', kernel driver, render node)] of the GPUs the Linux kernel has: the integrated
    one next to the NVIDIA cards too, which nvidia-smi does not list."""
    out = []
    for card in sorted(glob.glob(os.path.join(root, "card[0-9]*"))):
        if "-" in os.path.basename(card):                 # card1-HDMI-A-1: a connector, not a GPU
            continue
        dev = os.path.join(card, "device")
        try:
            with open(os.path.join(dev, "vendor")) as f: vendor = f.read().strip()
            with open(os.path.join(dev, "device")) as f: device = f.read().strip()
        except OSError:
            continue
        try:
            driver = os.path.basename(os.readlink(os.path.join(dev, "driver")))
        except OSError:
            driver = "no driver"
        node = next((os.path.basename(n) for n in sorted(glob.glob(os.path.join(dev, "drm", "renderD*")))), "no render node")
        out.append((DRM_VENDORS.get(vendor, vendor), f"{vendor[2:]}:{device[2:]}", driver, node))
    return out


def pci_gpus(root="/sys/bus/pci/devices"):
    """[(vendor, 'vvvv:dddd', kernel driver)] of the display controllers on the PCI bus.  Unlike drm_gpus
    this does not depend on a driver having made a DRM device: a server whose NVIDIA cards only compute
    has none for them."""
    out = []
    for dev in sorted(glob.glob(os.path.join(root, "*"))):
        try:
            with open(os.path.join(dev, "class")) as f:
                if not f.read().strip().lower().startswith("0x03"):
                    continue
            with open(os.path.join(dev, "vendor")) as f: vendor = f.read().strip().lower()
            with open(os.path.join(dev, "device")) as f: device = f.read().strip().lower()
        except OSError:
            continue
        try:
            driver = os.path.basename(os.readlink(os.path.join(dev, "driver")))
        except OSError:
            driver = "no driver"
        out.append((DRM_VENDORS.get(vendor, vendor), f"{vendor[2:]}:{device[2:]}", driver))
    return out


def windows_gpus():
    """pci_gpus' list on Windows: the display controllers Plug and Play has on the PCI bus now, each with
    its driver's service ('nvlddmkm', 'amdwddmg', 'BasicDisplay'), and after them the adapters DXGI lists
    whose maker is not among those (a virtual machine's share of its host's card is no PCI device).  A
    card that was taken out is in neither, though its driver, nvidia-smi and its registry entries stay
    (a PC whose RTX 4090 had left, November 2026); one that only computes is on the bus, and DXGI does
    not list it.  [] on another system, or when Windows does not answer."""
    if not (WINDOWS or MSYS):
        return []
    found = []
    try:
        import ctypes
        cm = ctypes.WinDLL("cfgmgr32")
        present = 0x1 | 0x100                                # CM_GETIDLIST_FILTER_ENUMERATOR | ..._PRESENT
        size = ctypes.c_ulong()
        if cm.CM_Get_Device_ID_List_SizeW(ctypes.byref(size), "PCI", present) or not size.value:
            return []
        buf = ctypes.create_unicode_buffer(size.value)
        if cm.CM_Get_Device_ID_ListW("PCI", buf, size.value, present):
            return []
        ids = buf[:size.value]

        def prop(node, which):                               # a device's property; NULs between its strings
            text, n = ctypes.create_unicode_buffer(2048), ctypes.c_ulong(4096)
            if cm.CM_Get_DevNode_Registry_PropertyW(node, which, None, text, ctypes.byref(n), 0):
                return ""
            return text[:n.value // 2].strip("\0")

        for dev in filter(None, ids.split("\0")):
            m = re.match(r"PCI\\VEN_([0-9A-F]{4})&DEV_([0-9A-F]{4})", dev.upper())
            node = ctypes.c_ulong()
            if not m or cm.CM_Locate_DevNodeW(ctypes.byref(node), dev, 0):
                continue
            if "&CC_03" not in prop(node, 2).upper():        # CM_DRP_HARDWAREID: ...&CC_030000 = display controller
                continue
            vendor = "0x" + m.group(1).lower()
            found.append((DRM_VENDORS.get(vendor, vendor), f"{m.group(1)}:{m.group(2)}".lower(),
                          prop(node, 5) or "no driver"))     # CM_DRP_SERVICE
    except Exception:
        return []                                            # the bus was not read: DXGI's list alone is no ground
    makers = {g[0] for g in found}
    for _, vendor_id in dxgi_adapters():
        vendor = f"0x{vendor_id:04x}"
        if DRM_VENDORS.get(vendor, vendor) not in makers:
            makers.add(DRM_VENDORS.get(vendor, vendor))
            found.append((DRM_VENDORS.get(vendor, vendor), f"{vendor_id:04x}:----", "DXGI"))
    return found


# What FFmpeg's ..._v4l2m2m decoders hand to the kernel: the camera's stream as it comes.  A device takes it
# on its OUTPUT queue under one of these names.  A stateless decoder (a Raspberry Pi 5's for HEVC: 'S265')
# wants the stream taken apart first, which this FFmpeg has no part for.
V4L2_STREAM_FORMATS = {"H264": "h264", "HEVC": "hevc", "MPG1": "mpeg1video", "MPG2": "mpeg2video",
                       "MPG4": "mpeg4", "H263": "h263", "VC1G": "vc1", "VP80": "vp8", "VP90": "vp9"}
_VIDIOC_QUERYCAP, _VIDIOC_ENUM_FMT = 0x80685600, 0xC0405602
_V4L2_M2M = 0x4000 | 0x8000             # V4L2_CAP_VIDEO_M2M_MPLANE, V4L2_CAP_VIDEO_M2M
_V4L2_OUTPUT_QUEUES = (10, 2)           # V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE, V4L2_BUF_TYPE_VIDEO_OUTPUT


def v4l2_decoders(pattern="/dev/video*"):
    """The codecs (FFmpeg's names) a V4L2 decoder of this machine takes as a stream, sorted: what
    --accel v4l2m2m can decode here.  None where that cannot be asked (not Linux, or a device that this
    user may not open)."""
    if not LINUX:
        return None
    try:
        import fcntl
        import struct
    except ImportError:
        return None
    found = set()
    for dev in sorted(glob.glob(pattern)):
        try:
            fd = os.open(dev, os.O_RDWR | os.O_NONBLOCK)
        except PermissionError:
            return None
        except OSError:
            continue
        try:
            cap = bytearray(104)
            fcntl.ioctl(fd, _VIDIOC_QUERYCAP, cap)
            caps, device_caps = struct.unpack_from("II", cap, 84)
            if not (device_caps if caps & 0x80000000 else caps) & _V4L2_M2M:
                continue
            for queue in _V4L2_OUTPUT_QUEUES:
                for i in range(64):
                    fmt = bytearray(64)
                    struct.pack_into("II", fmt, 0, i, queue)
                    try:
                        fcntl.ioctl(fd, _VIDIOC_ENUM_FMT, fmt)
                    except OSError:
                        break
                    codec = V4L2_STREAM_FORMATS.get(bytes(fmt[44:48]).decode("ascii", "replace"))
                    if codec:
                        found.add(codec)
        except OSError:
            pass
        finally:
            os.close(fd)
    return sorted(found)


def v4l2_obstacle(decoders, model=""):
    """The sentence for a machine whose V4L2 devices decode no stream (`decoders`: v4l2_decoders());
    None when one does, or when nothing is known."""
    if decoders is None or decoders:
        return None
    pi5 = (" (a Raspberry Pi 5 has no H.264 decoder, and its HEVC decoder is of the stateless kind: that one "
           "is --accel drm's, with an FFmpeg built for it)") if "raspberry pi 5" in model.lower() else ""
    return f"this machine has no V4L2 decoder that takes a camera's stream{pi5}"


def board_model(path="/proc/device-tree/model"):
    """What an ARM board calls itself ('Raspberry Pi 5 Model B Rev 1.1'), '' elsewhere."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().strip("\x00 \n")
    except OSError:
        return ""


# --accel values that are one GPU maker's, and the sentence for a machine without a GPU of that maker
ACCEL_MAKER = {**{a: "NVIDIA" for a in NVIDIA_ACCELS}, "qsv": "Intel", "amf": "AMD"}
NO_GPU_OF = {"NVIDIA": "this machine has no NVIDIA GPU",
             "Intel": "this machine has no Intel GPU, and Quick Sync is Intel's",
             "AMD": "this machine has no AMD GPU, and AMF is AMD's"}


def accel_obstacle(accel, gpus=None):
    """What stands between --accel and this machine whatever is installed in Python, in words for the log
    and for nova doctor; None when nothing is known to (always on a Mac; for a GPU's API also where the
    system shows no display controller at all: a container, an ARM board).  `gpus`: pci_gpus(), on
    Windows windows_gpus()."""
    a = (accel or "").lower()
    if a == "v4l2m2m":
        return v4l2_obstacle(v4l2_decoders(), board_model())
    maker = ACCEL_MAKER.get(a)
    if not maker:
        return None
    if gpus is None:
        gpus = pci_gpus() if LINUX and not WSL else windows_gpus()      # WSL reaches the GPU through /dev/dxg
    if not gpus:
        return None
    theirs = [g for g in gpus if g[0] == maker]
    if not theirs:
        return NO_GPU_OF[maker]
    if maker == "NVIDIA" and all(g[2] == "nouveau" for g in theirs):
        return ("the NVIDIA card runs on the nouveau driver, and NVIDIA's decoder (NVDEC) comes with "
                "NVIDIA's own driver only")
    return None


def nvidia_driver_missing(gpus=None):
    """The sentence for a Linux machine whose NVIDIA cards are on the PCI bus with no kernel driver at all:
    NVIDIA's driver is not installed, or its module is not loaded (none built for the kernel an update
    brought; one that Secure Boot refuses because the firmware does not hold its key, as after a new
    mainboard or a BIOS update).  None when a card has a driver, or where that cannot be asked.  FFmpeg's
    own words for it are "Generic error in an external library" (the decoder) and "Unknown error occurred"
    (NVENC).  To be asked after a decoder or an encoder did not open, never in place of trying: on a
    machine where nothing has needed the card yet (a server without a desktop) the module is loaded by
    the first program that opens CUDA, and until then the card looks the same.  For that reason it is not
    one of accel_obstacle's cases either, and a camera asks again.  `gpus`: pci_gpus()."""
    if gpus is None:
        gpus = pci_gpus() if LINUX and not WSL else []
    nvidia = [g for g in gpus if g[0] == "NVIDIA"]
    if not nvidia or any(g[2] != "no driver" for g in nvidia):
        return None
    return ("the NVIDIA card has no kernel driver: NVIDIA's driver is not installed, or its module is not "
            "loaded; nova doctor says which")


_ERR_LOG = re.compile(r"last error log:\s*(?:\[[^\]]*\]\s*)?(.+)$", re.S)
# FFmpeg's words when a GPU maker's library is not on the machine, and ours for it
_ERR_MEANS = (
    (("Cannot load libnvcuvid", "Failed loading nvcuvid", "Cannot load libcuda", "Could not dynamically load CUDA",
      "Cannot load nvcuvid", "Cannot load nvcuda", "Cannot load cu"), "NVIDIA's driver is not installed, or is too old for this FFmpeg"),
    (("Cannot load libnvidia-encode", "Cannot load nvEncodeAPI"), "NVIDIA's driver is not installed, or is too old for this FFmpeg"),
)


def hw_err(e) -> str:
    """short_err for a hardware decoder or encoder that did not open: FFmpeg's own last line belongs to
    it ('Operation not permitted' alone was all the log had of a missing NVIDIA library), and what that
    line means where it is one of the usual ones."""
    text = str(e)
    head = re.sub(r"\s+returned -?\d+$", "", short_err(text.split("; last error log")[0]))
    m = _ERR_LOG.search(text)
    last = " ".join(m.group(1).split()).rstrip(".") if m else ""
    if not last:
        return head
    for needles, meaning in _ERR_MEANS:
        if any(n in last for n in needles):
            return f"{head}: {last} ({meaning})"
    return f"{head}: {last}"


# Windows' error 4551, as an ImportError carries it: "DLL load failed while importing QtCore: An Application
# Control policy has blocked this file."  Smart App Control of Windows 11, or a policy an administrator set,
# loads only program files that are signed or that Microsoft's service knows, and what MSYS2 packages or a
# compiler on the PC made is neither.  Seen 2026-11-20: a fresh Windows 11 had it in evaluation mode and
# switched it on by itself nine days later; from then on Option B ended at its first import, and MSYS2's own
# `sleep` with "Permission denied".  Option A (python.org's Python, wheels from PyPI) ran on as before.
_POLICY_BLOCK = "Application Control policy has blocked"
POLICY_HELP = ("Windows refused the file: Smart App Control (Windows Security, App & browser control) or a policy "
               "of an administrator loads only program files that are signed or widely known, and what MSYS2 "
               "packages or a compiler on this PC made is neither. Nova on python.org's Python with the wheels "
               "from PyPI (docs/install.md, Option A) runs with Smart App Control on")


def policy_block(e, local=None):
    """True when `e` (an exception or its text) says that Windows' application control refused a file.
    A Windows in another language words error 4551 its own way: `local` is that sentence."""
    text = str(e)
    if _POLICY_BLOCK in text:
        return True
    if local is None and WINDOWS:
        try:
            import ctypes
            local = ctypes.FormatError(4551)
        except (OSError, AttributeError, ValueError):
            local = ""
    local = (local or "").strip().rstrip(".")
    return bool(local) and local in text


def smart_app_control(read=None):
    """"on", "evaluation" or "off" for Windows 11's Smart App Control; None on another system, on a Windows
    without it, and where the registry does not say.  In evaluation mode Windows decides by itself, some
    days after the install, whether it switches it on."""
    if read is None:
        if not WINDOWS:
            return None

        def read():
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\CI\Policy") as key:
                return winreg.QueryValueEx(key, "VerifiedAndReputablePolicyState")[0]
    try:
        return {0: "off", 1: "on", 2: "evaluation"}.get(read())
    except (OSError, ImportError):
        return None


def answers_for(pid=None, ask=None):
    """macOS: (pid, program name) of the process that answers for this one where the system asks whose a
    process is: the Terminal a command was typed in, the ssh login, or the process itself (the launcher
    starts cameras that way on macOS 15 and later, macself.py).  None on another system and where the call
    (a private one of libSystem) is not there.

    macOS 15 and later keep a process off the local network once that other program has ended, and a process
    that answers for itself until the user has allowed it: every connection to a camera then fails at once
    with "No route to host".  Asked after the other program's end, the call names the asking process (macOS
    27.0 on an M6: Terminal 1323, then the Python process's own pid), so a camera process asks when it starts
    and looks later whether that pid still lives (`process_gone`)."""
    if ask is None:
        if not MAC:
            return None

        def ask(pid):
            import ctypes
            libc = ctypes.CDLL(None)
            call = libc.responsibility_get_pid_responsible_for_pid
            call.argtypes, call.restype = [ctypes.c_int], ctypes.c_int
            owner = call(pid)
            path = ctypes.create_string_buffer(4096)        # proc_name() refuses root's sshd-session, this does not
            n = libc.proc_pidpath(owner, path, len(path)) if owner > 1 else 0
            return owner, os.path.basename(os.fsdecode(path.value)) if n > 0 else ""
    pid = os.getpid() if pid is None else pid
    try:
        owner, name = ask(pid)
    except (OSError, AttributeError, ValueError, TypeError):
        return None
    return (owner, name) if owner > 1 else None


def process_gone(pid):
    """True when no process has this pid any more (one of another user's that lives is not gone).  Never
    True on Windows, where os.kill(pid, 0) is no question but a Ctrl+C sent to that process group."""
    if WINDOWS:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    return False


def av_import_help(e):
    """What to tell a user whose `import av` raised `e`.  PyAV that is not installed is one thing; one
    that is installed and cannot load is a build of one's own whose FFmpeg has lost a system library
    (a distribution upgrade brings a new libx264, libx265 ...), and `pip install -r requirements.txt`,
    which the message used to recommend, answers that the requirement is satisfied."""
    text = " ".join(str(e).split())
    if isinstance(e, ModuleNotFoundError) and getattr(e, "name", "") in ("av", None, ""):
        return "av (PyAV) is required. Run 'pip install -r requirements.txt'"
    if policy_block(e):
        return f"av (PyAV) is installed but does not load ({text[:200]}). {POLICY_HELP}"
    lib = re.search(r"(lib[\w.+-]+\.so[\w.]*): cannot open shared object file", text)
    what = (f"cannot load {lib.group(1)}: the FFmpeg it was built against has lost a system library "
            f"(a distribution upgrade replaces libx264, libx265 and others), or LD_LIBRARY_PATH in [env] of "
            f"cameras.ini no longer leads to that FFmpeg") if lib else f"does not load ({text[:200]})"
    return (f"av (PyAV) is installed but {what}. A build of your own: build it again (docs/custom-ffmpeg.md); "
            f"the wheel from PyPI: pip install --force-reinstall av")


# Wheels from PyPI that are built for x86-64-v2 (SSE4.2, POPCNT): from which release on, and the newest that
# still runs on an older CPU. Seen on an Atom D525: the newer ones end the process with an illegal
# instruction at import, before Python can say a word (PySide6: in libshiboken6).
CPU_V2_WHEELS = (("PySide6", (6, 10), "6.9.3"), ("numpy", (2, 4), "2.3.5"))
# The distribution pip knows a package by, where that is not the package's name: requirements.txt asks for
# PySide6_Essentials (the Qt modules Nova uses: QtCore, QtGui, QtNetwork, QtOpenGL, QtSvg), not for the PySide6 that
# brings Qt's add-ons and its web engine along (350 MB more to download, which a board with 1 GB of memory
# could not even hold in its /tmp while pip worked: Raspberry Pi 3 B+).
WHEEL_DISTRIBUTIONS = {"PySide6": "PySide6_Essentials"}


def cpu_has_sse42(cpuinfo="/proc/cpuinfo"):
    """False when Linux says of an x86 CPU that it lacks SSE4.2 or POPCNT; True when it has them, and
    wherever nothing is known (another system, another architecture)."""
    if not LINUX or platform.machine().lower() not in ("x86_64", "amd64"):
        return True
    try:
        with open(cpuinfo, encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.startswith("flags"):
                    return {"sse4_2", "popcnt"} <= set(line.split(":", 1)[1].split())
    except (OSError, IndexError):
        pass
    return True


def wheels_too_new_for_cpu(cpuinfo="/proc/cpuinfo", installed=None):
    """[(package, its version, the newest version that runs here)] of the installed packages this CPU
    cannot run.  Nothing is imported for it: importing them is what ends the process."""
    if cpu_has_sse42(cpuinfo):
        return []
    if installed is None:
        from importlib import metadata

        def installed(name):
            try:
                return metadata.version(name)
            except Exception:
                return None
    out = []
    for name, first, last in CPU_V2_WHEELS:
        have = installed(WHEEL_DISTRIBUTIONS.get(name, name)) or installed(name)
        if have and tuple(int(x) for x in re.findall(r"\d+", have)[:2]) >= first:
            out.append((name, have, last))
    return out


def cpu_message(wheels=None):
    """One line for a user whose CPU cannot run what is installed, or None."""
    wheels = wheels_too_new_for_cpu() if wheels is None else wheels
    if not wheels:
        return None
    have = " and ".join(f"{n} {v}" for n, v, _ in wheels)
    pip = " ".join(f"{WHEEL_DISTRIBUTIONS.get(n, n)}=={last}" for n, _, last in wheels)
    return (f"this CPU has no SSE4.2, and {have} {'are' if len(wheels) > 1 else 'is'} built for it "
            f"(an `Illegal instruction` ends whatever imports {'them' if len(wheels) > 1 else 'it'}): "
            f"{sys.executable} -m pip install {pip}   (docs/install.md, A CPU without SSE4.2)")


def driver_own_libgl():
    """A system whose libGL.so.1 is the GPU driver's own (NVIDIA's legacy 340 series, older than libglvnd)
    still has libglvnd's libGLX.so.0, and PyOpenGL takes that one first.  Loaded for everyone to see, it
    answered Qt's GLX calls too, with Mesa behind it (`Could not initialize GLX`, and the window was gone),
    and PyOpenGL asked it for a current context that the driver's library had made (`no valid context`).
    PyOpenGL is given the driver's library for OpenGL and GLX alike.  True when that was done.  To be
    called before OpenGL.GL is imported, for a GLX window on Linux."""
    if not LINUX:
        return False
    try:
        import ctypes
        gl = ctypes.CDLL("libGL.so.1", mode=ctypes.RTLD_GLOBAL)
        with open("/proc/self/maps") as f:
            if "libGLdispatch" in f.read():
                return False                    # libglvnd's libGL: what PyOpenGL chooses by itself is right
        import OpenGL.platform as platform      # this loads libGLX.so.0 and takes its glXGetCurrentContext
        current = gl.glXGetCurrentContext
        current.restype = ctypes.c_void_p
        impl = platform.PLATFORM
        impl.GL = impl.GLX = gl
        impl.GetCurrentContext = impl.CurrentContextIsValid = current
        platform.GetCurrentContext = platform.CurrentContextIsValid = current
        return True
    except Exception:
        return False


def vaapi_node(gpu_idx=None, root=None):
    """The DRM render node --accel vaapi and the *_vaapi encoders use.  An index (--gpu N, or the launcher's
    NOVA_GPU_DEVICES) names /dev/dri/renderD(128+N).  None, nothing asked for, is the first node that is
    not an NVIDIA card, whose driver has no VAAPI: next to NVIDIA cards the integrated Intel or AMD GPU is
    renderD128 on one machine and renderD129 on the next.  renderD128 when the kernel tells nothing."""
    try:
        if gpu_idx is not None:
            return f"/dev/dri/renderD{128 + int(gpu_idx)}"
    except (TypeError, ValueError):
        pass
    nodes = []
    for p in glob.glob(os.path.join(root or DRM_ROOT, "renderD[0-9]*")):
        try:
            with open(os.path.join(p, "device", "vendor")) as f:
                nodes.append((int(os.path.basename(p)[7:]), f.read().strip().lower()))
        except (OSError, ValueError):
            continue
    for n, vendor in sorted(nodes):
        if vendor != "0x10de":
            return f"/dev/dri/renderD{n}"
    return "/dev/dri/renderD128"


def parse_geom(text):
    """'x,y,w,h' (a --geometry value, a layout entry, a control message) -> (x, y, w, h), w and h
    positive and every value within what a window can have; None for anything else."""
    try:
        x, y, w, h = (int(v) for v in str(text).split(","))
    except (TypeError, ValueError):
        return None
    if not (0 < w <= 100_000 and 0 < h <= 100_000 and -1_000_000 <= x <= 1_000_000 and -1_000_000 <= y <= 1_000_000):
        return None
    return x, y, w, h

def parse_zoom(text):
    """'rx,ry,rw,rh' (a --zoom value, a layout entry, a control message) -> ratios of the picture, each
    finite, the origin inside the picture, the size positive and at most the picture; None otherwise."""
    try:
        rx, ry, rw, rh = (float(v) for v in str(text).split(","))
    except (TypeError, ValueError):
        return None
    if any(v != v or abs(v) == float("inf") for v in (rx, ry, rw, rh)):       # NaN / inf
        return None
    if not (0.0 <= rx < 1.0 and 0.0 <= ry < 1.0 and 0.0 < rw <= 1.0 and 0.0 < rh <= 1.0):
        return None
    return rx, ry, rw, rh

def parse_tile(text):
    """'I/N' (a --tile value: cell I of N, counted from 1) -> (I, N); None for anything else."""
    try:
        i, n = (int(v) for v in str(text).split("/"))
    except (TypeError, ValueError):
        return None
    return (i, n) if 1 <= i <= n <= 10_000 else None


def tile_rect(i, n, area, grid=20, ratio=16 / 9):
    """(x, y, w, h) of cell i of n (from 1, row by row) in a grid of equal windows on area = (x, y, w, h),
    the screen without its panels. The columns are the count that gives the largest windows of the given
    shape; one grid step stays free between neighbours and to the area's edges, a window is at most a
    third of the area high (two cameras do not take over the screen), its height a multiple of the grid
    step as the keyboard resizing keeps it, and the block of cells is centred."""
    ax, ay, aw, ah = area
    gap = g = max(1, int(grid))
    best = None
    for cols in range(1, n + 1):
        rows = -(-n // cols)
        h = min((ah - gap * (rows + 1)) / rows, (aw - gap * (cols + 1)) / cols / ratio)
        if best is None or h > best[0]:
            best = (h, cols, rows)
    h, cols, rows = best
    h = min(h, ah / 3)
    h = max(g, int(h // g) * g) if h >= g else max(1, int(h))       # more windows than the area holds: tiny
    w = max(1, round(h * ratio))
    x0 = ax + max(0, (aw - (cols * w + (cols - 1) * gap)) // 2)
    y0 = ay + max(0, (ah - (rows * h + (rows - 1) * gap)) // 2)
    r, c = divmod(i - 1, cols)
    return x0 + c * (w + gap), y0 + r * (h + gap), w, h


def window_title(name):
    """Title of a camera window: 'Nova - NAME' (NAME as given with -n).  Unique per camera, so the
    taskbar tells the windows apart and compositor rules (nova layout export) can match them."""
    name = printable(name)
    return f"Nova - {name}" if name else "Nova"


def settings_dir():
    """Where Nova keeps its per-window files: the folder Qt gives user settings (~/.config/nova on Linux
    and macOS, %APPDATA%\\nova on Windows); None without PySide6."""
    try:
        from PySide6.QtCore import QSettings
    except ImportError:
        return None
    return os.path.dirname(QSettings(QSettings.IniFormat, QSettings.UserScope, "nova", "nova").fileName())


class WindowStore:
    """A camera window's place and zoom on record: one small INI file per window, named by the hash of the
    camera URL, under <settings_dir>/windows.  One file per window because processes that close at the
    same moment must not wait for one another: QSettings locks its file and retries with sleeps doubling
    from 0.1 s to 5 s, and thirteen windows closing on one shared file took up to 45 s to exit."""
    def __init__(self, base=None):
        self.base = base or settings_dir()
        self.dir = os.path.join(self.base, "windows") if self.base else None

    def path(self, h):
        return os.path.join(self.dir, f"{h}.conf")

    @staticmethod
    def _text(v):
        return None if v in (None, "") else str(v)

    def read(self, h):
        """(geometry, zoom) as 'x,y,w,h' / 'rx,ry,rw,rh' strings, each None when not on record."""
        from PySide6.QtCore import QSettings
        p = self.path(h)
        if not os.path.exists(p):
            return None, None
        s = QSettings(p, QSettings.IniFormat)
        return self._text(s.value("geometry")), self._text(s.value("zoom"))

    def write(self, h, geometry, zoom):
        """Write both values (a None removes that value); the file is created on first use."""
        from PySide6.QtCore import QSettings
        os.makedirs(self.dir, exist_ok=True)
        s = QSettings(self.path(h), QSettings.IniFormat)
        for key, v in (("geometry", geometry), ("zoom", zoom)):
            if v is None: s.remove(key)
            else: s.setValue(key, str(v))
        s.sync()
        return s.status() == QSettings.Status.NoError

    def remove(self, h):
        try: os.remove(self.path(h))
        except OSError: pass

    def hashes(self):
        """The hashes that have a file."""
        try:
            return sorted(f[:-5] for f in os.listdir(self.dir) if f.endswith(".conf"))
        except OSError:
            return []


if __name__ == "__main__":
    print(f'system: {_system}, WSL:{WSL}')
    print(mask_url("rtsp://admin:secret@192.168.1.2:554/user=admin&password=secret&channel=1"))
