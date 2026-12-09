# Copyright (C) 2020 Linaro Limited
#
# Author: Antonio Terceiro <antonio.terceiro@linaro.org>
#
# SPDX-License-Identifier: GPL-2.0-or-later

import base64
import re
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from lava_common.exceptions import TestError
from lava_dispatcher.actions.test.docker import DockerTestShell
from lava_dispatcher.actions.test.multinode import MultinodeMixin
from lava_dispatcher.actions.test.shell import TestShellAction
from lava_dispatcher.power import FinalizeAction
from tests.lava_dispatcher.test_basic import Factory


@pytest.fixture
def factory():
    return Factory()


@pytest.fixture
def job(factory):
    return factory.create_job("hi6220-hikey-r2-01", "sample_jobs/docker-test.yaml")


@pytest.fixture
def job_prefix(factory):
    return factory.create_job(
        "hi6220-hikey-r2-01",
        "sample_jobs/docker-test.yaml",
        dispatcher_config="{'prefix': 'prefix'}",
    )


@pytest.fixture
def action(job):
    return job.pipeline.actions[2]


@pytest.fixture
def first_test_action(action):
    return action


@pytest.fixture
def second_test_action(job):
    return job.pipeline.actions[3]


@pytest.fixture
def multinode_job(factory):
    return factory.create_job(
        "hi6220-hikey-r2-01", "sample_jobs/docker-test-multinode.yaml"
    )


@pytest.fixture
def multinode_action(multinode_job):
    return multinode_job.pipeline.actions[0]


def test_validate_schema(factory):
    factory.validate_job_strict = True
    # The next call not crashing means that the strict schema validation
    # passed.
    factory.create_job("hi6220-hikey-r2-01", "sample_jobs/docker-test.yaml")


def test_detect_correct_action(action):
    assert type(action).__name__ == "DockerTestAction"


def test_run(action, mocker):
    mocker.patch("lava_dispatcher.utils.containers.DockerDriver.__get_device_nodes__")
    ShellSesssion = mocker.patch("lava_dispatcher.actions.test.docker.ShellSession")
    docker_connection = mocker.MagicMock()
    ShellSesssion.return_value = docker_connection
    action_run = mocker.patch("lava_dispatcher.actions.test.docker.TestShellAction.run")
    connection = mocker.MagicMock()
    add_device_container_mappings = mocker.patch(
        "lava_dispatcher.utils.containers.DeviceContainerMappingMixin.add_device_container_mappings"
    )
    get_udev_devices = mocker.patch(
        "lava_dispatcher.actions.test.docker.get_udev_devices",
        return_value=["/dev/foobar"],
    )
    trigger_share_device_with_container = mocker.patch(
        "lava_dispatcher.utils.containers.DeviceContainerMappingMixin.trigger_share_device_with_container"
    )
    docker_wait = mocker.patch("lava_dispatcher.utils.docker.DockerRun.wait")
    docker_wait_file = mocker.patch("lava_dispatcher.utils.docker.DockerRun.wait_file")
    docker_prepare = mocker.patch("lava_dispatcher.utils.docker.DockerRun.prepare")
    remove_device_container_mappings = mocker.patch(
        "lava_dispatcher.actions.test.docker.remove_device_container_mappings"
    )
    docker_destroy = mocker.patch("lava_dispatcher.utils.docker.DockerRun.destroy")

    action.job.device["hostname"] = "hi6220-hikey-r2-01"
    action.job.device["devicetype"] = "hi6220-hikey-r2"

    action.validate()
    with action.timeout(None, None) as max_end_time:
        action.run(connection, max_end_time)

    # device is shared with the container
    add_device_container_mappings.assert_called()

    get_udev_devices.assert_called_with(
        device_info=[{"board_id": "0123456789"}], logger=mocker.ANY, required=False
    )

    # overlay gets created
    overlay = next(Path(action.job.tmp_dir).glob("lava-create-overlay-*/lava-*"))
    assert overlay.exists()
    # overlay gets the correct content
    lava_test_runner = overlay / "bin" / "lava-test-runner"
    assert lava_test_runner.exists()
    lava_test_0 = overlay / "0"
    assert lava_test_0.exists()

    environmentfile = overlay / "environment"
    with environmentfile.open() as env_file:
        env = {
            re.sub(r"=.*$", "", line): re.sub("^[^=]*=", "", line)
            for line in env_file.read().splitlines()
        }
    assert env["export ANDROID_SERIAL"] == "0123456789"
    assert env["export LAVA_BOARD_ID"] == "0123456789"
    assert env["export LAVA_DEVICE_HOSTNAME"] == "hi6220-hikey-r2-01"
    assert env["export LAVA_DEVICE_TYPE"] == "hi6220-hikey-r2"
    assert env["export LAVA_CONNECTION_COMMAND_UART0"] == "'telnet localhost 4002'"
    assert env["export LAVA_CONNECTION_COMMAND_UART1"] == "'telnet 192.168.1.200 8001'"
    # primary connection:
    assert env["export LAVA_CONNECTION_COMMAND"] == "'telnet 192.168.1.200 8001'"

    assert (
        env["export LAVA_HARD_RESET_COMMAND"] == "'/path/to/reset.sh 0 1 2 && sleep 5'"
    )
    assert env["export LAVA_POWER_ON_COMMAND"] == "'/path/to/power-on.sh 0 1 2'"
    assert env["export LAVA_POWER_OFF_COMMAND"] == "'/path/to/power-off.sh 0 1 2'"

    # docker gets called
    docker_call = ShellSesssion.mock_calls[0][1][0]
    assert docker_call.startswith("docker run")
    # overlay gets passed into docker
    assert (
        re.match(
            rf".* --mount=type=bind,source={overlay},destination=/{overlay.name}",
            docker_call,
        )
        is not None
    )

    # prepares container image
    docker_prepare.assert_called()

    # waits for container to be available
    docker_wait.assert_called()
    docker_wait_file.assert_called()

    # device shared with docker
    trigger_share_device_with_container.assert_called_with("/dev/foobar")

    # the lava-test-shell implementation gets called with the docker shell
    action_run.assert_called_with(docker_connection, mocker.ANY)

    # the docker shell gets finalized
    docker_connection.finalise.assert_called()

    # the device container mapping file gets deleted
    remove_device_container_mappings.assert_called_once()

    # the docker container gets destroyed
    docker_destroy.assert_called()


def test_stages(first_test_action, second_test_action):
    assert first_test_action.parameters["stage"] == 0
    assert second_test_action.parameters["stage"] == 1


def test_docker_test_shell_validate(action):
    action.validate()
    assert action.valid is True
    for a in action.pipeline.actions:
        a._errors.clear()

    action.job.parameters["dispatcher"]["test_docker_bind_mounts"] = [
        ["foo", "bar", "rw"]
    ]
    action.validate()
    assert action.valid is True
    for a in action.pipeline.actions:
        a._errors.clear()

    action.job.parameters["dispatcher"]["test_docker_bind_mounts"] = [["foo"]]
    action.validate()
    assert action.valid is False
    for a in action.pipeline.actions:
        a._errors.clear()

    action.job.parameters["dispatcher"]["test_docker_bind_mounts"] = [[["foo"], "bar"]]
    action.validate()
    assert action.valid is False
    for a in action.pipeline.actions:
        a._errors.clear()

    action.job.parameters["dispatcher"]["test_docker_bind_mounts"] = [
        ["foo", "bar", "foo"]
    ]
    action.validate()
    assert action.valid is False
    for a in action.pipeline.actions:
        a._errors.clear()

    for src in ("/run", "/run/lava-dispatcher-host.sock"):
        action.job.parameters["dispatcher"]["test_docker_bind_mounts"] = [[src, "bar"]]
        action.validate()
        assert action.valid is False
        for a in action.pipeline.actions:
            a._errors.clear()


def test_multinode_docker_test_shell(action, multinode_action):
    # docker test shell job without multinode
    assert isinstance(action.pipeline.actions[2], TestShellAction)
    assert not isinstance(action.pipeline.actions[2], MultinodeMixin)

    # docker test shell job with multinode
    assert isinstance(multinode_action.pipeline.actions[2], MultinodeMixin)


def test_docker_test_shell_run(first_test_action, mocker):
    mocker.patch(
        "lava_dispatcher.actions.test.docker.DockerTestShell.get_namespace_data",
        return_value=f"lava-{first_test_action.job.job_id}",
    )
    mocker.patch("lava_dispatcher.utils.docker.DockerRun.prepare")
    shell_session = mocker.patch("lava_dispatcher.actions.test.docker.ShellSession")
    mocker.patch(
        "lava_dispatcher.actions.test.docker.DockerTestShell.add_device_container_mappings"
    )
    mocker.patch("lava_dispatcher.utils.udev.get_udev_devices", return_value=[])
    mocker.patch("lava_dispatcher.utils.docker.DockerRun.wait")
    mocker.patch("lava_dispatcher.actions.test.shell.TestShellAction.run")
    mocker.patch("lava_dispatcher.actions.test.docker.remove_device_container_mappings")
    mocker.patch("lava_dispatcher.utils.docker.DockerRun.destroy")

    connection = MagicMock()
    connection.timeout = MagicMock()

    action = first_test_action.pipeline.find_action(DockerTestShell)

    action.test_docker_bind_mounts = []
    action.run(connection, 0)
    shell_session.assert_called_with(
        "docker run --interactive --tty --rm --init "
        f"--name=lava-docker-test-shell-{action.job.job_id}-3.3 "
        f"--mount=type=bind,source=lava-{action.job.job_id}/lava-{action.job.job_id},"
        f"destination=/lava-{action.job.job_id} "
        "'--env=PS1=docker-test-shell:$ ' adb-fastboot bash --norc -i",
        action.timeout,
        logger=action.logger,
    )


def test_docker_test_shell_run_prefix(job_prefix, mocker):
    mocker.patch(
        "lava_dispatcher.actions.test.docker.DockerTestShell.get_namespace_data",
        return_value=f"lava-{job_prefix.job_id}",
    )
    mocker.patch("lava_dispatcher.utils.docker.DockerRun.prepare")
    shell_session = mocker.patch("lava_dispatcher.actions.test.docker.ShellSession")
    mocker.patch(
        "lava_dispatcher.actions.test.docker.DockerTestShell.add_device_container_mappings"
    )
    mocker.patch("lava_dispatcher.utils.udev.get_udev_devices", return_value=[])
    mocker.patch("lava_dispatcher.utils.docker.DockerRun.wait")
    mocker.patch("lava_dispatcher.actions.test.shell.TestShellAction.run")
    mocker.patch("lava_dispatcher.actions.test.docker.remove_device_container_mappings")
    mocker.patch("lava_dispatcher.utils.docker.DockerRun.destroy")

    connection = MagicMock()
    connection.timeout = MagicMock()

    action = job_prefix.pipeline.find_action(DockerTestShell)

    action.test_docker_bind_mounts = []
    action.run(connection, 0)
    shell_session.assert_called_with(
        "docker run --interactive --tty --rm --init "
        f"--name=lava-docker-test-shell-prefix-{action.job.job_id}-3.3 "
        f"--mount=type=bind,source=lava-{action.job.job_id}"
        f"/lava-{action.job.job_id},destination=/lava-{action.job.job_id} "
        "'--env=PS1=docker-test-shell:$ ' adb-fastboot bash --norc -i",
        action.timeout,
        logger=action.logger,
    )


@pytest.fixture
def test_shell(job):
    return job.pipeline.find_action(DockerTestShell)


def test_device_commands_disabled_by_default(test_shell):
    test_shell.validate()
    assert test_shell.device_commands is False


def test_device_commands_enabled(test_shell):
    test_shell.parameters["device_commands"] = True
    test_shell.validate()
    assert test_shell.device_commands is True


def test_device_commands_undefined(test_shell, mocker):
    test_shell.parameters["device_commands"] = True
    test_shell.validate()
    run_cmd = mocker.patch.object(test_shell, "run_cmd")
    connection = MagicMock()

    test_shell.signal_device_command(connection, ["recovery_mode"])

    run_cmd.assert_not_called()
    connection.sendline.assert_called_once_with(
        "<LAVA_DEVICECMD_ACK recovery_mode 1>", delay=mocker.ANY
    )


def test_signal_device_command(test_shell, mocker):
    test_shell.parameters["device_commands"] = True
    test_shell.validate()
    run_cmd = mocker.patch.object(test_shell, "run_cmd", return_value=0)
    connection = MagicMock()

    test_shell.signal_device_command(connection, ["hard_reset"])

    assert run_cmd.mock_calls == [
        mocker.call("/path/to/reset.sh 0 1 2", allow_fail=True, env=mocker.ANY),
        mocker.call("sleep 5", allow_fail=True, env=mocker.ANY),
    ]
    connection.sendline.assert_called_once_with(
        "<LAVA_DEVICECMD_ACK hard_reset 0>", delay=mocker.ANY
    )


def test_signal_device_command_not_enabled(test_shell, mocker):
    test_shell.validate()
    run_cmd = mocker.patch.object(test_shell, "run_cmd")
    connection = MagicMock()

    test_shell.signal_device_command(connection, ["power_off"])

    run_cmd.assert_not_called()
    connection.sendline.assert_called_once_with(
        "<LAVA_DEVICECMD_ACK power_off 1>", delay=mocker.ANY
    )


def test_signal_device_command_failed(test_shell, mocker):
    test_shell.parameters["device_commands"] = True
    test_shell.validate()
    mocker.patch.object(test_shell, "run_cmd", return_value=3)
    connection = MagicMock()

    test_shell.signal_device_command(connection, ["power_on"])

    connection.sendline.assert_called_once_with(
        "<LAVA_DEVICECMD_ACK power_on 3>", delay=mocker.ANY
    )


def test_docker_test_shell_run_drops_namespace_when_the_test_fails(
    first_test_action, mocker
):
    # A test that raises must still take its namespace down with it. Left
    # behind, it holds a connection whose shell has just been finalised, and
    # the read-feedback at the end of the job dies reading from it with
    # "I/O operation on closed file".
    mocker.patch(
        "lava_dispatcher.actions.test.docker.DockerTestShell.get_namespace_data",
        return_value=f"lava-{first_test_action.job.job_id}",
    )
    mocker.patch("lava_dispatcher.utils.docker.DockerRun.prepare")
    mocker.patch("lava_dispatcher.actions.test.docker.ShellSession")
    mocker.patch(
        "lava_dispatcher.actions.test.docker.DockerTestShell.add_device_container_mappings"
    )
    mocker.patch("lava_dispatcher.utils.udev.get_udev_devices", return_value=[])
    mocker.patch("lava_dispatcher.utils.docker.DockerRun.wait")
    mocker.patch(
        "lava_dispatcher.actions.test.shell.TestShellAction.run",
        side_effect=TestError("Serial device doesnt exist"),
    )
    mocker.patch("lava_dispatcher.actions.test.docker.remove_device_container_mappings")
    mocker.patch("lava_dispatcher.utils.docker.DockerRun.destroy")

    connection = MagicMock()
    connection.timeout = MagicMock()
    action = first_test_action.pipeline.find_action(DockerTestShell)
    action.test_docker_bind_mounts = []

    with pytest.raises(TestError):
        action.run(connection, 0)

    assert "docker-test-shell" not in action.data


def test_device_command_files_are_attached(test_shell, mocker, tmp_path):
    test_shell.parameters["device_commands"] = True
    test_shell.validate()
    test_shell.definition = "0_smoke"
    output_dir = tmp_path / "out"
    mocker.patch.object(test_shell, "mkdtemp", return_value=str(output_dir))

    def write_screenshot(cmd, allow_fail, env):
        assert env["LAVA_OUTPUT_DIR"] == str(output_dir)
        (output_dir / "screen.png").write_bytes(b"png")
        return 0

    output_dir.mkdir()
    mocker.patch.object(test_shell, "run_cmd", side_effect=write_screenshot)
    attach = mocker.patch.object(test_shell.job.attachments, "attach")

    test_shell.signal_device_command(MagicMock(), ["power_on"])

    attach.assert_called_once_with(
        test_shell.logger,
        output_dir / "screen.png",
        "power_on",
        "0_smoke",
        test_shell.level,
    )


@pytest.fixture
def kvm_shell(test_shell):
    test_shell.validate()
    test_shell.job.device["hostname"] = "board-a"
    test_shell.job.device.pop("kvm", None)
    test_shell.job.parameters["dispatcher"] = {"kvm_command": "koictl --socket /s"}
    test_shell.definition = "0_display"
    return test_shell


def kvm_signal(action, *arguments):
    encoded = ["a" + base64.b64encode(a.encode()).decode() for a in arguments]
    return [action, *encoded]


def test_kvm_type(kvm_shell, mocker):
    run_cmd = mocker.patch.object(kvm_shell, "run_cmd", return_value=0)
    connection = MagicMock()

    kvm_shell.signal_kvm(connection, kvm_signal("type", "root\n"))

    run_cmd.assert_called_once_with(
        [
            "koictl",
            "--socket",
            "/s",
            "-t",
            "board-a",
            "keyboard",
            "type",
            "--",
            "root\n",
        ],
        allow_fail=True,
    )
    connection.sendline.assert_called_once_with(
        "<LAVA_KVM_ACK type 0>", delay=mocker.ANY
    )


def test_kvm_snapshot_is_attached(kvm_shell, mocker, tmp_path):
    mocker.patch.object(kvm_shell, "mkdtemp", return_value=str(tmp_path))

    def snapshot(command, allow_fail):
        Path(command[-1]).write_bytes(b"\x89PNG")
        return 0

    run_cmd = mocker.patch.object(kvm_shell, "run_cmd", side_effect=snapshot)
    attach = mocker.patch.object(kvm_shell.job.attachments, "attach")
    connection = MagicMock()

    kvm_shell.signal_kvm(connection, kvm_signal("snapshot", "boot-menu"))

    assert run_cmd.call_args.args[0] == [
        "koictl",
        "--socket",
        "/s",
        "-t",
        "board-a",
        "snapshot",
        str(tmp_path / "boot-menu.png"),
    ]
    attach.assert_called_once_with(
        kvm_shell.logger,
        tmp_path / "boot-menu.png",
        "kvm_snapshot",
        "0_display",
        kvm_shell.level,
    )
    connection.sendline.assert_called_once_with(
        "<LAVA_KVM_ACK snapshot 0>", delay=mocker.ANY
    )


def test_kvm_client_failure(kvm_shell, mocker):
    mocker.patch.object(kvm_shell, "run_cmd", return_value=3)
    connection = MagicMock()
    kvm_shell.signal_kvm(connection, kvm_signal("press", "f2"))
    connection.sendline.assert_called_once_with(
        "<LAVA_KVM_ACK press 3>", delay=mocker.ANY
    )


def test_kvm_invalid_request(kvm_shell, mocker):
    run_cmd = mocker.patch.object(kvm_shell, "run_cmd")
    connection = MagicMock()
    kvm_shell.signal_kvm(connection, kvm_signal("reboot"))
    run_cmd.assert_not_called()
    connection.sendline.assert_called_once_with(
        "<LAVA_KVM_ACK reboot 2>", delay=mocker.ANY
    )


def test_kvm_target_other_than_the_device_name(kvm_shell, mocker):
    kvm_shell.job.device["kvm"] = {"target": "port-3"}
    run_cmd = mocker.patch.object(kvm_shell, "run_cmd", return_value=0)
    kvm_shell.signal_kvm(MagicMock(), kvm_signal("press", "f2"))
    assert run_cmd.call_args.args[0][3:5] == ["-t", "port-3"]


def test_kvm_remote_koidaemon(kvm_shell, mocker):
    kvm_shell.job.device["kvm"] = {
        "koidaemon_host": "kvm-host-01",
        "koidaemon_port": 9000,
    }
    run_cmd = mocker.patch.object(kvm_shell, "run_cmd", return_value=0)
    kvm_shell.signal_kvm(MagicMock(), kvm_signal("press", "f2"))
    assert run_cmd.call_args.args[0][:7] == [
        "koictl",
        "--socket",
        "/s",
        "--url",
        "http://kvm-host-01:9000",
        "-t",
        "board-a",
    ]


def test_kvm_remote_koidaemon_default_port(kvm_shell, mocker):
    kvm_shell.job.device["kvm"] = {"koidaemon_host": "kvm-host-01"}
    run_cmd = mocker.patch.object(kvm_shell, "run_cmd", return_value=0)
    kvm_shell.signal_kvm(MagicMock(), kvm_signal("press", "f2"))
    assert "http://kvm-host-01:8470" in run_cmd.call_args.args[0]


def test_kvm_default_client(kvm_shell, mocker):
    kvm_shell.job.parameters["dispatcher"] = {}
    run_cmd = mocker.patch.object(kvm_shell, "run_cmd", return_value=0)
    kvm_shell.signal_kvm(MagicMock(), kvm_signal("press", "f2"))
    assert run_cmd.call_args.args[0][:3] == ["koictl", "-t", "board-a"]


def test_kvm_device_without_a_name(kvm_shell, mocker):
    del kvm_shell.job.device["hostname"]
    run_cmd = mocker.patch.object(kvm_shell, "run_cmd")
    connection = MagicMock()
    kvm_shell.signal_kvm(connection, kvm_signal("press", "f2"))
    run_cmd.assert_not_called()
    connection.sendline.assert_called_once_with(
        "<LAVA_KVM_ACK press 1>", delay=mocker.ANY
    )


@pytest.fixture
def downloads(kvm_shell, mocker, tmp_path):
    """The job's downloads directory, with this test in namespace "common"."""
    mocker.patch.object(
        type(kvm_shell.job),
        "tmp_dir",
        new_callable=mocker.PropertyMock,
        return_value=str(tmp_path),
    )
    kvm_shell.parameters["namespace"] = "common"
    directory = tmp_path / "downloads"
    (directory / "common").mkdir(parents=True)
    return directory


def test_kvm_storage_insert(kvm_shell, mocker, downloads):
    image = downloads / "common" / "installer.iso"
    image.write_bytes(b"iso")
    run_cmd = mocker.patch.object(kvm_shell, "run_cmd", return_value=0)
    connection = MagicMock()

    kvm_shell.signal_kvm(
        connection,
        kvm_signal("storage-insert", "cdrom", "/lava-downloads/installer.iso"),
    )

    assert run_cmd.call_args.args[0] == [
        "koictl",
        "--socket",
        "/s",
        "-t",
        "board-a",
        "storage",
        "insert",
        "--push-file",
        "--cdrom",
        "--",
        str(image),
    ]
    connection.sendline.assert_called_once_with(
        "<LAVA_KVM_ACK storage-insert 0>", delay=mocker.ANY
    )


def test_kvm_storage_image_from_another_namespace(kvm_shell, mocker, downloads):
    (downloads / "flash").mkdir()
    image = downloads / "flash" / "disk.img"
    image.write_bytes(b"img")
    run_cmd = mocker.patch.object(kvm_shell, "run_cmd", return_value=0)
    kvm_shell.signal_kvm(MagicMock(), kvm_signal("storage-insert", "stick", "disk.img"))
    assert run_cmd.call_args.args[0][-1] == str(image)


def test_kvm_storage_image_in_this_namespace_wins(kvm_shell, mocker, downloads):
    (downloads / "flash").mkdir()
    (downloads / "flash" / "disk.img").write_bytes(b"other")
    (downloads / "common" / "disk.img").write_bytes(b"mine")
    run_cmd = mocker.patch.object(kvm_shell, "run_cmd", return_value=0)
    kvm_shell.signal_kvm(MagicMock(), kvm_signal("storage-insert", "stick", "disk.img"))
    assert run_cmd.call_args.args[0][-1] == str(downloads / "common" / "disk.img")


def test_kvm_storage_image_in_two_other_namespaces(kvm_shell, mocker, downloads):
    for namespace in ("one", "two"):
        (downloads / namespace).mkdir()
        (downloads / namespace / "disk.img").write_bytes(b"img")
    run_cmd = mocker.patch.object(kvm_shell, "run_cmd")
    connection = MagicMock()
    kvm_shell.signal_kvm(connection, kvm_signal("storage-insert", "stick", "disk.img"))
    run_cmd.assert_not_called()
    connection.sendline.assert_called_once_with(
        "<LAVA_KVM_ACK storage-insert 1>", delay=mocker.ANY
    )


def test_kvm_storage_image_missing(kvm_shell, mocker, downloads):
    run_cmd = mocker.patch.object(kvm_shell, "run_cmd")
    connection = MagicMock()
    kvm_shell.signal_kvm(connection, kvm_signal("storage-insert", "stick", "disk.img"))
    run_cmd.assert_not_called()
    connection.sendline.assert_called_once_with(
        "<LAVA_KVM_ACK storage-insert 1>", delay=mocker.ANY
    )


def test_kvm_storage_link_out_of_the_downloads(kvm_shell, mocker, downloads, tmp_path):
    # A docker test shell can write to /lava-downloads, so could plant this.
    secret = tmp_path / "secret"
    secret.write_text("worker file")
    (downloads / "common" / "disk.img").symlink_to(secret)
    run_cmd = mocker.patch.object(kvm_shell, "run_cmd")
    connection = MagicMock()
    kvm_shell.signal_kvm(connection, kvm_signal("storage-insert", "stick", "disk.img"))
    run_cmd.assert_not_called()
    connection.sendline.assert_called_once_with(
        "<LAVA_KVM_ACK storage-insert 1>", delay=mocker.ANY
    )


def test_kvm_storage_eject(kvm_shell, mocker):
    run_cmd = mocker.patch.object(kvm_shell, "run_cmd", return_value=0)
    kvm_shell.signal_kvm(MagicMock(), kvm_signal("storage-eject"))
    assert run_cmd.call_args.args[0][-2:] == ["storage", "eject"]


def test_kvm_released_before_power_off(kvm_shell, mocker):
    run_cmd = mocker.patch.object(kvm_shell, "run_cmd", return_value=0)
    kvm_shell.signal_kvm(MagicMock(), kvm_signal("key-down", "shift"))
    run_cmd.reset_mock()

    assert kvm_shell.before_power_off() is False

    run_cmd.assert_called_once_with(
        ["koictl", "--socket", "/s", "-t", "board-a", "release"], allow_fail=True
    )


def test_kvm_released_once(kvm_shell, mocker):
    run_cmd = mocker.patch.object(kvm_shell, "run_cmd", return_value=0)
    kvm_shell.signal_kvm(MagicMock(), kvm_signal("press", "f2"))
    run_cmd.reset_mock()

    kvm_shell.before_power_off()
    kvm_shell.before_power_off()

    run_cmd.assert_called_once()


def test_kvm_released_even_if_the_request_failed(kvm_shell, mocker):
    # A request the client failed may still have left something held.
    run_cmd = mocker.patch.object(kvm_shell, "run_cmd", return_value=3)
    kvm_shell.signal_kvm(MagicMock(), kvm_signal("mouse-down"))
    run_cmd.reset_mock()

    assert kvm_shell.before_power_off() is False

    assert run_cmd.call_args.args[0][-1] == "release"


def test_kvm_not_released_when_never_used(kvm_shell, mocker):
    run_cmd = mocker.patch.object(kvm_shell, "run_cmd")

    assert kvm_shell.before_power_off() is False

    run_cmd.assert_not_called()


def test_kvm_not_released_after_an_invalid_request(kvm_shell, mocker):
    # The request never reached the client, so nothing can be held.
    run_cmd = mocker.patch.object(kvm_shell, "run_cmd")
    kvm_shell.signal_kvm(MagicMock(), kvm_signal("reboot"))

    kvm_shell.before_power_off()

    run_cmd.assert_not_called()


def test_kvm_release_uses_the_kvm_target(kvm_shell, mocker):
    kvm_shell.job.device["kvm"] = {"target": "port-3"}
    run_cmd = mocker.patch.object(kvm_shell, "run_cmd", return_value=0)
    kvm_shell.signal_kvm(MagicMock(), kvm_signal("press", "f2"))
    run_cmd.reset_mock()

    kvm_shell.before_power_off()

    assert run_cmd.call_args.args[0][-3:] == ["-t", "port-3", "release"]


def test_kvm_release_failure_is_only_a_warning(kvm_shell, mocker):
    run_cmd = mocker.patch.object(kvm_shell, "run_cmd", return_value=0)
    kvm_shell.signal_kvm(MagicMock(), kvm_signal("press", "f2"))
    run_cmd.return_value = 2
    warning = mocker.patch.object(kvm_shell.logger, "warning")

    assert kvm_shell.before_power_off() is False

    warning.assert_called_once()


def test_kvm_released_by_finalize(kvm_shell, mocker):
    run_cmd = mocker.patch.object(kvm_shell, "run_cmd", return_value=0)
    kvm_shell.signal_kvm(MagicMock(), kvm_signal("press", "f2"))
    run_cmd.reset_mock()
    assert kvm_shell in list(kvm_shell.job.pipeline._iter_actions())

    FinalizeAction(kvm_shell.job).before_power_off()

    assert run_cmd.call_args.args[0][-1] == "release"


def test_kvm_release_reaches_a_remote_koidaemon(kvm_shell, mocker):
    kvm_shell.job.device["kvm"] = {"koidaemon_host": "kvm-host-01"}
    run_cmd = mocker.patch.object(kvm_shell, "run_cmd", return_value=0)
    kvm_shell.signal_kvm(MagicMock(), kvm_signal("press", "f2"))
    run_cmd.reset_mock()

    kvm_shell.before_power_off()

    assert run_cmd.call_args.args[0][-5:] == [
        "--url",
        "http://kvm-host-01:8470",
        "-t",
        "board-a",
        "release",
    ]
