import asyncio
import json
import sys
from pathlib import Path

import pytest

from agent_f import launcher as launcher_module
from agent_f.launcher import Launcher
from conftest import FakeExtension, running_broker, wait_for_browsers
from test_broker import WINDOWS_A, call, mcp_client

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "host"))
import agent_f_host  # noqa: E402

pytestmark = pytest.mark.anyio

FIREFOX = {"path": r"C:\Program Files\Firefox Nightly\firefox.exe", "args": ["-P", "work"]}


def make_launcher(tmp_path, running=False):
    starts = []
    launcher = Launcher(tmp_path / "browsers.json", start=lambda path, args: starts.append((path, args)),
                        running=lambda path: running)
    return launcher, starts


async def connect_and_leave(hub, bridge_port):
    ext = FakeExtension(bridge_port, "nightly", "profile-a", WINDOWS_A, firefox=FIREFOX)
    await ext.connect()
    await wait_for_browsers(hub, 1)
    await ext.close()
    await wait_for_browsers(hub, 0)


async def test_starts_the_firefox_that_connected_last(tmp_path):
    launcher, starts = make_launcher(tmp_path)
    async with running_broker(launcher=launcher) as (hub, mcp_port, bridge_port):
        await connect_and_leave(hub, bridge_port)
        saved = json.loads((tmp_path / "browsers.json").read_text())
        assert saved["last"] == "profile-a"
        assert saved["browsers"]["profile-a"]["path"] == FIREFOX["path"]
        assert saved["browsers"]["profile-a"]["args"] == ["-P", "work"]

        relaunched = FakeExtension(bridge_port, "nightly", "profile-a", WINDOWS_A, firefox=FIREFOX)
        original_start = launcher._start

        def start(path, args):
            original_start(path, args)
            asyncio.get_running_loop().create_task(relaunched.connect())

        launcher._start = start
        async with mcp_client(mcp_port) as client:
            text, is_error = await call(client, "list_browsers")
            assert "Not running" in text and f"nightly: {FIREFOX['path']}" in text, text

            text, is_error = await call(client, "list_tabs")
            assert not is_error, text
            assert starts == [(FIREFOX["path"], ["-P", "work"])]
            assert "Agent F started browser nightly" in text
            assert "Slack" in text

            text, is_error = await call(client, "list_tabs", browser="nightly")
            assert not is_error, text
            assert len(starts) == 1, "a connected browser isn't started again"
        await relaunched.close()


async def test_doesnt_start_a_second_copy_of_a_running_firefox(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher_module, "RUNNING_GRACE", 0.3)
    launcher, starts = make_launcher(tmp_path, running=True)
    async with running_broker(launcher=launcher) as (hub, mcp_port, bridge_port):
        await connect_and_leave(hub, bridge_port)
        async with mcp_client(mcp_port) as client:
            text, is_error = await call(client, "list_tabs", browser="nightly")
            assert is_error
            assert "Error (browser_not_connected)" in text
            assert starts == []


async def test_unknown_browsers_still_fail(tmp_path):
    launcher, starts = make_launcher(tmp_path)
    async with running_broker(launcher=launcher) as (hub, mcp_port, bridge_port):
        async with mcp_client(mcp_port) as client:
            text, is_error = await call(client, "list_tabs")
            assert is_error and "Error (no_browser)" in text
            text, is_error = await call(client, "list_tabs", browser="beta")
            assert is_error and "Error (no_such_browser)" in text
            assert starts == []


def test_helper_keeps_only_the_profile_options():
    argv = ["-new-window", "https://app.slack.com/", "-P", "work", "--no-remote", "-osint", "-url", "x"]
    assert agent_f_host.profile_args(argv) == ["-P", "work", "--no-remote"]
    assert agent_f_host.profile_args(["-profile", r"C:\a b\profile"]) == ["-profile", r"C:\a b\profile"]
    assert agent_f_host.profile_args(["-P"]) == ["-P"]
