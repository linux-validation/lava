# Copyright (C) 2014-2019 Linaro Limited
#
# Author: Neil Williams <neil.williams@linaro.org>
#
# SPDX-License-Identifier: GPL-2.0-or-later
from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING

import pexpect

from lava_common.decorators import nottest
from lava_common.exceptions import (
    ConnectionClosedError,
    JobEndRequested,
    JobError,
    LAVATimeoutError,
    TestError,
)
from lava_dispatcher import kvm_client
from lava_dispatcher.action import Pipeline
from lava_dispatcher.actions.commands import CommandAction
from lava_dispatcher.actions.test.mixins import ReportMixin
from lava_dispatcher.connection import SignalMatch
from lava_dispatcher.logical import RetryAction
from lava_dispatcher.protocols.multinode import MultinodeProtocol

if TYPE_CHECKING:
    from typing import Any

    from lava_dispatcher.job import Job


# The timestamp of a kernel message, like '[   77.462092]'
KERNEL_TIMESTAMP = re.compile(r"\[\s*\d+\.\d+\]")


def handle_testcase(params):
    data = {}
    for param in params:
        parts = param.split("=", maxsplit=1)
        if len(parts) == 2:
            key, value = parts
            key = key.lower()
            data[key] = value
        elif KERNEL_TIMESTAMP.search(" ".join(params)):
            raise TestError(
                f"Malformed parameter for signal: {param!r} "
                "(signal corrupted by a kernel message, consider 'lava-signal: kmsg')"
            )
        else:
            raise TestError(f"Malformed parameter for signal: {param!r}")
    return data


@nottest
class TestShellRetry(RetryAction):
    name = "lava-test-retry"
    description = "Retry wrapper for lava-test-shell"
    summary = "Retry support for Lava Test Shell"

    def populate(self, parameters):
        self.pipeline = Pipeline(parent=self, job=self.job, parameters=parameters)
        self.pipeline.add_action(TestShellAction(self.job))


# FIXME: move to utils and call inside the overlay
class PatternFixup:
    def __init__(self, testdef, count):
        """
        Like all good arrays, the count is expected to start at zero.
        Avoid calling from validate() or populate() - this needs the
        RepoAction to be running.
        """
        super().__init__()
        self.pat = None
        # Use the same default dict from previous LAVA versions to keep
        # compatibility.
        self.fixup = {
            "PASS": "pass",
            "FAIL": "fail",
            "SKIP": "skip",
            "UNKNOWN": "unknown",
        }
        if isinstance(testdef, dict) and "metadata" in testdef:
            self.testdef = testdef
            self.name = "%d_%s" % (count, testdef["metadata"].get("name"))
        else:
            self.testdef = {}
            self.name = None

    def valid(self):
        return self.fixupdict() and self.pattern() and self.name

    def update(self, pattern, fixupdict):
        if not isinstance(pattern, str):
            raise TestError("Unrecognised test parse pattern type: %s" % type(pattern))
        try:
            self.pat = re.compile(pattern, re.M)
        except re.error as exc:
            raise TestError(f"Error parsing regular expression {self.pat!r}: {exc}")
        self.fixup = fixupdict

    def fixupdict(self):
        if "parse" in self.testdef and "fixupdict" in self.testdef["parse"]:
            self.fixup = self.testdef["parse"]["fixupdict"]
        return self.fixup

    def pattern(self):
        if "parse" in self.testdef and "pattern" in self.testdef["parse"]:
            self.pat = self.testdef["parse"]["pattern"]
            if not isinstance(self.pat, str):
                raise TestError(
                    "Unrecognised test parse pattern type: %s" % type(self.pat)
                )
            try:
                self.pat = re.compile(self.pat, re.M)
            except re.error as exc:
                raise TestError(f"Error parsing regular expression {self.pat!r}: {exc}")
        return self.pat


@nottest
class TestShellAction(ReportMixin):
    """
    Sets up and runs the LAVA Test Shell Definition scripts.
    Supports a pre-command-list of operations necessary on the
    booted image before the test shell can be started.
    """

    name = "lava-test-shell"
    description = "Executing lava-test-runner"
    summary = "Lava Test Shell"
    timeout_exception = LAVATimeoutError

    def __init__(self, job: Job):
        super().__init__(job)
        self.signal_director = self.SignalDirector(job, None)  # no default protocol
        self.patterns = {}
        self.signal_match = SignalMatch()
        self.definition = None
        self.reports: dict[str, dict[str, Any]] = {}
        self.start = None
        self.testdef_dict = {}
        # noinspection PyTypeChecker
        self.pattern = PatternFixup(testdef=None, count=0)
        self.current_run = None
        self.device_commands = False
        # Whether a test has driven the device's KVM, so that teardown
        # releases what it may have left held or inserted.
        self.kvm_used = False

    def _reset_patterns(self):
        # Extend the list of patterns when creating subclasses.
        self.patterns = {
            "exit": "<LAVA_TEST_RUNNER EXIT>",
            "error": "<LAVA_TEST_RUNNER INSTALL_FAIL>",
            "eof": pexpect.EOF,
            "timeout": pexpect.TIMEOUT,
            "signal": r"<LAVA_SIGNAL_(\S+) ([^>]+)>",
        }
        # noinspection PyTypeChecker
        self.pattern = PatternFixup(testdef=None, count=0)

    def validate(self):
        if "definitions" not in self.parameters:
            raise JobError("Missing test 'definitions'")

        for testdef in self.parameters["definitions"]:
            if "repository" not in testdef:
                self.errors_add("Repository missing from test definition")
        self._reset_patterns()
        self.device_commands = bool(self.parameters.get("device_commands", False))
        super().validate()

    def run(self, connection, max_end_time):
        """
        Common run function for subclasses which define custom patterns
        """
        super().run(connection, max_end_time)

        # Get the connection, specific to this namespace
        connection_namespace = self.parameters.get("connection-namespace")
        parameters = None
        if self.timeout.can_skip(self.parameters):
            self.logger.info(
                "The timeout has 'skip' enabled. "
                "If this test action block times out, the job will continue at the next action block."
            )

        if connection_namespace:
            self.logger.debug("Using connection namespace: %s", connection_namespace)
            parameters = {"namespace": connection_namespace}
        else:
            parameters = {"namespace": self.parameters.get("namespace", "common")}
            self.logger.debug("Using namespace: %s", parameters["namespace"])
        connection = self.get_namespace_data(
            action="shared",
            label="shared",
            key="connection",
            deepcopy=False,
            parameters=parameters,
        )

        if not connection:
            self.logger.error(
                "No connection to the DUT, Check that a boot action precede test actions"
            )
            if connection_namespace:
                self.logger.error(
                    "Also check actions in namespace %r", connection_namespace
                )
            raise JobError("No connection to the DUT")

        self.signal_director.connection = connection

        pattern_dict = {self.pattern.name: self.pattern}
        # pattern dictionary is the lookup from the STARTRUN to the parse pattern.
        self.set_namespace_data(
            action=self.name,
            label=self.name,
            key="pattern_dictionary",
            value=pattern_dict,
        )
        if self.character_delay > 0:
            self.logger.debug(
                "Using a character delay of %i (ms)", self.character_delay
            )

        if not connection.prompt_str:
            connection.prompt_str = [
                self.job.device.get_constant("default-shell-prompt")
            ]
            # FIXME: This should be logged whenever prompt_str is changed, by the connection object.
            self.logger.debug(
                "Setting default test shell prompt %s", connection.prompt_str
            )
        connection.timeout = self.connection_timeout
        # force an initial prompt - not all shells will respond without an excuse.
        connection.sendline(connection.check_char)
        self.wait(connection)

        # use the string instead of self.name so that inheriting classes (like multinode)
        # still pick up the correct command.
        running = self.parameters["stage"]
        pre_command_list = self.get_namespace_data(
            action="test", label="lava-test-shell", key="pre-command-list"
        )
        lava_test_results_dir = self.get_namespace_data(
            action="test", label="results", key="lava_test_results_dir"
        )
        lava_test_sh_cmd = self.get_namespace_data(
            action="test", label="shared", key="lava_test_sh_cmd"
        )

        # Any errors arising from this command are not checked.
        # If the result of the command means that lava-test-runner cannot be found,
        # this will cause the job to time out as Incomplete.
        if pre_command_list:
            for command in pre_command_list:
                connection.sendline(command, delay=self.character_delay)
                connection.wait()

        if lava_test_results_dir is None:
            raise JobError(
                "Nothing to run. Maybe the 'deploy' stage is missing, "
                "otherwise this is a bug which should be reported."
            )

        self.logger.debug("Using %s" % lava_test_results_dir)
        if lava_test_sh_cmd:
            connection.sendline(
                "export SHELL=%s" % lava_test_sh_cmd, delay=self.character_delay
            )
            connection.wait()

        # source the environment file containing device-specific shell variables
        connection.sendline(
            ". %s/environment" % lava_test_results_dir,
            delay=self.character_delay,
            check=True,
        )
        connection.wait()

        try:
            feedbacks = []
            for feedback_ns in self.data.keys():
                feedback_connection = self.get_namespace_data(
                    action="shared",
                    label="shared",
                    key="connection",
                    deepcopy=False,
                    parameters={"namespace": feedback_ns},
                )
                if feedback_connection == connection:
                    continue
                if feedback_connection:
                    self.logger.debug(
                        "Will listen to feedbacks from '%s' for 1 second", feedback_ns
                    )
                    feedbacks.append((feedback_ns, feedback_connection))

            with connection.test_connection() as test_connection:
                # the structure of lava-test-runner means that there is just one TestAction and it must run all definitions
                test_connection.sendline(
                    "%s/bin/lava-test-runner %s/%s"
                    % (lava_test_results_dir, lava_test_results_dir, running),
                    delay=self.character_delay,
                )

                test_connection.timeout = min(
                    self.timeout.duration, self.connection_timeout.duration
                )
                self.logger.info(
                    "Test shell timeout: %ds (minimum of the action and connection timeout)",
                    test_connection.timeout,
                )

                # Because of the feedbacks, we use a small value for the
                # timeout.  This allows to grab feedback regularly.
                last_check = time.monotonic()
                while self._keep_running(test_connection, test_connection.timeout):
                    # Only grab the feedbacks every test_connection.timeout
                    if (
                        feedbacks
                        and time.monotonic() - last_check > test_connection.timeout
                    ):
                        for feedback in feedbacks:
                            # The timeout is really small because the goal is only
                            # to clean the buffer of the feedback connections:
                            # the characters are already in the buffer.
                            # With an higher timeout, this can have a big impact on
                            # the performances of the overall loop.
                            bytes_read = feedback[1].listen_feedback(
                                timeout=1, namespace=feedback[0]
                            )
                            if bytes_read > 0:
                                self.logger.debug(
                                    "Listened to connection for namespace '%s' done",
                                    feedback[0],
                                )
                        last_check = time.monotonic()
        finally:
            if self.current_run is not None:
                self.logger.error("Marking unfinished test run as failed")
                self.current_run["duration"] = "%.02f" % (time.monotonic() - self.start)
                self.logger.results(self.current_run)
                self.current_run = None

        if self.errors:
            raise TestError(self.errors)
        return connection

    def pattern_error(self):
        stage = self.parameters["stage"]
        self.logger.error(
            "Unable to start stage %s. Read the log for more details.", stage
        )
        self.errors_add("Unable to start test stage %s" % stage)
        # This is not accurate but required when exiting.
        self.start = time.monotonic()
        self.current_run = {
            "definition": "lava",
            "case": "stage_%d" % stage,
            "result": "fail",
        }
        return True

    def signal_start_run(self, params):
        try:
            self.signal_director.test_uuid = params[1]
            self.definition = params[0]
        except IndexError:
            raise TestError("Invalid signal")
        uuid = params[1]
        self.start = time.monotonic()
        self.report = {}
        # For each test definition, save what results were reported and
        # run start/end status, so action cleanup knows what to do.
        self.reports[self.definition] = {"results": self.report, "ran": False}
        self.logger.info("Starting test lava.%s (%s)", self.definition, uuid)
        # set the pattern for this run from pattern_dict
        testdef_index = self.get_namespace_data(
            action="test-definition", label="test-definition", key="testdef_index"
        )
        uuid_list = self.get_namespace_data(
            action="repo-action", label="repo-action", key="uuid-list"
        )
        for key, value in enumerate(testdef_index):
            if self.definition == f"{key}_{value}":
                pattern_dict = self.get_namespace_data(
                    action="test", label=uuid_list[key], key="testdef_pattern"
                )
                if not pattern_dict:
                    self.logger.info("Skipping test definition patterns.")
                    continue
                pattern = pattern_dict["testdef_pattern"]["pattern"]
                fixup = pattern_dict["testdef_pattern"]["fixupdict"]
                self.patterns.update({"test_case_result": re.compile(pattern, re.M)})
                self.pattern.update(pattern, fixup)
                self.logger.info("Enabling test definition pattern %r" % pattern)
                self.logger.info(
                    "Enabling test definition fixup %r" % self.pattern.fixup
                )
        self.current_run = {
            "definition": "lava",
            "case": self.definition,
            "uuid": uuid,
            "result": "fail",
        }
        testdef_commit = self.get_namespace_data(
            action="test", label=uuid, key="commit-id"
        )
        if testdef_commit:
            self.current_run.update({"commit_id": testdef_commit})

    def signal_end_run(self, params):
        try:
            self.definition = params[0]
            uuid = params[1]
        except IndexError:
            raise TestError("Invalid signal")

        if expected := self.get_namespace_data(
            action="test", label=uuid, key="testdef_expected"
        ):
            self.handle_expected(expected, self.definition)

        # remove the pattern for this run from pattern_dict
        self._reset_patterns()
        # catch error in ENDRUN being handled without STARTRUN
        if not self.start:
            self.start = time.monotonic()
        self.logger.info("Ending use of test pattern.")
        self.logger.info(
            "Ending test lava.%s (%s), duration %.02f",
            self.definition,
            uuid,
            time.monotonic() - self.start,
        )
        self.current_run = None
        res = {
            "definition": "lava",
            "case": self.definition,
            "uuid": uuid,
            "repository": self.get_namespace_data(
                action="test", label=uuid, key="repository"
            ),
            "path": self.get_namespace_data(action="test", label=uuid, key="path"),
            "duration": "%.02f" % (time.monotonic() - self.start),
            "result": "pass",
        }
        revision = self.get_namespace_data(action="test", label=uuid, key="revision")
        res["revision"] = revision if revision else "unspecified"
        res["namespace"] = self.parameters["namespace"]
        connection_namespace = self.parameters.get("connection-namespace")
        if connection_namespace:
            res["connection-namespace"] = connection_namespace
        commit_id = self.get_namespace_data(action="test", label=uuid, key="commit-id")
        if commit_id:
            res["commit_id"] = commit_id

        self.logger.results(res)
        if self.definition in self.reports:
            self.reports[self.definition]["ran"] = True
        self.start = None

        self.handle_summary(self.definition)

    @nottest
    def signal_test_case(self, params):
        # If the STARTRUN signal was not received correctly, we cannot continue
        # as the test_uuid is missing.
        # This is only happening when the signal string is split by some kernel messages.
        if self.signal_director.test_uuid is None:
            self.logger.error(
                "Unknown test uuid. The STARTRUN signal for this test action was not received correctly."
            )
            raise TestError("Invalid TESTCASE signal")
        try:
            data = handle_testcase(params)
            # get the fixup from the pattern_dict
            res = self.signal_match.match(data, fixupdict=self.pattern.fixupdict())
        except TestError as exc:
            self.logger.error(str(exc))
            raise

        # turn the result dict inside out to get the unique
        # test_case_id/testset_name as key and result as value
        res_data = {
            "definition": self.definition,
            "case": res["test_case_id"],
            "result": res["result"],
        }
        # check for measurements
        if "measurement" in res:
            try:
                res_data["measurement"] = float(res["measurement"])
            except ValueError:
                raise TestError("Invalid measurement %s" % res["measurement"])
            if "units" in res:
                res_data["units"] = res["units"]

        if expected := self.get_namespace_data(
            action="test", label=self.signal_director.test_uuid, key="testdef_expected"
        ):
            res_data["result"] = self.handle_unexpected(
                expected, res_data["case"], res_data["result"]
            )

        if self.testset_name:
            res_data["set"] = self.testset_name
            self.report[res_data["case"]] = {
                "set": self.testset_name,
                "result": res_data["result"],
            }
        else:
            self.report[res_data["case"]] = res_data["result"]
        # Send the results back
        self.logger.results(res_data)

    @nottest
    def signal_test_reference(self, params):
        if len(params) != 3:
            raise TestError("Invalid use of TESTREFERENCE")
        res_dict = {
            "case": params[0],
            "definition": self.definition,
            "result": params[1],
            "reference": params[2],
        }
        if self.testset_name:
            res_dict.update({"set": self.testset_name})
        self.logger.results(res_dict)

    def signal_end_job(self, params):
        if not params or params[0] not in ("complete", "incomplete"):
            raise TestError("Invalid ENDJOB signal: use complete or incomplete")
        if any(p.name == MultinodeProtocol.name for p in self.job.protocols):
            raise TestError("lava-job-end is not supported in multinode jobs")

        result = params[0]
        reason = " ".join(params[1:])
        if result == "complete" and self.current_run is not None:
            # the test definition chose to stop here, so it did not fail
            self.current_run["result"] = "pass"
            self.current_run["duration"] = "%.02f" % (time.monotonic() - self.start)
            self.logger.results(self.current_run)
            self.current_run = None
        self.logger.info("Job end requested: %s %s", result, reason)
        self.logger.results(
            {
                "definition": "lava",
                "case": "job-end",
                "result": "pass" if result == "complete" else "fail",
                "requested": result,
                "reason": reason,
            }
        )
        raise JobEndRequested(result, reason)

    @nottest
    def signal_test_feedback(self, params):
        feedback_ns = params[0]
        if feedback_ns not in self.data.keys():
            self.logger.error("%s is not a valid namespace")
            return
        self.logger.info("Requesting feedback from namespace: %s", feedback_ns)
        feedback_connection = self.get_namespace_data(
            action="shared",
            label="shared",
            key="connection",
            deepcopy=False,
            parameters={"namespace": feedback_ns},
        )
        feedback_connection.listen_feedback(timeout=1, namespace=feedback_ns)

    @nottest
    def signal_test_set(self, params):
        name = None
        action = params.pop(0)
        if action == "START":
            name = "testset_" + action.lower()
            try:
                self.testset_name = params[0]
            except IndexError:
                raise JobError("Test set declared without a name")
            self.logger.info("Starting test_set %s", self.testset_name)
        elif action == "STOP":
            self.logger.info("Closing test_set %s", self.testset_name)
            self.testset_name = None
            name = "testset_" + action.lower()
        return name

    def signal_device_command(self, test_connection, params):
        name = params[0] if params else ""
        if self.device_commands:
            ret = self.run_device_command(name)
        else:
            self.logger.error("Device commands are not enabled for this test action")
            ret = 1
        test_connection.sendline(
            "<LAVA_DEVICECMD_ACK %s %d>" % (name, ret), delay=self.character_delay
        )

    def run_device_command(self, name) -> int:
        commands = self.job.device.get("commands", {})
        if name in CommandAction.builtin_commands and name in commands:
            command = commands[name]
        else:
            command = commands.get("users", {}).get(name, {}).get("do")
        if not command:
            self.logger.error("Device command %r is not defined for this device", name)
            return 1
        if not isinstance(command, list):
            command = [command]
        self.logger.info("Running device command %r", name)
        # Files the command leaves here are attached to the job, as results
        # of the test definition that asked for the command.
        output_dir = self.mkdtemp()
        env = {**os.environ, "LAVA_OUTPUT_DIR": output_dir}
        try:
            for cmd in command:
                ret = self.run_cmd(cmd, allow_fail=True, env=env)
                if ret != 0:
                    return 1 if ret is None else ret
            return 0
        finally:
            self.attach_files(output_dir, name, self.definition or "lava")

    def signal_kvm(self, test_connection, params):
        action = params[0] if params else ""
        ret = self.run_kvm_action(action, params[1:])
        test_connection.sendline(
            "<LAVA_KVM_ACK %s %d>" % (action, ret), delay=self.character_delay
        )

    def kvm_client(self) -> tuple[str, str | None, str | None]:
        """The worker's KVM client, the name it knows the device by, and the
        URL of the koid serving the device's KVM when it is not the
        worker's own.

        The device's name is its own, unless the device dictionary gives
        another with kvm_target, and the client talks to the worker's own
        koid, unless the device dictionary names another with
        koidaemon_host."""
        kvm = self.job.device.get("kvm") or {}
        target = kvm.get("target") or self.job.device.get("hostname")
        url = None
        if kvm.get("koidaemon_host"):
            url = kvm_client.koidaemon_url(
                kvm["koidaemon_host"], kvm.get("koidaemon_port", 8470)
            )
        kvm_command = self.job.parameters.get("dispatcher", {}).get(
            "kvm_command", kvm_client.DEFAULT_KVM_COMMAND
        )
        return kvm_command, target, url

    def run_kvm_action(self, action, encoded_arguments) -> int:
        """Run what lava-kvm asked for on the worker's KVM client. See
        lava_dispatcher.kvm_client."""
        kvm_command, target, url = self.kvm_client()
        if not target:
            self.logger.error("This device has no name to give the KVM client")
            return 1
        try:
            request = kvm_client.parse_request(
                action, kvm_client.decode_arguments(encoded_arguments)
            )
        except kvm_client.KVMRequestError as exc:
            self.logger.error("Invalid KVM request: %s", exc)
            return 2

        arguments = request.arguments
        if request.image is not None:
            image = self.find_download(request.image)
            if image is None:
                return 1
            arguments = [*arguments, str(image)]
        output_dir = None
        if request.label is not None:
            # Snapshots are attached to the job, as results of the test
            # definition that took them.
            output_dir = self.mkdtemp()
            arguments = [*arguments, os.path.join(output_dir, f"{request.label}.png")]
        self.logger.info("KVM %s", action)
        self.kvm_used = True
        try:
            ret = self.run_cmd(
                kvm_client.client_command(kvm_command, target, arguments, url),
                allow_fail=True,
            )
        finally:
            if output_dir is not None:
                self.attach_files(output_dir, "kvm_snapshot", self.definition or "lava")
        return 1 if ret is None else ret

    def before_power_off(self) -> bool:
        """
        Called by the finalize action, also when the job failed or was
        canceled. A test may have left a key or button held, or an image
        inserted, on the KVM: let go of all of it, so that the next job on
        this device, or other devices sharing the KVM, do not start with it.

        Returns False: releasing is quick, and leaves nothing for finalize
        to wait for.
        """
        if not self.kvm_used:
            return False
        self.kvm_used = False
        kvm_command, target, url = self.kvm_client()
        if not target:
            return False
        self.logger.info("KVM release")
        ret = self.run_cmd(
            kvm_client.client_command(kvm_command, target, ["release"], url),
            allow_fail=True,
        )
        if ret != 0:
            self.logger.warning("Failed to release the KVM: %s", ret)
        return False

    def find_download(self, name: str) -> Path | None:
        """A file the job downloaded, or a docker test shell left in
        /lava-downloads: this test's namespace first, then any other that
        has exactly one file of that name."""
        downloads = Path(self.job.tmp_dir) / "downloads"
        namespace = self.parameters.get(
            "downloads-namespace", self.parameters.get("namespace")
        )
        found = []
        if namespace and (downloads / namespace / name).exists():
            found = [downloads / namespace / name]
        elif downloads.is_dir():
            found = sorted(downloads.glob(f"*/{name}"))
        if not found:
            self.logger.error("No file %r in the job's downloads", name)
            return None
        if len(found) > 1:
            self.logger.error(
                "More than one %r in the job's downloads: %s",
                name,
                ", ".join(path.parent.name for path in found),
            )
            return None

        # A docker test shell can write to the downloads, so a link out of
        # them must not take the KVM client anywhere else on the worker.
        image = found[0].resolve()
        if not image.is_relative_to(downloads.resolve()) or not image.is_file():
            self.logger.error("%r is not a file in the job's downloads", name)
            return None
        return image

    @nottest
    def pattern_test_case(self, test_connection):
        match = test_connection.match
        if match is pexpect.TIMEOUT:
            self.logger.warning("err: lava_test_shell has timed out (test_case)")
            return False
        res = self.signal_match.match(
            match.groupdict(), fixupdict=self.pattern.fixupdict()
        )
        self.logger.debug("outer_loop_result: %s" % res)
        return True

    @nottest
    def pattern_test_case_result(self, test_connection):
        res = test_connection.match.groupdict()
        fixupdict = self.pattern.fixupdict()
        if fixupdict and res["result"] in fixupdict:
            res["result"] = fixupdict[res["result"]]
        if res:
            # disallow whitespace in test_case_id
            test_case_id = "%s" % res["test_case_id"].replace("/", "_")
            self.logger.marker({"case": res["test_case_id"], "type": "test_case"})
            if " " in test_case_id.strip():
                self.logger.debug(
                    "Skipping invalid test_case_id '%s'", test_case_id.strip()
                )
                return True
            res_data = {
                "definition": self.definition,
                "case": res["test_case_id"],
                "result": res["result"],
            }
            # check for measurements
            if "measurement" in res:
                try:
                    res_data["measurement"] = float(res["measurement"])
                except ValueError:
                    raise TestError("Invalid measurement %s" % res["measurement"])
                if "units" in res:
                    res_data["units"] = res["units"]

            self.logger.results(res_data)
            self.report[res["test_case_id"]] = res["result"]
        return True

    def check_patterns(self, event, test_connection):
        """
        Defines the base set of pattern responses.
        Stores the results of testcases inside the TestAction
        Call from subclasses before checking subclass-specific events.
        """
        ret_val = False
        if event == "exit":
            self.logger.info("ok: lava_test_shell seems to have completed")
            self.testset_name = None

        elif event == "error":
            # Parsing is not finished
            ret_val = self.pattern_error()

        elif event == "eof":
            self.testset_name = None
            raise ConnectionClosedError("Connection closed")

        elif event == "timeout":
            # allow feedback in long runs
            ret_val = True

        elif event == "signal":
            name, params = test_connection.match.groups()
            self.logger.debug(f"Received signal: <{name}> {params}")
            params = params.split()
            if name == "STARTRUN":
                self.signal_start_run(params)
            elif name == "ENDRUN":
                self.signal_end_run(params)
            elif name == "STARTTC":
                self.logger.marker({"case": params[0], "type": "start_test_case"})
            elif name == "ENDTC":
                self.logger.marker({"case": params[0], "type": "end_test_case"})
            elif name == "TESTCASE":
                self.logger.marker(
                    {
                        "case": params[0].replace("TEST_CASE_ID=", ""),
                        "type": "test_case",
                    }
                )
                self.signal_test_case(params)
            elif name == "TESTFEEDBACK":
                self.signal_test_feedback(params)
            elif name == "TESTREFERENCE":
                self.signal_test_reference(params)
            elif name == "TESTSET":
                ret = self.signal_test_set(params)
                if ret:
                    name = ret
            elif name == "TESTRAISE":
                raise TestError(" ".join(params))
            elif name == "ENDJOB":
                self.signal_end_job(params)
            elif name == "TESTEVENT":
                self.logger.event(" ".join(params))
            elif name == "DEVICECMD":
                self.signal_device_command(test_connection, params)
            elif name == "KVM":
                self.signal_kvm(test_connection, params)

            self.signal_director.signal(name, params)
            ret_val = True

        elif event == "test_case":
            ret_val = self.pattern_test_case(test_connection)
        elif event == "test_case_result":
            ret_val = self.pattern_test_case_result(test_connection)
        return ret_val

    def _keep_running(self, test_connection, timeout):
        if "test_case_results" in self.patterns:
            self.logger.info(
                "Test case result pattern: %r" % self.patterns["test_case_results"]
            )
        retval = test_connection.expect(list(self.patterns.values()), timeout=timeout)
        return self.check_patterns(list(self.patterns.keys())[retval], test_connection)

    def cleanup(self, connection, max_end_time=None):
        super().cleanup(connection, max_end_time=None)

        test_list = self.get_namespace_data(
            action="test-definition",
            label="test-definition",
            key="test_list",
        )
        # Test list is set when test definition deploy actions are populated. It
        # is needed for calculating test suite index.
        if not test_list:
            return

        testdefs = self.parameters.get("definitions", [])
        for sub_index, testdef in enumerate(testdefs):
            # Since test definitions may be unreachable or not yet deployed,
            # the feature is limited to expected test case list from job
            # definitions, ensuring the output is always consistent.
            expected = testdef.get("expected")
            if not expected:
                continue

            # The index equals the number of all test definitions in all test
            # actions defined before the current action within the same
            # namespace, plus the index of the current test definition within
            # the current test action.
            index = (
                sum(len(s) for s in test_list[: self.parameters["stage"]]) + sub_index
            )
            test_suite = f"{index}_{testdef['name']}"

            # At the end of each successful test run, the expected test case
            # list is already checked.
            if self.reports.get(test_suite, {}).get("ran"):
                continue

            # Reset test report for comparison.
            self.report = self.reports.get(test_suite, {}).get("results", {})
            self.handle_expected(expected, test_suite)

    class SignalDirector:
        # FIXME: create proxy handlers
        def __init__(self, job: Job, protocol=None):
            """
            Base SignalDirector for singlenode jobs.
            MultiNode and LMP jobs need to create a suitable derived class as both also require
            changes equivalent to the old _keep_running functionality.

            SignalDirector is the link between the Action and the Connection. The Action uses
            the SignalDirector to interact with the I/O over the Connection.
            """
            self.protocol = protocol  # communicate externally over the protocol API
            self.connection = None  # communicate with the device
            self.logger = job.logger
            self.test_uuid = None

        def setup(self, parameters, character_delay=0):
            """
            Allows the parent Action to pass extra data to a customised SignalDirector
            """
            pass

        def signal(self, name, params):
            handler = getattr(self, "_on_" + name.lower(), None)
            if handler:
                try:
                    # The alternative here is to drop the getattr and have a long if:elif:elif:else.
                    # Without python support for switch, this gets harder to read than using
                    # a getattr lookup for the callable (codehelp). So disable checkers:
                    # noinspection PyCallingNonCallable
                    handler(*params)
                except TypeError as exc:
                    # handle serial corruption which can overlap kernel messages onto test output.
                    self.logger.exception(str(exc))
                    raise TestError(
                        "Unable to handle the test shell signal correctly: %s"
                        % str(exc)
                    )
                return True
