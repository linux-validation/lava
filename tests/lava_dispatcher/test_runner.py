# Copyright (C) 2026 LAVA contributors
#
# Author: Igor Ponomarev <igor.ponomarev@collabora.com>
#
# SPDX-License-Identifier: GPL-2.0-or-later
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import MagicMock, patch

from lava_common.exceptions import JobEndRequested
from lava_common.log import (
    YAMLFileHandler,
    YAMLHTTPHandler,
    YAMLLogger,
    YAMLStderrHandler,
    run_output_sender,
)
from lava_common.yaml import yaml_safe_load
from lava_dispatcher.runner import main, parser, setup_logger


class TestLavaRun(TestCase):
    def test_lava_run_arg_parser_and_logger(self) -> None:
        arg_parser = parser()

        temp_dir_name = self.enterContext(TemporaryDirectory())
        temp_dir_path = Path(temp_dir_name)
        device_yaml_path = temp_dir_path / "device.yaml"
        job_definition_path = temp_dir_path / "job.yaml"

        options = arg_parser.parse_args(
            [
                "--job-id=12345",
                f"--output-dir={temp_dir_name}",
                "--url=example.com",
                "--token=qwerty",
                "--job-log-interval=10",
                f"--device={device_yaml_path}",
                str(job_definition_path),
            ]
        )

        self.enterContext(
            patch("lava_dispatcher.runner.DISPATCHER_DOWNLOAD_DIR", temp_dir_name)
        )
        multiprocess_mock = self.enterContext(patch("lava_common.log.multiprocessing"))

        logger = setup_logger(options)
        self.addCleanup(logger.close)

        self.assertIsInstance(logger, YAMLLogger)
        self.assertEqual(
            {type(h) for h in logger.handlers}, {YAMLFileHandler, YAMLHTTPHandler}
        )

        multiprocess_mock.Process.assert_called_once_with(
            target=run_output_sender,
            args=(
                multiprocess_mock.Queue(),
                "example.com/scheduler/internal/v1/jobs/12345/logs/",
                "qwerty",
                10,
                "12345",
            ),
        )

        self.assertTrue((temp_dir_path / "12345").is_dir())

    def test_lava_run_arg_parser_and_logger_no_url(self) -> None:
        arg_parser = parser()

        temp_dir_name = self.enterContext(TemporaryDirectory())
        temp_dir_path = Path(temp_dir_name)
        device_yaml_path = temp_dir_path / "device.yaml"

        options = arg_parser.parse_args(
            [
                "--job-id=12345",
                f"--output-dir={temp_dir_name}",
                f"--device={device_yaml_path}",
                str(temp_dir_path / "job.yaml"),
            ]
        )

        self.enterContext(
            patch("lava_dispatcher.runner.DISPATCHER_DOWNLOAD_DIR", temp_dir_name)
        )

        logger = setup_logger(options)
        self.addCleanup(logger.close)

        self.assertEqual(
            {type(h) for h in logger.handlers}, {YAMLFileHandler, YAMLStderrHandler}
        )

    def run_main_with_job_end(self, result: str, reason: str) -> tuple[int, dict]:
        temp_dir_path = Path(self.enterContext(TemporaryDirectory()))
        argv = [
            "lava-run",
            "--job-id=12345",
            f"--output-dir={temp_dir_path}",
            f"--device={temp_dir_path / 'device.yaml'}",
            "--skip-sudo-warning",
            str(temp_dir_path / "job.yaml"),
        ]
        job = MagicMock()
        job.secrets.iterate.return_value = []
        job.describe.return_value = {}
        job.run.side_effect = JobEndRequested(result, reason)
        self.enterContext(patch("sys.argv", argv))
        self.enterContext(patch("lava_dispatcher.runner.setproctitle"))
        self.enterContext(
            patch("lava_dispatcher.runner.DISPATCHER_DOWNLOAD_DIR", str(temp_dir_path))
        )
        self.enterContext(patch("lava_dispatcher.runner.signal.signal"))
        self.enterContext(
            patch("lava_dispatcher.runner.parse_job_file", return_value=job)
        )
        ret = main()
        result_yaml = temp_dir_path / "result.yaml"
        return ret, yaml_safe_load(result_yaml.read_text(encoding="utf-8"))

    def test_lava_run_job_end_complete(self) -> None:
        ret, result = self.run_main_with_job_end("complete", "done")
        self.assertEqual(ret, 0)
        self.assertEqual(result["result"], "pass")

    def test_lava_run_job_end_incomplete(self) -> None:
        ret, result = self.run_main_with_job_end("incomplete", "no network")
        self.assertEqual(ret, 1)
        self.assertEqual(result["result"], "fail")
        self.assertEqual(result["error_type"], "Test")
        self.assertEqual(result["error_msg"], "no network")
