"""Keeping the computer awake while a camera records or streams.

What is held off is the sleep a computer falls into by itself when nobody has touched it for a while, and only
that: the lid, the menu's Sleep and the power button sleep it as before, and the display goes dark when the
system says so.  It is asked for when a recording or a stream is switched on and given back when the last of
them is switched off; a process that ends, however it ends, gives it back by ending.

    macOS     an assertion of the kind `caffeinate -i` holds (PreventUserIdleSystemSleep): `pmset -g assertions`
    Windows   a power request of the kind SystemRequired: `powercfg /requests`, as administrator
    Linux     logind's "idle" inhibitor (`systemd-inhibit --list`), and the desktop's own word on its automatic
              suspend: GNOME, Cinnamon and MATE keep that in the session manager (org.gnome.SessionManager
              on all three; Inhibit with the flag 4, "suspend"), KDE and Xfce in org.freedesktop.PowerManagement

A desktop may answer that request with more than was asked.  Cinnamon 6.4's session manager takes a lock on sleep
and shutdown in logind for it, and logind obeys such a lock against its own user since systemd 257: Suspend and
Shut Down in the menu then ask for an administrator's password for as long as a camera records.  (GNOME's takes
the weak kind of lock, which leaves them alone.)  So the request is looked at again a moment after it was made
(KeepAwake.check), and a desktop that answered so gets it back: its automatic suspend stays its own setting.

A desktop may also read logind's lock as more than it says.  KDE's power daemon (Plasma 6.6) lists it among its own
requests and keeps the display on for it, where its own answer holds off the sleep and nothing else: on a KDE desktop
logind is asked only when the desktop took no request.  Given back while its display is dark, Plasma 6.6 mostly
waits for the next key press before its automatic suspend counts again; its own `kde-inhibit` too, so that is left
as it is.  (Xfce's power manager has one switch for both: for as long as its request is held it switches the
display's power saving off as well, and no narrower request exists there.)

NOVA_KEEP_AWAKE=0 leaves all of it alone.
"""
import ctypes
import logging
import os
import socket
import struct
from urllib.parse import unquote

from util import LINUX, MAC, WINDOWS


def wanted(environ=None):
    """False with NOVA_KEEP_AWAKE=0 (no, off, false)."""
    environ = os.environ if environ is None else environ
    return str(environ.get("NOVA_KEEP_AWAKE", "")).strip().lower() not in ("0", "no", "off", "false")


# ---------------------------------------------------------------- macOS

def _mac_hold(reason):
    cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    iokit = ctypes.CDLL("/System/Library/Frameworks/IOKit.framework/IOKit")
    cf.CFStringCreateWithCString.restype = ctypes.c_void_p
    cf.CFStringCreateWithCString.argtypes = (ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32)
    cf.CFRelease.argtypes = (ctypes.c_void_p,)
    iokit.IOPMAssertionCreateWithName.restype = ctypes.c_int32
    iokit.IOPMAssertionCreateWithName.argtypes = (ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p,
                                                  ctypes.POINTER(ctypes.c_uint32))
    iokit.IOPMAssertionRelease.restype = ctypes.c_int32
    iokit.IOPMAssertionRelease.argtypes = (ctypes.c_uint32,)
    utf8 = 0x08000100                                           # kCFStringEncodingUTF8
    kind = cf.CFStringCreateWithCString(None, b"PreventUserIdleSystemSleep", utf8)
    name = cf.CFStringCreateWithCString(None, reason.encode("utf-8"), utf8)
    held = ctypes.c_uint32(0)
    try:
        r = iokit.IOPMAssertionCreateWithName(kind, 255, name, ctypes.byref(held))     # kIOPMAssertionLevelOn
    finally:
        for s in (kind, name):
            if s:
                cf.CFRelease(s)
    if r:
        raise OSError(f"IOPMAssertionCreateWithName: 0x{r & 0xffffffff:08x}")
    return ["an assertion: pmset -g assertions"], [lambda: iokit.IOPMAssertionRelease(held.value)], None


# ---------------------------------------------------------------- Windows

def _windows_hold(reason):
    from ctypes import wintypes

    class Detailed(ctypes.Structure):
        _fields_ = [("LocalizedReasonModule", wintypes.HMODULE), ("LocalizedReasonId", wintypes.ULONG),
                    ("ReasonStringCount", wintypes.ULONG), ("ReasonStrings", ctypes.c_void_p)]

    class Reason(ctypes.Union):
        _fields_ = [("Detailed", Detailed), ("SimpleReasonString", wintypes.LPWSTR)]

    class ReasonContext(ctypes.Structure):
        _fields_ = [("Version", wintypes.ULONG), ("Flags", wintypes.DWORD), ("Reason", Reason)]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.PowerCreateRequest.restype = wintypes.HANDLE
    k32.PowerCreateRequest.argtypes = (ctypes.POINTER(ReasonContext),)
    for f in (k32.PowerSetRequest, k32.PowerClearRequest):
        f.restype, f.argtypes = wintypes.BOOL, (wintypes.HANDLE, ctypes.c_int)
    k32.CloseHandle.argtypes = (wintypes.HANDLE,)
    system_required = 1                                         # PowerRequestSystemRequired
    context = ReasonContext(0, 1)               # POWER_REQUEST_CONTEXT_VERSION, …_CONTEXT_SIMPLE_STRING
    context.Reason.SimpleReasonString = reason
    h = k32.PowerCreateRequest(ctypes.byref(context))
    if h in (None, ctypes.c_void_p(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())
    if not k32.PowerSetRequest(h, system_required):
        e = ctypes.WinError(ctypes.get_last_error())
        k32.CloseHandle(h)
        raise e

    def release():
        k32.PowerClearRequest(h, system_required)
        k32.CloseHandle(h)
    return ["a power request: powercfg /requests"], [release], None


# ---------------------------------------------------------------- Linux

def _socket_of(address):
    """The socket's name in a bus address: unix:path=/run/user/1000/bus,guid=…  (or unix:abstract=…)."""
    for one in address.split(";"):
        kind, _, rest = one.partition(":")
        keys = dict(kv.split("=", 1) for kv in rest.split(",") if "=" in kv)
        if kind == "unix" and "path" in keys:
            return unquote(keys["path"])
        if kind == "unix" and "abstract" in keys:
            return "\0" + unquote(keys["abstract"])
    raise OSError(f"no unix socket in the bus address {address!r}")


def _call_bytes(serial, dest, path, iface, member, sig="", args=()):
    """A D-Bus METHOD_CALL, little-endian, with arguments of the types s and u.  A service that is not running
    is not started for it (NO_AUTO_START)."""
    def string(v):
        b = v.encode("utf-8")
        return struct.pack("<I", len(b)) + b + b"\0"

    def padded(b, n):
        return b + b"\0" * (-len(b) % n)

    body = b""
    for t, v in zip(sig, args):
        body = padded(body, 4) + (string(v) if t == "s" else struct.pack("<I", v))
    fields = b""
    for code, t, v in ((1, b"o", path), (2, b"s", iface), (3, b"s", member), (6, b"s", dest), (8, b"g", sig)):
        if v:
            fields = padded(fields, 8) + bytes((code, 1)) + t + b"\0"
            fields += (bytes((len(v),)) + v.encode() + b"\0") if t == b"g" else string(v)
    head = struct.pack("<cBBBIII", b"l", 1, 2, 1, len(body), serial, len(fields))
    return padded(head + fields, 8) + body


def _fields(data, e):
    """The header fields of a message, {code: value}: 4 the error's name, 5 the serial it answers."""
    out, pos = {}, 0
    while pos < len(data):
        pos += -pos % 8
        if pos + 2 > len(data):
            break
        code, n = data[pos], data[pos + 1]
        sig = data[pos + 2:pos + 2 + n]
        pos += 3 + n
        if sig in (b"s", b"o"):
            pos += -pos % 4
            (length,) = struct.unpack_from(e + "I", data, pos)
            out[code] = data[pos + 4:pos + 4 + length].decode("utf-8", "replace")
            pos += 5 + length
        elif sig == b"u":
            pos += -pos % 4
            (out[code],) = struct.unpack_from(e + "I", data, pos)
            pos += 4
        elif sig == b"g":
            out[code] = data[pos + 1:pos + 1 + data[pos]].decode("ascii", "replace")
            pos += 2 + data[pos]
        else:
            break                               # a kind no answer to these calls has
    return out


class _Bus:
    """A connection to a D-Bus bus, with as much of the protocol as a method call with string and uint32
    arguments takes, answered with a uint32 or a file descriptor.  (Qt's D-Bus module is at hand, and PySide6
    6.12 cannot give a call an argument of the type uint32, which the session managers' Inhibit takes; no other
    D-Bus library is a requirement of Nova.)"""

    def __init__(self, address, timeout=2.0):
        self.s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.s.settimeout(timeout)
        self.fds, self.serial, self.e = [], 0, "<"
        try:
            self.s.connect(_socket_of(address))
            self.s.sendall(b"\0AUTH EXTERNAL " + str(os.getuid()).encode().hex().encode() + b"\r\n")
            if not self._line().startswith(b"OK"):
                raise OSError("the bus did not take the login")
            self.s.sendall(b"NEGOTIATE_UNIX_FD\r\n")
            self._line()                        # AGREE_UNIX_FD; after an ERROR no descriptor would come
            self.s.sendall(b"BEGIN\r\n")
            self.call("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "Hello")
        except BaseException:
            self.close()
            raise

    def _line(self):
        line = b""
        while not line.endswith(b"\r\n"):
            c = self.s.recv(1)
            if not c:
                raise OSError("the bus closed the connection")
            line += c
        return line

    def _recv(self, n):
        data = b""
        while len(data) < n:
            part, fds, _, _ = socket.recv_fds(self.s, n - len(data), 4)
            self.fds += fds
            if not part:
                raise OSError("the bus closed the connection")
            data += part
        return data

    def call(self, dest, path, iface, member, sig="", args=()):
        """The body of the answer; OSError with the error's name when the bus or the service says no."""
        self.serial += 1
        self.s.sendall(_call_bytes(self.serial, dest, path, iface, member, sig, args))
        while True:
            head = self._recv(16)
            self.e = "<" if head[:1] == b"l" else ">"
            body_len, _, fields_len = struct.unpack(self.e + "III", head[4:])
            fields = _fields(self._recv(fields_len + -fields_len % 8)[:fields_len], self.e)
            body = self._recv(body_len)
            if fields.get(5) != self.serial:
                continue                        # a signal (NameAcquired after Hello), not the answer
            if head[1] == 3:
                raise OSError(fields.get(4, "refused"))
            return body

    def uint(self, body):
        return struct.unpack_from(self.e + "I", body)[0]

    def text(self, body):
        return body[4:4 + self.uint(body)].decode("utf-8", "replace")

    def close(self):
        for fd in self.fds:
            try:
                os.close(fd)
            except OSError:
                pass
        self.fds = []
        self.s.close()


def _locks(body, e):
    """logind's ListInhibitors, a(ssssuu): [(what, who, why, mode, uid, pid)]."""
    (size,) = struct.unpack_from(e + "I", body)
    pos, out = 8, []
    while pos < 8 + size:
        pos += -pos % 8
        row = []
        for _ in range(4):
            pos += -pos % 4
            (n,) = struct.unpack_from(e + "I", body, pos)
            row.append(body[pos + 4:pos + 4 + n].decode("utf-8", "replace"))
            pos += 5 + n
        pos += -pos % 4
        out.append((*row, *struct.unpack_from(e + "II", body, pos)))
        pos += 8
    return out


# The desktops' own word on their automatic suspend: (service, object, interface, signature, arguments; None is
# the reason).  The first that answers is the session's; its hold lasts as long as the connection.  (MATE's session
# manager is on the bus under GNOME's name: GSM_DBUS_NAME in mate-session 1.26, 1.28 and its master.)
SESSIONS = (
    ("org.gnome.SessionManager", "/org/gnome/SessionManager", "org.gnome.SessionManager", "susu", ("nova", 0, None, 4)),
    ("org.freedesktop.PowerManagement", "/org/freedesktop/PowerManagement/Inhibit",
     "org.freedesktop.PowerManagement.Inhibit", "ss", ("Nova", None)),
)
_BUS_ERRORS = (OSError, struct.error, IndexError, ValueError)
_LOGIND = ("org.freedesktop.login1", "/org/freedesktop/login1", "org.freedesktop.login1.Manager")
_DBUS = ("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus")
_KDE = "org.kde.Solid.PowerManagement.PolicyAgent"         # on the session bus: KDE's power daemon (top of the file)
_takes_more = set()         # the services seen to answer with a lock on Suspend or Shut Down: not asked again


def _system_bus():
    return _Bus(os.environ.get("DBUS_SYSTEM_BUS_ADDRESS") or "unix:path=/run/dbus/system_bus_socket")


def _locked_by(session, service):
    """What of the user's own a desktop service has locked in logind: "Suspend", "Shut Down", both or nothing.
    A lock of the kind "block" on sleep or shutdown, held by the service's process, with logind answering
    "challenge" (a password) where the user asks for that themselves."""
    pid = session.uint(session.call(*_DBUS, "GetConnectionUnixProcessID", "s", (service,)))
    system = _system_bus()
    try:
        held = set()
        for what, _who, _why, mode, _uid, owner in _locks(system.call(*_LOGIND, "ListInhibitors"), system.e):
            if owner == pid and mode == "block":
                held.update(what.split(":"))
        return [word for lock, can, word in (("sleep", "CanSuspend", "Suspend"), ("shutdown", "CanPowerOff", "Shut Down"))
                if lock in held and system.text(system.call(*_LOGIND, can)) == "challenge"]
    finally:
        system.close()


def _linux_hold(reason):
    names, releases, said, session = [], [], [], []

    def logind():
        try:
            bus = _system_bus()
            try:
                body = bus.call(*_LOGIND, "Inhibit", "ssss", ("idle", "Nova", reason, "block"))
                fd = bus.fds.pop(bus.uint(body))    # the lock is this descriptor, for as long as it is open
                names.insert(0, "logind")
                releases.append(lambda: os.close(fd))
            finally:
                bus.close()
        except _BUS_ERRORS as e:
            said.insert(0, f"logind: {e or type(e).__name__}")

    bus, kde = None, False
    try:
        bus = _Bus(os.environ.get("DBUS_SESSION_BUS_ADDRESS") or f"unix:path=/run/user/{os.getuid()}/bus")
    except _BUS_ERRORS as e:
        lost = f"the session bus: {e or type(e).__name__}"
    else:
        try:
            kde = bool(bus.uint(bus.call(*_DBUS, "NameHasOwner", "s", (_KDE,))))
        except _BUS_ERRORS:
            pass
    if not kde:
        logind()
    if bus is None:
        said.append(lost)
    else:
        try:
            for service, obj, iface, sig, args in SESSIONS:
                if service in _takes_more:
                    said.append(f"{service} locks Suspend or Shut Down for it")
                    break
                try:
                    bus.call(service, obj, iface, "Inhibit", sig, tuple(reason if a is None else a for a in args))
                except OSError as e:
                    if isinstance(e, TimeoutError):
                        raise
                    continue                    # the desktop of that name is not this one
                names.append(service)
                releases.append(bus.close)
                session.append((bus, service))
                break
            else:
                said.append("no session manager on the session bus")
        except _BUS_ERRORS as e:
            said.append(f"the session bus: {e or type(e).__name__}")
        finally:
            if not session:
                bus.close()
    if kde and not session:
        logind()                                # KDE's daemon took nothing: logind's lock, which it does read
    if not names:
        raise OSError("; ".join(said))

    def check():
        """A moment after the request: the line for the log when the desktop was given its request back."""
        if not session:
            return None
        bus, service = session.pop()
        try:
            locked = _locked_by(bus, service)
        except _BUS_ERRORS:
            return None
        if not locked:
            return None
        bus.close()
        _takes_more.add(service)
        return (f"{service} answered by locking {' and '.join(locked)} in logind, for its own user too (the menu's "
                f"would ask for a password while a camera records): the request was taken back and the menu is as it "
                f"was. This desktop's own automatic suspend is not held off: that stays its power setting"
                + ("" if "logind" in names else "; nothing else here could be asked"))
    return names, releases, check


def _hold(reason):
    """(who was asked, what gives it back, a second look to take a moment later or None); OSError when nothing
    on this system could be asked."""
    if MAC:
        return _mac_hold(reason)
    if WINDOWS:
        return _windows_hold(reason)
    if LINUX:
        return _linux_hold(reason)
    raise OSError("no way is known on this system")


class KeepAwake:
    """`set(True)` while something records or streams, `set(False)` when nothing does; a line in the log each time
    the computer is asked and each time it is let go."""

    def __init__(self, name=""):
        self.name = name
        self._on = False
        self._releases = None
        self._check = None

    def held(self):
        return self._releases is not None

    def set(self, on):
        """True when the computer has just been asked: check() is to be called a moment later."""
        on = bool(on)
        if on == self._on:
            return False
        self._on = on
        if on:
            if not wanted():
                return False
            try:
                names, self._releases, self._check = _hold(f"Nova: {self.name or 'a camera'} is recording or streaming")
            except Exception as e:
                logging.info(f"[Awake] this computer could not be asked to stay awake while {self.name or 'the camera'} "
                             f"records or streams ({e}): if it goes to sleep by itself, that stops with it")
                return False
            logging.info(f"[Awake] recording or streaming: this computer is kept from going to sleep by itself "
                         f"({', '.join(names)}); the lid and the menu's Sleep sleep it as before")
            return self._check is not None
        if self._releases is not None:
            releases, self._releases, self._check = self._releases, None, None
            for release in releases:
                try:
                    release()
                except Exception as e:
                    logging.debug(f"[Awake] giving it back: {e}")
            logging.info("[Awake] no recording and no stream: the computer may go to sleep by itself again")
        return False

    def check(self):
        """The second look at what was asked (see the top of the file); a line in the log when it changed something."""
        check, self._check = self._check, None
        if check is None or self._releases is None:
            return
        try:
            line = check()
        except Exception as e:
            logging.debug(f"[Awake] the second look: {e}")
            return
        if line:
            logging.info(f"[Awake] {line}")
