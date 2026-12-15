#!/usr/bin/env python3
"""Tests for the 401-streak token renewal nudge (Windows daemon).

Mirror of test_token_renew.py (macOS). The daemon still never mints a
credential — test_freeride.py guards that. These cover the layer above it:
after N consecutive 401s the daemon runs a Claude Code command, checks whether
the *stored* token actually changed, and retries the poll with it.

Run: python -m pytest daemon/tests/test_windows_token_renew.py -x -q
"""
import asyncio
import json
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import daemon.claude_usage_daemon_windows as mod


# --- config parsing ---------------------------------------------------------

def test_renew_defaults_to_on_with_no_config(tmp_path):
    with patch.object(mod, "CONFIG_FILE", tmp_path / "absent"):
        assert mod.read_renew_setting() == mod.RenewPolicy(True, 3, 900.0)


def test_renew_off_is_honored(tmp_path):
    cfg = tmp_path / "config"
    cfg.write_text("clock = auto\ntoken_renew = off\n")
    with patch.object(mod, "CONFIG_FILE", cfg):
        assert mod.read_renew_setting().enabled is False


def test_renew_thresholds_are_read(tmp_path):
    cfg = tmp_path / "config"
    cfg.write_text("token_renew_after = 5\ntoken_renew_cooldown = 60\n")
    with patch.object(mod, "CONFIG_FILE", cfg):
        p = mod.read_renew_setting()
    assert (p.after, p.cooldown) == (5, 60.0)


def test_garbage_thresholds_fall_back_to_defaults(tmp_path):
    cfg = tmp_path / "config"
    cfg.write_text("token_renew_after = soon\ntoken_renew_cooldown = later\n")
    with patch.object(mod, "CONFIG_FILE", cfg):
        p = mod.read_renew_setting()
    assert (p.after, p.cooldown) == (3, 900.0)


# --- streak / cooldown gating ----------------------------------------------

def _renewer_with_stub_nudge(new_token="NEW"):
    r = mod.TokenRenewer()
    r._nudge = MagicMock(return_value=new_token)
    return r


def test_first_401s_do_not_nudge(tmp_path):
    r = _renewer_with_stub_nudge()
    with patch.object(mod, "CONFIG_FILE", tmp_path / "absent"):
        assert asyncio.run(r.on_expired()) is None
        assert asyncio.run(r.on_expired()) is None
        assert r._nudge.call_count == 0
        assert asyncio.run(r.on_expired()) == "NEW"
    assert r._nudge.call_count == 1


def test_cooldown_suppresses_a_second_nudge(tmp_path):
    r = _renewer_with_stub_nudge(new_token=None)
    with patch.object(mod, "CONFIG_FILE", tmp_path / "absent"):
        for _ in range(10):
            asyncio.run(r.on_expired())
    assert r._nudge.call_count == 1


def test_success_resets_the_streak(tmp_path):
    r = _renewer_with_stub_nudge()
    with patch.object(mod, "CONFIG_FILE", tmp_path / "absent"):
        asyncio.run(r.on_expired())
        asyncio.run(r.on_expired())
        r.note_ok()
        assert asyncio.run(r.on_expired()) is None
    assert r._nudge.call_count == 0


def test_off_never_nudges(tmp_path):
    cfg = tmp_path / "config"
    cfg.write_text("token_renew = off\n")
    r = _renewer_with_stub_nudge()
    with patch.object(mod, "CONFIG_FILE", cfg):
        for _ in range(5):
            assert asyncio.run(r.on_expired()) is None
    assert r._nudge.call_count == 0


# --- finding the CLI --------------------------------------------------------

def test_cli_found_off_path_in_native_install_dir(tmp_path):
    """The native installer doesn't always put .local\\bin on PATH — observed on
    a fresh Windows 11 on 2026-12-15 — so the daemon must look there itself."""
    exe = tmp_path / ".local" / "bin" / "claude.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    with patch.object(mod.shutil, "which", return_value=None), \
         patch.object(mod.Path, "home", return_value=tmp_path), \
         patch.dict(mod.os.environ, {"APPDATA": str(tmp_path / "Roaming")}):
        assert mod._claude_binary() == str(exe)


def test_no_cli_anywhere_is_none(tmp_path):
    with patch.object(mod.shutil, "which", return_value=None), \
         patch.object(mod.Path, "home", return_value=tmp_path), \
         patch.dict(mod.os.environ, {"APPDATA": str(tmp_path / "Roaming")}):
        assert mod._claude_binary() is None


# --- the nudge itself -------------------------------------------------------

def test_nudge_without_a_cli_is_a_clean_no_op():
    with patch.object(mod, "_claude_binary", return_value=None):
        assert mod.TokenRenewer()._nudge(3) is None


def test_nudge_stops_at_the_first_command_that_moves_the_token():
    tokens = iter(["OLD", "NEW"])
    ran = []
    with patch.object(mod, "_claude_binary", return_value="C:/claude.exe"), \
         patch.object(mod, "read_token", side_effect=lambda: next(tokens)), \
         patch.object(mod, "_run_renew", side_effect=lambda cmd: ran.append(cmd) or 0):
        assert mod.TokenRenewer()._nudge(3) == "NEW"
    assert len(ran) == 1
    assert ran[0][1:] == ["auth", "status"]


def test_nudge_escalates_then_gives_up_when_the_token_never_changes():
    ran = []
    with patch.object(mod, "_claude_binary", return_value="C:/claude.exe"), \
         patch.object(mod, "read_token", return_value="OLD"), \
         patch.object(mod, "_run_renew", side_effect=lambda cmd: ran.append(cmd) or 0):
        assert mod.TokenRenewer()._nudge(3) is None
    assert len(ran) == 2
    assert ran[1][1] == "-p"
    assert "login" not in " ".join(ran[1])


def test_renew_commands_never_include_auth_login():
    for cmd in mod._renew_commands("C:/claude.exe"):
        assert cmd[1:3] != ["auth", "login"]


def test_renew_runs_without_a_console_window():
    """The tray daemon runs under pythonw.exe; a console child without
    CREATE_NO_WINDOW would flash a black window on the user's desktop."""
    with patch.object(mod.subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True), \
         patch.object(mod.subprocess, "run",
                      return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
        assert mod._run_renew(["C:/claude.exe", "auth", "status"]) == 0
    kwargs = run.call_args.kwargs
    assert kwargs["creationflags"] == 0x08000000
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["timeout"] == mod.RENEW_TIMEOUT


# --- integration with the poll loop -----------------------------------------

def _connected_client(writes):
    client = AsyncMock()
    client.connect = AsyncMock(return_value=None)
    client.is_connected = True
    client.disconnect = AsyncMock()
    client.start_notify = AsyncMock()

    async def cap_write(uuid, data, response=False):
        writes.append(json.loads(data.decode() if isinstance(data, (bytes, bytearray)) else data))

    client.write_gatt_char = AsyncMock(side_effect=cap_write)
    return client


def _run_one_poll(renewer, seen):
    writes = []
    device = MagicMock()
    device.address = "AA:BB:CC:DD:EE:FF"
    client = _connected_client(writes)

    async def go():
        stop_event = asyncio.Event()

        async def fake_poll(token):
            seen.append(token)
            stop_event.set()              # one poll cycle, then unwind
            if token == "OLD":
                raise mod.AuthError(401)
            return {"s": 7, "ok": True}

        with patch.object(mod, "BleakClient", return_value=client), \
             patch.object(mod, "read_token", return_value="OLD"), \
             patch.object(mod, "poll_api", new=fake_poll), \
             patch.object(mod, "_RENEWER", renewer):
            await mod.connect_and_run(device, stop_event)

    asyncio.run(go())
    return writes


def test_poll_retries_once_with_the_renewed_token(tmp_path):
    """401 → nudge → the poll runs again with the new token in the same cycle,
    and the device gets real numbers instead of a no-data beat."""
    renewer = mod.TokenRenewer()
    renewer.on_expired = AsyncMock(return_value="NEW")
    seen = []
    writes = _run_one_poll(renewer, seen)
    assert seen == ["OLD", "NEW"]
    assert {"s": 7, "ok": True} in writes
    assert {"ok": False} not in writes


def test_poll_signals_no_data_when_the_nudge_fails(tmp_path):
    renewer = mod.TokenRenewer()
    renewer.on_expired = AsyncMock(return_value=None)
    seen = []
    writes = _run_one_poll(renewer, seen)
    assert seen == ["OLD"]
    assert {"ok": False} in writes        # → "No data", as before


# --- config encoding (shared by every setting reader) -----------------------

def test_config_is_read_as_utf8_whatever_the_ansi_code_page(tmp_path):
    """On a Traditional-Chinese Windows the ANSI code page is cp950, which can't
    decode the UTF-8 punctuation in config.example. A copied config used to
    raise UnicodeDecodeError out of every setting reader."""
    cfg = tmp_path / "config"
    cfg.write_bytes("# 天氣 — 台北\nweather = 25.03,121.56\nstocks = 2330\n".encode("utf-8"))
    real_read_text = mod.Path.read_text

    def ansi_default(self, encoding=None, errors=None):
        return real_read_text(self, encoding=encoding or "cp950", errors=errors)

    with patch.object(mod, "CONFIG_FILE", cfg), \
         patch.object(mod.Path, "read_text", ansi_default):
        assert mod.read_weather_setting() == "25.03,121.56"
        assert mod.read_stocks_setting() == ["2330"]


def test_config_with_a_notepad_bom_still_reads_its_first_key(tmp_path):
    cfg = tmp_path / "config"
    cfg.write_bytes("weather = 25.03,121.56\n".encode("utf-8-sig"))
    with patch.object(mod, "CONFIG_FILE", cfg):
        assert mod.read_weather_setting() == "25.03,121.56"
