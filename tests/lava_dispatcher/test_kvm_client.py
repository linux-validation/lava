# Copyright (C) 2026 Qualcomm Inc.
#
# SPDX-License-Identifier: GPL-2.0-or-later

import base64

import pytest

from lava_dispatcher.kvm_client import (
    KVMRequestError,
    client_command,
    decode_arguments,
    koidaemon_url,
    parse_request,
)


def encode(*arguments):
    """As lava-kvm encodes them."""
    return [
        "a" + base64.b64encode(argument.encode()).decode() for argument in arguments
    ]


def test_decode_arguments():
    arguments = ["root", "two words", "<LAVA_SIGNAL_X>", "", "naïve"]
    assert decode_arguments(encode(*arguments)) == arguments


@pytest.mark.parametrize("encoded", ["cm9vdA==", "a!!!", "a/w=="])
def test_badly_encoded_arguments(encoded):
    with pytest.raises(KVMRequestError, match="Badly encoded"):
        decode_arguments([encoded])


@pytest.mark.parametrize(
    "action, arguments, client_arguments",
    [
        ("type", ["root\n"], ["keyboard", "type", "--", "root\n"]),
        ("type", ["-h"], ["keyboard", "type", "--", "-h"]),
        (
            "press",
            ["f2", "ctrl+alt+delete"],
            ["keyboard", "press", "--", "f2", "ctrl+alt+delete"],
        ),
        ("press", ["-"], ["keyboard", "press", "--", "-"]),
        ("key-down", ["shift"], ["keyboard", "down", "--", "shift"]),
        ("key-up", ["shift"], ["keyboard", "up", "--", "shift"]),
        ("move", ["10", "20"], ["mouse", "move", "--", "10", "20"]),
        ("click", [], ["mouse", "click", "--button", "left"]),
        ("click", ["right"], ["mouse", "click", "--button", "right"]),
        ("click", ["5", "6"], ["mouse", "click", "--button", "left", "--at", "5", "6"]),
        (
            "double-click",
            ["middle", "5", "6"],
            ["mouse", "click", "--count", "2", "--button", "middle", "--at", "5", "6"],
        ),
        ("mouse-down", [], ["mouse", "down", "--button", "left"]),
        ("mouse-up", ["right"], ["mouse", "up", "--button", "right"]),
        ("scroll", ["-3"], ["mouse", "scroll", "--", "-3"]),
    ],
)
def test_parse_request(action, arguments, client_arguments):
    request = parse_request(action, arguments)
    assert request.arguments == client_arguments
    assert request.label is None


def test_snapshot():
    assert parse_request("snapshot", []).label == "screen"
    request = parse_request("snapshot", ["boot-menu"])
    assert (request.arguments, request.label) == (["snapshot"], "boot-menu")


@pytest.mark.parametrize(
    "action, arguments, message",
    [
        ("reboot", [], "Unknown KVM action"),
        ("snapshot", ["../x"], "Invalid snapshot label"),
        ("snapshot", ["a", "b"], "takes 0 to 1 arguments"),
        ("type", [], "takes 1 arguments"),
        ("type", ["x" * 4097], "longer than"),
        ("press", ["ctrl c"], "Invalid key name"),
        ("move", ["1"], "takes 2 arguments"),
        ("move", ["-1", "2"], "must not be negative"),
        ("move", ["1.5", "2"], "whole number"),
        ("click", ["5"], "Unknown button"),
        ("click", ["left", "5"], "whole number"),
        ("mouse-down", ["thumb"], "Unknown button"),
        ("scroll", ["up"], "whole number"),
    ],
)
def test_invalid_requests(action, arguments, message):
    with pytest.raises(KVMRequestError, match=message):
        parse_request(action, arguments)


def test_options_cannot_be_smuggled_in():
    # Everything from the device comes after "--", so it is never an option.
    request = parse_request("press", ["--socket=/tmp/x"])
    assert request.arguments == ["keyboard", "press", "--", "--socket=/tmp/x"]


def test_client_command_with_a_url():
    command = client_command("koictl", "board-a", ["release"], "http://kvm:8470")
    assert command == ["koictl", "--url", "http://kvm:8470", "-t", "board-a", "release"]


@pytest.mark.parametrize(
    "host, port, url",
    [
        ("kvm-host", 8470, "http://kvm-host:8470"),
        ("192.0.2.1", 9000, "http://192.0.2.1:9000"),
        ("2001:db8::1", 8470, "http://[2001:db8::1]:8470"),
    ],
)
def test_koidaemon_url(host, port, url):
    assert koidaemon_url(host, port) == url


def test_client_command():
    command = client_command(
        "koictl --socket '/run/k oid.sock'", "board-a", ["snapshot"]
    )
    assert command == [
        "koictl",
        "--socket",
        "/run/k oid.sock",
        "-t",
        "board-a",
        "snapshot",
    ]


@pytest.mark.parametrize(
    "arguments, client_arguments, image",
    [
        (["stick", "disk.img"], ["storage", "insert", "--push-file", "--"], "disk.img"),
        (
            ["stick", "disk.img", "writable"],
            ["storage", "insert", "--push-file", "--writable", "--"],
            "disk.img",
        ),
        (
            ["cdrom", "/lava-downloads/installer.iso"],
            ["storage", "insert", "--push-file", "--cdrom", "--"],
            "installer.iso",
        ),
        (
            ["stick", "rootfs.ext4.gz"],
            ["storage", "insert", "--push-file", "--"],
            "rootfs.ext4.gz",
        ),
    ],
)
def test_storage_insert(arguments, client_arguments, image):
    request = parse_request("storage-insert", arguments)
    assert (request.arguments, request.image) == (client_arguments, image)


def test_storage_eject():
    request = parse_request("storage-eject", [])
    assert (request.arguments, request.image) == (["storage", "eject"], None)


@pytest.mark.parametrize(
    "action, arguments, message",
    [
        ("storage-insert", ["stick"], "takes 2 to 3 arguments"),
        ("storage-insert", ["floppy", "disk.img"], "must be stick or cdrom"),
        ("storage-insert", ["stick", "disk.img", "rw"], "Unknown storage option"),
        ("storage-insert", ["cdrom", "a.iso", "writable"], "cannot be writable"),
        ("storage-insert", ["stick", "../etc/shadow"], "Invalid image"),
        ("storage-insert", ["stick", "/etc/shadow"], "Invalid image"),
        ("storage-insert", ["stick", "/lava-downloads/../x"], "Invalid image"),
        ("storage-insert", ["stick", "-rf"], "Invalid image"),
        ("storage-insert", ["stick", ""], "Invalid image"),
        ("storage-eject", ["now"], "takes 0 arguments"),
    ],
)
def test_invalid_storage_requests(action, arguments, message):
    with pytest.raises(KVMRequestError, match=message):
        parse_request(action, arguments)
