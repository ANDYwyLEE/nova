"""awake.py: the computer is asked to stay awake while something records or streams, and let go after."""
import logging
import os
import shutil
import signal
import subprocess
import sys
import time

import pytest

import awake
import util

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WINDOWS = os.name == "nt"


@pytest.fixture
def asked(monkeypatch):
    """awake._hold replaced: the list of reasons it was asked with, and of what was given back."""
    monkeypatch.delenv("NOVA_KEEP_AWAKE", raising=False)
    log = {"held": [], "released": []}

    def hold(reason):
        log["held"].append(reason)
        return ["a stand-in"], [lambda: log["released"].append(reason)], log.get("check")
    monkeypatch.setattr(awake, "_hold", hold)
    return log


# ---------------------------------------------------------------- when it is asked for

def test_it_is_asked_once_and_given_back_once(asked, caplog):
    caplog.set_level(logging.INFO)
    k = awake.KeepAwake("lounge")
    assert not k.held()
    k.set(True); k.set(True); k.set(1)
    assert asked["held"] == ["Nova: lounge is recording or streaming"] and k.held()
    k.set(False); k.set(False)
    assert asked["released"] == asked["held"] and not k.held()
    k.set(True)
    assert len(asked["held"]) == 2 and k.held()
    lines = [r.getMessage() for r in caplog.records]
    assert sum("kept from going to sleep by itself (a stand-in)" in l for l in lines) == 2
    assert sum("may go to sleep by itself again" in l for l in lines) == 1


def test_the_second_look_is_taken_once_and_only_while_held(asked, caplog):
    caplog.set_level(logging.INFO)
    looks = []
    asked["check"] = lambda: looks.append(1) or "the desktop was given its request back"
    k = awake.KeepAwake("lounge")
    assert k.set(True) is True                               # the caller's cue for check()
    assert k.set(True) is False
    k.check(); k.check()
    assert looks == [1] and k.held()
    assert [r.getMessage() for r in caplog.records][-1] == "[Awake] the desktop was given its request back"
    k.set(False)
    assert k.set(True) is True
    k.set(False)
    k.check()                                                # too late: nothing is held any more
    assert looks == [1]
    asked["check"] = None
    assert k.set(True) is False                              # macOS, Windows: nothing to look at again


@pytest.mark.parametrize("no", ["0", "no", "off", "False", " 0 "])
def test_nova_keep_awake_0_leaves_the_computer_alone(asked, monkeypatch, no):
    monkeypatch.setenv("NOVA_KEEP_AWAKE", no)
    k = awake.KeepAwake("lounge")
    k.set(True)
    assert asked["held"] == [] and not k.held()
    k.set(False)
    assert asked["released"] == []
    assert awake.wanted({}) and awake.wanted({"NOVA_KEEP_AWAKE": "1"}) and not awake.wanted({"NOVA_KEEP_AWAKE": no})


def test_a_system_that_cannot_be_asked_is_one_line_and_the_recording_goes_on(monkeypatch, caplog):
    monkeypatch.delenv("NOVA_KEEP_AWAKE", raising=False)
    caplog.set_level(logging.INFO)

    def hold(reason):
        raise OSError("logind: [Errno 2] No such file or directory; the session bus: no such socket")
    monkeypatch.setattr(awake, "_hold", hold)
    k = awake.KeepAwake("lounge")
    k.set(True); k.set(True)
    assert not k.held()
    lines = [r.getMessage() for r in caplog.records]
    assert len(lines) == 1 and "could not be asked to stay awake while lounge records or streams (logind:" in lines[0]
    k.set(False)                                             # nothing to give back, and no line about it
    assert len(caplog.records) == 1


def test_a_camera_asks_while_it_records_or_streams(asked, qapp, monkeypatch):
    """NovaCore: the recorder's and the streamer's switches are what the computer is held awake by."""
    import novacore
    core = novacore.NovaCore("rtsp://127.0.0.1:9/none", 0, False, None, True, False, None, False, "Front door", None, None,
                    None, None, None)
    on = {"rec": False, "stream": False}
    core.recorder.is_on = lambda: on["rec"]
    core.streamer.is_on = lambda: on["stream"]
    looks = []
    asked["check"] = lambda: looks.append(1)
    monkeypatch.setattr(novacore, "AWAKE_CHECK_MS", 0)
    core._bt_stat(False)
    assert asked["held"] == []
    on["rec"] = True
    core._bt_stat(True)
    assert asked["held"] == ["Nova: Front door is recording or streaming"] and looks == []
    qapp.processEvents()
    assert looks == [1]                                      # the second look, a moment after the request
    on["stream"] = True
    core._bt_stat(True)
    on["rec"] = False
    core._bt_stat(False)                                     # the stream is still on
    assert asked["released"] == [] and core.awake.held()
    on["stream"] = False
    core._bt_stat(False)
    assert len(asked["released"]) == 1 and not core.awake.held()
    on["rec"] = True
    core._bt_stat(True)
    core.recorder.close = core.streamer.close = core.audio.close = lambda: None
    core.vid_worker.stop = lambda: True
    core.stop()                                              # a camera that ends gives it back
    assert len(asked["released"]) == 2 and not core.awake.held()


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


# ---------------------------------------------------------------- Linux: the bus

def test_the_socket_in_a_bus_address():
    assert awake._socket_of("unix:path=/run/user/1000/bus") == "/run/user/1000/bus"
    assert awake._socket_of("unix:path=/tmp/a%20b,guid=0123") == "/tmp/a b"
    assert awake._socket_of("tcp:host=x,port=1;unix:abstract=/tmp/dbus-Xy,guid=ab") == "\0/tmp/dbus-Xy"
    with pytest.raises(OSError):
        awake._socket_of("tcp:host=localhost,port=4000")


def test_a_call_as_the_bus_reads_it():
    """The bytes of org.gnome.SessionManager.Inhibit("nova", 0, "r", 4) against the D-Bus specification's layout."""
    b = awake._call_bytes(7, "org.gnome.SessionManager", "/org/gnome/SessionManager", "org.gnome.SessionManager",
                          "Inhibit", "susu", ("nova", 0, "r", 4))
    assert b[:4] == b"l\x01\x02\x01"                         # little-endian, METHOD_CALL, NO_AUTO_START, version 1
    body_len, serial, fields_len = (int.from_bytes(b[i:i + 4], "little") for i in (4, 8, 12))
    assert serial == 7
    start = 16 + fields_len + -fields_len % 8
    assert len(b) == start + body_len and start % 8 == 0
    assert awake._fields(b[16:16 + fields_len], "<") == {
        1: "/org/gnome/SessionManager", 2: "org.gnome.SessionManager", 3: "Inhibit", 6: "org.gnome.SessionManager", 8: "susu"}
    assert b[start:] == (b"\x04\0\0\0nova\0" + b"\0\0\0" + b"\0\0\0\0" + b"\x01\0\0\0r\0" + b"\0\0" + b"\x04\0\0\0")
    hello = awake._call_bytes(1, "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "Hello")
    assert int.from_bytes(hello[4:8], "little") == 0 and 8 not in awake._fields(hello[16:], "<")


@pytest.fixture
def private_bus(tmp_path):
    """A dbus-daemon of the test's own (skipped where none is installed)."""
    daemon = shutil.which("dbus-daemon")
    if not util.LINUX or not daemon:
        pytest.skip("no dbus-daemon here")
    address = f"unix:path={tmp_path}/bus"
    p = subprocess.Popen([daemon, "--session", "--nofork", "--address", address], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
    try:
        deadline = time.time() + 10
        while not os.path.exists(tmp_path / "bus") and time.time() < deadline and p.poll() is None:
            time.sleep(0.05)
        if not os.path.exists(tmp_path / "bus"):
            pytest.skip("dbus-daemon did not start here")
        yield address
    finally:
        p.kill()
        p.wait()


def test_calls_on_a_real_bus(private_bus):
    """A dbus-daemon is the judge of the bytes: strings and uint32 go out, a uint32 comes back, an error has its
    name, and what a connection held is gone when the connection is."""
    name = "io.github.andywylee.nova.Test"
    bus = awake._Bus(private_bus)
    dbus = ("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus")
    assert bus.uint(bus.call(*dbus, "RequestName", "su", (name, 4))) == 1          # the primary owner
    assert bus.uint(bus.call(*dbus, "NameHasOwner", "s", (name,))) == 1
    with pytest.raises(OSError, match="org.freedesktop.DBus.Error.NameHasNoOwner"):     # and nothing is started for it
        bus.call("org.gnome.SessionManager", "/org/gnome/SessionManager", "org.gnome.SessionManager", "Inhibit",
                 "susu", ("nova", 0, "Nova: 현관 is recording or streaming", 4))
    other = awake._Bus(private_bus)
    assert other.uint(other.call(*dbus, "NameHasOwner", "s", (name,))) == 1
    bus.close()
    deadline = time.time() + 5
    while other.uint(other.call(*dbus, "NameHasOwner", "s", (name,))) and time.time() < deadline:
        time.sleep(0.05)
    assert other.uint(other.call(*dbus, "NameHasOwner", "s", (name,))) == 0
    other.close()


def test_logind_s_list_as_busctl_reads_it():
    """The system's own tool is the judge of the list read from the system bus (where there is logind)."""
    import shlex
    if not util.LINUX or not shutil.which("busctl"):
        pytest.skip("no busctl here")
    for _ in range(3):                                       # the list may change between the two readings
        try:
            bus = awake._system_bus()
            try:
                mine = awake._locks(bus.call(*awake._LOGIND, "ListInhibitors"), bus.e)
            finally:
                bus.close()
        except OSError as e:
            pytest.skip(f"no logind on a system bus here: {e}")
        out = subprocess.run(["busctl", "call", *awake._LOGIND, "ListInhibitors"], capture_output=True, text=True)
        if out.returncode:
            pytest.skip("busctl cannot ask logind here")
        words = shlex.split(out.stdout)
        assert words[0] == "a(ssssuu)"
        theirs = [(*words[i:i + 4], int(words[i + 4]), int(words[i + 5])) for i in range(2, len(words), 6)]
        if mine == theirs:
            break
    assert mine == theirs and len(theirs) == int(words[1])


class FakeBus:
    """awake._Bus for _linux_hold: `there` are the services that answer, `log` what was called and closed."""
    there, log = (), []

    def __init__(self, address, timeout=2.0):
        if "system" in address and "no-system-bus" in FakeBus.there:
            raise OSError(2, "No such file or directory")
        self.kind = "system" if "system" in address else "session"
        self.fds = [41, 42]

    e = "<"
    locks = ()                  # logind's list: (what, who, why, mode, uid, pid)
    can = {}                    # logind's CanSuspend, CanPowerOff

    def call(self, dest, path, iface, member, sig="", args=()):
        if member == "GetConnectionUnixProcessID":
            return (2393).to_bytes(4, "little")
        if member == "NameHasOwner":
            return (args[0] in FakeBus.there).to_bytes(4, "little")
        if member == "ListInhibitors":
            return _list_bytes(FakeBus.locks)
        if member in ("CanSuspend", "CanPowerOff"):
            word = FakeBus.can.get(member, "yes").encode()
            return len(word).to_bytes(4, "little") + word + b"\0"
        FakeBus.log.append((dest, member, sig, args))
        if dest not in FakeBus.there:
            raise OSError("org.freedesktop.DBus.Error.NameHasNoOwner")
        return (1).to_bytes(4, "little")                     # logind: the second descriptor; the others: a cookie

    def uint(self, body):
        return int.from_bytes(body[:4], "little")

    text = awake._Bus.text

    def close(self):
        FakeBus.log.append(("closed", self.kind, tuple(self.fds)))


def _list_bytes(rows):
    """a(ssssuu) as the D-Bus specification lays it out: the test's own writer for awake._locks to read."""
    data = b""
    for *strings, uid, pid in rows:
        data += b"\0" * (-len(data) % 8)
        for v in strings:
            data += b"\0" * (-len(data) % 4) + len(v.encode()).to_bytes(4, "little") + v.encode() + b"\0"
        data += b"\0" * (-len(data) % 4) + uid.to_bytes(4, "little") + pid.to_bytes(4, "little")
    return len(data).to_bytes(4, "little") + b"\0" * 4 + data


def test_logind_s_list_of_locks_is_read():
    rows = [("sleep", "NetworkManager", "NetworkManager needs to turn off networks", "delay", 0, 2136),
            ("shutdown:sleep", "someone", "user session inhibited", "block", 1000, 2393),
            ("idle", "Nova", "Nova: 현관 is recording or streaming", "block", 1000, 229129),
            ("sleep", "x", "", "block-weak", 1000, 7)]
    assert awake._locks(_list_bytes(rows), "<") == rows
    assert awake._locks(_list_bytes([]), "<") == []


@pytest.fixture
def fake_bus(monkeypatch):
    FakeBus.there, FakeBus.log, FakeBus.locks, FakeBus.can = (), [], (), {}
    monkeypatch.setattr(awake, "_takes_more", set())
    monkeypatch.setattr(awake, "_Bus", FakeBus)
    closed = []
    monkeypatch.setattr(awake.os, "close", closed.append)
    monkeypatch.delenv("DBUS_SYSTEM_BUS_ADDRESS", raising=False)
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/user/1000/bus")
    return closed


def test_linux_asks_logind_and_the_desktop_s_session(fake_bus):
    FakeBus.there = ("org.freedesktop.login1", "org.gnome.SessionManager")
    names, releases, check = awake._linux_hold("Nova: lounge is recording or streaming")
    assert names == ["logind", "org.gnome.SessionManager"]
    assert FakeBus.log[0] == ("org.freedesktop.login1", "Inhibit", "ssss",
                              ("idle", "Nova", "Nova: lounge is recording or streaming", "block"))
    assert FakeBus.log[1] == ("closed", "system", (41,))     # logind's lock is the descriptor, not the connection
    assert FakeBus.log[2] == ("org.gnome.SessionManager", "Inhibit", "susu",
                              ("nova", 0, "Nova: lounge is recording or streaming", 4))
    assert len(FakeBus.log) == 3 and fake_bus == []          # the session's connection stays open: it is the hold
    for release in releases:
        release()
    assert fake_bus == [42] and FakeBus.log[3][:2] == ("closed", "session")


def test_a_desktop_that_locks_the_menu_s_suspend_and_shut_down_gets_its_request_back(fake_bus):
    """Cinnamon 6.4 on systemd 259: the session manager takes "shutdown:sleep" in logind for an application's
    request not to suspend, and logind then asks the user for a password at Shut Down."""
    FakeBus.there = ("org.freedesktop.login1", "org.gnome.SessionManager")
    mine = ("idle", "Nova", "r", "block", 1000, 229129)
    FakeBus.locks = (mine, ("shutdown:sleep", "someone", "user session inhibited", "block", 1000, 2393))
    FakeBus.can = {"CanSuspend": "no", "CanPowerOff": "challenge"}      # a PC that cannot suspend at all
    names, releases, check = awake._linux_hold("r")
    assert names == ["logind", "org.gnome.SessionManager"]
    line = check()
    assert line.startswith("org.gnome.SessionManager answered by locking Shut Down in logind") and "taken back" in line
    assert FakeBus.log[-1][:2] == ("closed", "session") and fake_bus == []        # logind's own lock stays
    assert check() is None                                   # one look
    # the next camera of this process does not ask that desktop again
    FakeBus.log = []
    names, releases, check = awake._linux_hold("r")
    assert names == ["logind"] and check() is None
    assert [c[0] for c in FakeBus.log if c[1] == "Inhibit"] == ["org.freedesktop.login1"]
    # both in the menu: a laptop
    awake._takes_more.clear()
    FakeBus.can = {"CanSuspend": "challenge", "CanPowerOff": "challenge"}
    assert "locking Suspend and Shut Down in logind" in awake._linux_hold("r")[2]()


@pytest.mark.parametrize("locks, can", [
    ((("sleep", "someone", "user session inhibited", "block-weak", 1000, 2393),), {"CanSuspend": "yes"}),      # GNOME 50
    ((("shutdown:sleep", "someone", "user session inhibited", "block", 1000, 2393),), {}),         # systemd before 257
    ((("shutdown:sleep", "other", "an update is installed", "block", 0, 99),), {"CanPowerOff": "challenge"}),  # not its lock
    ((("sleep", "someone", "x", "delay", 1000, 2393),), {"CanSuspend": "challenge"}),          # an ssh login asks: no lock
])
def test_a_desktop_that_leaves_the_menu_alone_keeps_the_request(fake_bus, locks, can):
    FakeBus.there = ("org.freedesktop.login1", "org.gnome.SessionManager")
    FakeBus.locks, FakeBus.can = locks, can
    names, releases, check = awake._linux_hold("r")
    assert check() is None and awake._takes_more == set()
    assert not any(c[0] == "closed" and c[1] == "session" for c in FakeBus.log)


def test_linux_kde_and_xfce_are_asked_where_no_session_manager_answers(fake_bus):
    FakeBus.there = ("org.freedesktop.login1", "org.freedesktop.PowerManagement")
    names, releases, check = awake._linux_hold("r")
    assert names == ["logind", "org.freedesktop.PowerManagement"]
    assert [c[0] for c in FakeBus.log if c[0].startswith("org.") and c[1] == "Inhibit"] == [
        "org.freedesktop.login1", "org.gnome.SessionManager", "org.freedesktop.PowerManagement"]
    assert FakeBus.log[-1] == ("org.freedesktop.PowerManagement", "Inhibit", "ss", ("Nova", "r"))


def test_on_kde_only_the_desktop_is_asked(fake_bus):
    """Plasma 6.6 lists logind's "idle" lock among its own requests and keeps the display on for it; its own
    answer holds off the sleep alone (seen in a virtual machine that slept and darkened by itself, 2026-12-06)."""
    FakeBus.there = ("org.freedesktop.login1", "org.freedesktop.PowerManagement", awake._KDE)
    names, releases, check = awake._linux_hold("r")
    assert names == ["org.freedesktop.PowerManagement"] and len(releases) == 1
    assert [c[0] for c in FakeBus.log if c[1] == "Inhibit"] == ["org.gnome.SessionManager", "org.freedesktop.PowerManagement"]
    assert check() is None
    # its daemon is there and takes nothing: logind's lock, which that daemon reads, is better than none
    FakeBus.there, FakeBus.log = ("org.freedesktop.login1", awake._KDE), []
    names, releases, check = awake._linux_hold("r")
    assert names == ["logind"] and len(releases) == 1
    assert [c[0] for c in FakeBus.log if c[1] == "Inhibit"][-1] == "org.freedesktop.login1"
    # and with neither, the two reasons in their old order
    FakeBus.there = ("no-system-bus", awake._KDE)
    with pytest.raises(OSError, match="logind: .*No such file.*; no session manager on the session bus"):
        awake._linux_hold("r")


def test_linux_without_a_desktop_holds_logind_s_alone_and_without_anything_says_so(fake_bus):
    FakeBus.there = ("org.freedesktop.login1",)
    names, releases, check = awake._linux_hold("r")
    assert names == ["logind"] and len(releases) == 1 and check() is None
    assert FakeBus.log[-1][:2] == ("closed", "session")      # a session bus nobody answered on is not kept
    FakeBus.there, FakeBus.log = ("no-system-bus", "org.freedesktop.PowerManagement"), []
    names, releases, check = awake._linux_hold("r")
    assert names == ["org.freedesktop.PowerManagement"] and len(releases) == 1
    FakeBus.there = ("no-system-bus",)
    with pytest.raises(OSError, match="logind: .*No such file.*; no session manager on the session bus"):
        awake._linux_hold("r")


# ---------------------------------------------------------------- the real thing, on the system the tests run on

def _system_list():
    """What this system lists as holding it awake (None where it cannot be read)."""
    if util.MAC:
        cmd = ["pmset", "-g", "assertions"]
    elif WINDOWS:
        cmd = ["powercfg", "/requests"]
    elif util.LINUX and shutil.which("systemd-inhibit"):
        cmd = ["systemd-inhibit", "--list", "--no-pager"]
    else:
        return None
    try:
        out = subprocess.run(cmd, capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode:
        return None                                          # powercfg /requests is for administrators
    return out.stdout.decode("utf-8", "replace") + out.stdout.decode("mbcs" if WINDOWS else "utf-8", "replace")


def _listed(word, wanted, seconds=5):
    """True: `word` is (or is not, as wanted) in the system's list; None: the list cannot be read here."""
    deadline = time.time() + seconds
    while True:
        text = _system_list()
        if text is None:
            return None
        if (word in text) == wanted or time.time() > deadline:
            return (word in text) == wanted
        time.sleep(0.2)


UNREAD = "asked and let go without an error, but the system's list cannot be read here to see it (powercfg /requests is for administrators)"


def test_this_system_is_asked_and_let_go(monkeypatch):
    monkeypatch.delenv("NOVA_KEEP_AWAKE", raising=False)
    word = f"awake-test-{os.getpid()}"
    try:
        names, releases, _check = awake._hold(f"Nova: {word} is recording or streaming")
    except OSError as e:
        if util.MAC or WINDOWS:
            raise
        pytest.skip(f"nothing to ask here: {e}")             # a container: no logind, no session
    try:
        assert names and releases
        if util.LINUX and "logind" not in names:
            return                                           # the session's hold has no list to read here
        seen = _listed(word, True)
        assert seen is not False, _system_list()
    finally:
        for release in releases:
            release()
    assert _listed(word, False) is not False, _system_list()
    if seen is None:
        pytest.skip(UNREAD)


def test_a_recording_nova_holds_the_computer_awake_and_lets_go_at_its_end(test_clip, tmp_path):
    """End to end: `nova.py --headless -r` is in the system's list while it runs, and out of it after."""
    word = f"awake-e2e-{os.getpid()}"
    cmd = [sys.executable, "-u", os.path.join(ROOT, "nova.py"), "--headless", "-r", "-i", str(test_clip), "-n", word,
           "--recording-dir", str(tmp_path / "rec"), "-e", "libx264", "--ffmpeg", "-preset ultrafast", "-l", "INFO"]
    kw = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if WINDOWS else {}
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", PYTHONPATH=ROOT)
    env.pop("NOVA_KEEP_AWAKE", None)
    log = tmp_path / "nova.log"
    with open(log, "wb") as f:
        p = subprocess.Popen(cmd, cwd=ROOT, env=env, stdout=f, stderr=subprocess.STDOUT, **kw)
    try:
        deadline = time.time() + 40
        text = ""
        while time.time() < deadline and p.poll() is None and "[Awake]" not in text:
            time.sleep(0.2)
            text = log.read_text(encoding="utf-8", errors="replace")
        assert "[Awake]" in text, text
        kept = "is kept from going to sleep by itself" in text
        assert kept or "could not be asked to stay awake" in text, text
        if util.MAC or WINDOWS:
            assert kept, text
        seen = True
        if kept and not (util.LINUX and "(logind" not in text):
            seen = _listed(word, True)
            assert seen is not False, (_system_list(), text)
        p.send_signal(signal.CTRL_BREAK_EVENT if WINDOWS else signal.SIGINT)
        try:
            p.wait(30)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
    finally:
        if p.poll() is None:
            p.kill()
            p.wait()
    text = log.read_text(encoding="utf-8", errors="replace")
    assert "Traceback" not in text, text
    if kept and not WINDOWS:                                 # Ctrl+Break on Windows ends the process without the line
        assert "may go to sleep by itself again" in text, text
    assert _listed(word, False) is not False, _system_list()
    if seen is None:
        pytest.skip(UNREAD)
