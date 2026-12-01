"""The launcher's pure logic: cameras.ini parsing, id/option splitting, GPU dealing, layouts."""
import hashlib
import os
import json
import sys

import pytest

import cams

INI = """\
[defaults]
opts = --opengl -f 30 -l ERROR
python = PYTHON_EXE
stagger = 0

[env]
NOVA_TIMEOUT = 5000000
NOVA_GPU_DEVICES = 0,1

[a]
url = rtsp://admin:pw@10.0.0.1:554/s

[b]
name = Camera B
url = rtsp://10.0.0.2:554/user=x&password=%41$y&channel=1
opts = -r --gpu 1

[c]
url = rtsp://admin:pw@10.0.0.3:554/s
enabled = no

[d]
url = rtsp://admin:pw@10.0.0.4:554/s

[nourl]
name = forgotten
""".replace("PYTHON_EXE", sys.executable)      # an absolute path on every OS


@pytest.fixture
def cfg(tmp_path):
    p = tmp_path / "cameras.ini"
    p.write_text(INI, encoding="utf-8")
    return cams.load(str(p))


def test_load(tmp_path, capsys):
    p = tmp_path / "cameras.ini"
    p.write_text(INI, encoding="utf-8")
    defaults, env, cs = cams.load(str(p))
    assert [c.id for c in cs] == ["a", "b", "c", "d"]            # [nourl] skipped with a warning
    assert "no url" in capsys.readouterr().err
    assert env["NOVA_TIMEOUT"] == "5000000"                       # key case preserved
    assert "%41$y" in cs[1].url                                   # no interpolation of % and $
    assert cs[0].name == "a" and cs[1].name == "Camera B"
    assert [c.enabled for c in cs] == [True, True, False, True]
    assert cams.python_exe(defaults) == sys.executable
    assert defaults.get("stagger") == "0"


def test_missing_ini_exits(tmp_path):
    with pytest.raises(SystemExit):
        cams.load(str(tmp_path / "nope.ini"))


def test_select(cfg):
    _, _, cs = cfg
    assert [c.id for c in cams.select(cs, [], only_enabled=True)] == ["a", "b", "d"]
    assert [c.id for c in cams.select(cs, ["c"], only_enabled=True)] == ["c"]   # by id, even if disabled
    with pytest.raises(SystemExit):
        cams.select(cs, ["zzz"], only_enabled=False)


def test_command_and_mode(cfg):
    defaults, env, cs = cfg
    a, b = cs[0], cs[1]
    argv = cams.command(a, defaults, ["-t", "rtmp://x/live2/k"])
    assert argv[:2] == [sys.executable, "-u"] and argv[2].endswith("nova.py")
    assert argv[3:7] == ["--opengl", "-f", "30", "-l"]
    assert argv[-6:] == ["-n", "a", "-i", a.url, "-t", "rtmp://x/live2/k"]
    assert cams.mode_of(argv) == "window+stream"
    assert cams.mode_of(cams.command(a, defaults, [])) == "window"
    assert cams.mode_of(cams.command(a, defaults, [], record=True)) == "headless+rec"
    assert cams.mode_of(cams.command(b, defaults, [])) == "window+rec"
    assert cams.mode_of(cams.command(a, defaults, ["--headless"])) == "headless"     # refused by start


def test_gpu_dealing(cfg, monkeypatch):
    monkeypatch.delenv("NOVA_GPU_DEVICES", raising=False)     # the launcher falls back to it
    defaults, env, cs = cfg
    a, b, c, d = cs
    assert cams.gpu_list(env) == ["0", "1"]
    assert cams.gpu_list({"NOVA_GPU_DEVICES": "x"}) == []
    plan = {cam.id: cams.assign_gpu(cam, cs, env, cams.command(cam, defaults, [])) for cam in cs}
    assert plan == {"a": "0", "b": "1", "c": "0", "d": "0"}       # a,b,d dealt in order; b pinned; c by file order
    assert cams.assign_gpu(a, cs, env, cams.command(a, defaults, ["--gpu=1"])) == "1"
    assert cams.assign_gpu(a, cs, {"NOVA_GPU_DEVICES": "0"}, cams.command(a, defaults, [])) is None
    assert cams.assign_gpu(a, cs, {}, cams.command(a, defaults, [])) is None
    e = cams.process_env({"NOVA_GPU_DEVICES": "0,1"}, "1")
    assert e["NOVA_GPU_DEVICES"] == "1"


def test_split_ids_and_take_option():
    assert cams.split_ids(["a", "b", "-r", "-t", "x"]) == (["a", "b"], ["-r", "-t", "x"])
    assert cams.split_ids(["--", "a"]) == ([], ["a"])
    assert cams.split_ids([]) == ([], [])
    extra = ["-r", "--layout", "night", "-l", "INFO"]
    assert cams.take_option(extra, "--layout")[0] == "night" and extra == ["-r", "-l", "INFO"]
    extra = ["--layout=work"]
    assert cams.take_option(extra, "--layout")[0] == "work" and extra == []
    assert cams.take_option(["-r"], "--layout") == (None, None)


def test_layouts(cfg, tmp_path, monkeypatch):
    defaults, env, cs = cfg
    monkeypatch.setattr(cams, "LAYOUTS", str(tmp_path / "layouts"))
    with pytest.raises(SystemExit):
        cams.layout_path("bad/name")
    assert cams.layout_path("work-1.v2").endswith("work-1.v2.json")
    with pytest.raises(SystemExit):
        cams.load_layout("missing")
    (tmp_path / "layouts").mkdir()
    (tmp_path / "layouts" / "night.json").write_text(json.dumps(
        {"saved": "2026-10-11T23:00:00", "cameras": {"a": {"geometry": "1,2,3,4", "zoom": "0,0,1,1"}, "zzz": {}}}))
    lay = cams.load_layout("night")
    assert cams.layout_names() == ["night"]
    assert cams.layout_flags(lay, cs[0]) == ["--geometry", "1,2,3,4", "--zoom", "0,0,1,1"]
    assert cams.layout_flags(lay, cs[1]) == []
    argv = cams.command(cs[0], defaults, ["-l", "DEBUG"], layout=lay)
    assert argv[-6:] == ["--geometry", "1,2,3,4", "--zoom", "0,0,1,1", "-l", "DEBUG"]


def test_window_title_and_export(cfg):
    defaults, env, cs = cfg
    assert cams.window_title(" Camera B ") == "Nova - Camera B" and cams.window_title("") == "Nova"
    assert cams.re_literal("a.b (1) [x]|y") == r"a\.b \(1\) \[x\]\|y" and cams.re_literal("front-desk 2") == "front-desk 2"
    lay = {"cameras": {"a": {"geometry": "300,760,391,220", "zoom": "0,0,1,1"}, "b": {"geometry": "0,0,10,10"},
                       "c": {}, "zzz": {"geometry": "1,1,1,1"}, "d": {"geometry": "junk"}}}
    sway = cams.export_rules(lay, "work", cs, "sway")
    assert ('for_window [title="^Nova - a$"] floating enable, border none, resize set 391 220, '
            'move absolute position 300 760') in sway
    assert 'for_window [title="^Nova - Camera B$"]' in sway and sway.count("for_window") == 2
    assert "zzz" not in sway and "junk" not in sway and sway.startswith("# Nova layout 'work'")
    kwin = cams.export_rules(lay, "work", cs, "kwin")
    assert ("[nova-a]\nDescription=Nova - a\ntitle=Nova - a\ntitlematch=1\nwmclass=nova.wayland\nwmclassmatch=1\n"
            "position=300,760\npositionrule=3\n"
            "size=391,220\nsizerule=3\nnoborder=true\nnoborderrule=2\n") in kwin
    hypr = cams.export_rules(lay, "work", cs, "hyprland")
    assert hypr.startswith("-- Nova layout")
    assert ('hl.window_rule({ match = { title = "^Nova - a$" }, float = true, border_size = 0, '
            'size = {391, 220}, move = {300, 760} })') in hypr
    hl = cams.export_rules(lay, "work", cs, "hyprlang")
    assert hl.startswith("# Nova layout") and hl.count("windowrule {") == 2
    assert ("windowrule {\n    name = nova-a\n    match:title = ^Nova - a$\n    float = yes\n    move = 300 200\n"
            "    size = 391 220\n    border_size = 0\n}\n").replace("move = 300 200", "move = 300 760") in hl
    with pytest.raises(SystemExit):
        cams.export_rules(lay, "work", cs, "gnome")


def test_uptime_and_restart_groups():
    assert cams.fmt_uptime(5) == "0:00:05" and cams.fmt_uptime(26 * 3600 + 61) == "1d 2:01:01"
    pids = {"a": {"pid": 1, "mode": "window", "layout": "work"}, "b": {"pid": 2, "mode": "headless+rec+stream"},
            "c": {"pid": 3, "mode": "window+rec"}}
    assert cams.restart_groups(["a", "b", "c", "d"], pids, None) == {
        (False, "work"): ["a"], (True, None): ["b"], (False, None): ["c", "d"]}
    assert cams.restart_groups(["a", "b"], pids, "night") == {(False, "night"): ["a"], (True, None): ["b"]}
    a = cams.Args(["x"], ["-r"], "work")
    assert (a.ids, a.extra, a.layout, a.timeout, a.id) == (["x"], ["-r"], "work", None, None)
    assert cams.stop_timeout({"NOVA_TIMEOUT": "10000000"}) == 25.0       # 2 x a stalled stream's deadline
    assert cams.stop_timeout({"NOVA_TIMEOUT": "2000000"}) == 15.0
    assert cams.stop_timeout({"NOVA_TIMEOUT": "x"}) == 25.0
    assert cams.stop_timeout({"NOVA_TIMEOUT": "10000000"}, streaming=True) == 55.0   # plus a stream's connect
    a1, a2 = cams.control_address("x y"), cams.control_address("x y")
    assert a1 != a2 and " " not in os.path.basename(a1)      # unique per launch, a usable socket name


def test_url_hash_matches_the_view_key():
    import novacore
    url = "rtsp://admin:pw@10.0.0.1:554/s"
    assert cams.url_hash(url) == novacore.settings_key(url) == hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]


def test_pids_file_compat(tmp_path, monkeypatch):
    p = tmp_path / ".nova-pids.json"
    monkeypatch.setattr(cams, "PIDS", str(p))
    assert cams.read_pids() == {}
    p.write_text(json.dumps({"old": 123, "new": {"pid": 5, "mode": "window", "gpu": "1"}}))
    d = cams.read_pids()
    assert d["old"] == {"pid": 123, "mode": "?"} and d["new"]["gpu"] == "1"
    cams.write_pids(d)
    assert json.loads(p.read_text())["old"]["pid"] == 123


def test_log_tail(tmp_path, monkeypatch):
    monkeypatch.setattr(cams, "LOGDIR", str(tmp_path))
    (tmp_path / "x.log").write_text("a\n\nb\nc\nd\ne\nf\n")
    assert cams.log_tail("x", 3) == ["d", "e", "f"]
    assert cams.log_tail("missing") == []


def test_a_qt_platform_in_env_reaches_nova_py_as_novas_own(monkeypatch):
    """nova.py ignores a QT_QPA_PLATFORM the desktop exports on a Wayland session; one in cameras.ini [env] is the
    user's choice and is handed on as NOVA_QT_PLATFORM."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "wayland")            # the desktop's
    monkeypatch.delenv("NOVA_QT_PLATFORM", raising=False)
    assert "NOVA_QT_PLATFORM" not in cams.child_env({})
    e = cams.child_env({"QT_QPA_PLATFORM": "wayland"})
    assert e["NOVA_QT_PLATFORM"] == "wayland" and e["QT_QPA_PLATFORM"] == "wayland"
    assert cams.child_env({"QT_QPA_PLATFORM": "wayland", "NOVA_QT_PLATFORM": "xcb"})["NOVA_QT_PLATFORM"] == "xcb"


def test_windows_without_a_place_are_numbered_for_a_grid(cfg, tmp_path, monkeypatch):
    """Thirteen cameras started for the first time on Windows opened as one pile of 320x180 windows: nova
    start now gives every window that has no place its cell (--tile I/N); the others are not counted."""
    defaults, env, cs = cfg
    chosen = [c for c in cs if c.id in "abd"]

    class Store:
        def __init__(self, placed): self.placed = placed
        def read(self, h): return ("1,2,640,360", None) if h in self.placed else (None, "0,0,1,1")

    monkeypatch.setattr(cams, "window_settings", lambda: Store(set()))
    t = cams.tile_flags(chosen, {}, defaults, [], False, None)
    assert t == {"a": ["--tile", "1/3"], "b": ["--tile", "2/3"], "d": ["--tile", "3/3"]}
    assert cams.launch_argv(chosen[0], defaults, t["a"], "cameras.ini", "ctl")[-2:] == ["--tile", "1/3"]
    # a remembered place, a layout entry, a --geometry typed after start, a headless camera: no cell
    monkeypatch.setattr(cams, "window_settings", lambda: Store({cams.url_hash(chosen[1].url)}))
    assert cams.tile_flags(chosen, {}, defaults, [], False, None) == {"a": ["--tile", "1/2"], "d": ["--tile", "2/2"]}
    lay = {"cameras": {"a": {"geometry": "0,0,640,360"}}}
    assert cams.tile_flags(chosen, {}, defaults, [], False, lay) == {"d": ["--tile", "1/1"]}
    assert cams.tile_flags(chosen, {}, defaults, ["--geometry=-10,0,640,360"], False, None) == {}
    assert cams.tile_flags(chosen, {}, defaults, [], True, None) == {}                  # nova record
    # a camera that is already running is not started, so it takes no cell
    monkeypatch.setattr(cams, "window_settings", lambda: Store(set()))
    monkeypatch.setattr(cams, "alive", lambda pid: pid == 4242)
    assert cams.tile_flags(chosen, {"a": {"pid": 4242}}, defaults, [], False, None) == {"b": ["--tile", "1/2"], "d": ["--tile", "2/2"]}
    # without PySide6 for the launcher there is no store to ask: every window is numbered, and one that
    # has a place ignores its number
    monkeypatch.setattr(cams, "window_settings", lambda: None)
    assert len(cams.tile_flags(chosen, {}, defaults, [], False, None)) == 3


def test_a_camera_that_a_signal_ended_is_put_in_words():
    """A process ended by a signal wrote nothing into its log: `exited with code -4` was all a user saw
    of a numpy that the CPU could not run."""
    import signal
    assert cams.how_it_ended(0) == "exited with code 0" and cams.how_it_ended(1) == "exited with code 1"
    assert cams.how_it_ended(-signal.SIGTERM) == "was ended by SIGTERM"
    for code in (-signal.SIGILL, cams.ILLEGAL_INSTRUCTION):
        said = cams.how_it_ended(code)
        assert "illegal instruction" in said and "built for a newer CPU" in said and "nova doctor" in said, said
    assert cams.how_it_ended(-signal.SIGILL).startswith("was ended by SIGILL (")
    assert cams.how_it_ended(-250) == "was ended by signal 250"


def test_commands_that_need_qt_say_so_on_a_cpu_that_cannot_run_it(monkeypatch, capsys):
    """`nova record` on a CPU without SSE4.2 with the pinned PySide6: the launcher itself was ended by an
    illegal instruction when it read the window places, and printed nothing."""
    import util
    monkeypatch.setattr(util, "cpu_message", lambda wheels=None: "this CPU has no SSE4.2, and PySide6 6.12.0 is built for it")
    for cmd in ("start", "record", "run", "restart", "layout"):
        with pytest.raises(SystemExit) as e:
            cams.main([cmd])
        assert str(e.value) == "nova: this CPU has no SSE4.2, and PySide6 6.12.0 is built for it"
    assert cams.main(["-h"]) == 0 and "nova start" in capsys.readouterr().out      # what needs no Qt still answers


def test_a_mac_starts_cameras_that_answer_for_themselves():
    """macOS 15 and later take the local network from a camera when the Terminal it was started in quits:
    the launcher starts cameras through macself.py there, as the Python.app whose signature macOS can match to
    the user's "allow", and NOVA_MAC_SELF=0 keeps the old way."""
    run = ["/v/python", "-u", "/n/nova.py", "--camera", "yard"]
    copy = lambda python: ("/c/Python.app/Contents/MacOS/Python", None)
    asis = lambda python: ("", None)
    never = lambda python: (_ for _ in ()).throw(AssertionError("not to be asked"))
    assert cams.answering_for_itself(run, {}, macos=0, app=never) == (run, None)            # not a Mac
    assert cams.answering_for_itself(run, {}, macos=14, app=never) == (run, None)           # no such rule before 15
    for macos in (15, 27):
        out, why = cams.answering_for_itself(run, {}, macos=macos, app=copy)
        assert why is None and out[0] == run[0] and os.path.basename(out[1]) == "macself.py" and os.path.isfile(out[1])
        assert out[2:] == ["--venv", "/v/python", "/c/Python.app/Contents/MacOS/Python", "-u", "/n/nova.py", "--camera", "yard"]
    out, why = cams.answering_for_itself(run, {}, macos=27, app=asis)                       # a Python.app signed as itself
    assert why is None and out[2:] == run and os.path.basename(out[1]) == "macself.py"
    # no Python.app that macOS could match: answering for itself, the camera would never get a picture
    assert cams.answering_for_itself(run, {}, macos=27, app=lambda python: (None, "not a framework build")) == \
        (run, "not a framework build")
    for no in ("0", "no", "off", "False", " 0 "):
        assert cams.answering_for_itself(run, {"NOVA_MAC_SELF": no}, macos=27, app=never) == (run, None)
    assert cams.answering_for_itself(run, {"NOVA_MAC_SELF": "1"}, macos=27, app=copy)[0] != run
    assert (cams.mac_version("15.8.3"), cams.mac_version("27.0"), cams.mac_version(""), cams.mac_version("x.1")) == (15, 27, 0, 0)
    if sys.platform != "darwin":
        assert cams.mac_version() == 0 and cams.answering_for_itself(run, {}) == (run, None)
    assert "nova.py" in " ".join(cams.answering_for_itself(run, {}, macos=27, app=copy)[0])    # `alive` knows a camera by that


class _Mac:
    """A Python with a Python.app, and a codesign, for mac_python_app: what was run, what is signed how."""
    def __init__(self, tmp_path, signed="INS@1wxSBi", framework=True, sign_ok=True, exe=None):
        import plistlib
        self.base = tmp_path / "Python.framework" / "Versions" / "3.12"
        self.python = str(tmp_path / "venv" / "bin" / "python")
        self.exe = exe or self.python
        self.app = self.base / "Resources" / "Python.app"
        self.signed = {}
        self.sign_ok = sign_ok
        self.ran = []
        if framework:
            (self.app / "Contents" / "MacOS").mkdir(parents=True)
            (self.app / "Contents" / "MacOS" / "Python").write_bytes(b"binary")
            with open(self.app / "Contents" / "Info.plist", "wb") as f:
                plistlib.dump({"CFBundleIdentifier": "org.python.python", "CFBundleExecutable": "Python"}, f)
            self.signed[str(self.app)] = signed

    def run(self, argv, **kw):
        import types
        self.ran.append(argv[:5])
        if argv[0] == self.python:
            return types.SimpleNamespace(returncode=0, stdout=f"{self.exe}\n{self.base}\nPython\n", stderr="")
        if argv[:2] == ["codesign", "-dv"]:
            ident = self.signed.get(argv[2])
            if ident is None:
                return types.SimpleNamespace(returncode=1, stdout="", stderr=f"{argv[2]}: code object is not signed at all\n")
            return types.SimpleNamespace(returncode=0, stdout="", stderr=f"Executable={argv[2]}\nIdentifier={ident}\nSignature=adhoc\n")
        if argv[:4] == ["codesign", "--force", "--sign", "-"]:
            if not self.sign_ok:
                return types.SimpleNamespace(returncode=1, stdout="", stderr="error: The specified item could not be found in the keychain.\n")
            assert argv[4] == "--identifier"
            self.signed[argv[6]] = argv[5]
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")
        raise AssertionError(argv)


def test_a_mac_python_app_macos_cannot_match_is_copied_and_signed_as_itself(tmp_path):
    """MacPorts' Python.app carries the linker's signature under the name of the installer's temporary file:
    macOS lists Python as allowed and refuses the process (MacBook Pro M6, 2026-12-01).  The launcher keeps a
    copy signed under the bundle's own identifier and makes it again when the original changes."""
    mac, cache = _Mac(tmp_path), str(tmp_path / "cache")
    binary, why = cams.mac_python_app(mac.python, cache, mac.run)
    assert why is None and binary.startswith(cache) and binary.endswith(os.path.join("Python.app", "Contents", "MacOS", "Python"))
    assert open(binary, "rb").read() == b"binary"
    copy = os.path.dirname(os.path.dirname(os.path.dirname(binary)))
    assert mac.signed[copy] == "org.python.python" and mac.signed[str(mac.app)] == "INS@1wxSBi"     # the original is left alone
    signs = lambda: sum(a[:2] == ["codesign", "--force"] for a in mac.ran)
    assert signs() == 1
    assert cams.mac_python_app(mac.python, cache, mac.run) == (binary, None) and signs() == 1         # kept
    (mac.app / "Contents" / "MacOS" / "Python").write_bytes(b"a newer binary")                        # Python was upgraded
    assert cams.mac_python_app(mac.python, cache, mac.run) == (binary, None) and signs() == 2
    assert open(binary, "rb").read() == b"a newer binary"
    del mac.signed[copy]                                                                              # a copy that lost its signature
    assert cams.mac_python_app(mac.python, cache, mac.run) == (binary, None) and signs() == 3


def test_a_mac_python_app_that_fits_is_used_as_it_is_and_one_that_cannot_be_made_is_said(tmp_path):
    mac = _Mac(tmp_path, signed="org.python.python")                    # python.org's
    assert cams.mac_python_app(mac.python, str(tmp_path / "cache"), mac.run) == ("", None)
    assert not os.path.exists(tmp_path / "cache")
    mac = _Mac(tmp_path / "intel", signed=None)                         # not signed at all (MacPorts on an Intel Mac)
    binary, why = cams.mac_python_app(mac.python, str(tmp_path / "cache2"), mac.run)
    assert why is None and os.path.isfile(binary)
    mac = _Mac(tmp_path / "plain", framework=False)                     # no Python.app: nothing macOS could ask about
    binary, why = cams.mac_python_app(mac.python, str(tmp_path / "cache3"), mac.run)
    assert binary is None and "no Python.app" in why
    mac = _Mac(tmp_path / "nosign", sign_ok=False)
    binary, why = cams.mac_python_app(mac.python, str(tmp_path / "cache4"), mac.run)
    assert binary is None and "codesign did not sign" in why and "keychain" in why
    mac = _Mac(tmp_path / "wrapper", exe="/opt/local/bin/python3.12")   # [defaults] python = a script that starts Python
    binary, why = cams.mac_python_app(mac.python, str(tmp_path / "cache5"), mac.run)
    assert binary is None and "not the interpreter itself" in why
