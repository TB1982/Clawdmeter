#!/usr/bin/env python3
"""Tests for the battery log (Windows daemon).

The daemon reads the standard BLE Battery Level characteristic the firmware
already publishes, and appends (time, percent) rows to battery.csv so one
charge can be measured end to end.

Run: python -m pytest daemon/tests/test_windows_battery_log.py -x -q
"""
import asyncio
import datetime
from unittest.mock import AsyncMock, patch

from bleak.exc import BleakError

import daemon.claude_usage_daemon_windows as mod


def _on_windows(tmp_path):
    return (patch.object(mod.sys, "platform", "win32"),
            patch.dict(mod.os.environ, {"LOCALAPPDATA": str(tmp_path)}))


def test_rows_are_appended_under_a_header(tmp_path):
    a, b = _on_windows(tmp_path)
    with a, b:
        mod.record_battery(100, datetime.datetime(2026, 12, 15, 9, 0, 0))
        mod.record_battery(99, datetime.datetime(2026, 12, 15, 9, 1, 0))
    lines = (tmp_path / "Clawdmeter" / "battery.csv").read_text(encoding="utf-8").splitlines()
    assert lines == ["time,battery_pct",
                     "2026-12-15 09:00:00,100",
                     "2026-12-15 09:01:00,99"]


def test_csv_rolls_over_past_the_size_cap(tmp_path):
    a, b = _on_windows(tmp_path)
    with a, b, patch.object(mod, "BATTERY_CSV_MAX_BYTES", 10):
        mod.record_battery(80)
        mod.record_battery(79)          # first file is now > 10 bytes → rolled
    d = tmp_path / "Clawdmeter"
    assert (d / "battery.csv.old").exists()
    assert (d / "battery.csv").read_text(encoding="utf-8").splitlines()[0] == "time,battery_pct"


def test_nothing_is_written_off_windows(tmp_path):
    with patch.object(mod.sys, "platform", "linux"), \
         patch.dict(mod.os.environ, {"LOCALAPPDATA": str(tmp_path)}):
        mod.record_battery(50)
    assert not (tmp_path / "Clawdmeter").exists()


def test_session_reads_the_standard_battery_level(tmp_path):
    client = AsyncMock()
    client.read_gatt_char = AsyncMock(return_value=bytearray([87]))
    s = mod.Session(client)
    with patch.object(mod, "record_battery") as rec:
        assert asyncio.run(s.log_battery()) == 87
    client.read_gatt_char.assert_awaited_with(mod.BATTERY_LEVEL_UUID)
    rec.assert_called_once_with(87)


def test_a_failed_read_is_not_retried_on_the_same_link():
    """A diagnostic must never get in the way of the usage poll: one failure,
    one log line, then it stays quiet until the next connection."""
    client = AsyncMock()
    client.read_gatt_char = AsyncMock(side_effect=BleakError("not found"))
    s = mod.Session(client)
    with patch.object(mod, "record_battery") as rec:
        assert asyncio.run(s.log_battery()) is None
        assert asyncio.run(s.log_battery()) is None
    assert client.read_gatt_char.await_count == 1
    rec.assert_not_called()
