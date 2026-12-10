# Copyright (C) 2026 Qualcomm Inc.
#
# SPDX-License-Identifier: GPL-2.0-or-later

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SHELL_DIR = Path(__file__).parents[2] / "lava_dispatcher" / "lava_test_shell"


@pytest.mark.parametrize(
    "helper, command",
    [
        ("lava-power-on", "power_on"),
        ("lava-power-off", "power_off"),
        ("lava-hard-reset", "hard_reset"),
    ],
)
def test_helper_runs_lava_device_command_beside_it(tmp_path, helper, command):
    # A single node test shell does not set LAVA_TEST_BIN, which only the
    # MultiNode helpers get, so the helper has to find lava-device-command
    # in its own directory.
    shutil.copy(SHELL_DIR / helper, tmp_path / helper)
    fake = tmp_path / "lava-device-command"
    fake.write_text('#!/bin/sh\necho "lava-device-command $*"\n')
    fake.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k != "LAVA_TEST_BIN"}

    out = subprocess.run(
        ["sh", str(tmp_path / helper)],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )

    assert out.stdout.strip() == f"lava-device-command {command}"
