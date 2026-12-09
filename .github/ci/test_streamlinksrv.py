#!/usr/bin/env python3
"""Offline test of streamlinksrv with the streamlink of the runner (CI, also runs locally).

A local HTTP server serves an HLS VOD (master playlist with 360p and 720p, the
segments are plain bytes: streamlink copies HLS segments without looking at
them). The daemon runs as on the box: its own start(), ForkingMixIn (threads
where there is no fork), a config file. Every request is checked by the bytes
the "player" gets: which quality, or exactly the offline clip.

No stream comes from the internet; only the plugin lookup of the "no plugin"
cases sends a request to names that do not resolve (*.invalid).

Both plugin loading modes of streamlink 8 run:
  lazy  - pip install: plugins are loaded on demand (_plugins.json)
  eager - as the OE images (no dist-info RECORD, the checksum check fails):
          all plugins are loaded at the start

usage: test_streamlinksrv.py [path of streamlinksrv]
"""
import http.server
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DAEMON = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else os.path.join(ROOT, "streamlinksrv"))
OFFLINE = os.path.join(ROOT, "offline.mp4")
FORK = hasattr(os, "fork")
SEGMENTS = 6
SLOW_SEGMENTS = 20
SLOW_DELAY = 0.5

# the daemon in a process of its own, as the init script starts it
RUNNER = r"""
import os, signal, socketserver, sys, types
path, port, logfile, config, offline, mode, plugins, action, pidfile = sys.argv[1:10]
if mode == "eager":
    # as the OE images: no valid _plugins.json, every plugin is loaded at the start
    import streamlink.session.plugins as _sp
    _sp.StreamlinkPluginsData.load = classmethod(lambda cls: None)
    from streamlink import Streamlink
    if len(Streamlink().plugins.get_loaded()) < 10:
        sys.exit("eager plugin loading did not work (streamlink changed StreamlinkPluginsData?)")
if not hasattr(os, "fork"):
    socketserver.ForkingMixIn = socketserver.ThreadingMixIn
    for _name in ("SIGTSTP", "SIGQUIT"):
        if not hasattr(signal, _name):
            setattr(signal, _name, signal.SIGINT)
src = open(path, encoding="utf-8").read()
mod = types.ModuleType("streamlinksrv")
exec(compile(src, path, "exec"), mod.__dict__)
mod.OFFLINE_CLIP = offline
mod.PORT_NUMBER = int(port)
mod.LOGFILE = logfile
mod.CONFIG_FILES = [config]
mod.PLUGINS_DIR = plugins
if action == "run":
    mod.start()
else:
    # the Daemon class as the init script uses it: start (double fork, pidfile) / stop
    getattr(mod.StreamlinkDaemon(pidfile), action)()
"""

# a sideloaded plugin with arguments: the stream of --testargs-quality from --testargs-base
TEST_PLUGIN = '''
import re
from streamlink.plugin import Plugin, pluginargument, pluginmatcher
from streamlink.stream.hls import HLSStream


@pluginmatcher(re.compile(r"https?://testargs\\.invalid/"))
@pluginargument("base", help="HLS server")
@pluginargument("quality", default="720", help="360 or 720")
@pluginargument("secret", sensitive=True, help="logged masked")
class TestArgs(Plugin):
    def _get_streams(self):
        url = f"{self.get_option('base')}/v{self.get_option('quality')}.m3u8"
        return {"live": HLSStream(self.session, url)}


__plugin__ = TestArgs
'''


def segment(quality, n):
    return (f"{quality}-{n};" * 400).encode()


class HLSHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_body(self, body, ctype):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    @staticmethod
    def media(name, count):
        lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:2", "#EXT-X-MEDIA-SEQUENCE:0",
                 "#EXT-X-PLAYLIST-TYPE:VOD"]
        for n in range(count):
            lines += ["#EXTINF:2.0,", f"seg_{name}_{n}.ts"]
        return "\n".join(lines + ["#EXT-X-ENDLIST", ""])

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/master.m3u8":
            body = "\n".join([
                "#EXTM3U",
                "#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360",
                "v360.m3u8",
                "#EXT-X-STREAM-INF:BANDWIDTH=2500000,RESOLUTION=1280x720",
                "v720.m3u8",
                ""])
            return self.send_body(body.encode(), "application/vnd.apple.mpegurl")
        if path in ("/v360.m3u8", "/v720.m3u8"):
            return self.send_body(self.media(path[2:5], SEGMENTS).encode(), "application/vnd.apple.mpegurl")
        if path == "/slow.m3u8":
            return self.send_body(self.media("slow", SLOW_SEGMENTS).encode(), "application/vnd.apple.mpegurl")
        if path.startswith("/seg_") and path.endswith(".ts"):
            name, n = path[5:-3].split("_")
            if name == "slow":
                time.sleep(SLOW_DELAY)
            return self.send_body(segment(name, int(n)), "video/mp2t")
        self.send_error(404)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def runner_args(tmp, mode, port, logfile, action="run", pidfile="-"):
    return [sys.executable, "-c", RUNNER, DAEMON, str(port), logfile, os.path.join(tmp, "config"), OFFLINE, mode,
            os.path.join(tmp, "plugins"), action, pidfile]


def wait_port(port, proc=None, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc and proc.poll() is not None:
            return False
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return True
        except OSError:
            time.sleep(0.2)
    return False


class Daemon:
    def __init__(self, tmp, mode, port=None):
        self.port = port or free_port()
        self.logfile = os.path.join(tmp, f"streamlinksrv-{mode}.log")
        # stderr into a file: a pipe nobody reads could fill and block the daemon
        self.errfile = open(os.path.join(tmp, f"stderr-{mode}-{self.port}.txt"), "w+")
        self.proc = subprocess.Popen(runner_args(tmp, mode, self.port, self.logfile),
                                     stdout=subprocess.DEVNULL, stderr=self.errfile)
        if not wait_port(self.port, self.proc):
            self.stop()
            self.errfile.seek(0)
            raise RuntimeError(f"daemon did not start: {self.errfile.read()[-2000:]}")

    def get(self, path, timeout=60, method="GET", limit=None):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/{path}", method=method)

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args):
                return None

        opener = urllib.request.build_opener(NoRedirect)
        try:
            with opener.open(req, timeout=timeout) as r:
                return r.status, r.read(limit) if limit else r.read()
        except urllib.error.HTTPError as err:
            return err.code, b""

    def log(self):
        try:
            with open(self.logfile, encoding="utf-8", errors="replace") as f:
                return f.read()
        except OSError:
            return ""

    def stop(self):
        if self.proc.poll() is None:
            if FORK:
                self.proc.send_signal(signal.SIGTERM)  # as the init script stop
            else:
                self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.errfile.close()
        return self.proc.returncode


RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append(ok)
    result = "PASS" if ok else "FAIL"
    detail = " - " + detail if detail else ""
    print(f"{result} {name}{detail}", flush=True)


def quality_of(body):
    """The quality of the stream bytes, "offline" for the offline clip."""
    if body == OFFLINE_DATA:
        return "offline"
    for q in ("360", "720", "slow"):
        if body.startswith(segment(q, 0)[:8]):
            return q
    return "?"


def stream_tests(tmp, mode, hls):
    d = Daemon(tmp, mode)
    plugin_url = "https://testargs.invalid/channel --testargs-base " + hls.rsplit("/", 1)[0]
    try:
        full = b"".join(segment("720", n) for n in range(SEGMENTS))
        cases = [
            # name, request path, expected quality, log line
            ("default quality = best", hls, "720", "Opening stream: 720p"),
            ("hls:// prefix", "hls://" + hls, "720", "Opening stream: 720p"),
            ("q=360p", "q=360p/" + hls, "360", "Opening stream: 360p"),
            ("q= list, first match", "q=1080p,360p/" + hls, "360", "Opening stream: 360p"),
            ("q= unknown -> best", "q=999p/" + hls, "720", "could not be found, using '720p'"),
            ("--default-stream in the URL", hls + " --default-stream 360p", "360", "Opening stream: 360p"),
            ("URL option: forbidden (config only)", hls + " --logfile /tmp/x", "720", "ignored in the URL"),
            ("URL option: abbreviated forbidden", hls + " --logf /tmp/x", "720", "ignored in the URL"),
            ("URL option: @file", hls + " --stream-timeout 30 @/etc/passwd", "720", "ignored in the URL"),
            ("URL option: open quote", hls + ' --http-header "x', "offline", "No closing quotation"),
            ("file:// URL", "file:///etc/passwd", "offline", "No plugin can handle URL"),
            ("hls:// to a file:// playlist", "hls://file:///etc/passwd", "offline", ""),
            ("no plugin", "https://invalid.invalid/", "offline", "No plugin can handle URL"),
            ("q= without /", "q=360p", "offline", "No plugin can handle URL"),
            ("404 playlist", hls.replace("master", "missing"), "offline", ""),
            ("URL option: --loglevel (config only)", hls + " --loglevel none", "720", "Opening stream: 720p"),
            ("URL option: -l short form", hls + " -lnone", "720", "Opening stream: 720p"),
            ("URL option: merged short options", hls + " -4lnone", "720", "Opening stream: 720p"),
            ("URL option: --ringbuffer-size", hls + " --ringbuffer-size 3000M", "720", "ignored in the URL"),
            ("control characters in the URL", hls + "\nfake line", "offline", "control characters in the URL"),
            # sideloaded plugin with arguments: config.testargs sets quality 360, the URL gives the server
            ("plugin options: config.<plugin>", plugin_url, "360", "Found matching plugin testargs"),
            ("plugin options: URL wins over config.<plugin>", plugin_url + " --testargs-quality 720", "720",
             "Found matching plugin testargs"),
            ("plugin options: secret not in the log", plugin_url + " --testargs-secret TOPSECRET42", "360",
             "Found matching plugin testargs"),
        ]
        for name, path, expect, logline in cases:
            before = len(d.log())
            status, body = d.get(urllib.parse.quote(path, safe=":/?=&@,"))
            log = d.log()[before:]
            got = quality_of(body)
            ok = status == 200 and got == expect and (not logline or logline in log)
            if ok and expect == "720" and name.startswith("default"):
                ok = body == full
            if ok and "secret" in name:
                ok = "TOPSECRET42" not in log
            check(f"[{mode}] {name}", ok,
                  f"status {status}, got {got} ({len(body)} bytes)"
                  + ("" if logline in log else ", log line missing: " + logline))
            if not ok:
                print("    log:\n      " + log.replace("\n", "\n      "))

        status, body = d.get(hls, method="HEAD")
        check(f"[{mode}] HEAD", status == 200 and body == b"", f"status {status}")

        # a plugin put into the plugins folder while the daemon runs works without a restart
        late = os.path.join(tmp, "plugins", f"testlate{mode}.py")
        with open(late, "w") as f:
            f.write(TEST_PLUGIN.replace("testargs", f"testlate{mode}").replace("TestArgs", "TestLate"))
        try:
            status, body = d.get(urllib.parse.quote(
                f"https://testlate{mode}.invalid/channel --testlate{mode}-base " + hls.rsplit("/", 1)[0],
                safe=":/?=&@,"))
            check(f"[{mode}] plugin added while running", status == 200 and quality_of(body) == "720",
                  f"status {status}, got {quality_of(body)}")
        finally:
            os.remove(late)

        # a newer version of a built-in plugin put into the plugins folder: its new arguments work
        over = os.path.join(tmp, "plugins", "twitch.py")
        with open(over, "w") as f:
            f.write(TEST_PLUGIN.replace("testargs", "twitch").replace("TestArgs", "TwitchNewer"))
        try:
            status, body = d.get(urllib.parse.quote(
                "https://twitch.invalid/channel --twitch-base " + hls.rsplit("/", 1)[0], safe=":/?=&@,"))
            check(f"[{mode}] sideloaded plugin overriding a built-in one, new arguments",
                  status == 200 and quality_of(body) == "720", f"status {status}, got {quality_of(body)}")
        finally:
            os.remove(over)

        # an invalid URL option: the URL options are ignored, the config files still count
        # (config.testargs: the server and quality 360)
        before = len(d.log())
        status, body = d.get(urllib.parse.quote("https://testargs.invalid/channel --retry-open abc",
                                                safe=":/?=&@,"))
        log = d.log()[before:]
        check(f"[{mode}] invalid URL option keeps the config files",
              status == 200 and quality_of(body) == "360" and "ignored" in log,
              f"status {status}, got {quality_of(body)}")

        log = d.log()
        check(f"[{mode}] one done line per request",
              log.count("Request done after") == log.count("Request from"),
              f"{log.count('Request from')} requests, {log.count('Request done after')} done")
        check(f"[{mode}] no traceback in the log", "Traceback" not in log)
        # the general config holds an option of another plugin (with a secret value) before stream-timeout
        bad = [s for s in ("unrecognized arguments", "invalid choice", "secret123") if s in log]
        check(f"[{mode}] other plugins' options in the general config", not bad, ", ".join(bad))
    finally:
        rc = d.stop()
    with open(d.errfile.name, encoding="utf-8", errors="replace") as f:
        err = f.read()
    check(f"[{mode}] no traceback on stderr", "Traceback" not in err, err[-500:])
    if FORK:
        check(f"[{mode}] stops on SIGTERM", rc == 0 and "Server stopped" in d.log(),
              f"exit code {rc}")


def daemon_class_test(tmp):
    """start/stop of the Daemon class (init script): double fork, pidfile, stale pidfile of another program."""
    port = free_port()
    logfile = os.path.join(tmp, "streamlinksrv-daemon.log")
    pidfile = os.path.join(tmp, "streamlink.pid")
    sleeper = subprocess.Popen(["sleep", "120"])
    try:
        # pidfile of a crashed daemon whose pid now belongs to another program
        with open(pidfile, "w") as f:
            f.write(f"{sleeper.pid}\n")
        r = subprocess.run(runner_args(tmp, "lazy", port, logfile, "start", pidfile), capture_output=True, timeout=60)
        up = r.returncode == 0 and wait_port(port)
        check("daemon: start with a stale pidfile (pid of another program)", up,
              f"exit {r.returncode} {r.stderr.decode(errors='replace')[-300:]}")
        if not up:
            return
        with open(pidfile) as f:
            dpid = int(f.read())
        check("daemon: pidfile has the daemon pid", dpid != sleeper.pid)
        r = subprocess.run(runner_args(tmp, "lazy", port, logfile, "start", pidfile), capture_output=True, timeout=60)
        check("daemon: second start refused", r.returncode == 1 and b"already running" in r.stderr,
              f"exit {r.returncode}")
        started = time.monotonic()
        r = subprocess.run(runner_args(tmp, "lazy", port, logfile, "stop", pidfile), capture_output=True, timeout=60)
        with open(logfile, encoding="utf-8", errors="replace") as f:
            log = f.read()
        check("daemon: stop (SIGTERM once)", r.returncode == 0 and "Server stopped" in log
              and not os.path.exists(pidfile) and "killing" not in r.stderr.decode(errors="replace"),
              f"exit {r.returncode} in {time.monotonic() - started:.1f} s")
        # a stale pidfile again: stop must not kill the other program
        with open(pidfile, "w") as f:
            f.write(f"{sleeper.pid}\n")
        subprocess.run(runner_args(tmp, "lazy", port, logfile, "stop", pidfile), capture_output=True, timeout=60)
        check("daemon: stop leaves another program with the pid alone", sleeper.poll() is None)
    finally:
        # a failed check must not leave the daemon running (it holds the port and the log)
        subprocess.run(runner_args(tmp, "lazy", port, logfile, "stop", pidfile), capture_output=True, timeout=60)
        sleeper.kill()
        sleeper.wait()


def restart_test(tmp, base):
    """A stop/restart while a stream runs: the daemon must not wait for it, the new one must bind the port."""
    a = Daemon(tmp, "lazy")
    got = {}

    def player():
        got["status"], got["body"] = a.get(base + "/slow.m3u8", timeout=120)

    t = threading.Thread(target=player)
    t.start()
    time.sleep(3)  # stream running
    started = time.monotonic()
    rc = a.stop()
    check("restart: daemon stops while a stream runs", rc is not None and time.monotonic() - started < 5,
          f"{time.monotonic() - started:.1f} s")
    try:
        b = Daemon(tmp, "lazy", port=a.port)
    except RuntimeError as err:
        check("restart: new daemon binds the port", False, str(err))
        t.join()
        return
    try:
        status, body = b.get("q=360p/" + base + "/master.m3u8")
        check("restart: new daemon binds the port and streams", quality_of(body) == "360")
        t.join(120)
        full = b"".join(segment("slow", n) for n in range(SLOW_SEGMENTS))
        check("restart: the running stream played to the end", got.get("body") == full,
              f"{len(got.get('body') or b'')} of {len(full)} bytes")
    finally:
        b.stop()


def option_tests():
    """Options of a config file / the URL -> streamlink session options (no network)."""
    import socketserver
    if not FORK:
        socketserver.ForkingMixIn = socketserver.ThreadingMixIn
    with open(DAEMON, encoding="utf-8") as f:
        src = f.read()
    mod = types.ModuleType("streamlinksrv")
    exec(compile(src, DAEMON, "exec"), mod.__dict__)
    mod.PARSER = mod.build_parser()
    cases = [
        ("removed in streamlink 7 -> new names",
         "--hls-segment-threads 4 --hls-segment-attempts 7 --hls-segment-timeout 15 --hls-timeout 90",
         {"stream-segment-threads": 4, "stream-segment-attempts": 7, "stream-segment-timeout": 15.0,
          "stream-timeout": 90.0}),
        ("new names win", "--hls-segment-threads 4 --stream-segment-threads 2", {"stream-segment-threads": 2}),
        ("out of range is ignored", "--hls-segment-threads 99", {"stream-segment-threads": 1}),
        ("segmented options", "--stream-segmented-queue-deadline 6 --stream-segmented-duration 1h",
         {"stream-segmented-queue-deadline": 6.0, "stream-segmented-duration": 3600.0}),
        ("ffmpeg options", "--ffmpeg-validation-timeout 10 --ffmpeg-loglevel debug",
         {"ffmpeg-validation-timeout": 10.0, "ffmpeg-loglevel": "debug"}),
        ("https-proxy -> http-proxy", "--https-proxy http://127.0.0.1:3128", {"http-proxy": "http://127.0.0.1:3128"}),
    ]
    for name, argstr, expect in cases:
        s = mod.Streamlink2()
        args = mod.setup_args(mod.argsplit(argstr), config_files=[])
        mod.setup_http_session(s, args)
        mod.setup_transport_options(s, args)
        got = {k: s.get_option(k) for k in expect}
        check("[options] " + name, got == expect, str(got))

    for argstr, forbidden in (("--ffmpeg-ffmpeg /bin/sh", True), ("--ffmpeg-ffm /bin/sh", True),
                              ("--http-ssl-cert /x", True), ("@/etc/passwd", True),
                              ("-4lnone", True), ("-4 --loglevel=none", True),
                              ("--http-header A=B", False), ("--stream-timeout 30", False)):
        got = bool(mod.forbidden_url_args(mod.argsplit(argstr))[0])
        check(f"[options] {argstr} {'forbidden' if forbidden else 'allowed'}", got == forbidden)

    s = mod.Streamlink2()
    try:
        s.http.get("file:///etc/passwd")
        check("[options] file:// in the HTTP session refused", False, "file was read")
    except Exception as err:
        check("[options] file:// in the HTTP session refused", "not allowed" in str(err), repr(err))

    # URL arguments that do not parse: none of them can be checked, all are dropped (fail closed)
    arglist = mod.argsplit("--retry-open abc --ffmpeg-ffmpeg /bin/sh")
    mod.forbidden_url_args(arglist)
    check("[options] URL options with an error are all dropped", arglist == [], str(arglist))

    with tempfile.TemporaryDirectory() as tmp:
        cfg = os.path.join(tmp, "config")
        with open(cfg, "w") as f:
            f.write("stream-timeout=77\nhttp-header=A=B\n")
        # an error with the URL arguments: the config files still count, no URL option half applied
        args = mod.setup_args(mod.argsplit("--hls-live-edge 5 --stream-timeout x"), config_files=[cfg])
        check("[options] error in the URL options keeps the config files",
              args.stream_timeout == 77.0 and args.http_header == [("A", "B")] and args.hls_live_edge != 5,
              f"{args.stream_timeout} {args.http_header} {args.hls_live_edge}")

        # an error in the config file at the start comes back for the log (no logging yet)
        with open(cfg, "w") as f:
            f.write("loglevel=debug\nstream-timeout=x\nlogfile=none\n")
        mod.CONFIG_FILES = [cfg]
        level, logfile, error = mod.read_start_config()
        check("[options] config error at the start is reported", level == "debug" and error and cfg in error,
              f"{level} {logfile} {error}")


def main():
    global OFFLINE_DATA
    with open(OFFLINE, "rb") as f:
        OFFLINE_DATA = f.read()
    import streamlink
    print(f"streamlink {streamlink.__version__}, Python {sys.version.split()[0]}, {'fork' if FORK else 'threads'}",
          flush=True)

    hls_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), HLSHandler)
    threading.Thread(target=hls_server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{hls_server.server_address[1]}"

    option_tests()
    with tempfile.TemporaryDirectory() as tmp:
        with open(os.path.join(tmp, "config"), "w") as f:
            # an option of another plugin (twitch) before the last line: all lines must be read
            f.write("loglevel=debug\ntwitch-api-header=Authorization=OAuth secret123\nstream-timeout=60\n")
        with open(os.path.join(tmp, "config.testargs"), "w") as f:
            # the URL of the plugin cases sets the server again (URL wins)
            f.write(f"testargs-quality=360\ntestargs-base={base}\n")
        os.mkdir(os.path.join(tmp, "plugins"))
        with open(os.path.join(tmp, "plugins", "testargs.py"), "w") as f:
            f.write(TEST_PLUGIN)
        for mode in ("lazy", "eager"):
            stream_tests(tmp, mode, base + "/master.m3u8")
        if FORK:
            restart_test(tmp, base)
            daemon_class_test(tmp)
        else:
            print("SKIP restart and Daemon class tests (no fork)")
        if os.environ.get("GITHUB_STEP_SUMMARY") or os.environ.get("SHOW_LOGS"):
            for mode in ("lazy", "eager"):
                path = os.path.join(tmp, f"streamlinksrv-{mode}.log")
                if os.path.exists(path):
                    print(f"\n--- log {mode}")
                    with open(path, encoding="utf-8", errors="replace") as f:
                        print(f.read()[-6000:])
    hls_server.shutdown()

    failed = RESULTS.count(False)
    print(f"\n{len(RESULTS)} checks, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
