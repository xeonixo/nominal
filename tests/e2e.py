"""End to end: maki with nominal's plugins in a hidden terminal, against the mock API (tests/mock.py).

    NOMINAL_MAKI=/path/to/maki python tests/e2e.py [part of a test name ...]

Needs pyte, on Windows also pywinpty. NOMINAL_BIN defaults to target/debug/nominal (cargo build -p nominal).
Every run has its own temporary folders and fake keys; nothing of the real setup or the network is used.
The tests don't depend on each other and run at the same time, each in its own process (NOMINAL_E2E_JOBS, default: half
the processors, at most 8).
"""

import re
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from concurrent.futures import ProcessPoolExecutor
from itertools import chain
from pathlib import Path

import pyte

from mock import Mock, lm_studio, ollama, reply  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
WINDOWS = os.name == "nt"
COLS, ROWS = 140, 40

ESC, ENTER, BACKSPACE, DOWN = "\x1b", "\r", "\x7f", "\x1b[B"
CTRL_S, CTRL_X, CTRL_C = "\x13", "\x18", "\x03"


def alt(char):
    return ESC + char


class Terminal:
    def __init__(self, argv, env, cwd):
        self.screen = pyte.Screen(COLS, ROWS)
        self.screen.write_process_input = self.write  # answers the terminal queries
        self.stream = pyte.Stream(self.screen)
        self.lock = threading.Lock()
        self.alive = True
        self.raw = []
        if WINDOWS:
            from winpty import PtyProcess

            self.proc = PtyProcess.spawn(argv, cwd=str(cwd), env=env, dimensions=(ROWS, COLS))
        else:
            import fcntl
            import pty
            import struct
            import subprocess
            import termios

            self.fd, slave = pty.openpty()
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, COLS, 0, 0))

            def own_terminal():
                os.setsid()
                fcntl.ioctl(0, termios.TIOCSCTTY, 0)

            self.proc = subprocess.Popen(argv, cwd=str(cwd), env=env, stdin=slave, stdout=slave, stderr=slave,
                                         preexec_fn=own_terminal)
            os.close(slave)
        threading.Thread(target=self.read, daemon=True).start()

    def read(self):
        import codecs

        decode = codecs.getincrementaldecoder("utf-8")("replace").decode
        while True:
            try:
                if WINDOWS:
                    data = self.proc.read(65536)
                else:
                    data = decode(os.read(self.fd, 65536))
            except (EOFError, OSError):
                break
            with self.lock:
                self.raw.append(data)
                try:
                    self.stream.feed(data)
                except Exception:  # pyte doesn't know every sequence
                    pass
        self.alive = False

    def write(self, data):
        try:
            if WINDOWS:
                self.proc.write(data)
            else:
                os.write(self.fd, data.encode())
        except (EOFError, OSError):
            pass

    def lines(self):
        with self.lock:
            return list(self.screen.display)

    def running(self):
        return self.proc.isalive() if WINDOWS else self.proc.poll() is None

    def kill(self):
        try:
            if WINDOWS:
                if self.proc.isalive():
                    # /T takes the commands maki started along
                    os.system("taskkill /F /T /PID %d >nul 2>&1" % self.proc.pid)
                    self.proc.terminate(force=True)
            else:
                import signal

                os.killpg(self.proc.pid, signal.SIGKILL)
                self.proc.wait(5)
        except Exception:
            pass


def maki_path():
    path = os.environ.get("NOMINAL_MAKI") or shutil.which("maki")
    if not path:
        sys.exit("set NOMINAL_MAKI to the maki program")
    return str(Path(path).resolve())


def nominal_path():
    return os.environ.get("NOMINAL_BIN") or str(ROOT / "target" / "debug" / ("nominal.exe" if WINDOWS else "nominal"))


KEY_VARS = {"vibe": "MISTRAL_API_KEY_VIBE", "api": "MISTRAL_API_KEY_API", "freepi": "FREEPI_API_KEY",
            "google": "GEMINI_API_KEY", "claude": "ANTHROPIC_API_KEY"}
SECRET = ("KEY", "TOKEN", "MISTRAL", "ANTHROPIC", "CLAUDE", "GEMINI", "GOOGLE", "FREEPI", "NOMINAL", "OPENAI", "OLLAMA", "LOCAL_")


class Box:
    """The folders of one installation: config, state, home and a project."""

    def __init__(self, files=None):
        self.root = Path(tempfile.mkdtemp(prefix="nominal-e2e-"))
        self.home = self.root / "home"
        self.work = self.root / "work"
        self.bin = self.root / "bin"
        if WINDOWS:
            self.appdata = self.home / "AppData" / "Roaming"
            self.config = self.appdata / "maki"
        else:
            self.config = self.home / ".config" / "maki"
        for d in (self.home, self.work, self.bin):
            d.mkdir(parents=True)
        shutil.copytree(ROOT / "maki", self.config)
        # a fresh model catalog, or maki asks models.dev for one and warns when it can't
        cache = self.home / ("AppData/Local" if WINDOWS else ".cache") / "maki"
        cache.mkdir(parents=True)
        catalog = {n: {"id": n, "name": n, "env": ["UNSET"], "npm": "@ai-sdk/openai-compatible", "api": "http://127.0.0.1:9",
                       "models": {}} for n in ("opencode", "opencode-go")}
        (cache / "models-dev-catalog.json").write_text(json.dumps(catalog), "utf-8")
        # an LM Studio or Ollama on this computer is not part of the tests
        for name, text in {"home/.nominal/local": "off", **(files or {})}.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(text, bytes):
                path.write_bytes(text)
            else:
                path.write_text(text, "utf-8")

    def env(self):
        env = {k: v for k, v in os.environ.items() if not any(s in k.upper() for s in SECRET) and k not in ("TZ", "WT_SESSION")}
        env["PATH"] = str(self.bin) + os.pathsep + env.get("PATH", env.get("Path", ""))
        env.pop("Path", None)
        for k in ("SSH_CONNECTION", "SSH_TTY", "SSH_CLIENT", "WT_PROFILE_ID"):
            env.pop(k, None)
        if WINDOWS:
            env["USERPROFILE"] = env["HOME"] = str(self.home)
            env["APPDATA"] = str(self.appdata)
            env["LOCALAPPDATA"] = str(self.home / "AppData" / "Local")
            Path(env["LOCALAPPDATA"]).mkdir(parents=True, exist_ok=True)
        else:
            env["HOME"] = str(self.home)
            for var, sub in (("XDG_CONFIG_HOME", ".config"), ("XDG_DATA_HOME", ".local/share"),
                             ("XDG_STATE_HOME", ".local/state"), ("XDG_CACHE_HOME", ".cache")):
                env[var] = str(self.home / sub)
            env["TERM"] = "xterm-256color"
            env["COLORTERM"] = "truecolor"
        # nothing but the mock is reachable
        env["HTTP_PROXY"] = env["HTTPS_PROXY"] = env["ALL_PROXY"] = "http://127.0.0.1:9"
        env["NO_PROXY"] = "127.0.0.1,localhost"
        env["NOMINAL_KEY_STORE"] = str(self.root / "keys")
        return env

    def program(self, name, code):
        """A program in bin/ (first on PATH) that runs Python code."""
        script = self.bin / (name + ".py")
        script.write_text(code, "utf-8")
        if WINDOWS:
            path = self.bin / (name + ".cmd")
            path.write_text('@"%s" "%s" %%*\n' % (sys.executable, script), "utf-8")
        else:
            path = self.bin / name
            path.write_text('#!/bin/sh\nexec "%s" "%s" "$@"\n' % (sys.executable, script), "utf-8")
            path.chmod(0o755)
        return path

    def logs(self):
        return "".join(p.read_text("utf-8", "replace") for p in self.root.rglob("*.log*") if "maki" in p.name)

    def remove(self):
        for _ in range(20):
            shutil.rmtree(self.root, ignore_errors=True)
            if not self.root.exists():
                return
            time.sleep(0.1)


class Maki:
    def __init__(self, script=None, keys=("vibe",), env=None, args=(), box=None, files=None, launcher=False, mock=None):
        self.mock = mock or Mock(script)
        self.own_box = box is None
        self.box = box or Box(files)
        e = self.box.env()
        for k in keys:
            e[KEY_VARS[k]] = "fake-%s-key-for-tests" % k
        e.update(NOMINAL_KEYS=" ".join(keys), NOMINAL_COMPACT_K="400", NOMINAL_FAST="", MAKI_DISABLE_UPDATE="1",
                 NOMINAL_BIN=nominal_path(), TZ="CST-8" if WINDOWS else "Asia/Shanghai",
                 MISTRAL_VIBE_BASE_URL=self.mock.url, MISTRAL_API_BASE_URL=self.mock.url, FREEPI_BASE_URL=self.mock.url,
                 # its own tests turn it on: it adds text to the first message
                 NOMINAL_PROJECT="off",
                 # nothing of the built-in providers may reach the network either
                 ANTHROPIC_BASE_URL=self.mock.url[: -len("/v1")], GEMINI_BASE_URL=self.mock.url, GOOGLE_BASE_URL=self.mock.url)
        e.update(env or {})
        e = {k: v for k, v in e.items() if v != ""}
        if launcher:  # nominal itself, which starts maki and the bridge
            e.pop("NOMINAL_KEYS", None)
            e["NOMINAL_MAKI"] = maki_path()
        self.term = Terminal([nominal_path() if launcher else maki_path(), *args], e, self.box.work)

    def screen(self):
        return "\n".join(self.term.lines())

    def wait(self, what, timeout=15):
        """what: text on the screen, or a function. Returns whether it came."""
        test = what if callable(what) else lambda: what in self.screen()
        end = time.time() + timeout
        while time.time() < end:
            if test():
                return True
            time.sleep(0.05)
        return bool(test())

    def gone(self, text, timeout=10):
        return self.wait(lambda: text not in self.screen(), timeout)

    def ready(self):
        ok = self.wait(lambda: "Build  │" in self.screen(), 30)
        time.sleep(0.6)  # keys bound after the start
        return ok

    def click(self, text, dx=1, pause=0.4, start=0):
        """Clicks the last place on the screen where the text stands. Returns whether there is one."""
        for y, line in reversed(list(enumerate(self.term.lines()))):
            if text in line[start:]:
                at = "%d;%d" % (line.index(text, start) + 1 + dx, y + 1)
                self.key(ESC + "[<0;%sM" % at, 0.05)
                self.key(ESC + "[<0;%sm" % at, pause)
                return True
        return False

    def key(self, key, pause=0.15):
        self.term.write(key)
        time.sleep(pause)

    def type(self, text):
        for i in range(0, len(text), 16):
            self.term.write(text[i : i + 16])
            time.sleep(0.03)
        time.sleep(0.25)

    def send(self, text):
        """Types a message or command and presses Enter."""
        self.type(text)
        self.key(ENTER)

    def clear_input(self):
        for _ in range(12):
            self.term.write(BACKSPACE * 8)
        time.sleep(0.3)

    def input_line(self):
        for line in reversed(self.term.lines()):
            if line.strip().startswith("\u276f"):
                return line.strip()[1:].split("│")[0].replace("\u258f", "").strip()  # without the caret
        return ""

    def problems(self):
        """Warnings and errors in maki.log that are not to be expected."""
        expected = ("failed to create provider", "keyboard enhancement", '"keymap shadowed by plugin","key":"<C-x>"',
                    "catalog", "failed to list models")
        return [l for l in self.box.logs().split("\n")
                if ('"level":"WARN"' in l or '"level":"ERROR"' in l) and not any(e in l for e in expected)]

    def esc_esc(self):
        self.key(ESC, 0.25)
        self.key(ESC, 0.25)

    def main_chats(self):
        """The chat requests of agents: those with tools. Titles and summaries have none."""
        return [r for r in self.mock.chats() if r["body"].get("tools")]

    def wait_chats(self, n, timeout=15, main=True):
        get = self.main_chats if main else self.mock.chats
        return self.wait(lambda: len(get()) >= n, timeout)

    def close(self):
        self.term.kill()
        self.mock.close()
        if self.own_box:
            self.box.remove()


def messages(request):
    return request["body"]["messages"]


def system_text(body):
    if "system" in body:
        return "\n".join(b.get("text", "") for b in body["system"])
    return content_text(body["messages"][0])


def history_text(body):
    """Everything but the system prompt, as one string."""
    return json.dumps([m for m in body["messages"] if m["role"] != "system"])


def content_text(message):
    c = message.get("content")
    if isinstance(c, str):
        return c
    return "\n".join(p.get("text", "") for p in c or [] if isinstance(p, dict))


def last_user(body):
    for m in reversed(body["messages"]):
        if m["role"] == "user":
            return content_text(m)
    return ""


def tool_results(body):
    return [content_text(m) for m in body["messages"] if m["role"] == "tool"]


class Checks:
    def __init__(self, name):
        self.name, self.results, self.makis, self.boxes = name, [], [], []

    def __call__(self, ok, what, detail=""):
        self.results.append((bool(ok), what, "" if ok else str(detail)))
        return bool(ok)

    def maki(self, *args, **kwargs):
        m = Maki(*args, **kwargs)
        self.makis.append(m)
        return m


TESTS = []


def test(fn):
    TESTS.append(fn)
    return fn


def run_one(fn):
    check = Checks(fn.__name__)
    start = time.time()
    try:
        fn(check)
    except Exception:
        check(False, "test crashed", traceback.format_exc())
    finally:
        if any(not ok for ok, _, _ in check.results):
            for m in check.makis:
                dump = os.environ.get("NOMINAL_E2E_DUMP")
                if dump:
                    Path(dump, "%s-%d.txt" % (check.name, check.makis.index(m))).write_text(
                        m.screen() + "\n\n" + m.box.logs()[-6000:], "utf-8")
        for m in check.makis:
            m.close()
        for mock, box in check.boxes:
            mock.close()
            box.remove()
    return check.name, check.results, time.time() - start


def run_named(name):
    """In a worker process: a function can't be sent there, its name can."""
    return run_one(next(t for t in TESTS if t.__name__ == name))


SLOW_FIRST = ("menu_entries", "move_commands", "instructions", "live_panel", "undo", "menu", "finds_logs", "goal_pause", "start")


def main():
    maki_path()
    wanted = sys.argv[1:]
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    tests = [t for t in TESTS if not wanted or any(w in t.__name__ for w in wanted)]
    start, passed, failed = time.time(), 0, 0
    # The long ones first, so that none of them is left running alone at the end
    names = [t.__name__ for t in tests]
    names.sort(key=lambda n: next((i for i, s in enumerate(SLOW_FIRST) if n.startswith(s)), len(SLOW_FIRST)))
    jobs = int(os.environ.get("NOMINAL_E2E_JOBS") or max(1, min(8, (os.cpu_count() or 2) // 2)))
    # It takes the whole processor for a moment, and the others would wait for a key too long
    alone = [n for n in names if n == "many_workers"]
    names = [n for n in names if n not in alone]
    with ProcessPoolExecutor(jobs) as pool:
        first = [pool.submit(run_named, n).result() for n in alone]
        for name, results, seconds in chain(first, pool.map(run_named, names)):
            for ok, what, detail in results:
                passed, failed = passed + ok, failed + (not ok)
                print("%s %s: %s" % ("PASS" if ok else "FAIL", name, what))
                if detail:
                    print("     " + detail[-1500:].replace("\n", "\n     "))
            print("     (%s took %.1f s)" % (name, seconds), flush=True)
    print("\n%d passed, %d failed, %.0f s" % (passed, failed, time.time() - start))
    sys.exit(1 if failed or not passed else 0)


# ---------------------------------------------------------------- tests

LOGO = "everything nominal can do"  # the logo itself is a picture made of colors
BACK, DOWN, UP, F1 = BACKSPACE, ESC + "[B", ESC + "[A", ESC + "OP"


def answering(rules):
    """A script: rules maps a word of the newest user message to a reply or a list of tool calls. After a tool result
    the answer is "done tool"."""

    def script(body):
        if not body.get("tools"):
            return reply("A summary.")
        last = body["messages"][-1]
        if last["role"] == "tool" or "tool_result" in json.dumps(last):
            return reply("done tool")
        text = last_user(body)
        for word, r in rules.items():
            if word in text:
                return reply(tools=r) if isinstance(r, list) else r
        return None

    return script


def bash(command):
    return [("bash", {"command": command})]


def stream(seconds=15.0):
    return reply(chunks=["partial%d " % i for i in range(int(seconds * 4))], chunk_delay=0.25)


@test
def side_column(check):
    global COLS
    old, COLS = COLS, 178
    try:
        code = "fn main() {}\n"
        rules = {
            "change": [("write", {"path": "new.rs", "content": code})],
            "run": bash("echo fine"),
            "invent": reply("See `src/ghost.rs:12`, `real.txt`, `sub/real.py` and `https://example.org/a.js`."),
        }
        m = check.maki(answering(rules), files={"work/sub/real.py": "x = 1\n", "work/real.txt": "x"})
        m.ready()
        check("You asked" not in m.screen(), "not on the start screen", m.screen())
        m.send("change it")
        check(m.wait("done tool") and "maki" not in m.screen().lower(), "the other name is nowhere", m.screen())
        check(m.wait("Changes") and "You asked" not in m.screen(), "only the changes at first", m.screen())
        m.send("/side all")
        check(m.wait("You asked") and m.wait("Changed files") and m.wait("Done in"), "questions, files and state", m.screen())
        check("new.rs" in m.screen().split("Changed files")[1], "the changed file is listed", m.screen())
        check(m.wait("1.0k of"), "tokens in the chat", m.screen())
        check(m.wait("code changed, nothing run since"), "says when a change was not tried", m.screen())
        m.send("run it")
        check(m.gone("nothing run since"), "running something clears it", m.screen())
        m.send("invent something")
        check(m.wait("not on disk: src/ghost.rs"), "a made-up file is noticed", m.screen())
        check("not on disk: sub/real.py" not in m.screen() and "not on disk: https" not in m.screen(), "real ones and links are fine", m.screen())
        time.sleep(1.5)
        before = len(m.term.raw)
        time.sleep(2)
        quiet = "".join(m.term.raw[before:])
        import re
        drawn = re.sub(r"\x1b\[[0-9;?]*[a-zA-Z]", "", quiet).strip()
        # maki itself sends about ten empty frames a second while a window is docked
        check(not drawn, "nothing is drawn while nothing happens", repr(quiet[:300]))
        m.key(alt("b"), 0.5)
        check(m.gone("You asked"), "Alt+B hides it", m.screen())
        m.key(alt("b"), 0.5)
        check(m.wait("Changes") and "You asked" not in m.screen(), "then the calm one comes back", m.screen())
        m.key(alt("b"), 0.5)
        check(m.wait("You asked"), "and all details", m.screen())
        system = system_text(m.main_chats()[0]["body"])
        check("Facts before claims" in system, "the model is asked for proof", system[-1500:])
        check(not m.problems(), "no warnings", m.problems())
    finally:
        COLS = old


@test
def times(check):
    """How long everything takes and what it needs, and commands in the background of an open claude"""
    global COLS
    old, COLS = COLS, 178
    box = Box({})
    box.program("claude", FAKE_CLI)
    try:
        m = check.maki(box=box, keys=(), launcher=True)
        m.ready()
        # Titles are asked for without tools
        turns = lambda: [c for c in cli_calls(box) if "--input-format" in c["args"]]
        answers = lambda n: m.wait(lambda: m.screen().count("Claude answers") >= n, 15)
        m.send("/side all")
        m.send("do steps")
        check(m.wait("Claude answers") and m.wait("Done in"), "answered", m.screen())
        side = lambda: "\n".join(l[118:] for l in m.term.lines())
        check(m.wait(lambda: re.search(r"Done in \d[\d.]*s  60\.0k\u2191 7\.0k\u2193", side())), "time and tokens of the answer", side())
        check(m.wait(lambda: re.search(r"\u2713 Bash count sheep +1\.\ds  ~2\.0k", side())), "time and size of a tool", side())
        check(m.wait(lambda: re.search(r"do steps +\d[\d.]*s", side())), "time next to the question", side())
        m.send("holdtool")
        check(m.wait(lambda: re.search(r"Running +sleep long +[1-9]s .*Ctrl\+B background", m.screen())), "a running tool counts up, with the key for it", m.screen())
        check(re.search(r"Running .*Esc Esc stop", m.screen()), "and the key that stops the answer", m.screen())
        m.key("\x02", 0.1)
        check(m.wait("Moved to the background"), "Ctrl+B says what it did", m.screen())
        check(answers(2) and m.wait(lambda: re.search(r"In the background +sleep long +[1-9]s", m.screen())), "the answer goes on and the line says where the command is", m.screen())
        check(re.search(r"Run +sleep long +in the background", m.screen()), "the chat says it next to the command", m.screen())
        check(m.wait(lambda: re.search(r"Done +sleep long", m.screen()), 15), "the line says that it is done", m.screen())
        check(m.wait("Long sleep is over.", 15), "its end is told without asking", m.screen())
        calls = turns()
        check(len(calls) == 2, "and that asks claude for nothing", len(calls))
        m.send("do steps again")
        check(answers(3), "the next message works", m.screen())
        c = turns()[-1]
        check(c["prompt"].strip() == "do steps again" and c["pid"] == calls[0]["pid"], "in the same claude, with only the new message", c)
        check(m.wait(lambda: re.search(r"Whole chat \d[\d.]*s  180\.0k\u2191 21\.0k\u2193", side())), "the whole chat is added up", side())
        check(not m.problems(), "no warnings", m.problems())
    finally:
        COLS = old


@test
def progress(check):
    """What claude does is said while it does it, and what came out of its tools is in the chat"""
    box = Box({})
    box.program("claude", FAKE_CLI)
    m = check.maki(box=box, keys=(), launcher=True)
    m.ready()
    m.send("longfile")
    check(m.wait(lambda: re.search(r"Thinking +the prices are wrong", m.screen())), "what it thinks", m.screen())
    check(m.wait(lambda: re.search(r"Preparing +Write src/long\.py +\d+ lines", m.screen())), "the file it writes, while it writes it", m.screen())
    check(re.search(r"Write +src/long\.py", m.screen()) and "+ new price" not in m.screen(), "the chat names it before it is done", m.screen())
    check(m.wait("Claude answers") and "- old price" in m.screen() and "+ new price" in m.screen(), "then the changed lines", m.screen())
    once = m.wait(lambda: len(re.findall(r"Write +src/long\.py", m.screen())) == 1, 0.6)  # the strip follows a tick later
    check(once, "named once", m.screen())
    check("no rule for prices" in m.screen(), "why a command failed", m.screen())
    check(not m.problems(), "no warnings", m.problems())


@test
def progress_api(check):
    """The same for a model with an API key: maki tells what arrives"""
    def script(body):
        if not body.get("tools"):
            return reply("title")
        if tool_results(body):
            return reply(chunks=["All ", "is ", "written. "] * 5, chunk_delay=0.2, delay=1.0)
        text = "".join("line %d \\ of the file\n" % i for i in range(60))
        return reply(thoughts=["First. ", "The prices ", "are wrong"], chunk_delay=0.5, tool_delay=0.05,
                     tools=[("write", {"path": "src/long.py", "content": text})])

    m = check.maki(script, launcher=True)
    m.ready()
    m.send("write a long file")
    check(m.wait(lambda: re.search(r"Thinking +The prices are wrong", m.screen())), "what it thinks", m.screen())
    check(m.wait(lambda: re.search(r"Preparing +write src/long\.py +\d+ lines", m.screen())), "the file it writes, while it writes it", m.screen())
    seen = lambda: int((re.search(r"long\.py +(\d+) lines", m.screen()) or [0, 0])[1])
    first = seen()
    check(m.wait(lambda: seen() > first), "the lines count up", m.screen())
    check(m.wait(lambda: re.search(r"Waiting for the model +.*1 step ", m.screen())), "it waits for the model", m.screen())
    check(m.wait(lambda: re.search(r"Writing +.*1 step ", m.screen())), "it writes the answer", m.screen())
    check((m.box.work / "src/long.py").read_text().count("\n") == 60, "the file is there")
    check(not m.problems(), "no warnings", m.problems())


TASKS_CLI = r"""import json, sys, time
sys.stdout.reconfigure(encoding="utf-8"); sys.stdin.reconfigure(encoding="utf-8")
def out(e): print(json.dumps({"session_id": "s", "parent_tool_use_id": None, **e}), flush=True)
def tool(id, name, inp, result, extra=None):
    out({"type": "assistant", "message": {"id": "m" + id, "content": [{"type": "tool_use", "id": id, "name": name, "input": inp}]}}); time.sleep(.1)
    out({"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": id, "content": result}]}, "tool_use_result": extra or {}})
for line in sys.stdin:
    m = json.loads(line)
    if m["type"] != "user": continue
    out({"type": "system", "subtype": "init"}); out({"type": "user", "isReplay": True, "message": m["message"]})
    if "--tools" not in sys.argv:
        for i, t in enumerate(("Paint the fence", "Feed the cat")): tool("c%d" % i, "TaskCreate", {"subject": t}, "Task #%d created successfully" % (i + 1))
        tool("u1", "TaskUpdate", {"taskId": "1", "status": "completed"}, "ok"); tool("u2", "TaskUpdate", {"taskId": "2", "status": "in_progress"}, "ok")
        tool("e1", "Edit", {"file_path": "shop.py"}, "ok", {"filePath": "shop.py", "originalFile": "old", "structuredPatch": [{"oldStart": 40, "newStart": 41, "lines": [" a = 1", "-price = 100", "+price = 250"]}]})
        time.sleep(3); tool("u3", "TaskUpdate", {"taskId": "2", "status": "completed"}, "ok")
        out({"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Both are done."}}})
    out({"type": "result", "is_error": False, "result": "Both are done."})
"""


@test
def tasks(check):
    """Claude's own list: in the side column, in the strip of a narrow window, and never as steps in the chat"""
    global COLS
    old = COLS
    for COLS in (178, 110):
        try:
            box = Box({"work/shop.py": "price = 250\n"})
            box.program("claude", TASKS_CLI)
            m = check.maki(box=box, keys=(), launcher=True)
            m.ready()
            m.send("do both")
            if COLS > 150:
                check(m.wait(lambda: re.search(r"Plan +1 of 2", m.screen()) and re.search("\u25cf +Feed the cat", m.screen())), "the column has the list", m.screen())
                check(re.search("\u2713 +Paint the fence", m.screen()), "what is done is ticked off", m.screen())
            else:
                check(m.wait(lambda: re.search(r"Now +Feed the cat +1 of 2", m.screen())), "the strip has it in a narrow window", m.screen())
            check(m.wait("42 + price = 250") and "41 - price = 100" in m.screen(), "a diff has the line numbers of the file", m.screen())
            check(m.wait("Both are done.") and "TaskUpdate" not in m.screen() and "TaskCreate" not in m.screen(), "the list makes no steps", m.screen())
            check(m.wait(lambda: re.search(r"\u2713 \d+(\.\d)?s +1 file", m.screen())), "the result stands below the answer", m.screen())
            check(not m.problems(), "no warnings", m.problems())
        finally:
            COLS = old


def red_picture(width, height):
    import struct, zlib

    part = lambda kind, data: struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    rows = (b"\0" + b"\xff\0\0" * width) * height
    return (b"\x89PNG\r\n\x1a\n" + part(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + part(b"IDAT", zlib.compress(rows)) + part(b"IEND", b""))


@test
def clicks(check):
    """Files, pictures, code and results open with a click"""
    global COLS
    old, COLS = COLS, 178
    try:
        rows = "\n\n".join("paragraph %d" % i for i in range(60))
        rules = {
            "where": reply("Look at src/shop.py:42 and the chart plot.png now.\n\n```python\nprint(1)\nprint(2)\n```"),
            "change": [("edit", {"path": "src/shop.py", "old_string": "line 7\n", "new_string": "line seven\n"})],
            "long": reply(rows),
        }
        box = Box({"work/src/shop.py": "".join("line %d\n" % i for i in range(1, 90))})
        (box.work / "plot.png").write_bytes(red_picture(60, 40))
        program = box.program("fake-nominal", FAKE_NOMINAL)
        calls = lambda: "".join(p.read_text() for p in box.bin.glob("calls.txt"))
        m = check.maki(answering(rules), box=box, env={"NOMINAL_BIN": str(program)})
        m.ready()
        m.send("where is it")
        red = lambda: any(c.bg == "ff0000" or c.fg == "ff0000" for y in range(ROWS) for c in m.term.screen.buffer[y].values())
        check(m.wait(red) and m.wait("copy"), "the picture is drawn below the answer", m.screen())
        check(m.click("src/shop.py:42", 3) and m.wait("42  line 42"), "a click on a path opens the file at its line", m.screen())
        m.key(ESC, 0.5)
        m.click("plot.png", 2)
        check(m.wait(lambda: "_open" in calls() and "plot.png" in calls()), "a click on a picture opens it on the desktop", calls())
        m.click("copy ")
        check(m.wait("Copied 2 lines"), "a click copies the code", m.screen())
        m.send("change it")
        check(m.wait("click for the changes") and m.wait("Changes"), "the result of the answer", m.screen())
        check(m.wait(lambda: re.search(r"src/shop\.py +\+1 -1", m.screen())), "the column counts the lines", m.screen())
        m.click("click for the changes")
        check(m.wait("1 file changed") and m.wait("7 + line seven"), "a click on it shows the changes", m.screen())
        m.key(ESC, 0.5)
        m.click("src/shop.py", start=138)
        check(m.wait("1 file changed"), "and so does one on the file in the column", m.screen())
        m.key(ESC, 0.5)
        m.send("long one")
        check(m.wait("paragraph 59"), "a long answer", m.screen())
        check(m.wait(lambda: m.term.lines()[0].strip().startswith("\u276f long one")), "its question stays on top", m.screen())
        m.key(ESC + "[5~", 0.5)
        check(m.wait(lambda: re.search(r"\u2193 \d+ lines", m.screen())), "the way back is shown", m.screen())
        m.click("\u2193 ")
        check(m.wait("paragraph 59") and m.wait(lambda: not re.search(r"\u2193 \d+ lines", m.screen())), "a click goes to the end", m.screen())
        m.key(ESC + "[1;3A", 0.5)
        check(m.wait("paragraph 0") and "long one" in m.screen(), "Alt+Up goes to the question", m.screen())
        m.key(ESC + "[1;3A", 0.5)
        check(m.wait("change it"), "and to the one before", m.screen())
        m.key(ESC + "[1;3B", 0.3)
        m.key(ESC + "[1;3B", 0.5)
        check(m.wait("paragraph 59"), "Alt+Down goes to the end again", m.screen())
        check(not m.problems(), "no warnings", m.problems())
    finally:
        COLS = old


@test
def steering(check):
    """A message sent while Claude works goes into that work: nothing is stopped and no new answer begins"""
    box = Box({})
    box.program("claude", FAKE_CLI)
    turns = lambda: [c for c in cli_calls(box) if "--input-format" in c["args"]]
    for name, key in (("Enter", ENTER), ("Alt+S", alt("s"))):
        m = check.maki(box=box, keys=(), launcher=True)
        m.ready()
        n = len(turns())
        m.send("twosteps please")
        check(m.wait("step one"), name + ": it works", m.screen())
        m.type("use blue")
        m.key(key, 0.1)
        check(m.wait("goes along with the next step", 2) and m.input_line() in ("", "Add something while it works"), name + ": the line says where the message is", m.screen())
        check(m.wait("Heard: use blue", 6) and "you use blue" in m.screen().replace("*", ""), name + ": it is taken after the step and stands in the chat", m.screen())
        check(m.wait("step two") and m.wait("Claude answers"), name + ": the work goes on", m.screen())
        check("ancelled" not in m.screen() and len(turns()) == n + 1, name + ": nothing was interrupted, it is one answer", m.screen())
        m.send("flowing words")
        m.wait("some words")
        m.send("late one")
        check(m.wait(lambda: turns()[-1]["prompt"].strip() == "late one", 10) and m.wait("late one"), name + ": sent while it writes, it is answered next", turns()[-1]["prompt"])
        check(m.wait(lambda: "Esc Esc stop" not in " ".join(m.screen().split()), 8), name + ": then it is done", m.screen())
        check(not m.problems(), name + ": no warnings", m.problems())
        m.close()
    m = check.maki(box=box, keys=(), launcher=True)
    m.ready()
    m.send("slowly")
    m.wait("part5", 20)
    m.send("never mind")
    m.wait("goes along", 3)
    m.esc_esc()
    check(m.wait(lambda: m.input_line() == "never mind", 8), "after Esc Esc the message is back in the input", m.screen())
    m.clear_input()
    m.send("selfmade")
    check(m.wait("Nested one", 8) and m.wait("1 working"), "a subagent that another one started is on the board", m.screen())
    time.sleep(2)
    check("1 working" in m.screen(), "also when the answer is over", m.screen())


@test
def speed(check):
    """Claude is started while the user types, its speed is measured and shown"""
    global COLS
    old, COLS = COLS, 178
    box = Box({})
    box.program("claude", FAKE_CLI)
    file = box.bin / "starts.jsonl"
    starts = lambda: [json.loads(l) for l in file.read_text("utf-8").splitlines()] if file.exists() else []
    try:
        m = check.maki(box=box, keys=(), launcher=True)
        m.ready()
        check(not starts(), "no claude before somebody types", starts())
        m.send("/side all")
        time.sleep(0.5)
        known = len(starts())
        m.type("flowing text please")
        check(m.wait(lambda: len(starts()) == 1, 5) and known <= 1, "claude starts while the message is typed", starts())
        check(not cli_calls(box), "and is asked nothing yet", cli_calls(box))
        m.key(ENTER)
        side = lambda: "\n".join(l[118:] for l in m.term.lines())
        check(m.wait(lambda: re.search(r"Writing", side()) and re.search(r"Speed  \d+ tok/s", side())), "says that it writes, and how fast", side())
        check(m.wait("Done in"), "answered", m.screen())
        calls = [c for c in cli_calls(box) if "--input-format" in c["args"]]
        check(len(calls) == 1 and len(starts()) == 1 and calls[0]["pid"] == starts()[0]["pid"], "by the one that was started before", (len(calls), starts()))
        check(m.wait(lambda: re.search(r"5 hours  37% used", side()) and re.search(r"7 days  12% used", side())), "what is used of the limits", side())
        check("Opus 5.6" in side(), "the model by its name", side())
        m.type("one more")
        time.sleep(1)
        check(len(starts()) == 1, "no second one while the first is open", starts())
        m.clear_input()
        m.send("/speed")
        check(m.wait(lambda: re.search(r"Opus 5\.6 +\S+ +\d+ tok/s", m.screen())), "/speed lists the measured models", m.screen())
        check(not any("fastMode" in a for x in starts() for a in x["args"]), "never in the mode that costs extra", starts())
        m.key(ESC, 0.7)
        check(not m.problems(), "no warnings", m.problems())
    finally:
        COLS = old


@test
def graphics_card(check):
    """In the Nominal profile of Windows Terminal nominal only marks where the pictures go, and sends nothing for them after that"""
    m = check.maki(script=answering({"hello": reply("Hi there.")}), env={"WT_PROFILE_ID": "{D33B5EEC-0DE0-4C1A-9F1E-7A1B5E0C4D01}"})
    m.ready()
    def marked(area):
        with m.term.lock:
            return sum(c.bg.startswith(area) and len(c.bg) == 6 for row in m.term.screen.buffer.values() for c in row.values())
    check(m.wait(lambda: marked("01") > COLS * 8), "the start screen is marked", marked("01"))
    check(m.wait(LOGO), "with the keys below", m.screen())
    time.sleep(3)
    before = len(m.term.raw)
    time.sleep(1.5)
    drawn = re.sub(r"\x1b\[[0-9;?]*[a-zA-Z]", "", "".join(m.term.raw[before:])).strip()
    check(not drawn, "then nothing is sent for it", repr(drawn[:200]))
    m.send("hello")
    check(m.wait("Hi there.") and m.wait(lambda: marked("01") == 0, 3), "the start screen is gone", marked("01"))
    m.send("/effects off")
    check(m.wait("nothing moves by itself"), "/effects off", m.screen())
    m.send("hello again")
    check(m.wait(lambda: m.screen().count("Hi there.") >= 2) and marked("03") == 0, "no marks without effects", marked("03"))
    check(not m.problems(), "no warnings", m.problems())


@test
def small_window(check):
    """The side column fits into a normal window, and effects can be turned off"""
    global COLS
    old, COLS = COLS, 120
    try:
        m = check.maki(answering({"hello": reply("Hi there.")}))
        m.ready()
        m.send("/side all")
        m.send("hello")
        side = lambda: "\n".join(l[84:] for l in m.term.lines())
        check(m.wait(lambda: "Done in" in side() and "Context" in side() and "You asked" in side()), "the side column shows at 120 columns", m.screen())
        check(m.wait(lambda: "Hi there." in m.screen()), "next to the chat", m.screen())
        m.send("/effects off")
        check(m.wait("nothing moves by itself"), "/effects off", m.screen())
        m.send("hello again")
        check(m.wait(lambda: m.screen().count("Hi there.") >= 2) and m.wait("Done in"), "everything works without them", m.screen())
        check(not m.problems(), "no warnings", m.problems())
    finally:
        COLS = old


@test
def glow(check):
    """nominal glow changes only the profile of nominal"""
    if not WINDOWS:
        return check(True, "only for Windows Terminal")
    import subprocess
    box = Box({})
    try:
        env = dict(box.env(), LOCALAPPDATA=str(box.work / "local"))
        frag = box.work / "local/Microsoft/Windows Terminal/Fragments/Nominal/nominal.json"
        frag.parent.mkdir(parents=True)
        (box.work / "glow.hlsl").write_text("x")
        profile = {"profiles": [{"name": "Nominal", "icon": str(box.work / "nominal.png"), "experimental.pixelShaderPath": ""}]}
        frag.write_text(json.dumps(profile))
        own = box.work / "local/Packages/Microsoft.WindowsTerminal_8wekyb3d8bbwe/LocalState/settings.json"
        own.parent.mkdir(parents=True)
        own.write_text("{ /* mine */ }")
        os.utime(own, (1, 1))
        run = lambda *a: subprocess.run([nominal_path(), "glow", *a], env=env, capture_output=True, text=True)
        path = lambda: json.loads(frag.read_text())["profiles"][0]["experimental.pixelShaderPath"]
        r = run("on")
        check(r.returncode == 0 and path().endswith("glow.hlsl"), "on", (r.stdout, r.stderr, path()))
        check(own.read_text() == "{ /* mine */ }" and own.stat().st_mtime > 1000, "Windows Terminal is told, its settings stay as they are")
        r = run("off")
        check(r.returncode == 0 and path() == "", "off", (r.stdout, r.stderr, path()))
    finally:
        box.remove()


@test
def own_tab(check):
    """nominal typed in another profile opens where the graphics are, and only then"""
    if not WINDOWS:
        return check(True, "only for Windows Terminal")
    def start(args=(), shader="glow.hlsl", **env):
        box = Box({})
        try:
            box.program("wt", "import sys, json\nopen(%r, 'w').write(json.dumps(sys.argv[1:]))" % str(box.root / "wt.json"))
            frag = Path(box.env()["LOCALAPPDATA"]) / "Microsoft/Windows Terminal/Fragments/Nominal/nominal.json"
            frag.parent.mkdir(parents=True)
            frag.write_text(json.dumps({"profiles": [{"name": "Nominal", "experimental.pixelShaderPath": shader}]}))
            m = Maki(box=box, launcher=True, args=args, env=dict({"WT_SESSION": ""}, **env))
            end = time.time() + 15
            while time.time() < end and not (box.root / "wt.json").exists() and "nominal" not in m.screen():
                time.sleep(0.1)
            time.sleep(0.3)
            m.close()
            return json.loads((box.root / "wt.json").read_text()) if (box.root / "wt.json").exists() else None, str(box.work)
        finally:
            box.remove()
    got, work = start(WT_SESSION="x", WT_PROFILE_ID="{61c54bbd-c2c6-5271-96e7-009a87ff44bf}")
    check(got == ["-w", "0", "new-tab", "-p", "Nominal", "-d", work], "a tab in the same window, in this folder", got)
    got, work = start()
    check(got and got[:2] == ["-w", "new"], "from another terminal: a new window", got)
    got, work = start(["fast"], WT_SESSION="x")
    check(got and got[-1] == "fast", "fast stays fast", got)
    check(start(WT_SESSION="x", WT_PROFILE_ID="{d33b5eec-0de0-4c1a-9f1e-7a1b5e0c4d01}")[0] is None, "already there: starts right here")
    check(start(["here"], WT_SESSION="x")[0] is None, "nominal here stays")
    check(start(shader="", WT_SESSION="x")[0] is None, "glow off: stays")


@test
def strip(check):
    """The lines above the input: what goes on and in which state"""
    def script(body):
        if body["messages"][-1]["role"] == "tool":
            return reply(chunks=["w "] * 12, chunk_delay=0.5)
        return reply(tools=bash("sleep 6; echo finished")) if "slowcmd" in last_user(body) else reply("fine")

    m = check.maki(script)
    m.ready()
    line = lambda state, text: m.wait(lambda: re.search(r"%s +%s" % (state, text), m.screen()), 12)
    check("Working" not in m.screen(), "no line while nothing goes on", m.screen())
    m.send("slowcmd")
    check(line("Running", r"sleep 6; echo finished +[1-9]s .*Ctrl\+B background"), "a running command, its time and key", m.screen())
    m.key("\x02", 0.1)
    check(line("In the background", r"sleep 6; echo finished +[1-9]s"), "Ctrl+B: the same line says in the background, the time goes on", m.screen())
    m.send("next one")
    check(line("Waiting", "your message goes along with the next step"), "a waiting message", m.screen())
    check(line("Done", "sleep 6; echo finished"), "the command is done", m.screen())
    check(m.wait(lambda: "Working" not in m.screen() and "Done  " not in m.screen(), 25), "the lines go when all is done", m.screen())
    m.key("\t", 0.1)
    check(line("Plan mode", "only reads and plans"), "plan mode is said for as long as it is on", m.screen())
    m.key("\t", 0.1)
    check(m.gone("only reads and plans"), "and no longer", m.screen())
    check(not m.problems(), "no warnings", m.problems())


@test
def inside_claude(check):
    """What claude does with its own tools counts like what maki's do: changed files, /undo, /goal"""
    global COLS
    old, COLS = COLS, 178
    box, before = Box({"work/old.py": ""}), b"old = 1\r\n"
    (box.root / "work/old.py").write_bytes(before)
    box.program("claude", FAKE_CLI)
    try:
        m = check.maki(box=box, keys=(), launcher=True)
        m.ready()
        m.send("editfile")
        check(m.wait("Changes") and "old.py" in m.screen() and "made.py" in m.screen(), "changed files are listed", m.screen())
        m.send("/side all")
        check(m.wait("code changed, nothing run since"), "says that it was not tried", m.screen())
        time.sleep(1)
        m.send("/undo")
        check(m.wait("before which message"), "/undo knows the message", m.screen())
        m.key("\r", 0.5)
        check(m.wait(lambda: (box.root / "work/old.py").read_bytes() == before), "/undo restores the file, with its line ends",
              (box.root / "work/old.py").read_bytes())
        check(not (box.root / "work/made.py").exists(), "and removes the new one")
        m.send("/goal build a thing")
        check(m.wait("What colour?") and m.wait("clarifying goal"), "/goal asks in the answer", m.screen())
        time.sleep(1)
        m.send("the colour is red")
        check(m.wait("goal, round 1", 15), "the goal in the answer starts the work", m.screen())
        check(m.wait("GOAL DONE", 15), "it goes on by itself until it is done", m.screen())
        time.sleep(2)
        rounds = [c for c in cli_calls(box) if "[/goal, round" in c["prompt"] and "--input-format" in c["args"]]
        check(len(rounds) == 2 and "Build a red thing" in rounds[0]["prompt"], "and then stops", len(rounds))
        check(not m.problems(), "no warnings", m.problems())
    finally:
        COLS = old


@test
def start(check):
    m = check.maki()
    check(m.ready(), "maki starts", m.screen())
    check(m.wait(LOGO), "start screen with the logo", m.screen())
    check("F1       menu" in m.screen() and "Ctrl+L   model" in m.screen(), "key hints lead to F1", m.screen())
    check("What should be done?" in m.screen() and "maki" not in m.screen().lower(), "the assistant is called miku", m.screen())
    check(m.wait(lambda: re.search(r"Budget .*23%", m.screen())), "budget bar in the status bar", m.screen())
    colors = {c.fg for y in range(ROWS) for c in m.term.screen.buffer[y].values() if c.data.strip()}
    check({"e9e9ee", "3a3a43", "b9b9c4"} <= colors, "theme nominal is active and the entrance is over", colors)
    m.type("/")
    # maki shuffles plugin commands, and there are a few more than rows
    listed = lambda: sum(l.strip().startswith("/") for l in m.term.lines())
    check(m.wait(lambda: listed() >= 30 and "/model" in m.screen()), "command palette opens over the start screen, with all the room", m.screen())
    m.type("und")
    check(m.wait("/undo "), "typing finds a command", m.screen())
    for _ in "und":
        m.key(BACKSPACE, 0.05)
    m.key(BACKSPACE, 0.4)
    check(m.wait(LOGO), "the logo comes back after it", m.screen())
    m.send("/usage")
    check(m.wait("Vibe budget") and "API budget" in m.screen() and "11.70 / 50.00" in m.screen(),
          "/usage shows both budgets, over the start screen", m.screen())
    m.key(ESC, 0.5)
    m.key("\x0c", 0.3)
    check(m.wait("Models"), "the model picker opens over the start screen", m.screen())
    m.key(ESC, 0.5)
    for i in range(6):
        m.type("line %d" % i)
        m.key("\n", 0.05)
    check(m.wait(lambda: all("line %d" % i in m.screen() for i in range(6)), 5), "a long message has room", m.screen())
    for _ in range(6):
        m.term.write(BACKSPACE * 7)
    time.sleep(0.5)
    m.send("hello there")
    check(m.wait("Mock answer."), "answer is shown", m.screen())
    check(m.gone(LOGO), "start screen is gone once the chat begins", m.screen())
    request = m.main_chats()[0]
    body = request["body"]
    check(body["model"] == "deepseek-v4-1-flash-1017", "default model", body["model"])
    check(body.get("reasoning_effort") == "high", "thinking high is sent", body.get("reasoning_effort"))
    check(body.get("metadata", {}).get("call_source") == "vibe_code", "vibe request is billed to Vibe", body.get("metadata"))
    m.send("/clear")
    check(m.wait(LOGO), "/clear starts a new chat", m.screen())
    m.send("/effort low")
    time.sleep(0.5)
    m.send("second chat")
    check(m.wait_chats(2), "request after /clear")
    body = m.main_chats()[-1]["body"]
    check(len(body["messages"]) == 2, "the new chat has no history", len(body["messages"]))
    check(body.get("reasoning_effort") == "low", "/effort low", body.get("reasoning_effort"))
    time.sleep(0.5)
    check(not m.problems(), "no warnings or errors in maki.log", "\n".join(m.problems())[:900])
    check("error" not in m.screen().lower(), "no error on screen", m.screen())
    m.send("/quit")
    check(m.wait(lambda: not m.term.running(), 8), "/quit quits")


@test
def side_requests(check):
    task = [("task", {"description": "look around", "prompt": "subwork here"})]
    for keys, env, source in ((("vibe",), {"NOMINAL_FAST": "1"}, "vibe_code"), (("api",), {}, None)):
        name = keys[0]
        m = check.maki(answering({"delegate": task}), keys=keys, env=env)
        m.ready()
        m.send("please delegate")
        check(m.wait("done tool", 20), name + ": a subagent ran", m.screen())
        m.send("/compact")
        check(m.wait(lambda: any(not r["body"].get("tools") for r in m.mock.chats())), name + ": compaction request")
        chats = m.mock.chats()
        check(len(chats) >= 4, name + ": main, subagent and summary requests", len(chats))
        sources = [r["body"].get("metadata", {}).get("call_source") for r in chats]
        check(all(s == source for s in sources), name + ": call_source of all requests is %s" % source, sources)
        if env:
            efforts = [r["body"].get("reasoning_effort") for r in chats]
            check(all(e == "none" for e in efforts), "NOMINAL_FAST sends reasoning_effort none", efforts)


@test
def keys_and_shell(check):
    m = check.maki(answering({"runenv": bash("env | cut -d= -f1; echo TZ=$TZ")}), keys=("vibe", "freepi", "google", "claude"))
    m.ready()
    m.send("runenv")
    check(m.wait("done tool", 20), "bash ran", m.screen())
    names = tool_results(m.main_chats()[-1]["body"])[-1].split("\n")
    leaked = [k for k in KEY_VARS.values() if k in names]
    check(not leaked, "the model's shell doesn't see the keys", leaked)
    check(any(n.startswith("TZ=") and len(n) > 3 for n in names), "TZ is there", names[-3:])
    m.send("/model")
    m.wait("Models")
    screen = m.screen()
    check("Mistral Vibe" in screen and "freepi" in screen and "Mistral API" not in screen,
          "the picker has the models of the stored keys only", screen)


@test
def last_model(check):
    box = Box()
    try:
        first = check.maki(keys=("vibe", "api"), box=box)
        first.ready()
        first.send("/model")
        first.wait("Models")
        first.type("glm-5-4")
        first.key(ENTER, 0.8)
        first.send("remember")
        check(first.wait("Mock answer."), "chat with another model", first.screen())
        first.send("/quit")
        first.wait(lambda: not first.term.running(), 8)
        again = check.maki(keys=("vibe", "api"), box=box)
        again.ready()
        again.send("hi")
        again.wait_chats(1)
        check(again.main_chats()[0]["body"]["model"] == "zai-glm-5-4", "the last used model is taken again")
        again.send("/quit")
        again.wait(lambda: not again.term.running(), 8)
        gone = check.maki(keys=("vibe",), box=box)
        gone.ready()
        gone.send("hi")
        check(gone.wait_chats(1), "starts without the key of the last model", gone.screen())
        check(gone.main_chats()[0]["body"]["model"] == "deepseek-v4-1-flash-1017", "and takes the default")
    finally:
        for maki in check.makis:
            maki.term.kill()
        box.remove()


@test
def compaction(check):
    size = {"now": 78000}
    m = check.maki(lambda b: reply("ok%d" % len(b["messages"]), prompt_tokens=size["now"]) if b.get("tools") else reply("Summary."),
                   env={"NOMINAL_COMPACT_K": "100"})
    m.ready()

    def summaries():
        return [r for r in m.mock.chats() if not r["body"].get("tools")]

    for text in ("one", "two"):
        m.send(text)
        check(m.wait_chats(1 if text == "one" else 2), "request " + text)
        time.sleep(0.5)
    check(not summaries(), "78k tokens with a 100k window: no compaction")
    size["now"] = 105000
    m.send("three")
    m.wait_chats(3)
    time.sleep(0.5)
    size["now"] = 1000
    m.send("four")
    check(m.wait(lambda: summaries(), 10), "105k tokens: compacts (the models themselves have 1M)", m.screen())
    check("of 100k" in m.screen(), "the window shown is the number that was set", m.screen())


@test
def continue_and_queue(check):
    m = check.maki(answering({"stream": stream()}))
    m.ready()
    m.send("stream one")
    m.wait("partial3")
    m.send("queued words")
    time.sleep(0.3)
    m.esc_esc()
    check(m.wait("Cancelled."), "Esc Esc stops the answer", m.screen())
    time.sleep(0.8)
    check(len(m.main_chats()) == 1, "the queued message is not sent")
    m.key(UP, 0.5)
    check(m.input_line() == "queued words", "Up brings the queued message back", m.screen())
    m.clear_input()
    m.send("/go and more")
    check(m.wait_chats(2), "/go sends a request", m.screen())
    body = m.main_chats()[-1]["body"]
    check("partial3" in history_text(body), "the partial answer is kept", history_text(body)[-600:])
    check("Continue exactly where you stopped" in history_text(body) and "and more" in history_text(body), "/go text")
    m.wait("Mock answer.")
    time.sleep(0.5)
    m.key(alt("g"), 0.5)
    check(m.wait_chats(3), "Alt+G continues too", m.screen())


@test
def move_commands(check):
    slow = bash("sleep 12; echo finished")
    writing = reply(chunks=["w "] * 6, chunk_delay=0.4, tools=slow)

    def script(body):
        last = body["messages"][-1]
        text = last_user(body)
        if last["role"] == "tool":
            return reply("done tool")
        if "hurry" in text:
            return reply("Got: hurry")
        if "slowcmd" in text:
            return reply(tools=slow)
        if "writing" in text:
            return writing
        return reply("Got: " + text.split("\n")[-1][:40])

    def moved(m):
        return "background" in m.screen() and "\u2197" in m.screen()

    m = check.maki(script)
    m.ready()
    m.send("slowcmd")
    time.sleep(3.5)
    check(not moved(m), "a command is not moved when nobody sent anything", m.screen())
    m.send("are you there")
    check(m.wait("Got:", 7) and "are you there" in history_text(m.main_chats()[-1]["body"]),
          "Enter moves the running command and the model answers", m.screen())

    for name, keys in (("Alt+S", [alt("s")]), ("Ctrl+X Ctrl+S", [CTRL_X, CTRL_S])):
        m = check.maki(script)
        m.ready()
        m.send("slowcmd")
        m.wait("sleep 12")
        time.sleep(0.4)
        m.type("hurry")
        for k in keys:
            m.key(k, 0.1)
        check(m.wait("Got: hurry", 6), name + " moves it at once", m.screen())

    m = check.maki(script)
    m.ready()
    m.send("writing")
    m.wait("w w")
    m.send("also this")
    check(m.wait("n the background", 8) and m.wait("also this"), "sent while the model writes: the command is moved", m.screen())

    m = check.maki()
    m.ready()
    m.type("a draft")
    m.key(CTRL_X, 0.1)
    check(m.wait("Tasks"), "Ctrl+X alone opens the tasks", m.screen())
    m.key(ESC, 0.6)
    m.clear_input()
    m.key(CTRL_X, 0.1)
    check(m.wait("Tasks"), "Ctrl+X with an empty input too", m.screen())
    m.key(ESC, 0.6)
    m.key(CTRL_S, 0.3)
    check(m.wait("Nothing to pick") or "Files" in m.screen(), "Ctrl+S alone opens the file picker", m.screen())


@test
def force_send(check):
    """Ctrl+X Ctrl+S while the model writes: nothing is stopped, the message goes along. Only agy can't do that and is stopped"""

    def script(body):
        text = last_user(body)
        if "long" in text and "hurry" not in text:
            return reply(chunks=["w%d " % i for i in range(16)], chunk_delay=0.2)
        return reply("Got: " + " + ".join(text.split()))

    for name, keys, enter in (
        ("Ctrl+X Ctrl+S", [CTRL_X, CTRL_S], False),
        ("Alt+S", [alt("s")], False),
        ("Ctrl+X Ctrl+S after Enter", [CTRL_X, CTRL_S], True),
    ):
        m = check.maki(script, launcher=True)
        m.ready()
        m.send("long story")
        check(m.wait("w3 "), "the model writes", m.screen())
        m.type("hurry up")
        if enter:
            m.key(ENTER, 0.4)
        for k in keys:
            m.key(k, 0.2)
        check(m.wait("goes along with the next step", 2), name + ": the line says where the message is", m.screen())
        check(m.wait("Got:", 8) and "hurry up" in last_user(m.main_chats()[-1]["body"]), name + ": it is answered", m.screen())
        check(m.wait(lambda: m.input_line() == "", 5) and "w15" in m.screen() and "ancelled" not in m.screen(), name + ": nothing was stopped", m.screen())
        m.close()

    box = Box()
    box.program("claude", FAKE_CLI)
    try:
        m = check.maki(box=box, keys=(), launcher=True)
        m.ready()
        m.send("slowly")
        check(m.wait("part3 ", 20), "a subscription writes", m.screen())
        m.type("hurry up")
        m.key(CTRL_X, 0.2)
        m.key(CTRL_S, 0.2)
        check(m.wait("goes along with the next step", 3), "with Claude nothing is stopped", m.screen())
        check("ancelled" not in m.screen() and "Writing" in m.screen(), "it goes on writing", m.screen())
    finally:
        m.close()
        box.remove()
    if not WINDOWS:
        return
    box = Box()
    box.program("agy", FAKE_CLI)
    try:
        m = check.maki(box=box, keys=(), launcher=True, env={"PATH": str(box.bin) + os.pathsep + os.environ["SystemRoot"] + "\\System32"})
        m.ready()
        m.send("slowly")
        check(m.wait("part3 ", 20), "Gemini writes", m.screen())
        m.type("hurry up")
        m.key(alt("s"), 0.2)
        check(m.wait("Gemini answers", 10), "Gemini is stopped and gets the message", m.screen())
        check(cli_calls(box)[-1]["prompt"].strip().endswith("hurry up"), "as its next one", cli_calls(box)[-1]["prompt"][-300:])
    finally:
        m.close()
        box.remove()


GOAL = {"goal": "Make it", "requirements": ["a"], "not_acceptable": ["b"], "done_when": ["c"]}


@test
def goal_rounds(check):
    def script(body):
        text = last_user(body)
        if not body.get("tools"):
            return reply("x")
        if body["messages"][-1]["role"] == "tool":
            return reply("done tool")
        if "[/goal] The user" in text:
            return reply(tools=[("goal_set", GOAL)])
        if "[/goal, round 5]" in text:
            return reply(tools=[("goal_done", {"summary": "all verified"})])
        return reply("working on it")

    m = check.maki(script)
    m.ready()
    m.send("/goal build a thing")
    check(m.wait("Goal finished after 5 rounds", 30), "goal_set, five rounds on its own, goal_done", m.screen())
    time.sleep(2)
    count = len(m.main_chats())
    time.sleep(1.5)
    check(len(m.main_chats()) == count, "goal_done stops the loop")


@test
def goal_quick_rounds(check):
    """Rounds of every length up to 0.4 s: none may end just when the look for an Esc comes, and be taken for one"""
    def script(body):
        text = last_user(body)
        if not body.get("tools"):
            return reply("x")
        if body["messages"][-1]["role"] == "tool":
            return reply("done tool")
        if "[/goal] The user" in text:
            return reply(tools=[("goal_set", GOAL)])
        if "[/goal, round 40]" in text:
            return reply(tools=[("goal_done", {"summary": "all verified"})])
        time.sleep(int(re.search(r"round (\d+)", text)[1]) / 100)
        return reply("working on it")

    m = check.maki(script)
    m.ready()
    m.send("/goal build a thing")
    m.wait(lambda: "Goal finished" in m.screen() or "goal paused" in m.screen(), 50)
    check("Goal finished after 40 rounds" in m.screen(), "forty rounds of different lengths, never paused", m.screen())


@test
def goal_pause_and_retry(check):
    mode = {"m": "stream"}

    def script(body):
        text = last_user(body)
        if body["messages"][-1]["role"] == "tool":
            return reply("done tool")
        if "[/goal] The user" in text:
            return reply(tools=[("goal_set", GOAL)])
        if "[/goal, round" in text or "Continue exactly" in text:
            if mode["m"] == "error":
                mode["m"] = "stream"
                return reply(status=400, error="budget gone")
            return stream()
        return None

    m = check.maki(script, env={"NOMINAL_TEST_RETRY": "1"})
    m.ready()
    m.send("/goal build a thing")
    m.wait("partial3")
    m.esc_esc()
    check(m.wait("Goal paused"), "Esc Esc pauses the goal", m.screen())
    n = len(m.main_chats())
    time.sleep(1.5)
    check(len(m.main_chats()) == n, "a paused goal is not sent on")
    mode["m"] = "error"
    m.send("/goal r")
    check(m.wait("budget gone", 8), "a provider error is shown", m.screen())
    check(m.wait_chats(n + 2, 10), "and it is retried", m.screen())
    m.wait("partial2")
    m.esc_esc()
    m.wait("Goal paused")
    m.send("/goal r")
    check(m.wait("goal \u00b7 round"), "/goal r resumes", m.screen())
    m.term.kill()
    again = check.maki(script, box=m.box, args=("-c",))
    again.ready()
    check(again.wait("goal paused"), "after a restart the goal is paused", again.screen())
    time.sleep(1)
    check(not again.mock.chats(), "and nothing is sent on its own")


@test
def live_panel(check):
    command = ("/bg for i in 1 2 3; do echo \"line $i\"; printf '\\033[31mred %s\\033[0m\\n' $i; "
               "printf 'p 10%%\\rp 90%%\\rp done %s\\n' $i; sleep 1; done; printf 'caf\\351\\n'; sleep 30")
    m = check.maki(answering({"livelog": [("live_log", {"path": "tool.log", "title": "Tool build"})]}))
    m.ready()
    m.send(command)
    check(m.wait("Live output") and m.wait("line 3", 10), "/bg output appears in the panel", m.screen())
    check(m.gone(LOGO), "the start screen makes way for a command", m.screen())
    screen = m.screen()
    check("red 2" in screen and "[31m" not in screen.split("Live output")[1], "colour codes are removed", screen)
    check("p done 2" in screen and "p 90%\u2502" not in screen, "progress bars show their last state", screen)
    check(m.wait("caf\ufffd"), "a log that isn't UTF-8 is shown", m.screen())
    m.key(alt("l"), 0.8)
    check("\u25c2 1" in m.screen(), "Alt+L folds", m.screen())
    m.key(alt("l"), 0.8)
    check("line 3" in m.screen(), "and unfolds", m.screen())
    m.send("/logs off")
    check(m.gone("Live output"), "/logs off closes", m.screen())
    m.send("livelog")
    check(m.wait("Waiting for"), "live_log opens the panel before the file exists", m.screen())
    log = m.box.work / "tool.log"
    log.write_bytes(b"first\nsecond\n")
    check(m.wait("second", 4), "and follows it", m.screen())
    with open(log, "ab") as f:
        f.write(b"noise noise noise\n" * 400000 + b"the end\n")
    check(m.wait("the end", 6), "a fast growing log skips ahead", m.screen())
    begin = time.time()
    m.type("typing still works")
    check(m.wait("typing still works", 3) and time.time() - begin < 2, "the UI is not frozen", m.screen())
    m.clear_input()
    m.send("/logs off")
    log.write_bytes(b"linked\n")
    m.send("/logs tool.log")
    check(m.wait("linked"), "/logs <file>", m.screen())
    (m.box.work / "other.log").write_text("".join("other %d\n" % i for i in range(300)), "utf-8")
    m.send("/logs other.log")
    check(m.wait("other 299"), "a second log", m.screen())
    m.key(alt("r"), 0.8)
    check("other 299" in m.screen() and "fold in the panel" in m.screen(), "Alt+R opens the newest log", m.screen())
    m.key("\t", 0.8)
    check("linked" in m.screen() and "other 270" not in m.screen(), "Tab goes to the next one", m.screen())
    m.key("f", 0.8)
    check("linked" not in m.screen() and "\u25b8 tool.log" in m.screen() and "other 299" in m.screen(), "f folds that log", m.screen())
    m.key(alt("r"), 0.8)
    m.key(ESC + "[5~", 0.5)
    check("other 250" in m.screen() and "other 299" not in m.screen(), "PageUp scrolls back", m.screen())
    m.key(ESC + "[H", 0.5)
    check("other 0 " in m.screen(), "Home goes to the start", m.screen())
    with open(m.box.work / "other.log", "a") as f:
        f.write("newest line\n")
    time.sleep(1)
    check("other 0 " in m.screen(), "new lines don't move what is being read", m.screen())
    m.key(ESC + "[F", 0.5)
    check("newest line" in m.screen(), "End shows the newest", m.screen())
    m.key("x", 0.8)
    check("newest line" not in m.screen() and "\u25b8 tool.log" in m.screen(), "x takes it out of the panel", m.screen())
    check(not m.problems(), "no warnings or errors", "\n".join(m.problems())[:900])


@test
def finds_logs(check):
    slow = "echo starting > %s; for i in 1 2 3 4 5 6 7; do echo step $i >> %s; sleep 1; done; echo finished"
    m = check.maki(answering({
        "redirect": bash(slow % ("build.log", "build.log")),
        "piped": bash("(for i in 1 2 3 4 5 6 7; do echo piece $i; sleep 1; done) 2>&1 | tee sub/piped.txt"),
        "quick": bash("echo quick > quick.log")}), files={"work/sub/x": ""})
    m.ready()
    m.send("quick one")
    m.wait("done tool")
    m.send("redirect it")
    check(m.wait("Live output", 8) and m.wait("step 4", 8), "the file of a slow command is found", m.screen())
    check("\u25be quick.log" not in m.screen(), "one that ended at once is not shown")
    m.wait(lambda: m.screen().count("done tool") > 1, 15)
    m.send("/logs off")
    m.gone("Live output")
    m.send("piped one")
    check(m.wait("Live output", 8) and m.wait("piped.txt"), "a file behind tee too", m.screen())
    check(not m.problems(), "no warnings or errors", "\n".join(m.problems())[:900])


def png():
    import struct
    import zlib

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    rows = b"".join(b"\0" + b"".join(bytes((x * 8, y * 8, 200)) for x in range(32)) for y in range(32))
    head = struct.pack(">IIBBBBB", 32, 32, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", head) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


@test
def viewer(check):
    files = {"work/notes.txt": "alpha\nbeta\ngamma\n", "work/pic.png": png(), "work/sub/b.py": "def f():\n    return 1\n",
             "work/bin.dat": b"\0\1\2"}
    m = check.maki(answering({"mention": reply("See notes.txt:2 and `sub/b.py`.")}), files=files)
    m.ready()
    m.send("/view notes.txt")
    check(m.wait("2  beta"), "/view of a text file, with line numbers", m.screen())
    m.key(ENTER, 0.5)
    check(m.gone("2  beta"), "Enter closes it", m.screen())
    m.send("/view sub")
    check(m.wait("b.py") and "../" in m.screen(), "/view of a folder", m.screen())
    m.key(DOWN, 0.2)
    m.key(ENTER, 0.6)
    check(m.wait("return 1"), "arrows and Enter open a file", m.screen())
    m.key(BACKSPACE, 0.6)
    check(m.wait("../"), "Backspace goes back to the folder", m.screen())
    m.key(ESC, 0.6)
    m.send("/view pic.png")
    check(m.wait("\u2580\u2580\u2580"), "/view of a PNG", m.screen())
    m.key(ESC, 0.6)
    m.send("/view bin.dat")
    check(m.wait("not a text file"), "a binary file says so", m.screen())
    m.key(ESC, 0.6)
    m.send("mention")
    m.wait("See notes.txt")
    m.send("/view")
    check(m.wait("Files in this chat") and m.wait("notes.txt") and "b.py" in m.screen(),
          "/view lists the files of the chat", m.screen())
    m.key(ESC, 0.6)
    m.key(alt("v"), 0.5)
    check(m.wait("Files in this chat"), "Alt+V", m.screen())


# A claude that works for as long as the word "seconds<n>" in its task says, and notes when it began and ended
WORKER_CLI = r"""import json, os, re, sys, time
def out(e): print(json.dumps(e), flush=True)
task, here = sys.stdin.read(), os.path.dirname(os.path.abspath(__file__))
name = os.path.join(here, "ran-%d.json" % os.getpid())
note = {"start": time.time(), "env": sorted(os.environ), "task": task}
def save():
    with open(name, "w", encoding="utf-8") as f: json.dump(note, f)
save()
out({"type": "assistant", "session_id": "s", "message": {"id": "m", "content": [{"type": "tool_use", "id": "t", "name": "Read", "input": {"file_path": "x.txt"}}], "usage": {"input_tokens": 9000, "output_tokens": 100}}})
time.sleep(float((re.findall(r"seconds([\d.]+)", task) or ["0"])[-1]))
note["end"] = time.time(); save()
if "breaks" in task: out({"type": "result", "is_error": True, "result": "limit reached"})
else: out({"type": "result", "session_id": "s", "is_error": False, "result": "Fake Claude says hi", "usage": {"input_tokens": 9000, "output_tokens": 100}})
"""


def crew(n, seconds=0.0, **more):
    return [("workers", {"workers": [{"name": "Job %d" % i, "task": "do %d seconds%s" % (i, seconds), "agent": "claude"} for i in range(1, n + 1)], **more})]


def worker_box():
    box = Box()
    box.program("claude", WORKER_CLI)
    box.program("agy", "raise SystemExit(1)")
    return box


def ran(box):
    return [json.loads(p.read_text("utf-8")) for p in box.bin.glob("ran-*.json") if p.stat().st_size]


@test
def workers(check):
    box = worker_box()
    try:
        three = crew(3, 3)
        three[0][1]["workers"][1]["task"] += " breaks"
        m = check.maki(answering({"askthem": three, "again": crew(2, 30)}), box=box)
        m.ready()
        m.send("askthem")
        check(m.wait("Workers  "), "the board is there", m.screen())
        check(all("Job %d" % i in m.screen() for i in (1, 2, 3)), "every worker is on it from the start", m.screen())
        check(m.wait("Read x.txt"), "it says what they do", m.screen())
        check(m.wait("done tool", 25), "the answer goes on when all are done", m.screen())
        result = tool_results(m.main_chats()[-1]["body"])[-1]
        check(result.count("Fake Claude says hi") == 2 and "FAILED: limit reached" in result and "## Job 3" in result, "their reports go to the model", result)
        check("2 of 3 done" in m.screen() and "1 failed" in m.screen(), "the board sums it up", m.screen())
        names = ran(box)[0]["env"]
        check("NOMINAL_AGENT" in names, "a worker is told that it is one", names)
        bad = [n for n in names if n == "TZ" or (n.startswith("NOMINAL_") and n != "NOMINAL_AGENT") or n in KEY_VARS.values()]
        check(not bad, "a worker gets no keys and no TZ", bad)

        m.key(alt("w"), 0.6)
        check(m.wait("Report") and "Fake Claude says hi" in m.screen() and "Steps" in m.screen(), "Alt+W: the report and the steps", m.screen())
        m.key(DOWN, 0.5)
        check(m.wait("What went wrong") and "limit reached" in m.screen(), "Alt+W: why one failed", m.screen())
        m.key(ESC, 0.5)
        m.send("again")
        check(m.wait("2 working"), "two more", m.screen())
        check(m.wait(lambda: "Job 3" not in m.screen().split("Workers  ")[-1], 1.5), "the board shows only the new group", m.screen())
        m.key(alt("w"), 0.6)
        m.key("x", 0.3)
        check(m.wait("1 stopped"), "x stops one", m.screen())
        m.key("X", 0.3)
        m.key("X", 0.3)
        check(m.wait("2 stopped"), "X X stops the rest", m.screen())
        m.key(ESC, 0.4)
        check(m.wait(lambda: "STOPPED" in tool_results(m.main_chats()[-1]["body"])[-1]), "the model hears it")
        check(not m.problems(), "no warnings", "\n".join(m.problems())[:900])
    finally:
        for maki in check.makis:
            maki.term.kill()
        box.remove()


@test
def worker_view(check):
    """A click on a worker shows its work in place of the chat, and there is a way back"""
    global COLS
    old, COLS = COLS, 178
    box = worker_box()
    try:
        m = check.maki(answering({"askthem": crew(2, 6)}), box=box)
        m.ready()
        m.send("askthem")
        m.wait("Read x.txt")
        m.click("Job 2")
        check(m.wait("‹ Main chat") and "do 2 seconds6" in m.screen(), "a click opens it: its task", m.screen())
        check("askthem" not in m.screen() and "Read    x.txt" in m.screen(), "its steps are there instead of the chat", m.screen())
        m.key("\t", 0.5)
        check("do 1 seconds6" in m.screen(), "Tab goes on to the next", m.screen())
        check(m.wait("Fake Claude says hi", 15), "its report, when it is done", m.screen())
        m.key(ESC, 0.5)
        check("askthem" in m.screen() and "‹ Main chat" not in m.screen(), "Esc goes back to the chat", m.screen())
        check(m.wait("done tool", 15), "the answer went on meanwhile", m.screen())
        m.click("Job 1")
        check(m.wait("‹ Main chat"), "it opens later too", m.screen())
        m.click("‹ Main chat")
        check(m.gone("‹ Main chat", 3), "a click goes back", m.screen())
        check(not m.problems(), "no warnings", "\n".join(m.problems())[:900])
    finally:
        COLS = old
        for maki in check.makis:
            maki.term.kill()
        box.remove()


@test
def worker_model(check):
    """The icon of a worker tells on a click what it really runs on, and one that has ended leaves the lists after a while"""
    global COLS
    old, COLS = COLS, 178
    box = worker_box()
    notes = box.home / ".claude" / "projects" / "work" / "s.jsonl"
    notes.parent.mkdir(parents=True)
    notes.write_text(json.dumps({"type": "assistant", "effort": "medium", "message": {"model": "claude-sonnet-5-6"}}) + "\n", "utf-8")
    try:
        both = [("workers", {"workers": [{"name": "Long one", "task": "do seconds16", "agent": "claude", "effort": "medium"},
                                         {"name": "Short one", "task": "sing a song", "effort": "medium"}]})]
        m = check.maki(answering({"askthem": both, "sing a song": reply("La la la")}), box=box,
                       env={"NOMINAL_MAKI": maki_path(), "NOMINAL_WORKERS_STAY": "6"})
        m.ready()
        m.send("askthem")
        check(m.wait("1 of 2 done", 15), "one is done, one works", m.screen())
        rows = [l for l in m.term.lines() if "Long one" in l or "Short one" in l]
        check(any("\u2736  Long one" in l for l in rows) and any("\u25c9  Short one" in l for l in rows), "each has the icon of its model", m.screen())
        m.click("\u25c9  Short one", dx=0)
        check(m.wait("deepseek-v4-1-flash-1017", 2) and "effort low (asked: medium)" in m.screen(), "a click: the effort it really got", m.screen())
        m.click("\u2736  Long one", dx=0)
        check(m.wait("claude-sonnet-5-6", 2) and "\u2039 Main chat" not in m.screen(), "a click on the icon doesn't open the worker", m.screen())
        check("1 working" in m.screen() and "stopped" not in m.screen(), "and doesn't stop it", m.screen())
        dump = os.environ.get("NOMINAL_E2E_DUMP")
        if dump:
            Path(dump, "worker_model.txt").write_text(m.screen(), "utf-8")
        m.key(alt("w"), 0.6)
        if dump:
            Path(dump, "worker_model_overview.txt").write_text(m.screen(), "utf-8")
        check("claude-sonnet-5-6 · effort medium" in m.screen(), "Alt+W tells it too", m.screen())
        check(m.gone("Short one", 10) and "Long one" in m.screen(), "the one that ended is gone from Alt+W", m.screen())
        m.key("\t", 0.5)
        check("Short one" in m.screen(), "Tab: all of them", m.screen())
        m.key(DOWN, 0.5)
        check(m.wait("Report") and "deepseek-v4-1-flash-1017 · effort low (asked: medium)" in m.screen(), "with what it ran on", m.screen())
        m.key(ESC, 0.5)
        check("Short one" not in m.screen().split("Workers  ")[-1] and "1 of 2 done" in m.screen(), "gone from the board, which still counts it", m.screen())
        check(m.wait("done tool", 25), "the long one was never disturbed", m.screen())
        result = tool_results(m.main_chats()[-1]["body"])[-1]
        check("Fake Claude says hi" in result and "La la la" in result, "both reports came", result)
        side = lambda: any("Long one" in l[140:] for l in m.term.lines())
        check(m.wait(lambda: not side(), 12), "the right side is empty again by itself", m.screen())
        check(not m.problems(), "no warnings", "\n".join(m.problems())[:900])
    finally:
        COLS = old
        for maki in check.makis:
            maki.term.kill()
        box.remove()


@test
def task_model(check):
    """A subagent of maki on another model than the chat"""
    call = {"description": "Tasky", "prompt": "sleepy thing", "subagent_type": "general", "model": "mistral-vibe/mistral-5-flash", "thinking": "low"}
    m = check.maki(answering({"gotask": [("task", call)], "sleepy": reply(chunks=["a "] * 16, chunk_delay=0.25)}))
    m.ready()
    m.send("gotask")
    check(m.wait("\u25b2  Tasky", 8), "the icon of its model, not of the chat's", m.screen())
    m.click("\u25b2  Tasky", dx=0)
    check(m.wait("mistral-5-flash", 2) and "effort low" in m.screen(), "what it runs on", m.screen())
    check(m.wait("done tool", 15), "it goes on", m.screen())
    check(not m.problems(), "no warnings", "\n".join(m.problems())[:900])


def assign(m, name):
    """# on a row of /model: that model for the weak tier"""
    m.send("/model")
    m.wait("Models")
    m.type(name)
    m.wait(lambda: name in m.screen())
    m.key("#", 0.5)
    m.key(ESC, 0.5)


@test
def worker_weak_model(check):
    """# in /model sends read-only workers without a model to that model, and nothing else"""
    def script(body):
        if not body.get("tools"):
            return reply("A summary.")
        last = body["messages"][-1]
        if last["role"] == "tool" or "tool_result" in json.dumps(last):
            return reply("done tool")
        text = last_user(body)
        if "look around" in text:
            return reply(tools=[("workers", {"workers": [{"name": "Look", "task": "research the codebase", "read_only": True}]})])
        if "change it" in text:
            return reply(tools=[("workers", {"workers": [{"name": "Changer", "task": "change the thing"}]})])
        if "pick one" in text:
            return reply(tools=[("workers", {"workers": [{"name": "Picked", "task": "do a thing", "model": "mistral-vibe/mistral-5-flash"}]})])
        if "research the codebase" in text or "change the thing" in text or "do a thing" in text:
            return reply("the report")
        return reply("ok")

    m = check.maki(script, keys=("vibe",), env={"NOMINAL_MAKI": maki_path()})

    def ran(prompt):
        return [r["body"]["model"] for r in m.mock.chats() if r["body"].get("tools") and prompt in last_user(r["body"])]

    def hints(text):
        return [system_text(r["body"]) + history_text(r["body"]) for r in m.mock.chats()
                if r["body"].get("tools") and text in last_user(r["body"])]

    m.ready()
    m.send("look around")
    check(m.wait(lambda: len(ran("research the codebase")) >= 1, 20), "the first read-only worker runs", m.screen())
    check(ran("research the codebase") == ["deepseek-v4-1-flash-1017"], "without an assignment it stays on the chat's model",
          ran("research the codebase"))
    check(not any("chose for that" in h for h in hints("look around")), "the prompt has no hint without an assignment",
          hints("look around")[:1])

    assign(m, "mistral-5-nano")
    state = "home/AppData/Roaming/maki/model-tiers" if WINDOWS else "home/.local/state/maki/model-tiers"
    tiers = (m.box.root / state).read_text("utf-8") if (m.box.root / state).exists() else ""
    check("mistral-vibe/mistral-5-nano" in tiers, "# assigns the weak tier", tiers)

    m.send("look around")
    check(m.wait(lambda: len(ran("research the codebase")) >= 2, 20), "the second read-only worker runs", m.screen())
    check(ran("research the codebase")[-1] == "mistral-5-nano", "a read-only worker without a model runs on the assigned one",
          ran("research the codebase"))
    check(not any("chose for that" in h for h in hints("look around")), "the prompt of a running nominal stays the same",
          hints("look around")[-1:])
    m.key(alt("w"), 0.8)
    check(m.wait("mistral-5-nano", 5), "the board shows the model of the worker", m.screen())
    m.key(ESC, 0.4)
    m.send("change it")
    check(m.wait(lambda: len(ran("change the thing")) >= 1, 20), "the worker that may write runs", m.screen())
    check(ran("change the thing") == ["deepseek-v4-1-flash-1017"], "a worker that may write stays on the chat's model",
          ran("change the thing"))
    m.send("pick one")
    check(m.wait(lambda: len(ran("do a thing")) >= 1, 20), "the worker with a model runs", m.screen())
    check(ran("do a thing") == ["mistral-5-flash"], "a worker with a model stays on it", ran("do a thing"))
    check(not m.problems(), "no warnings", "\n".join(m.problems())[:900])
    m = check.maki(script, box=m.box, keys=("vibe",), env={"NOMINAL_MAKI": maki_path()})
    m.ready()
    m.send("hello there")
    m.wait_chats(1)
    check(any("They run on mistral-vibe/mistral-5-nano" in h for h in hints("hello there")), "after a new start the model is told",
          hints("hello there")[-1:])


RETRY = "def retry():\n    delay = 100\n    return delay\n"


@test
def head_start(check):
    """The first message comes with a map of the project and the places it is about"""
    files = {"work/src/retry.py": RETRY, "work/src/shop.py": "x = 1\n", "work/.env": "RETRY=topsecret\n"}
    m = check.maki(answering({"retry": reply("fine one"), "next": reply("fine two")}), files=files, env={"NOMINAL_PROJECT": ""})
    m.ready()
    m.send("the retry has no delay, please fix that")
    check(m.wait("fine one"), "it answers", m.screen())
    sent = last_user(m.main_chats()[0]["body"])
    check(sent.startswith("the retry has no delay, please fix that"), "the message comes first", sent)
    check("src/retry.py (3 lines)" in sent and "1: def retry():" in sent and "retry.py shop.py" in sent, "the map and the places", sent)
    check("topsecret" not in sent, "nothing out of .env", sent)
    check("Looked up first: the project, retry.py" in m.screen(), "the user sees one line about it", m.screen())
    check("written by the user" not in m.screen(), "and not all of it", m.screen())
    m.send("next one please")
    check(m.wait("fine two"), "it goes on", m.screen())
    sent = last_user(m.main_chats()[-1]["body"])
    check("nominal summary" not in sent, "only once in a chat", sent)
    check(not m.problems(), "no warnings", "\n".join(m.problems())[:900])


@test
def own_check(check):
    """After a change the project is checked, and the model fixes what it broke before it is done"""
    def script(body):
        if not body.get("tools"):
            return reply("A summary.")
        text = history_text(body)
        if body["messages"][-1]["role"] == "tool":
            return reply("It is repaired now." if "nominal checked the project" in text else "I changed it.")
        if "nominal checked the project" in last_user(body):
            return reply(tools=[("write", {"path": "a.py", "content": "x = 1\n"})])
        if "nothing" in last_user(body):
            return reply("Only words.")
        return reply(tools=[("write", {"path": "a.py", "content": "x = (\n"})])

    m = check.maki(script, env={"NOMINAL_PROJECT": ""})
    m.ready()
    m.send("breakit now please")
    check(m.wait("It is repaired now.", 25), "it is sent back and repairs it", m.screen())
    back = [last_user(r["body"]) for r in m.main_chats() if "nominal checked the project" in last_user(r["body"])]
    check(back and "a.py" in back[0], "with the error", back[:1])
    check("Check failed: " in m.screen() and "Fix what your changes caused" not in m.screen(), "the user sees one line", m.screen())
    check(m.wait("passed"), "the second check passes, and the result says so", m.screen())
    check((m.box.work / "a.py").read_text("utf-8") == "x = 1\n", "the file is right")
    n = len(m.main_chats())
    m.send("nothing to do")
    check(m.wait("Only words."), "an answer without changes", m.screen())
    time.sleep(1)
    check(len(m.main_chats()) == n + 1, "is not checked", len(m.main_chats()) - n)
    check(not m.problems(), "no warnings", "\n".join(m.problems())[:900])


@test
def learns_commands(check):
    """Which tests work here is known in the next chat, and they run by themselves after a change"""
    test_file = "import unittest\nclass T(unittest.TestCase):\n    def test_a(self):\n        import a\n        self.assertEqual(a.x, 1)\n"
    run = "python -m unittest test_a.py"
    rules = {"runtests": bash(run), "change": [("write", {"path": "a.py", "content": "x = 2\n"})]}

    def script(body):
        if "nominal checked the project" in last_user(body) and body.get("tools"):
            return reply("I leave it.")
        return answering(rules)(body)

    box = Box({"work/a.py": "x = 1\n", "work/test_a.py": test_file})
    if WINDOWS:  # the one that runs these tests, not the one of the Store
        (box.bin / "python.cmd").write_text('@"%s" %%*\n' % sys.executable, "utf-8")
        (box.bin / "python").write_text('#!/bin/sh\nexec "%s" "$@"\n' % sys.executable.replace("\\", "/"), "utf-8")
    try:
        m = check.maki(script, box=box, env={"NOMINAL_PROJECT": ""})
        m.ready()
        m.send("runtests")
        check(m.wait("done tool", 20), "the model runs the tests", m.screen())
        store = box.home / ".nominal" / "learned"
        check(m.wait(lambda: store.is_dir() and any(run in p.read_text("utf-8") for p in store.glob("*.json"))), "it is remembered")
        m.send("change it")
        check(m.wait("I leave it.", 25), "they run after a change and find the mistake", m.screen())
        m.term.kill()
        m = check.maki(script, box=box, env={"NOMINAL_PROJECT": ""})
        m.ready()
        m.send("hello there my friend")
        m.wait_chats(1)
        sent = last_user(m.main_chats()[0]["body"])
        check(run + " (worked" in sent, "the next chat knows the command", sent)
    finally:
        for maki in check.makis:
            maki.term.kill()
        box.remove()


@test
def worker_keys(check):
    """A key that is only in the environment, not stored: maki hides it from what it starts, a worker needs it all the same"""
    m = check.maki(answering({"askthem": [("workers", {"workers": [{"name": "Singer", "task": "sing a song", "effort": "low"}]})],
                              "sing a song": reply("La la la")}), env={"NOMINAL_MAKI": maki_path()})
    m.ready()
    m.send("askthem")
    check(m.wait("done tool", 25), "it ends", m.screen())
    result = tool_results(m.main_chats()[-1]["body"])[-1]
    check("La la la" in result and "policy" not in result, "it works on the model of the chat", result)


@test
def stopped_workers(check):
    """Esc Esc ends the answer and its workers, and the board says so"""
    box = worker_box()
    try:
        m = check.maki(answering({"askthem": crew(2, 40)}), box=box)
        m.ready()
        m.send("askthem")
        check(m.wait("2 working"), "they work", m.screen())
        m.key(ESC, 0.2)
        m.key(ESC, 0.2)
        check(m.wait("2 stopped", 6), "both are shown as stopped", m.screen())
        check("cancel hook failed" not in box.logs(), "no error behind it", "\n".join(m.problems())[:900])
    finally:
        for maki in check.makis:
            maki.term.kill()
        box.remove()


@test
def ctrl_c(check):
    """Ctrl+C is what people press to copy: with patches/maki-ctrl-c.patch it stops nothing"""
    if b"Selected text is copied already" not in Path(maki_path()).read_bytes():
        return check(True, "only with the patched maki")
    box = worker_box()
    try:
        m = check.maki(answering({"askthem": crew(2, 6)}), box=box)
        m.ready()
        m.send("askthem")
        check(m.wait("2 working"), "they work", m.screen())
        m.key(CTRL_C, 0.1)
        check(m.wait("Still working", 3), "it says how to stop", m.screen())
        m.key(CTRL_C, 0.3)
        check("2 working" in m.screen() and "Cancelled" not in m.screen(), "nothing was stopped", m.screen())
        check(m.wait("done tool", 20) and "2 of 2 done" in m.screen(), "all of it is finished", m.screen())
        m.key(CTRL_C, 0.3)
        check(m.wait(lambda: not m.term.running(), 5), "with nothing to do it still quits")
    finally:
        for maki in check.makis:
            maki.term.kill()
        box.remove()


@test
def many_workers(check):
    """More than any limit of maki lets through: 8 subagents, 16 in the background, 25 in a batch"""
    box = worker_box()
    try:
        m = check.maki(answering({"askthem": crew(30, 14)}), box=box)
        m.ready()
        m.send("askthem")
        check(m.wait(lambda: len(ran(box)) == 30, 30), "all 30 start", len(ran(box)))
        check(m.wait("30 working", 5), "the board counts them", m.screen())
        check(m.wait("done tool", 60), "all come back", m.screen())
        all_ = ran(box)
        check(max(a["start"] for a in all_) < min(a["end"] for a in all_), "all 30 worked at the same moment")
        check(tool_results(m.main_chats()[-1]["body"])[-1].count("Fake Claude says hi") == 30, "30 reports")
    finally:
        for maki in check.makis:
            maki.term.kill()
        box.remove()


@test
def claude_subagents(check):
    """The subagents of Claude itself and the agents it starts in the shell are on the same board"""
    box = Box()
    box.program("claude", FAKE_CLI)
    try:
        m = check.maki(box=box, keys=(), launcher=True)
        m.ready()
        m.send("use subagents")
        check(m.wait("2 working", 20) and m.wait(lambda: "Inner a1" in m.screen() and "Read a2.rs" in m.screen(), 1.5), "both are on the board with their step", m.screen())
        m.click("\u2736  Inner a1", dx=0)
        check(m.wait("claude-haiku-5-5", 1.5) and "effort medium" in m.screen(), "a click on the icon: model and effort from Claude's own notes", m.screen())
        check(m.wait("2 of 2 done", 10), "and how they ended", m.screen())
        check(m.screen().split("Workers  ")[0].count("a1.rs") == 0, "their steps don't fill the chat", m.screen())
        m.key(alt("w"), 0.6)
        check(m.wait("Report of a1"), "Alt+W: what one found", m.screen())
        m.key(ESC, 0.4)
        chat = next(p.name[6:-5] for p in (box.home / ".nominal" / "bridge").glob("spent-*.json"))
        e = {**box.env(), "NOMINAL_CHAT": chat}
        p = subprocess.Popen([nominal_path(), "agent", "run", "--agent", "claude", "--name", "From the shell", "slowly"], cwd=box.work, env=e,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            m.send("second")
            check(m.wait("From the shell", 15), "an agent that Claude starts in the shell is there too", m.screen())
        finally:
            p.kill()
            p.wait()
    finally:
        for maki in check.makis:
            maki.term.kill()
        box.remove()


@test
def workers_in_background(check):
    box = worker_box()
    try:
        m = check.maki(answering({"askthem": crew(2, 6), "hello": reply("Hello to you.")}), box=box)
        m.ready()
        m.send("askthem")
        check(m.wait("2 working"), "they work", m.screen())
        m.send("hello")
        check(m.wait("Hello to you.", 6) and "2 working" in m.screen(), "a message is answered while they work", m.screen())
        check(m.wait("2 of 2 done", 20), "they go on", m.screen())
        check(m.wait(lambda: json.dumps(m.main_chats()[-1]["body"]["messages"][-3:]).count("Fake Claude says hi") == 2, 10), "their reports arrive on their own",
              json.dumps(m.main_chats()[-1]["body"]["messages"][-3:])[:1500])
    finally:
        for maki in check.makis:
            maki.term.kill()
        box.remove()


# Stand-ins for `claude` and `agy`. Every call is noted in calls.jsonl. What they do depends on a word in the prompt.
FAKE_CLI = r"""import json, os, queue, sys, threading, time
sys.stdout.reconfigure(encoding="utf-8"); sys.stdin.reconfigure(encoding="utf-8")
here, args, agy = os.path.dirname(os.path.abspath(__file__)), sys.argv[1:], "agy" in os.path.basename(__file__)
def out(e): print(json.dumps(e), flush=True)
def option(name): return args[args.index(name) + 1] if name in args else None
if agy and args == ["models"]:
    print("Fetching available models...\ngemini-4-neon-low\tNeon\ngemini-4-neon-high\tNeon\ngemini-test-only\tT"); sys.exit()
resume = option("--conversation" if agy else "--resume")
session = resume or "%s-%d" % ("agy" if agy else "cla", os.getpid())
stays, inbox, count = "--input-format" in args, queue.Queue(), 0
def text(t):
    if agy: out({"conversation_id": session, "event": "step_update", "step_update": {"step_index": 3, "state": "ACTIVE", "step_type": "agent_response", "text_delta": t}})
    else: out({"type": "stream_event", "session_id": session, "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": t}}})
def answer(prompt):
    global count
    if prompt.startswith("Read all of the file "):
        prompt = open(prompt[21:].split(" first. ")[0], encoding="utf-8").read()
    with open(os.path.join(here, "calls.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps({"agy": agy, "args": args, "prompt": prompt, "cwd": os.getcwd(), "pid": os.getpid(), "resume": session if count else resume,
                            "model": option("--model"), "env": sorted(os.environ), "agent": os.environ.get("NOMINAL_AGENT")}) + "\n")
    count += 1
    if agy: out({"event": "init", "conversation_id": session})
    else: out({"type": "system", "subtype": "init", "session_id": session})
    if stays: out({"type": "user", "session_id": session, "isReplay": True, "message": {"role": "user", "content": prompt}})
    last = prompt[-300:]
    if "breaks" in last:
        if agy: out({"event": "result", "result": {"status": "ERROR", "error": "quota is used up"}})
        else: out({"type": "result", "is_error": True, "result": "limit reached"})
        os._exit(1)
    if "slowly" in last:
        for i in range(200):
            text("part%d " % i); time.sleep(0.1)
            if not inbox.empty() and inbox.queue[0]["type"] == "control_request":
                inbox.get()
                out({"type": "control_response"})
                return out({"type": "result", "session_id": session, "is_error": True, "subtype": "error_during_execution"})
    def use(id, command): out({"type": "assistant", "session_id": session, "message": {"content": [{"type": "tool_use", "id": id, "name": "Bash", "input": {"command": command}}]}})
    def used(id, text): out({"type": "user", "session_id": session, "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": id, "content": text}]}})
    def background(*names): out({"type": "system", "subtype": "background_tasks_changed", "tasks": [{"task_id": "t1", "description": n, "start_time": int(time.time() * 1000)} for n in names]})
    if "flowing" in last:
        for i in range(60): text("some words of it "); time.sleep(0.03)
    if "steps" in last:
        use("s1", "count sheep"); time.sleep(1.2); used("s1", "x" * 8000)
    if "longfile" in last:
        path = os.path.join(os.getcwd(), "src", "long.py")
        def ev(e): out({"type": "stream_event", "session_id": session, "event": e})
        ev({"type": "message_start", "message": {}})
        ev({"type": "content_block_start", "content_block": {"type": "thinking", "thinking": ""}})
        for _ in range(10): ev({"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "the prices are wrong "}}); time.sleep(0.1)
        ev({"type": "content_block_start", "content_block": {"type": "tool_use", "id": "w1", "name": "Write", "input": {}}})
        whole = json.dumps({"file_path": path, "content": "x = 1\n" * 90})
        for i in range(0, len(whole), 24): ev({"type": "content_block_delta", "delta": {"type": "input_json_delta", "partial_json": whole[i:i + 24]}}); time.sleep(0.05)
        out({"type": "assistant", "session_id": session, "message": {"content": [{"type": "tool_use", "id": "w1", "name": "Write", "input": json.loads(whole)}]}})
        out({"type": "user", "session_id": session, "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "w1", "content": "ok"}]},
             "tool_use_result": {"type": "update", "structuredPatch": [{"lines": [" same", "-old price", "+new price"]}]}})
        use("f1", "make prices"); out({"type": "user", "session_id": session, "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "f1", "content": "no rule for prices", "is_error": True}]}})
    if "twosteps" in last:
        use("t1", "step one"); time.sleep(2.5); used("t1", "ok")
        extra = []
        while not inbox.empty(): extra.append(inbox.get())
        for m in [m for m in extra if m["type"] == "user"]:
            out({"type": "user", "session_id": session, "isReplay": True, "message": m["message"]})
            text("Heard: " + m["message"]["content"] + ". ")
        use("t2", "step two"); time.sleep(1); used("t2", "ok")
    if "selfmade" in last:
        out({"type": "system", "subtype": "task_started", "task_id": "n1", "tool_use_id": "nested1", "description": "Nested one", "task_type": "local_agent"})
    if "editfile" in last:
        for name, new in (("old.py", "new = 2\r\n"), ("made.py", "x")):
            path = os.path.join(os.getcwd(), name)
            old = open(path, newline="").read() if os.path.exists(path) else None
            open(path, "w", newline="").write(new)
            out({"type": "assistant", "session_id": session, "message": {"content": [{"type": "tool_use", "id": name, "name": "Write", "input": {"file_path": path}}]}})
            out({"type": "user", "session_id": session, "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": name, "content": "ok"}]},
                 "tool_use_result": {"type": "create" if old is None else "update", "filePath": path, "structuredPatch": [], "originalFile": old and old.replace("\r\n", "\n")}})
    if "subagents" in last:
        ids = ["a1", "a2"]
        for i in ids: out({"type": "assistant", "session_id": session, "message": {"content": [{"type": "tool_use", "id": i, "name": "Agent", "input": {"description": "Inner " + i, "prompt": "look at " + i, "subagent_type": "general"}}]}})
        notes = os.path.join(os.path.expanduser("~"), ".claude", "projects", "work", session, "subagents")
        os.makedirs(notes, exist_ok=True)
        for i in ids:
            with open(os.path.join(notes, "agent-t%s.jsonl" % i), "w", encoding="utf-8") as f:
                f.write(json.dumps({"type": "assistant", "effort": "medium", "message": {"model": "claude-haiku-5-5"}}) + "\n")
            out({"type": "system", "subtype": "task_started", "session_id": session, "task_id": "t" + i, "tool_use_id": i, "description": "Inner " + i, "task_type": "local_agent"})
        for i in ids: out({"type": "assistant", "session_id": session, "parent_tool_use_id": i, "message": {"id": "in" + i, "model": "claude-haiku-5-5", "content": [{"type": "tool_use", "id": "x" + i, "name": "Read", "input": {"file_path": i + ".rs"}}], "usage": {"input_tokens": 5000, "output_tokens": 10}}})
        time.sleep(2.5)
        for i in ids: used(i, "Report of " + i)
        time.sleep(1)
    if "holdtool" in last:
        use("h1", "sleep long")
        out({"type": "system", "subtype": "task_started", "task_id": "t1", "tool_use_id": "h1"})
        while inbox.empty(): time.sleep(0.05)
        asked = inbox.get()["request"]["subtype"]
        background("sleep long"); time.sleep(0.8)  # a real one has to think before it goes on
        out({"type": "user", "session_id": session, "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "h1", "content": "moved by " + asked}]}, "tool_use_result": {"backgroundTaskId": "t1"}})
        threading.Timer(4, lambda: inbox.put({"type": "news"})).start()
    if "sendworkers" in last:
        background("two workers")
        threading.Timer(3, lambda: inbox.put({"type": "reports"})).start()
    if "usetool" in last:
        if agy: out({"conversation_id": session, "event": "step_update", "step_update": {"step_index": 2, "state": "ACTIVE", "step_type": "tool", "tool_name": "run_command", "tool_info": {"parameters": {"CommandLine": "make it"}}}})
        else: out({"type": "assistant", "session_id": session, "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": "make it"}}]}})
    says = "%s answers call %d" % ("Gemini" if agy else "Claude", sum(1 for _ in open(os.path.join(here, "calls.jsonl"), encoding="utf-8")))
    if "[/goal] The user" in prompt: says += ". What colour?"
    if "colour is red" in last: says += "\n\n```goal\nBuild a red thing\n```"
    if "[/goal, round 2]" in prompt: says += "\n\nGOAL DONE: it is red"
    text(says[:6]); text(says[6:])
    if agy:
        out({"conversation_id": session, "event": "step_update", "step_update": {"step_index": 3, "state": "DONE", "step_type": "agent_response", "usage": {"input_tokens": 10, "output_tokens": 5}}})
        out({"event": "result", "result": {"conversation_id": session, "status": "SUCCESS", "response": says}})
    else:
        for _ in range(2):  # one for every block, each with the same early count
            out({"type": "assistant", "session_id": session, "message": {"id": "msg_1", "content": [{"type": "text", "text": says}], "usage": {"input_tokens": 2, "cache_read_input_tokens": 60000, "output_tokens": 5}}})
        out({"type": "stream_event", "session_id": session, "event": {"type": "message_delta", "delta": {}, "usage": {"input_tokens": 2, "cache_read_input_tokens": 60000, "output_tokens": 7000}}})
        out({"type": "rate_limit_event", "session_id": session, "rate_limit_info": {"unifiedWindows": {"five_hour": {"utilization": 0.37, "resetsAt": 1900000000}, "seven_day": {"utilization": 0.12, "resetsAt": 1900000000}}}})
        out({"type": "result", "session_id": session, "is_error": False, "result": says})
if stays:
    with open(os.path.join(here, "starts.jsonl"), "a", encoding="utf-8") as f: f.write(json.dumps({"pid": os.getpid(), "args": args}) + "\n")
    def listen():
        for line in sys.stdin: inbox.put(json.loads(line))
        inbox.put({"type": "end"})
    threading.Thread(target=listen, daemon=True).start()
    while True:
        m = inbox.get()
        if m["type"] == "end": break
        if m["type"] == "reports":  # two workers are done, and it takes its time to read what they say
            out({"type": "system", "subtype": "task_notification", "task_id": "t1", "tool_use_id": "h1", "status": "completed"})
            out({"type": "system", "subtype": "background_tasks_changed", "tasks": []})
            out({"type": "stream_event", "session_id": session, "event": {"type": "message_start", "message": {}}})
            time.sleep(36)
            out({"type": "assistant", "session_id": session, "message": {"content": [{"type": "text", "text": "Both workers found nothing."}]}})
            out({"type": "result", "session_id": session, "is_error": False, "result": "Both workers found nothing."})
        if m["type"] == "news":
            out({"type": "system", "subtype": "task_notification", "task_id": "t1", "tool_use_id": "h1", "status": "completed"})
            out({"type": "system", "subtype": "background_tasks_changed", "tasks": []})
            out({"type": "system", "subtype": "init", "session_id": session})
            out({"type": "assistant", "session_id": session, "message": {"content": [{"type": "text", "text": "Long sleep is over."}]}})
            out({"type": "result", "session_id": session, "is_error": False, "result": "Long sleep is over."})
        if m["type"] == "user": answer(m["message"]["content"])
else:
    answer(next((a[8:] for a in args if a.startswith("--print=")), "") if agy else sys.stdin.read())
"""


@test
def late_reports(check):
    """Claude's workers go on after its answer. When they are done it reads their reports, and what it says then has to come by itself,
    also when that takes long"""
    box = Box()
    box.program("claude", FAKE_CLI)
    try:
        m = check.maki(box=box, keys=(), launcher=True)
        m.ready()
        m.send("sendworkers")
        check(m.wait("answers call"), "it answers at once", m.screen())
        check(m.wait("reads the results", 15), "the user sees that it goes on", m.screen())
        check(m.wait("Both workers found nothing.", 50), "its answer comes without a new message", m.screen())
        check(m.gone("reads the results", 5), "and then it rests", m.screen())
    finally:
        for maki in check.makis:
            maki.term.kill()
        box.remove()


def cli_calls(box):
    f = box.bin / "calls.jsonl"
    return [json.loads(l) for l in f.read_text("utf-8").splitlines()] if f.exists() else []


def alive(pid):
    if WINDOWS:
        out = subprocess.run(["tasklist", "/FI", "PID eq %d" % pid, "/NH"], capture_output=True).stdout.decode("utf-8", "replace")
        return str(pid) in out
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


OWN_FILES = {"home/.nominal/%s.md" % n: "MARK-" + n for n in ("AGENTS", "CLAUDE", "OTHER")}


@test
def subscriptions(check):
    box = Box(OWN_FILES)
    box.program("claude", FAKE_CLI)
    box.program("agy", FAKE_CLI)
    try:
        m = check.maki(box=box, keys=(), launcher=True)
        check(m.ready(), "starts without any API key", m.screen())

        def turn(text, expect):
            # Titles are asked for without tools (--tools "" or plan mode); the turns of the chat are the rest
            n = len(turns())
            m.send(text)
            check(m.wait(lambda: len(turns()) > n, 20), "sent: " + text, m.screen())
            check(m.wait(expect, 15), "answer to: " + text, m.screen())
            time.sleep(1)
            return turns()[-1]

        def turns():
            return [c for c in cli_calls(box) if "bypassPermissions" in c["args"] or "auto" in c["args"]]

        c = turn("first usetool", "Claude answers")
        check(c["model"] == "claude-opus-5-6" and not c["resume"], "Claude is the first choice", c["args"])
        check(Path(c["cwd"]).resolve() == box.work.resolve(), "it works in the chat's folder", c["cwd"])
        check(re.search(r"Run +make it", m.screen()), "its tools are shown", m.screen())
        system = " ".join(c["args"])
        check("MARK-CLAUDE" in system and "MARK-AGENTS" not in system and "MARK-OTHER" not in system and "agent run" in system, "gets CLAUDE.md and the workers", system)
        bad = [n for n in c["env"] if n != "NOMINAL_CHAT" and n.startswith(("NOMINAL_", "ANTHROPIC_")) or n == "TZ"]
        check(not bad, "gets nothing of nominal's environment", bad)
        session, first = "cla-%d" % c["pid"], c["pid"]
        check(m.wait(lambda: re.search(r"1[67]% of 400k", m.screen())), "the context is what the last step read and wrote, of the size that was set", m.screen())
        c = turn("second", "Claude answers")
        check(c["resume"] == session and c["prompt"].strip().endswith("second") and "first" not in c["prompt"],
              "the next turn goes on in its session with only the new message", c)
        check(c["pid"] == first, "the same claude answers, none is started for it")

        switch(m, "gemini-4-neon")
        c = turn("third", "Gemini answers")
        check(c["agy"] and c["model"].startswith("gemini-4-neon-") and "first usetool" in c["prompt"] and "Claude answers" in c["prompt"],
              "Gemini takes over with the conversation so far", c)
        check("MARK-OTHER" in c["prompt"] and "MARK-CLAUDE" not in c["prompt"] and "MARK-AGENTS" not in c["prompt"],
              "gets OTHER.md only", c["prompt"][:900])
        switch(m, "claude-sonnet-5-6")
        c = turn("fourth", lambda: m.screen().count("Claude answers") >= 1)
        check(c["model"] == "claude-sonnet-5-6" and c["resume"] == session and "third" in c["prompt"] and "first usetool" not in c["prompt"],
              "back at Claude it hears only what it missed", c)
        check(m.wait(lambda: not alive(first), 10), "the claude with the other model has ended")

        n = len(turns())
        m.send("slowly")
        check(m.wait("part5", 20), "text appears as it is written", m.screen())
        pid = turns()[-1]["pid"]
        m.esc_esc()
        time.sleep(0.5)
        c = turn("after the stop", "Claude answers")
        check(len(turns()) == n + 2 and c["pid"] == pid, "Esc Esc ends the answer, the program goes on", c)
        check(c["prompt"].strip() == "after the stop", "and gets only the new message", c["prompt"])
        m.send("breaks")
        check(m.wait("limit reached", 15), "its error is shown", m.screen())
        c = turn("and again", "Claude answers")
        check(c["pid"] != pid and c["resume"] == session, "a claude that ended is started again in its session", c)
        m.send("/usage")
        check(m.wait("37%", 10), "/usage shows how much of the subscription is used", m.screen())
        m.key(ESC, 0.5)
        problems = [p for p in m.problems() if "limit reached" not in p]
        check(not problems, "no warnings", "\n".join(problems)[:900])
        bridge = [p for p in (box.home / ".nominal" / "bridge").iterdir() if p.name.startswith("claude-")]
        check(len(bridge) == 1, "one chat is noted for Claude", bridge)
    finally:
        for maki in check.makis:
            maki.term.kill()
        box.remove()


@test
def subscription_helper(check):
    """# in /model tells the subscription's program to give simple work to that model"""
    box = Box()
    box.program("claude", FAKE_CLI)
    box.program("agy", FAKE_CLI)
    try:
        m = check.maki(box=box, keys=(), launcher=True)
        check(m.ready(), "starts without any API key", m.screen())

        def turns():
            return [c for c in cli_calls(box) if "bypassPermissions" in c["args"] or "auto" in c["args"]]

        def started():
            f = box.bin / "starts.jsonl"
            return [json.loads(l) for l in f.read_text("utf-8").splitlines()] if f.exists() else []

        m.send("first hello")
        check(m.wait(lambda: len(turns()) >= 1, 20), "the first turn goes to Claude", m.screen())
        check(m.wait("Claude answers", 15), "it answers", m.screen())
        c = turns()[-1]
        session = "cla-%d" % c["pid"]
        system = " ".join(c["args"])
        check("simple work" not in system, "without an assignment the instructions stay as they were", system[-500:])

        assign(m, "claude-haiku-5-5")
        state = "home/AppData/Roaming/maki/model-tiers" if WINDOWS else "home/.local/state/maki/model-tiers"
        tiers = (box.root / state).read_text("utf-8") if (box.root / state).exists() else ""
        check("claude-sub/claude-haiku-5-5" in tiers, "# assigns the weak tier", tiers)

        n = len(turns())
        m.send("second hello")
        check(m.wait(lambda: len(turns()) > n, 20), "the next turn goes on", m.screen())
        check(m.wait("Claude answers", 15), "it answers again", m.screen())
        c = turns()[-1]
        system = " ".join(c["args"])
        check("simple work" in system and 'model "haiku"' in system,
              "the assigned Haiku is in the instructions, as Claude's own subagents", system[-700:])
        check("agent run --read-only --model claude-sub/claude-haiku-5-5" not in system,
              "no second process for a model of the subscription itself", system[-700:])
        check(c["resume"] == session, "the conversation is kept when the instructions change", c)
        check("context-update" not in c["prompt"], "and the instructions for maki's own tools stay out of it", c["prompt"][-900:])

        check(m.wait(lambda: started() and 'model "haiku"' in " ".join(started()[-1]["args"]), 15),
              "the claude started while typing gets the same instructions", [s["args"] for s in started()][-1:])

        # A worker on a subscription model: agent run --model claude-sub/... is --agent claude --model <bare id>
        p = subprocess.run([nominal_path(), "agent", "run", "--read-only", "--model", "claude-sub/claude-haiku-5-5", "say hi"],
                           env=box.env(), cwd=box.work, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, timeout=60)
        out = p.stdout.decode("utf-8", "replace")
        c = cli_calls(box)[-1]
        check(p.returncode == 0 and "Claude answers" in out and c["model"] == "claude-haiku-5-5" and "--agent" not in c["args"],
              "a worker on claude-sub/... runs Claude with the bare id, no --agent", (out[-200:], c["args"]))
        check(not [p for p in m.problems() if "limit reached" not in p], "no warnings", "\n".join(m.problems())[:900])
    finally:
        for maki in check.makis:
            maki.term.kill()
        box.remove()


def lm_model(key, options=("off", "on"), context=0, **more):
    """As LM Studio lists it. context: it is loaded, with this many tokens"""
    return {"type": "llm", "key": key, "display_name": key, "max_context_length": 131072,
            "loaded_instances": [{"id": key, "config": {"context_length": context}}] if context else [],
            "capabilities": {"vision": False, "trained_for_tool_use": True, "reasoning": {"allowed_options": list(options), "default": options[-1]}},
            **more}


# The loaded one is neither the first nor the only one trained for tools
LM_MODELS = [
    {"type": "embedding", "key": "text-embedding-nomic-embed-text-v1.5", "display_name": "Nomic", "loaded_instances": [], "max_context_length": 2048},
    lm_model("google/gemma-4-26b-a4b"),
    lm_model("openai/gpt-oss-20b", ("low", "medium", "high")),
    lm_model("qwen/qwen3-8b", context=24576),
]


def local_server(check, local, script=None):
    """A mock with local models, and a box that is told its address"""
    mock = Mock(script, local)
    box = Box({"home/.nominal/local": mock.url[: -len("/v1")]})
    check.boxes.append((mock, box))
    return mock, box


def no_subscriptions(box):
    """PATH without the claude and agy of this computer: a subscription would be the first choice"""
    names = [n + e for n in ("claude", "agy") for e in (("", ".exe", ".cmd", ".bat") if WINDOWS else ("",))]
    dirs = [d for d in box.env()["PATH"].split(os.pathsep) if d and not any((Path(d) / n).is_file() for n in names)]
    return {"PATH": os.pathsep.join(dirs)}


def nominal_run(box, *args, **env):
    env = {**box.env(), **no_subscriptions(box), "NOMINAL_MAKI": maki_path(), **env}
    p = subprocess.run([nominal_path(), *args], env=env, cwd=box.work, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, timeout=60)
    return p.returncode, p.stdout.decode("utf-8", "replace")


def chat_models(mock):
    return [r["body"]["model"] for r in mock.chats()]


@test
def local_ai(check):
    """LM Studio's models without any key"""
    mock, box = local_server(check, lm_studio(LM_MODELS), answering({"runenv": bash("env")}))
    m = check.maki(box=box, mock=mock, keys=(), launcher=True, env={"LM_API_TOKEN": "lm-token-for-tests", **no_subscriptions(box)})
    check(m.ready(), "starts without any key", m.screen())
    m.send("hello there")
    check(m.wait("Mock answer."), "a message is answered", m.screen())
    first = m.main_chats()[0]
    check(first["path"] == "/v1/chat/completions" and first["body"]["model"] == "qwen/qwen3-8b", "by the loaded model, under its whole id",
          (first["path"], first["body"]["model"]))
    check("reasoning_effort" not in first["body"], "no effort for a model that has none", first["body"].get("reasoning_effort"))
    asked = [r for r in mock.requests if r["path"] == "/api/v1/models"] + [first]
    sent = [{k.lower(): v for k, v in r["headers"].items()}.get("authorization") for r in asked]
    check(len(asked) > 1 and set(sent) == {"Bearer lm-token-for-tests"}, "LM_API_TOKEN goes along", sent)
    m.send("runenv")
    check(m.wait("done tool"), "a command runs", m.screen())
    leaked = [l for l in tool_results(m.main_chats()[-1]["body"])[-1].split("\n") if "lm-token-for-tests" in l]
    check(not leaked, "the model's shell doesn't see the token", leaked)
    m.send("/compact")
    check(m.wait(lambda: any("tools" not in r["body"] for r in mock.chats())), "a side request", m.screen())
    time.sleep(1.5)  # the title
    check(set(chat_models(mock)) == {"qwen/qwen3-8b"}, "title and summary load no other model", chat_models(mock))

    m.send("/model")
    m.wait("LM Studio")
    m.type("-")  # unfolds the list, all of them have one
    check(m.wait(lambda: all(x["key"] in m.screen() for x in LM_MODELS[1:])), "/model has the chat models", m.screen())
    check("nomic" not in m.screen().lower(), "and not the one for embeddings", m.screen())
    m.key(BACKSPACE)
    m.type("gpt-oss")
    m.key(ENTER, 1.0)
    n = len(m.main_chats())
    m.send("and now you")
    check(m.wait_chats(n + 1), "another model is asked", m.screen())
    body = m.main_chats()[-1]["body"]
    check(body["model"] == "openai/gpt-oss-20b" and body.get("reasoning_effort") in ("low", "medium", "high"), "with an effort, because it has them",
          (body["model"], body.get("reasoning_effort")))
    check(not m.problems(), "no warnings", "\n".join(m.problems())[:900])


@test
def local_ai_and_key(check):
    mock, box = local_server(check, lm_studio(LM_MODELS))
    m = check.maki(box=box, mock=mock, launcher=True, env=no_subscriptions(box))
    m.ready()
    m.send("hello there")
    check(m.wait("Mock answer."), "a message is answered", m.screen())
    check(set(chat_models(mock)) == {"deepseek-v4-1-flash-1017"}, "with a key its model stays the default", chat_models(mock))
    switch(m, "qwen3-8b")
    n = len(m.main_chats())
    m.send("and now you")
    check(m.wait_chats(n + 1) and chat_models(mock)[-1] == "qwen/qwen3-8b", "the local one is in /model too", m.screen())


@test
def local_ai_ollama(check):
    mock, box = local_server(check, ollama(["qwen3:8b", "gemma4:4b"]))
    m = check.maki(box=box, mock=mock, keys=(), launcher=True, env=no_subscriptions(box))
    check(m.ready(), "starts without any key", m.screen())
    m.send("hello there")
    check(m.wait("Mock answer."), "a message is answered", m.screen())
    m.send("/model")
    m.wait("Ollama")
    m.type(":")
    check(m.wait(lambda: "Ollama" in m.screen() and "gemma4:4b" in m.screen()), "/model has Ollama's models", m.screen())
    check(set(chat_models(mock)) == {"qwen3:8b"}, "all went to its first model", chat_models(mock))
    code, out = nominal_run(box, "agent", "models")
    check(code == 0 and "ollama/qwen3:8b" in out, "nominal agent models has them as ollama/", out)


@test
def local_ai_commands(check):
    mock, box = local_server(check, lm_studio(LM_MODELS), lambda body: reply("the report"))
    run = lambda *args, **env: nominal_run(box, *args, **env)
    server = re.compile(r"^(LM Studio|Ollama|Local server) at ", re.M)
    address = mock.url[: -len("/v1")]
    code, out = run("local")
    check(code == 0 and "LM Studio" in out and address in out and "qwen/qwen3-8b" in out and "nomic" not in out, "nominal local shows what it found", out)
    check(server.search(out) and re.search(r"qwen/qwen3-8b +24k +loaded", out), "with the context it is loaded with", out)
    code, out = run("agent", "models")
    check(code == 0 and "local/openai/gpt-oss-20b" in out and "nomic" not in out, "nominal agent models has them", out)
    code, out = run("agent", "run", "--model", "local/openai/gpt-oss-20b", "say something")
    check(code == 0 and "the report" in out, "a worker on a local model", out)
    check(set(chat_models(mock)) == {"openai/gpt-oss-20b"}, "on the one that was asked for", chat_models(mock))
    code, out = run("agent", "run", "--model", "local/qwen/qwen3-8b", "say something")
    check(code == 0 and "the report" in out and chat_models(mock)[-1] == "qwen/qwen3-8b", "and on the loaded one", out)

    code, out = run("local", "off")
    check(code == 0, "nominal local off", out)
    seen = len(mock.requests)
    out = run("agent", "models")[1]
    check("local/" not in out and len(mock.requests) == seen, "then the models are gone and nobody is asked", out)
    code, out = run("local", address)
    check(code == 0 and "local/qwen/qwen3-8b" in run("agent", "models")[1], "nominal local <address> brings them back", out)

    for rubbish in ("rubbish", [1, 2], {"error": "no"}, {"models": "x", "data": 5}, {"models": [1, {}, {"key": 5}], "data": [None, {"id": []}]}):
        mock.local = lambda path: rubbish
        code, out = run("local")
        check(code == 0 and out.strip() and not server.search(out), "no server: %s" % json.dumps(rubbish), out)
        code, out = run("agent", "models", MISTRAL_API_KEY_VIBE="fake-key-for-tests")
        check(code == 0 and "local/" not in out and "mistral-vibe/" in out, "and the other models are there", out)
    m = check.maki(box=box, mock=mock, launcher=True, env=no_subscriptions(box))
    m.ready()
    m.send("hello there")
    check(m.wait("the report"), "nominal starts with such a server", m.screen())


LM_FULL = ("The number of tokens to keep from the initial prompt is greater than the context length. Try to load the model "
           "with a larger context length, or provide a shorter input")


@test
def local_ai_full_context(check):
    """LM Studio's words for a context that is full are none maki knows"""
    refuse = {"chats": 0, "all": False}

    def script(body):
        if refuse["all"] or body.get("tools") and refuse["chats"]:
            refuse["chats"] = 0
            return reply(status=400, error=LM_FULL)
        return None if body.get("tools") else reply("A summary.")

    mock, box = local_server(check, lm_studio(LM_MODELS), script)
    m = check.maki(box=box, mock=mock, keys=(), launcher=True, env=no_subscriptions(box))
    m.ready()
    for n, text in enumerate(("first words", "second words"), 1):
        m.send(text)
        check(m.wait_chats(n) and m.wait("Mock answer."), "answered: " + text, m.screen())
        time.sleep(0.5)
    refuse["chats"] = 1
    m.send("third words")
    check(m.wait_chats(4), "after the refusal it is asked again", m.screen())
    last = history_text(m.main_chats()[-1]["body"])
    check("A summary." in last and "first words" not in last, "with a summary in place of the chat", last)
    time.sleep(1)

    refuse["all"] = True
    n = len(mock.chats())
    m.send("fourth words")
    check(m.wait("context length exceeded"), "if that doesn't help, the error is shown", m.screen())
    time.sleep(3)
    asked = len(mock.chats())
    time.sleep(2)
    check(asked == len(mock.chats()) and asked - n < 10, "and nothing is asked over and over", (n, asked, len(mock.chats())))


@test
def local_ai_context(check):
    """The window of a chat follows the context the model is loaded with"""
    loaded = lm_model("qwen/qwen3-8b", context=32768)
    models = [loaded]
    mock, box = local_server(check, lm_studio(models))
    m = check.maki(box=box, mock=mock, launcher=True, env={"LM_API_TOKEN": "lm-token-for-tests", **no_subscriptions(box)})
    m.ready()
    switch(m, "qwen3-8b")
    m.send("hello there")
    check(m.wait("of 32.8k"), "the window is the loaded context", m.screen())

    def reload(context, then=lambda: None):
        loaded["loaded_instances"][0]["config"]["context_length"] = context
        time.sleep(10.5)  # nominal asks every 10 s at most
        then()
        m.type("go on")

    reload(24576)
    check(m.wait("of 24.6k"), "less context: the window shrinks while the user types", m.screen())
    m.clear_input()

    def open_model():
        m.send("/model")
        m.wait("Models")
        m.type("downloaded")
        check(m.wait("later/downloaded-since"), "/model has what came after the start", m.screen())
        m.key(ESC, 0.7)

    models.append(lm_model("later/downloaded-since"))
    reload(40960, open_model)
    check(m.wait("of 41k"), "more context: /model and the window grows", m.screen())
    m.clear_input()

    reload(8192)
    check(m.wait("of 8.2k"), "less again", m.screen())
    m.key(ENTER)
    check(m.wait("context of 8192 tokens"), "the notice has the new number", m.screen())
    sent = [{k.lower(): v for k, v in r["headers"].items()}.get("authorization") for r in mock.requests if r["path"] == "/api/v1/models"]
    check(len(sent) > 3 and set(sent) == {"Bearer lm-token-for-tests"}, "asked with LM_API_TOKEN", sent)
    switch(m, "deepseek-v4-1-flash")
    check(m.wait("of 400k"), "with a cloud model the cap is gone", m.screen())
    check(not m.problems(), "no warnings", "\n".join(m.problems())[:900])


@test
def local_ai_load(check):
    """A model that is not loaded is loaded while the user types"""
    model = lm_model("qwen/qwen3-8b")
    loads = lambda: [r for r in mock.chats() if r["body"].get("max_tokens") == 1]

    def script(body):
        if body.get("max_tokens") == 1:
            model["loaded_instances"] = [{"id": model["key"], "config": {"context_length": 24576}}]

    mock, box = local_server(check, lm_studio([model]), script)
    m = check.maki(box=box, mock=mock, launcher=True, env={"LM_API_TOKEN": "lm-token-for-tests", **no_subscriptions(box)})
    m.ready()

    def type_later(text):
        time.sleep(10.5)  # nominal asks every 10 s at most
        m.clear_input()
        m.type(text)
        time.sleep(2)

    m.type("hello")
    time.sleep(1.5)
    check(not loads(), "nothing is loaded for a cloud model", loads())
    m.clear_input()
    switch(m, "qwen3-8b")
    m.type("/usage")
    time.sleep(1)
    check(not loads(), "nor for a command", loads())
    m.clear_input()
    m.type("hello")
    check(m.wait("LM Studio loads qwen/qwen3-8b"), "it says that the model loads", m.screen())
    check(m.wait("24.6k context"), "and the window is what it was loaded with", m.screen())
    check([(r["body"]["model"], len(r["body"]["messages"])) for r in loads()] == [("qwen/qwen3-8b", 1)], "by one small request", loads())
    check({r["headers"].get("Authorization", r["headers"].get("authorization")) for r in loads()} == {"Bearer lm-token-for-tests"},
          "with the token", [r["headers"] for r in loads()])
    check(len(mock.chats()) == 1, "and no message was sent", chat_models(mock))
    type_later("still typing")
    check(len(loads()) == 1, "nothing more while it is loaded", loads())
    model["loaded_instances"] = []
    type_later("after a break")
    check(m.wait(lambda: len(loads()) == 2), "unloaded again, it is loaded again", loads())
    model["loaded_instances"] = []
    m.clear_input()
    switch(m, "deepseek-v4-1-flash")
    type_later("to the cloud")
    check(len(loads()) == 2, "but not while the chat uses a cloud model", loads())
    check(not m.problems(), "no warnings", "\n".join(m.problems())[:900])


@test
def local_ai_load_ollama(check):
    mock, box = local_server(check, ollama(["qwen3:8b", "gpt-oss:120b-cloud"]))
    m = check.maki(box=box, mock=mock, keys=(), launcher=True, env=no_subscriptions(box))
    m.ready()
    loads = lambda: [r["body"] for r in mock.requests if r["path"] == "/api/generate"]
    m.type("hello")
    check(m.wait(lambda: loads()), "Ollama is asked to load while the user types", m.screen())
    time.sleep(1)
    m.type(" and more")
    time.sleep(1)
    check(loads() == [{"model": "qwen3:8b"}] and not mock.chats(), "once, without a message", (loads(), mock.chats()))
    m.clear_input()
    switch(m, "cloud")
    check(m.wait("gpt-oss:120b-cloud"), "a model in Ollama's cloud is chosen", m.screen())
    m.type("hello")
    time.sleep(2)
    check(len(loads()) == 1, "not for a model in Ollama's cloud", loads())
    check(not m.problems(), "no warnings", "\n".join(m.problems())[:900])


@test
def local_ai_proxy(check):
    """A proxy can't reach this computer"""
    mock, box = local_server(check, lm_studio(LM_MODELS))
    dead = {"http_proxy": "http://127.0.0.1:9", "no_proxy": "", "NO_PROXY": ""}
    m = check.maki(box=box, mock=mock, keys=(), launcher=True, env={**dead, **no_subscriptions(box)})
    check(m.ready(), "starts", m.screen())
    m.send("hello there")
    check(m.wait("Mock answer."), "a local model answers despite the proxy", m.screen())


@test
def images(check):
    files = {"work/i%d.png" % i: png() for i in range(25)}
    calls = [("view_image", {"path": "i%d.png" % i}) for i in range(25)]
    m = check.maki(answering({"look": calls}), files=files)
    m.ready()
    m.send("look at them")
    check(m.wait("Mock answer.", 30), "25 images were looked at", m.screen())
    body = m.main_chats()[-1]["body"]
    text = json.dumps(body)
    count = text.count('"type": "image_url"')
    check(0 < count <= 20, "at most 20 images go along", count)
    check("Older image removed" in text, "older ones are replaced by a note")


@test
def user_lua(check):
    config = "home/AppData/Roaming/maki" if WINDOWS else "home/.config/maki"
    m = check.maki(files={config + "/lua/user.lua": "error('boom')\n"})
    check(m.ready(), "starts with a broken user.lua", m.screen())
    check(m.wait("user.lua has an error"), "and says so", m.screen())
    m.send("hi")
    check(m.wait("Mock answer."), "and works", m.screen())
    remote = check.maki(answering({"ping": [("notify_user", {"message": "plug it in"})]}), env={"SSH_CONNECTION": "1 2 3 4"})
    remote.ready()
    remote.send("ping")
    check(remote.wait("plug it in") and remote.wait("done tool"), "notify_user over SSH shows in the terminal", remote.screen())


def switch(m, name):
    m.send("/model")
    m.wait("Models")
    m.type(name)
    m.key(ENTER, 1.0)


def instruction_tools(check):
    def script(body):
        last = body["messages"][-1]
        if "usetool" in json.dumps(last) and "tool_result" not in json.dumps(last) and last["role"] == "user":
            return reply(reasoning="think hard", tools=bash("echo k=${ANTHROPIC_API_KEY-unset}"))
        return reply("answer %d" % len(body["messages"]), reasoning="some thought")

    def marks(m):
        body = m.main_chats()[-1]["body"]
        return [w for w in ("MARK-AGENTS", "MARK-CLAUDE", "MARK-OTHER") if w in system_text(body) + history_text(body)]

    def turn(m, text):
        n = len(m.main_chats())
        m.send(text)
        check(m.wait_chats(n + (2 if "usetool" in text else 1), 15), "turn " + text, m.screen())
        time.sleep(1)

    return script, marks, turn


@test
def instructions(check):
    script, marks, turn = instruction_tools(check)
    m = check.maki(script, keys=("vibe", "claude"), files=OWN_FILES)
    m.ready()
    turn(m, "usetool one")
    check(marks(m) == ["MARK-AGENTS"], "DeepSeek gets AGENTS.md only", marks(m))
    switch(m, "claude-opus-5-6")
    turn(m, "usetool two")
    request = m.main_chats()[-1]
    check(request["path"].startswith("/v1/messages"), "switched to anthropic", request["path"])
    check(marks(m) == ["MARK-CLAUDE"], "Claude gets CLAUDE.md only", marks(m))
    history = history_text(request["body"])
    check("usetool one" in history and '"tool_use"' in history and "k=unset" in history,
          "tool calls survive the switch to Claude; ANTHROPIC_API_KEY is hidden", history[:900])
    switch(m, "deepseek")
    turn(m, "back again")
    body = m.main_chats()[-1]["body"]
    history = history_text(body)
    check(marks(m) == ["MARK-AGENTS"], "back on DeepSeek: AGENTS.md only", marks(m))
    check(history.count('"tool_call_id"') == 2 and "think hard" in history, "tool calls and reasoning survive the way back",
          history[:900])

    # A second chat with another model, then back to the first
    m.key("\x10", 0.8)  # Ctrl+P: earlier chats
    m.key("\x0e", 1.0)  # Ctrl+N: a new one
    switch(m, "claude-opus-5-6")
    turn(m, "second chat")
    check(marks(m) == ["MARK-CLAUDE"], "second chat on Claude: CLAUDE.md", marks(m))
    m.key("\x10", 0.8)
    m.type("usetool one")
    m.key(ENTER, 1.2)
    turn(m, "first chat")
    body = m.main_chats()[-1]["body"]
    check("usetool one" in history_text(body) and marks(m) == ["MARK-AGENTS"], "first chat still gets AGENTS.md",
          (body["model"], marks(m)))


@test
def instructions_other(check):
    """AGENTS.md is for DeepSeek V4.1 Flash alone"""
    script, marks, turn = instruction_tools(check)
    m = check.maki(script, keys=("vibe", "freepi"), files=OWN_FILES)
    m.ready()
    turn(m, "one")
    check(marks(m) == ["MARK-AGENTS"], "DeepSeek of Mistral: AGENTS.md", marks(m))
    for name in ("mistral-5-flash", "zai-glm-5-3-flash"):
        switch(m, name)
        turn(m, "now " + name)
        check(m.main_chats()[-1]["body"]["model"] == name and marks(m) == ["MARK-OTHER"], name + ": OTHER.md only",
              (m.main_chats()[-1]["body"]["model"], marks(m)))
    switch(m, "deepseek-v4.1-flash")
    turn(m, "free")
    check(m.main_chats()[-1]["body"]["model"] == "deepseek-v4.1-flash" and marks(m) == ["MARK-AGENTS"],
          "DeepSeek of freepi: AGENTS.md only", (m.main_chats()[-1]["body"]["model"], marks(m)))


@test
def instructions_print(check):
    """Without a screen maki can't be asked for the model"""
    script, marks, _ = instruction_tools(check)
    state = "home/AppData/Roaming/maki/model" if WINDOWS else "home/.local/state/maki/model"
    vibe = "mistral-vibe/"
    for what, saved, env, args, expect in (
        ("the first choice", None, {}, (), "MARK-AGENTS"),
        ("the saved model", vibe + "mistral-5-flash", {}, (), "MARK-OTHER"),
        ("a saved model without a key", "google/gemini-4-neon", {}, (), "MARK-AGENTS"),
        ("-m", None, {"NOMINAL_MODEL": vibe + "mistral-5-flash"}, ("-m", vibe + "mistral-5-flash"), "MARK-OTHER"),
    ):
        m = check.maki(script, files={**OWN_FILES, **({state: saved} if saved else {})}, env=env, args=("-p", "hello", *args))
        check(m.wait_chats(1, 30), "-p asks: " + what, m.screen())
        if m.main_chats():
            check(marks(m) == [expect], "-p, %s: %s" % (what, expect), (m.main_chats()[-1]["body"]["model"], marks(m)))


@test
def instructions_off(check):
    script, marks, turn = instruction_tools(check)
    bare = check.maki(script, keys=("vibe", "claude"))
    bare.ready()
    turn(bare, "no files")
    check(marks(bare) == [] and not bare.problems(), "no files is fine", bare.problems())
    off = check.maki(script, keys=("vibe", "claude"), files=OWN_FILES, env={"NOMINAL_NO_AGENTS_MD": "1"})
    off.ready()
    turn(off, "none please")
    check(marks(off) == [], "NOMINAL_NO_AGENTS_MD=1 leaves them out", marks(off))
    switch(off, "claude-opus-5-6")
    turn(off, "still none")
    check(marks(off) == [], "for Claude too", marks(off))


BOM = b"\xef\xbb\xbf"
ORIGINAL = {
    "crlf.txt": BOM + b"one\r\ntwo\r\nthree\r\n",
    "bin.dat": bytes(range(256)) * 8,
    "b.txt": b"x\ny\n",
    "c.txt": b"sub\n",
    "d.txt": b"d original\n",
    "e.txt": b"e original\n",
}


def read_all(work):
    return {p.relative_to(work).as_posix(): p.read_bytes() for p in work.rglob("*") if p.is_file() and ".git" not in p.parts}


def pick(m, downs=0):
    m.send("/undo")
    ok = m.wait("Files back to before which message?")
    for _ in range(downs):
        m.key(DOWN, 0.15)
    m.key(ENTER, 1.2)
    return ok


@test
def undo(check):
    box = Box({"work/" + n: data for n, data in ORIGINAL.items()})
    work = box.work
    (work / "folder").mkdir()

    def path(n):
        return str(work / n)

    def edit(n, old, new):
        return {"path": path(n), "old_string": old, "new_string": new}

    first = [("write", {"path": path("new.txt"), "content": "made by the model\n"}),
             ("edit", edit("crlf.txt", "two", "2")),
             ("multiedit", {"path": path("b.txt"), "edits": [{"old_string": "x", "new_string": "X"}]}),
             ("write", {"path": path("bin.dat"), "content": "no longer binary\n"})]
    second = [("batch", {"tool_calls": [{"tool": "edit", "parameters": edit("d.txt", "original", "changed")},
                                        {"tool": "edit", "parameters": edit("crlf.txt", "one", "1")}]}),
              ("edit", edit("crlf.txt", "three", "3")),
              ("task", {"description": "edit c", "prompt": "subwork", "subagent_type": "general"}),
              ("edit", edit("e.txt", "not there", "x")),
              ("edit", edit("folder", "a", "b")),
              ("edit", edit("missing.txt", "a", "b"))]

    def script(body):
        if not body.get("tools"):
            return reply("x")
        last = body["messages"][-1]
        text = last_user(body)
        if "subwork" in content_text(body["messages"][1]):
            return reply("sub done") if last["role"] == "tool" else reply(tools=[("edit", edit("c.txt", "sub", "SUB"))])
        if last["role"] == "tool":
            return reply("finished " + ("one" if "message one" in text else "two"))
        if "message one" in text:
            return reply(tools=first)
        if "message two" in text:
            return reply(tools=second)
        if "slowly" in text:
            return stream()
        return None

    try:
        original = read_all(work)
        m = check.maki(script, box=box)
        m.ready()
        m.send("/undo")
        check(m.wait("Nothing to undo"), "nothing to undo in a new chat", m.screen())
        m.send("message one")
        check(m.wait("finished one", 20), "first changes", m.screen())
        one = read_all(work)
        m.send("message two")
        check(m.wait("finished two", 30), "batch, subagent and refused edits run", m.screen())
        two = read_all(work)
        check(two["c.txt"] == b"SUB\n" and two["d.txt"] == b"d changed\n" and two["e.txt"] == b"e original\n",
              "the edits happened", {k: two.get(k) for k in ("c.txt", "d.txt", "e.txt")})
        check(one != original and two != one and "missing.txt" not in two, "files changed")
        time.sleep(0.5)
        check(pick(m), "/undo lists the messages", m.screen())
        check(read_all(work) == one, "undo to before message two is byte identical", diff_of(read_all(work), one))
        m.send("after undo")
        m.wait("Mock answer.")
        check("These files are as they were earlier" in history_text(m.main_chats()[-1]["body"]),
              "the model is told about the restored files")
        pick(m)  # the newest entry is the undo itself
        check(read_all(work) == two, "undoing the undo brings everything back", diff_of(read_all(work), two))
        pick(m, downs=3)
        check(read_all(work) == original, "undo to before message one: byte identical, the new file is gone",
              diff_of(read_all(work), original))
        m.send("slowly now")
        m.wait("partial2")
        m.send("/undo")
        check(m.wait("still working") and "Files back to" not in m.screen(), "/undo while the model works only says so", m.screen())
        m.esc_esc()
        m.wait("Cancelled.")
        m.send("/quit")
        m.wait(lambda: not m.term.running(), 8)
        session = next(p.stem for p in box.root.rglob("*.jsonl") if p.parent.name == "sessions")
        again = check.maki(script, box=box, args=("-r", session))
        again.ready()
        again.send("/undo")
        check(again.wait("Files back to before which message?") and "message two" in again.screen(),
              "after a restart the steps are still there", again.screen())
        again.key(ESC, 0.6)
        # A file whose present state can't be copied (too large) must be left alone
        (work / "e.txt").write_bytes(b"e original\n")
        big = b"z" * (21 * 1024 * 1024)
        (work / "bin.dat").write_bytes(big)
        pick(again, downs=again_index(again))
        check((work / "bin.dat").read_bytes() == big, "a file that can't be copied first is left alone")
        check(again.wait("Could not restore"), "and it says so", again.screen())
        check(not [p for p in again.problems() if "undo" in p], "no undo warnings", again.problems())
    finally:
        for maki in check.makis:
            maki.term.kill()
        box.remove()


def again_index(m):
    """How far down the entry of "message one" is in the open undo list, which is then closed."""
    m.send("/undo")
    m.wait("Files back to before which message?")
    rows = [l for l in m.term.lines() if "\u00b7" in l and "\u2502" in l]
    m.key(ESC, 0.6)
    return next((i for i, l in enumerate(rows) if "message one" in l), 0)


def diff_of(a, b):
    return {k: (a.get(k, b"(gone)")[:40], b.get(k, b"(gone)")[:40]) for k in set(a) | set(b) if a.get(k) != b.get(k)}


@test
def diff_commits(check):
    diff(check, "commits")


@test
def diff_no_commits(check):
    diff(check, "no commits")


@test
def diff_no_git(check):
    diff(check, "no git")


def diff(check, *kinds):
    import subprocess

    for kind in kinds:
        box = Box({"work/old.txt": "before\n"})
        if kind != "no git":
            git = ["git", "-C", str(box.work), "-c", "user.name=t", "-c", "user.email=t@t"]
            subprocess.run(git + ["init", "-q"], check=True, env=box.env())
            if kind == "commits":
                subprocess.run(git + ["add", "."], check=True, env=box.env())
                subprocess.run(git + ["commit", "-qm", "first"], check=True, env=box.env())
        calls = [("edit", {"path": str(box.work / "old.txt"), "old_string": "before", "new_string": "after"}),
                 ("write", {"path": str(box.work / "fresh.txt"), "content": "brand new\n"}),
                 ("write", {"path": str(box.work / "zlong.txt"), "content": "".join("row %d\n" % i for i in range(80))})]
        try:
            m = check.maki(answering({"change": calls}), box=box)
            m.ready()
            if kind != "no commits":
                m.send("/diff")
                check(m.wait("No changes."), kind + ": nothing changed", m.screen())
            m.send("change it")
            m.wait("done tool", 20)
            m.send("/diff")
            ok = m.wait("+ after") and "- before" in m.screen()
            check(ok and "fresh.txt" in m.screen(), kind + ": /diff shows changed and new files", m.screen())
            if kind == "no git":  # git repos only name new files
                screen = m.screen()
                check(screen.find("fresh.txt") < screen.find("old.txt"), "the files are sorted", screen)
                m.key(ESC + "[F", 0.5)
                check(m.wait("80 + row 79"), "and a long diff is whole, with line numbers", m.screen())
        finally:
            for maki in check.makis:
                maki.term.kill()
            box.remove()


FAKE_NOMINAL = r"""import os, sys
with open(os.path.join(os.path.dirname(__file__), "calls.txt"), "a") as f:
    f.write(" ".join(sys.argv[1:]) + "\n")
"""


def menu_with_draft(check, m, open_menu, choose):
    check(open_menu(), "F1 opens the menu", m.screen())
    m.key(ESC, 0.5)
    check(m.gone("type to search"), "Esc closes it", m.screen())
    m.type("my draft")
    check(open_menu(), "F1 with a draft", m.screen())
    m.key(ESC, 0.5)
    check(m.input_line() == "my draft", "the draft stays", m.input_line())
    for label, command in (("Ask a quick side question", "/btw"), ("Work on a goal", "/goal"),
                           ("Rename this chat", "/rename"), ("show a log file", "/logs"),
                           ("Run a command", "/bg"), ("Change the folder", "/cd")):
        m.clear_input()
        m.type("my draft")
        choose(label)
        check(m.wait(command + " my draft", 3), "menu: %s puts %s before the draft" % (label, command), m.input_line())
        m.type("!")
        check(m.wait(command + " my draft!", 3), "menu: %s leaves the cursor at the end" % label, m.input_line())
        m.clear_input()


@test
def menu_drafts(check):
    menu(check, "drafts")


@test
def menu_entries(check):
    menu(check, "entries")


@test
def menu_actions(check):
    menu(check, "actions")


def menu_actions_of(check, m, box, calls, choose, entry):
    choose("API keys")
    check(m.wait(lambda: "setup" in calls()), "menu: API keys starts nominal setup", calls())
    for label, name in (("Instructions for DeepSeek", "AGENTS.md"), ("Instructions for Claude", "CLAUDE.md"),
                        ("Instructions for all other", "OTHER.md")):
        choose(label)
        check(m.wait(lambda: "_open" in calls() and name in calls()), "menu: %s opens %s" % (label, name), calls())
        check((box.home / ".nominal" / name).exists(), "menu: %s creates the file" % name)
    m.send("hello")
    m.wait("Mock answer.")
    entry("Copy this chat", "hello", None)
    time.sleep(0.8)
    entry("Continue after", "continue", None)
    check(m.wait_chats(2), "menu: continue sends a request", m.screen())
    time.sleep(0.8)
    n = len(m.mock.chats())
    choose("Summarize this chat")
    check(m.wait(lambda: len(m.mock.chats()) > n), "menu: compact", m.screen())
    time.sleep(1.0)
    entry("New chat", LOGO, None)
    check(not m.problems(), "no warnings or errors after all entries", "\n".join(m.problems())[:900])
    m.send("/menu")
    check(m.wait("type to search"), "/menu works too", m.screen())
    m.type("Quit")
    m.key(ENTER, 0.3)
    check(m.wait(lambda: not m.term.running(), 8), "menu: Quit", m.screen())


def menu(check, part):
    box = Box()
    fake = box.program("fake-nominal", FAKE_NOMINAL)

    def calls():
        f = box.bin / "calls.txt"
        return f.read_text() if f.exists() else ""

    try:
        m = check.maki(box=box, env={"NOMINAL_BIN": str(fake)})
        m.ready()

        def open_menu():
            m.key(F1, 0.2)
            return m.wait("type to search", 5)

        def choose(label):
            open_menu()
            m.type(label)
            m.key(ENTER, 0.3)

        if part == "drafts":
            return menu_with_draft(check, m, open_menu, choose)

        def entry(label, expect, close=ESC):
            choose(label)
            check(m.wait(expect, 6), "menu: " + label, m.screen())
            if close:
                m.key(close, 0.7)

        if part == "actions":
            return menu_actions_of(check, m, box, calls, choose, entry)
        entry("Goal: show", "No goal.", None)
        entry("Goal: pause", "No goal.", None)
        entry("Goal: resume", "No goal.", None)
        entry("Goal: end", "No goal.", None)
        entry("Stop the model", "Press Esc twice", None)
        entry("Continue after", "Nothing to continue", None)
        entry("Search in this chat", "Search")
        entry("Choose the model", "Models")
        entry("how long it thinks", "xhigh" if False else "Thinking")
        entry("Budget and tokens", "Token usage")
        entry("Look at files", "../")
        entry("Browse this folder", "../")
        entry("Insert a file", "Nothing to pick", None)
        entry("fold or unfold", "No live output", None)
        entry("read all of it", "No live output", None)
        entry("close it", LOGO, None)
        entry("running command to the background", "No command is running", None)
        entry("What is running", "Tasks")
        entry("See what changed", "No changes.", None)
        entry("Take back changes", "Nothing to undo", None)
        entry("MCP servers", "MCP")
        entry("What it remembers", "No memories", None)
        entry("Colors", "Themes")
        entry("All shortcuts", "Keybindings")
        entry("Earlier chats", "Sessions")
        check(not m.problems(), "no warnings or errors after all entries", "\n".join(m.problems())[:900])
    finally:
        for maki in check.makis:
            maki.term.kill()
        box.remove()


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).parent))
    main()
