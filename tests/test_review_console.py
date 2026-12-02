"""Ctrl+C in a real Windows console: a hidden console window of its own, Windows PowerShell running
the real Invoke-ProsBrowser (its ForEach-Object pipe included), a parent process in uv's place and
the real `pros review`. Ctrl+C is a console event to every process there, as the keyboard sends it;
what the owner sees is read back from the console's screen buffer. Only the browser is replaced.
"""

import ctypes
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from shipyap.automation import launch
from shipyap.automation.initialise import initialise

REPO = Path(__file__).resolve().parents[1]
DRIVER = Path(__file__).resolve().parent / "console_driver.py"
WAITING = "Ctrl+C again stops now"
windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows console")


def until(condition, seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.1)
    return bool(condition())


class Console:
    def __init__(self, tmp_path: Path, slow: float) -> None:
        self.dir = tmp_path
        self.marks = tmp_path / "marks"
        self.marks.mkdir()
        config = initialise(tmp_path / "ws", "sample-owner/retry-lab").workspace_root / "pros.toml"
        script = tmp_path / "review.ps1"
        script.write_text(
            f". '{REPO}\\scripts\\browser-launch.ps1'\n"
            f"function uv {{ & '{sys.executable}' '{DRIVER}' uv '{config}' '{self.marks}' }}\n"
            "function Start-Process { param([string]$FilePath) "
            f"[IO.File]::WriteAllText('{tmp_path}\\url.txt', $FilePath) }}\n"
            f"exit (Invoke-ProsBrowser -Command review -Config '{config}' -Port 0)\n",
            "utf-8-sig",
        )
        private = ("PROS_BUFFER_API_KEY", "PUBLISHING_DISABLED", "PROS_ANTHROPIC_API_KEY")
        env = {k: v for k, v in os.environ.items() if k not in private}
        env |= {"SLOW": str(slow), "LOCALAPPDATA": str(tmp_path / "local")}
        # A program started by a background job inherits "ignore Ctrl+C"; an owner's window does not.
        ctypes.WinDLL("kernel32").SetConsoleCtrlHandler(None, False)
        info = subprocess.STARTUPINFO()
        info.dwFlags, info.wShowWindow = subprocess.STARTF_USESHOWWINDOW, 0
        self.shell = subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-NoExit", "-ExecutionPolicy", "Bypass", "-File", str(script)],
            env=env, creationflags=subprocess.CREATE_NEW_CONSOLE, startupinfo=info, cwd=tmp_path,
        )  # fmt: skip
        assert until((tmp_path / "url.txt").exists, 60), self.screen()
        self.url = (tmp_path / "url.txt").read_text()

    def _attach(self, what: str) -> str:
        out = self.dir / "attach.txt"
        command = [sys.executable, str(DRIVER), "attach", str(self.shell.pid), str(out), what]
        subprocess.run(command, creationflags=subprocess.CREATE_NO_WINDOW, timeout=30, check=True)
        return out.read_text("utf-8")

    def screen(self) -> str:
        return " ".join(self._attach("screen").split())  # lines wrap at the window's width

    def ctrl_c(self) -> None:
        assert self._attach("ctrlc") == "sent"

    def open_page(self):
        command = [sys.executable, str(DRIVER), "get", self.url, str(self.dir / "reply.txt")]
        self.client = subprocess.Popen(command, creationflags=subprocess.CREATE_NO_WINDOW)
        assert until((self.marks / "started").exists, 20)

    def reply(self) -> str:
        self.client.wait(30)
        return (self.dir / "reply.txt").read_text("utf-8")

    def running(self) -> bool:
        pid = int((self.marks / "pid").read_text())
        kernel = ctypes.WinDLL("kernel32")
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return False
        try:
            return kernel.WaitForSingleObject(handle, 0) != 0
        finally:
            kernel.CloseHandle(handle)

    def close(self) -> None:
        subprocess.run(
            ["taskkill.exe", "/PID", str(self.shell.pid), "/T", "/F"],
            capture_output=True,
            check=False,
        )
        if self.running():
            pid = (self.marks / "pid").read_text()
            subprocess.run(["taskkill.exe", "/PID", pid, "/F"], capture_output=True, check=False)


@pytest.fixture
def console(tmp_path):
    made = []

    def start(slow):
        made.append(Console(tmp_path, slow))
        return made[0]

    yield start
    for each in made:
        each.close()


@windows_only
def test_one_ctrl_c_says_it_waits_and_the_reply_still_arrives(console):
    window = console(6)
    window.open_page()
    window.ctrl_c()
    assert until(lambda: WAITING in window.screen(), 5), window.screen()
    assert not (window.marks / "finished").exists()  # said while it waits, not afterwards
    assert window.reply() == "200"  # the action's answer is sent before the process ends
    assert until(lambda: not window.running(), 10)
    assert "STOPPED_EARLY" not in window.screen()


@windows_only
def test_a_second_ctrl_c_warns_to_check_buffer(console):
    window = console(60)
    window.open_page()
    window.ctrl_c()
    assert until(lambda: WAITING in window.screen(), 5), window.screen()
    window.ctrl_c()
    assert until(lambda: not window.running(), 10)
    assert until(lambda: "STOPPED_EARLY" in window.screen(), 5), window.screen()
    assert "check Buffer" in window.screen()
    assert not (window.marks / "finished").exists()


def test_without_a_console_the_note_goes_to_standard_output(monkeypatch, capsys):
    def none(*_args, **_kwargs):
        raise OSError

    monkeypatch.setattr(launch, "open", none, raising=False)
    launch.tell_owner("a note")
    assert capsys.readouterr().out == "a note\n"


@pytest.mark.parametrize("error", [BrokenPipeError, OSError, ValueError])
def test_a_note_that_cannot_be_shown_never_raises(monkeypatch, error):
    def broken(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(launch, "open", broken, raising=False)
    monkeypatch.setattr(launch, "print", broken, raising=False)
    launch.tell_owner("a note")
