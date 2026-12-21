# Copyright (C) 2018-2019 Linaro Limited
#
# Author: Milosz Wasilewski <milosz.wasilewski@linaro.org>
#
# SPDX-License-Identifier: GPL-2.0-or-later
from __future__ import annotations

import csv
import json
import xml.etree.ElementTree as ET
from datetime import timedelta
from typing import TYPE_CHECKING
from urllib.parse import urlencode

import pytest
from django.conf import settings
from django.contrib.auth.models import Group, User
from django.http import FileResponse, HttpResponse
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from lava_common.version import __version__
from lava_common.yaml import yaml_safe_load
from lava_rest_app.v02 import serializers
from lava_results_app import models as result_models
from lava_scheduler_app.models import (
    Alias,
    Device,
    DeviceType,
    DeviceTypeQueueSnapshot,
    GroupDevicePermission,
    GroupDeviceTypePermission,
    LavaLogEntryDevice,
    LavaLogEntryWorker,
    RemoteArtifactsAuth,
    Tag,
    TestJob,
    Worker,
)
from lava_scheduler_app.tables import SingleDeviceLogEntryTable, WorkersLogEntryTable
from lava_server.files import File
from linaro_django_xmlrpc.models import AuthToken

if TYPE_CHECKING:
    from typing import Any

EXAMPLE_JOB = """
job_name: test
visibility: public
timeouts:
  job:
    minutes: 10
  action:
    minutes: 5
actions: []
protocols: {}
"""

EXAMPLE_WORKING_JOB = """
device_type: public_device_type1
job_name: test
visibility: public
timeouts:
  job:
    minutes: 10
  action:
    minutes: 5
actions: []
protocols: {}
"""

EXAMPLE_WORKING_JOB_RESTRICTED_DEVICE_TYPE = """
device_type: restricted_device_type1
job_name: test
visibility: public
timeouts:
  job:
    minutes: 10
  action:
    minutes: 5
actions: []
protocols: {}
"""

LOG_FILE = """
- {"dt": "2018-10-03T16:28:28.199903", "lvl": "info", "msg": "lava-dispatcher, installed at version: 2018.7-1+stretch"}
- {"dt": "2018-10-03T16:28:28.200807", "lvl": "info", "msg": "start: 0 validate"}
"""

EXAMPLE_DEVICE = """
{% extends 'qemu.jinja2' %}
{% set mac_addr = 'BA:DD:AD:CC:09:01' %}
{% set memory = '1024' %}
{% set sync_to_lava = {'device_type': 'qemu', 'worker': 'worker0', 'tags': ['1gb', 'qemu01']} %}
"""


class TestRestApi:
    @pytest.fixture(autouse=True)
    def setUp(self, db):
        self.version = "v0.2"  # use v0.2 API

        # create users
        self.admin = User.objects.create(username="admin", is_superuser=True)
        self.admin_pwd = "supersecret"
        self.admin.set_password(self.admin_pwd)
        self.admin.save()
        self.user = User.objects.create(username="user1")
        self.user_pwd = "supersecret"
        self.user.set_password(self.user_pwd)
        self.user.save()
        self.user_no_token_pwd = "secret"
        self.user_no_token = User.objects.create(username="user2")
        self.user_no_token.set_password(self.user_no_token_pwd)
        self.user_no_token.save()

        self.group1 = Group.objects.create(name="group1")
        self.group2 = Group.objects.create(name="group2")
        self.user.groups.add(self.group2)
        admintoken = AuthToken.objects.create(  # nosec - unit test support
            user=self.admin, secret="adminkey"
        )
        self.usertoken = AuthToken.objects.create(  # nosec - unit test support
            user=self.user, secret="userkey"
        )
        # create second token to check whether authentication still works
        AuthToken.objects.create(user=self.user, secret="userkey2")  # nosec - unittest

        self.anonymousclient = APIClient()
        self.userclient = APIClient()
        self.userclient.credentials(HTTP_AUTHORIZATION="Token " + self.usertoken.secret)
        self.userclient_no_token = APIClient()
        self.adminclient = APIClient()
        self.adminclient.credentials(HTTP_AUTHORIZATION="Token " + admintoken.secret)

        # Create workers
        self.worker1 = Worker.objects.create(
            hostname="worker1", state=Worker.STATE_ONLINE, health=Worker.HEALTH_ACTIVE
        )
        self.worker2 = Worker.objects.create(
            hostname="worker2",
            state=Worker.STATE_OFFLINE,
            health=Worker.HEALTH_MAINTENANCE,
        )
        self.spec_worker1 = Worker.objects.create(
            hostname="worker!~`@[].'",
            state=Worker.STATE_ONLINE,
            health=Worker.HEALTH_ACTIVE,
        )

        # create devicetypes
        self.public_device_type1 = DeviceType.objects.create(name="public_device_type1")
        self.restricted_device_type1 = DeviceType.objects.create(
            name="restricted_device_type1"
        )
        self.spec_device_type1 = DeviceType.objects.create(name="device_type!'.]~!")
        GroupDeviceTypePermission.objects.assign_perm(
            DeviceType.VIEW_PERMISSION, self.group1, self.restricted_device_type1
        )
        GroupDeviceTypePermission.objects.assign_perm(
            DeviceType.CHANGE_PERMISSION, self.group1, self.restricted_device_type1
        )
        self.invisible_device_type1 = DeviceType.objects.create(
            name="invisible_device_type1", display=False
        )

        Alias.objects.create(name="test1", device_type=self.public_device_type1)
        Alias.objects.create(name="test2", device_type=self.public_device_type1)
        Alias.objects.create(name="test3", device_type=self.invisible_device_type1)
        Alias.objects.create(name="test4", device_type=self.restricted_device_type1)

        # create devices
        self.public_device1 = Device.objects.create(
            hostname="public01",
            device_type=self.public_device_type1,
            worker_host=self.worker1,
        )
        self.public_device2 = Device.objects.create(
            hostname="public02",
            device_type=self.public_device_type1,
            worker_host=self.worker1,
            state=Device.STATE_RUNNING,
        )
        self.retired_device1 = Device.objects.create(
            hostname="retired01",
            device_type=self.public_device_type1,
            health=Device.HEALTH_RETIRED,
            worker_host=self.worker2,
        )
        self.restricted_device1 = Device.objects.create(
            hostname="restricted_device1",
            device_type=self.restricted_device_type1,
            worker_host=self.worker1,
        )
        self.device_with_template = Device.objects.create(
            hostname="x86-01",
            device_type=self.public_device_type1,
            worker_host=self.worker1,
        )
        self.spec_char_device1 = Device.objects.create(
            hostname="device:.'][~;!",
            device_type=self.public_device_type1,
            worker_host=self.worker1,
        )

        GroupDevicePermission.objects.assign_perm(
            Device.VIEW_PERMISSION, self.group1, self.restricted_device1
        )
        GroupDevicePermission.objects.assign_perm(
            Device.CHANGE_PERMISSION, self.group1, self.restricted_device1
        )

        # create testjobs
        self.public_testjob1 = TestJob.objects.create(
            definition=EXAMPLE_WORKING_JOB,
            submitter=self.user,
            requested_device_type=self.public_device_type1,
            health=TestJob.HEALTH_INCOMPLETE,
            end_time=timezone.now(),
        )
        self.private_testjob1 = TestJob.objects.create(
            definition=EXAMPLE_JOB,
            submitter=self.admin,
            requested_device_type=self.restricted_device_type1,
            health=TestJob.HEALTH_COMPLETE,
            end_time=timezone.now(),
        )
        self.private_testjob1.submit_time = timezone.now() - timedelta(days=7)
        self.private_testjob1.save()

        # create logs

        # create results for testjobs
        self.public_lava_suite = result_models.TestSuite.objects.create(
            name="lava", job=self.public_testjob1
        )
        self.public_test_case1 = result_models.TestCase.objects.create(
            name="foo",
            suite=self.public_lava_suite,
            result=result_models.TestCase.RESULT_FAIL,
        )
        self.public_test_case2 = result_models.TestCase.objects.create(
            name="bar",
            suite=self.public_lava_suite,
            result=result_models.TestCase.RESULT_PASS,
        )
        self.private_lava_suite = result_models.TestSuite.objects.create(
            name="lava", job=self.private_testjob1
        )
        self.private_test_case1 = result_models.TestCase.objects.create(
            name="foo",
            suite=self.private_lava_suite,
            result=result_models.TestCase.RESULT_FAIL,
        )
        self.private_test_case2 = result_models.TestCase.objects.create(
            name="bar",
            suite=self.private_lava_suite,
            result=result_models.TestCase.RESULT_PASS,
        )
        self.tag1 = Tag.objects.create(name="tag1", description="description1")
        self.tag2 = Tag.objects.create(name="tag2", description="description2")

        # create user1 remote artifact tokens
        RemoteArtifactsAuth.objects.create(
            user=self.user, name="token1", token="value1"
        )
        RemoteArtifactsAuth.objects.create(
            user=self.user, name="token2", token="value2"
        )

    def hit(self, client: APIClient, url: str) -> dict[str, Any] | str:
        response = client.get(url)
        assert response.status_code == 200  # nosec - unit test support

        if isinstance(response, HttpResponse):
            text = response.content.decode("utf-8")
            if response["Content-Type"] == "application/json":
                return json.loads(text)
            return text
        elif isinstance(response, FileResponse):
            return "".join(
                fragment.decode("utf-8") for fragment in response.streaming_content
            )
        else:
            raise TypeError("Unknown response type")

    def test_root(self):
        self.hit(self.userclient, reverse("api-root", args=[self.version]))

    def test_token(self):
        auth_dict = {
            "username": "%s" % self.user_no_token.get_username(),
            "password": self.user_no_token_pwd,
        }
        response = self.userclient_no_token.post(
            reverse("api-root", args=[self.version]) + "token/", auth_dict
        )
        assert response.status_code == 200  # nosec - unit test support
        text = response.content.decode("utf-8")
        assert "token" in json.loads(text).keys()  # nosec - unit test support

    def test_token_retrieval(self):
        auth_dict = {
            "username": "%s" % self.user.get_username(),
            "password": self.user_pwd,
        }
        response = self.userclient_no_token.post(
            reverse("api-root", args=[self.version]) + "token/", auth_dict
        )
        assert response.status_code == 200  # nosec - unit test support
        # response shouldn't cause exception. Below lines are just
        # additional check
        text = response.content.decode("utf-8")
        assert "token" in json.loads(text).keys()  # nosec - unit test support

    def test_testjobs(self):
        data = self.hit(
            self.userclient, reverse("api-root", args=[self.version]) + "jobs/"
        )
        assert len(data["results"]) == 1  # nosec - unit test support

    def test_testjobs_admin(self):
        data = self.hit(
            self.adminclient, reverse("api-root", args=[self.version]) + "jobs/"
        )
        assert len(data["results"]) == 2  # nosec - unit test support

    def test_testjob_item(self):
        self.hit(
            self.userclient,
            reverse("api-root", args=[self.version])
            + "jobs/%s/" % self.public_testjob1.id,
        )

    def test_testjob_attachments(self, monkeypatch, tmp_path):
        (tmp_path / "attachments").mkdir()
        (tmp_path / "attachments" / "kvm-001-screen.png").write_bytes(b"\x89PNG")
        (tmp_path / "attachments" / ".kvm-002-screen.png.partial").write_bytes(b"x")
        monkeypatch.setattr(TestJob, "output_dir", str(tmp_path))
        url = (
            reverse("api-root", args=[self.version])
            + "jobs/%s/attachments/" % self.public_testjob1.id
        )

        data = self.hit(self.userclient, url)
        assert data == [  # nosec - unit test support
            {
                "name": "kvm-001-screen.png",
                "size": 4,
                "url": "http://testserver" + url + "kvm-001-screen.png/",
            }
        ]

        response = self.userclient.get(data[0]["url"])
        assert response.status_code == 200  # nosec - unit test support
        assert b"".join(response.streaming_content) == b"\x89PNG"  # nosec
        assert response["Content-Type"] == "application/octet-stream"  # nosec

        response = self.userclient.get(url + "missing.png/")
        assert response.status_code == 404  # nosec - unit test support

    def test_testjob_attachments_of_a_private_job(self, monkeypatch, tmp_path):
        monkeypatch.setattr(TestJob, "output_dir", str(tmp_path))
        response = self.userclient_no_token.get(
            reverse("api-root", args=[self.version])
            + "jobs/%s/attachments/" % self.private_testjob1.id
        )
        assert response.status_code == 404  # nosec - unit test support

    def test_testjob_logs(self, monkeypatch, tmp_path):
        (tmp_path / "output.yaml").write_text(LOG_FILE, encoding="utf-8")
        monkeypatch.setattr(TestJob, "output_dir", str(tmp_path))

        data = self.hit(
            self.userclient,
            reverse("api-root", args=[self.version])
            + "jobs/%s/logs/" % self.public_testjob1.id,
        )
        # the value below depends on the log fragment used
        # be careful when changing either the value below or the log fragment
        assert len(data) == 203  # nosec - unit test support

    def test_testjob_logs_count(self, monkeypatch, tmp_path):
        (tmp_path / "output.yaml").write_text(LOG_FILE, encoding="utf-8")
        monkeypatch.setattr(TestJob, "output_dir", str(tmp_path))
        url = (
            reverse("api-root", args=[self.version])
            + "jobs/%s/logs/count/" % self.public_testjob1.id
        )
        lines = len(LOG_FILE.splitlines())
        assert self.hit(self.userclient, url) == {"lines": lines}  # nosec

        # no logs yet
        monkeypatch.setattr(TestJob, "output_dir", str(tmp_path / "missing"))
        assert self.hit(self.userclient, url) == {"lines": 0}  # nosec

        response = self.userclient.get(
            reverse("api-root", args=[self.version])
            + "jobs/%s/logs/count/" % self.private_testjob1.id
        )
        assert response.status_code == 404  # nosec - unit test support

    def test_testjob_configuration(self, monkeypatch, tmp_path):
        monkeypatch.setattr(TestJob, "output_dir", str(tmp_path))
        url = reverse("api-root", args=[self.version]) + "jobs/%s/configuration/"
        job = TestJob.objects.create(
            definition=EXAMPLE_WORKING_JOB,
            submitter=self.user,
            requested_device_type=self.public_device_type1,
            state=TestJob.STATE_FINISHED,
            is_public=True,
        )
        files = {
            "definition": "job.yaml",
            "device": "device.yaml",
            "dispatcher": "dispatcher.yaml",
            "env": "env.yaml",
            "env_dut": "env-dut.yaml",
        }
        for key, name in files.items():
            (tmp_path / name).write_text(f"{key}: 1\n", encoding="utf-8")
        expected = {key: f"{key}: 1\n" for key in files}
        assert self.hit(self.userclient, url % job.id) == expected  # nosec
        # Public jobs can be read anonymously, as with XML-RPC
        assert self.hit(self.anonymousclient, url % job.id) == expected  # nosec

        (tmp_path / "dispatcher.yaml").unlink()
        (tmp_path / "env-dut.yaml").unlink()
        expected.update({"dispatcher": None, "env_dut": None})
        assert self.hit(self.userclient, url % job.id) == expected  # nosec

        # Not started yet
        response = self.userclient.get(url % self.public_testjob1.id)
        assert response.status_code == 404  # nosec - unit test support

        # Not visible to this user
        self.private_testjob1.state = TestJob.STATE_FINISHED
        self.private_testjob1.save()
        response = self.userclient.get(url % self.private_testjob1.id)
        assert response.status_code == 404  # nosec - unit test support
        assert self.hit(self.adminclient, url % self.private_testjob1.id) == (  # nosec
            expected
        )

    def test_testjob_logs_growing(self, monkeypatch, tmp_path):
        log_path = tmp_path / "output.yaml"
        log_path.write_text(LOG_FILE, encoding="utf-8")
        monkeypatch.setattr(TestJob, "output_dir", str(tmp_path))
        self.public_testjob1.state = TestJob.STATE_RUNNING
        self.public_testjob1.save()

        response = self.userclient.get(
            reverse("api-root", args=[self.version])
            + "jobs/%s/logs/" % self.public_testjob1.id
        )
        with log_path.open("a", encoding="utf-8") as log:
            log.write(LOG_FILE)

        assert response.status_code == 200
        assert "Content-Length" not in response
        assert b"".join(response.streaming_content) == (LOG_FILE * 2).encode("utf-8")

    def test_testjob_logs_finished_has_content_length(self, monkeypatch, tmp_path):
        log_path = tmp_path / "output.yaml"
        log_path.write_text(LOG_FILE, encoding="utf-8")
        monkeypatch.setattr(TestJob, "output_dir", str(tmp_path))
        self.public_testjob1.state = TestJob.STATE_FINISHED
        self.public_testjob1.save()

        response = self.userclient.get(
            reverse("api-root", args=[self.version])
            + "jobs/%s/logs/" % self.public_testjob1.id
        )

        assert response.status_code == 200
        assert response["Content-Length"] == str(log_path.stat().st_size)
        assert b"".join(response.streaming_content) == LOG_FILE.encode("utf-8")

    def test_testjob_logs_offset(self, monkeypatch, tmp_path):
        (tmp_path / "output.yaml").write_text(LOG_FILE, encoding="utf-8")
        monkeypatch.setattr(TestJob, "output_dir", str(tmp_path))

        # use start=2 as log lines count start from 1
        data = self.hit(
            self.userclient,
            reverse("api-root", args=[self.version])
            + "jobs/%s/logs/?start=2" % self.public_testjob1.id,
        )
        # the value below depends on the log fragment used
        # be careful when changing either the value below or the log fragment
        assert len(data) == 82  # nosec - unit test support

    def test_testjob_logs_offset_end(self, monkeypatch, tmp_path):
        (tmp_path / "output.yaml").write_text(LOG_FILE, encoding="utf-8")
        monkeypatch.setattr(TestJob, "output_dir", str(tmp_path))

        # use start=2 as log lines count start from 1
        data = self.hit(
            self.userclient,
            reverse("api-root", args=[self.version])
            + "jobs/%s/logs/?start=1&end=2" % self.public_testjob1.id,
        )
        # the value below depends on the log fragment used
        # be careful when changing either the value below or the log fragment
        assert len(data) == 120  # nosec - unit test support

    def test_testjob_logs_bad_offset(self, monkeypatch, tmp_path):
        (tmp_path / "output.yaml").write_text(LOG_FILE, encoding="utf-8")
        monkeypatch.setattr(TestJob, "output_dir", str(tmp_path))

        # use start=2 as log lines count start from 1
        response = self.userclient.get(
            reverse("api-root", args=[self.version])
            + "jobs/%s/logs/?start=2&end=1" % self.public_testjob1.id
        )
        assert response.status_code == 404  # nosec - unit test support

    def test_testjob_nologs(self, monkeypatch, tmp_path):
        monkeypatch.setattr(TestJob, "output_dir", str(tmp_path))

        response = self.userclient.get(
            reverse("api-root", args=[self.version])
            + "jobs/%s/logs/" % self.public_testjob1.id
        )
        assert response.status_code == 404  # nosec - unit test support

    def test_testjob_logs_invalid_start_end(self, monkeypatch, tmp_path):
        (tmp_path / "output.yaml").write_text(LOG_FILE, encoding="utf-8")
        monkeypatch.setattr(TestJob, "output_dir", str(tmp_path))

        base_url = (
            reverse("api-root", args=[self.version])
            + "jobs/%s/logs/?" % self.public_testjob1.id
        )
        for params in [{"start": "NaN"}, {"start": "-1"}, {"end": "NaN"}]:
            response = self.userclient.get(base_url + urlencode(params))
            assert response.status_code == 400  # nosec - unit test support

    def test_testjob_export_invalid_limit_offset(self):
        root = reverse("api-root", args=[self.version])
        suite = self.public_testjob1.testsuite_set.first()
        job_url = f"{root}jobs/{self.public_testjob1.id}/"
        suite_url = f"{job_url}suites/{suite.id}/"
        for url in [job_url, suite_url]:
            for export in ["csv", "yaml"]:
                for params in [{"limit": "NaN"}, {"limit": "-1"}, {"offset": "NaN"}]:
                    response = self.userclient.get(
                        f"{url}{export}/?" + urlencode(params)
                    )
                    assert response.status_code == 400  # nosec - unit test support

    def test_testjob_suites_invalid_job_id(self):
        root = reverse("api-root", args=[self.version])
        for url in ["jobs/NaN/suites/", "jobs/NaN/tests/", "jobs/NaN/suites/1/"]:
            response = self.userclient.get(root + url)
            assert response.status_code == 404  # nosec - unit test support

    def test_testjob_suites(self):
        data = self.hit(
            self.userclient,
            reverse("api-root", args=[self.version])
            + "jobs/%s/suites/" % self.public_testjob1.id,
        )
        assert len(data["results"]) == 1  # nosec - unit test support

    def test_testjob_tests(self):
        data = self.hit(
            self.userclient,
            reverse("api-root", args=[self.version])
            + "jobs/%s/tests/" % self.public_testjob1.id,
        )
        assert len(data["results"]) == 2  # nosec - unit test support

    def test_testjob_tests_permissions(self):
        # Test that restricted jobs don't reveal test cases.
        restricted_tests_url = (
            reverse("api-root", args=[self.version])
            + f"jobs/{self.private_testjob1.id}/tests/"
        )
        response = self.userclient.get(restricted_tests_url)

        assert response.status_code == 403  # nosec - unit test support

    def test_testjob_tests_filter(self):
        data_pass = self.hit(
            self.userclient,
            reverse("api-root", args=[self.version])
            + "jobs/%s/tests/?result=pass" % self.public_testjob1.id,
        )
        assert len(data_pass["results"]) == 1  # nosec - unit test support
        data_fail = self.hit(
            self.userclient,
            reverse("api-root", args=[self.version])
            + "jobs/%s/tests/?result=fail" % self.public_testjob1.id,
        )
        assert len(data_fail["results"]) == 1  # nosec - unit test support
        data_skip = self.hit(
            self.userclient,
            reverse("api-root", args=[self.version])
            + "jobs/%s/tests/?result=skip" % self.public_testjob1.id,
        )
        assert len(data_skip["results"]) == 0  # nosec - unit test support

    def test_testjob_suite(self):
        data = self.hit(
            self.userclient,
            reverse("api-root", args=[self.version])
            + "jobs/%s/suites/%s/"
            % (self.public_testjob1.id, self.public_testjob1.testsuite_set.first().id),
        )
        assert data["id"] == self.public_testjob1.testsuite_set.first().id  # nosec - unit test support

    def test_testjob_suite_tests(self):
        data = self.hit(
            self.userclient,
            reverse("api-root", args=[self.version])
            + "jobs/%s/suites/%s/tests/"
            % (self.public_testjob1.id, self.public_testjob1.testsuite_set.first().id),
        )
        assert len(data["results"]) == 2  # nosec - unit test support

    def test_testjob_suite_tests_filter(self):
        data_pass = self.hit(
            self.userclient,
            reverse("api-root", args=[self.version])
            + "jobs/%s/suites/%s/tests/?result=pass"
            % (self.public_testjob1.id, self.public_testjob1.testsuite_set.first().id),
        )
        assert len(data_pass["results"]) == 1  # nosec - unit test support
        data_fail = self.hit(
            self.userclient,
            reverse("api-root", args=[self.version])
            + "jobs/%s/suites/%s/tests/?result=fail"
            % (self.public_testjob1.id, self.public_testjob1.testsuite_set.first().id),
        )
        assert len(data_fail["results"]) == 1  # nosec - unit test support
        data_skip = self.hit(
            self.userclient,
            reverse("api-root", args=[self.version])
            + "jobs/%s/suites/%s/tests/?result=skip"
            % (self.public_testjob1.id, self.public_testjob1.testsuite_set.first().id),
        )
        assert len(data_skip["results"]) == 0  # nosec - unit test support

    def test_testjob_suite_test(self):
        data = self.hit(
            self.userclient,
            reverse("api-root", args=[self.version])
            + "jobs/%s/suites/%s/tests/%s/"
            % (
                self.public_testjob1.id,
                self.public_testjob1.testsuite_set.first().id,
                self.public_testjob1.testsuite_set.first().testcase_set.first().id,
            ),
        )
        assert (
            data["id"]
            == self.public_testjob1.testsuite_set.first().testcase_set.first().id
        )  # nosec - unit test support

    def test_testjob_suite_permissions(self):
        # Test that restricted jobs don't reveal test suites.
        restricted_suites_url = (
            reverse("api-root", args=[self.version])
            + f"jobs/{self.private_testjob1.id}/suites/"
        )
        response = self.userclient.get(restricted_suites_url)

        assert response.status_code == 403  # nosec - unit test support

    def test_testjob_metadata(self):
        data = self.hit(
            self.userclient,
            reverse("api-root", args=[self.version])
            + "jobs/%s/metadata/" % self.public_testjob1.id,
        )
        assert data["metadata"] == []  # nosec - unit test support

    def test_testjob_csv(self):
        csv_url = (
            f"{reverse('api-root', args=(self.version,))}"
            f"jobs/{self.public_testjob1.id}/csv/"
        )
        data = self.hit(self.userclient, csv_url)
        csv_data = csv.reader(data.splitlines())
        assert list(csv_data)[1][0] == str(self.public_testjob1.id)  # nosec - unit test support

        # Test limit
        data_with_limit = self.hit(
            self.userclient,
            f"{csv_url}?limit=1",
        )
        assert len(data_with_limit.splitlines()) == 2  # nosec - unit test support
        # Test offset
        data_with_offset = self.hit(
            self.userclient,
            f"{csv_url}?offset=1",
        )
        assert len(data_with_offset.splitlines()) == 2  # nosec - unit test support

    def test_testjob_yaml(self):
        yaml_url = (
            f"{reverse('api-root', args=(self.version,))}"
            f"jobs/{self.public_testjob1.id}/yaml/"
        )
        data = self.hit(
            self.userclient,
            yaml_url,
        )
        data = yaml_safe_load(data)
        assert data[0]["job"] == str(self.public_testjob1.id)  # nosec - unit test support

        # Test limit
        data_with_limit = self.hit(
            self.userclient,
            f"{yaml_url}?limit=1",
        )
        assert len(yaml_safe_load(data_with_limit)) == 1  # nosec - unit test support
        # Test offset
        data_with_offset = self.hit(
            self.userclient,
            f"{yaml_url}?offset=1",
        )
        assert len(yaml_safe_load(data_with_offset)) == 1  # nosec - unit test support

    def test_testjob_junit(self):
        data = self.hit(
            self.userclient,
            reverse("api-root", args=[self.version])
            + "jobs/%s/junit/" % self.public_testjob1.id,
        )
        tree = ET.fromstring(data)
        assert tree.tag == "testsuites"
        assert tree.attrib == {
            "failures": "1",
            "errors": "0",
            "tests": "2",
            "disabled": "0",
            "time": "0.0",
        }
        assert len(tree) == 1

        assert tree[0].tag == "testsuite"
        # Different junit_xml versions have additional fields; we have to
        # remove attrs here to support both bulseye and buster
        tree[0].attrib.pop("file", None)
        tree[0].attrib.pop("log", None)
        tree[0].attrib.pop("url", None)
        assert tree[0].attrib == {
            "name": "lava",
            "disabled": "0",
            "failures": "1",
            "errors": "0",
            "skipped": "0",
            "time": "0",
            "tests": "2",
            "timestamp": self.public_testjob1.end_time.isoformat(),
        }
        assert len(tree[0]) == 2

        assert tree[0][0].tag == "testcase"
        assert tree[0][0].attrib["name"] == "foo"
        assert tree[0][0].attrib["classname"] == "lava"
        assert "timestamp" in tree[0][0].attrib
        assert len(tree[0][0]) == 1

        assert tree[0][0][0].tag == "failure"
        assert tree[0][0][0].attrib == {"type": "failure", "message": "failed"}
        assert len(tree[0][0][0]) == 0

        assert tree[0][1].tag == "testcase"
        assert tree[0][1].attrib["name"] == "bar"
        assert tree[0][1].attrib["classname"] == "lava"
        assert "timestamp" in tree[0][0].attrib
        assert len(tree[0][1]) == 0

    def test_testjob_junit_classname_prefix(self):
        data = self.hit(
            self.userclient,
            reverse("api-root", args=[self.version])
            + "jobs/%s/junit/?classname_prefix=unique_id" % self.public_testjob1.id,
        )
        tree = ET.fromstring(data)
        assert tree[0][0].attrib["classname"] == "unique_id_lava"

    def test_testjob_tap13(self):
        data = self.hit(
            self.userclient,
            reverse("api-root", args=[self.version])
            + "jobs/%s/tap13/" % self.public_testjob1.id,
        )
        assert (  # nosec - unit test support
            data
            == """TAP version 13
1..2
# TAP results for lava
not ok 1 foo
ok 2 bar
"""
        )

    def test_testjob_suite_csv(self):
        data = self.hit(
            self.userclient,
            reverse("api-root", args=[self.version])
            + "jobs/%s/suites/%s/csv/"
            % (self.public_testjob1.id, self.public_testjob1.testsuite_set.first().id),
        )
        csv_data = csv.reader(data.splitlines())
        # Case id column is number 13 in a row.
        assert list(csv_data)[1][12] == str(
            self.public_testjob1.testsuite_set.first().testcase_set.first().id
        )  # nosec - unit test support

    def test_testjob_suite_yaml(self):
        data = self.hit(
            self.userclient,
            reverse("api-root", args=[self.version])
            + "jobs/%s/suites/%s/yaml/"
            % (self.public_testjob1.id, self.public_testjob1.testsuite_set.first().id),
        )
        data = yaml_safe_load(data)
        assert data[0]["suite"] == self.public_testjob1.testsuite_set.first().name  # nosec - unit test support

    def test_testjob_validate(self):
        response = self.userclient.post(
            reverse("api-root", args=[self.version]) + "jobs/validate/",
            {"definition": EXAMPLE_WORKING_JOB},
        )
        assert response.status_code == 200  # nosec - unit test support
        msg = json.loads(response.content)
        assert msg["message"] == "Job valid."

    def test_testjob_validate_invalid(self):
        response = self.userclient.post(
            reverse("api-root", args=[self.version]) + "jobs/validate/",
            {"definition": "job_name:"},
        )
        assert response.status_code == 200  # nosec - unit test support
        msg = json.loads(response.content)
        assert msg["message"] == "Job invalid: expected str @ ['job_name']"

    def test_testjob_validate_bad_yaml(self):
        response = self.userclient.post(
            reverse("api-root", args=[self.version]) + "jobs/validate/",
            {"definition": "job_name: 'unterminated"},
        )
        assert response.status_code == 400  # nosec - unit test support

    def test_testjob_validate_testdef_bad_yaml(self):
        response = self.userclient.post(
            reverse("api-root", args=[self.version]) + "jobs/validate_testdef/",
            {"definition": "metadata: 'unterminated"},
        )
        assert response.status_code == 400  # nosec - unit test support

    def test_testjob_validate_testdef(self):
        "Test validating valid test definition."
        testdef = """
        metadata:
            format: Lava-Test Test Definition 1.0
            name: testdef validation
        parameters:
            key1: val1
        run:
            steps:
            - lava-test-case kernel-info --shell uname -a
        """
        response = self.userclient.post(
            reverse("api-root", args=[self.version]) + "jobs/validate_testdef/",
            {"definition": testdef},
        )
        assert response.status_code == 200  # nosec - unit test support
        msg = json.loads(response.content)
        assert msg["message"] == "Test definition valid."

    def test_testjob_validate_testdef_extra_key(self):
        "Test extra keys are allowed."
        testdef = """
        metadata:
            format: Lava-Test Test Definition 1.0
            name: testdef validation
            extra: allow extra
        """
        response = self.userclient.post(
            reverse("api-root", args=[self.version]) + "jobs/validate_testdef/",
            {"definition": testdef},
        )
        assert response.status_code == 200  # nosec - unit test support
        msg = json.loads(response.content)
        assert msg["message"] == "Test definition valid."

    def test_testjob_validate_testdef_missing_key(self):
        "Test test definition without required 'name' metadata is invalid."
        testdef = """
        metadata:
            format: Lava-Test Test Definition 1.0
        """
        response = self.userclient.post(
            reverse("api-root", args=[self.version]) + "jobs/validate_testdef/",
            {"definition": testdef},
        )
        assert response.status_code == 200  # nosec - unit test support
        msg = json.loads(response.content)
        assert (
            msg["message"]
            == "Test definition invalid: required key not provided @ data['metadata']['name']"
        )

    def test_testjob_validate_testdef_wrong_key_type(self):
        "Test test definition key with wrong type is invalid."
        testdef = """
        metadata:
            format: Lava-Test Test Definition 1.0
            name: testdef validation
        parameters: wrong str type instead of dict
        """
        response = self.userclient.post(
            reverse("api-root", args=[self.version]) + "jobs/validate_testdef/",
            {"definition": testdef},
        )
        assert response.status_code == 200  # nosec - unit test support
        msg = json.loads(response.content)
        assert (
            msg["message"]
            == "Test definition invalid: expected dict for dictionary value @ data['parameters']"
        )

    def test_testjobs_filters(self):
        data = self.hit(
            self.adminclient,
            reverse("api-root", args=[self.version]) + "jobs/?health=Incomplete",
        )
        assert len(data["results"]) == 1  # nosec - unit test support

        job1_submit_time = timezone.make_naive(self.public_testjob1.submit_time)
        data = self.hit(
            self.adminclient,
            reverse("api-root", args=[self.version])
            + "jobs/?submit_time=%s" % job1_submit_time,
        )
        assert len(data["results"]) == 1  # nosec - unit test support

        data = self.hit(
            self.adminclient,
            reverse("api-root", args=[self.version])
            + "jobs/?submit_time__lt=%s" % job1_submit_time,
        )
        assert len(data["results"]) == 1  # nosec - unit test support

        data = self.hit(
            self.adminclient,
            reverse("api-root", args=[self.version])
            + "jobs/?definition__contains=public_device",
        )
        assert len(data["results"]) == 1  # nosec - unit test support

    def test_testjobs_ordering_priority(self):
        low = TestJob.objects.create(
            definition=EXAMPLE_WORKING_JOB,
            submitter=self.user,
            requested_device_type=self.public_device_type1,
            priority=TestJob.LOW,
        )
        high = TestJob.objects.create(
            definition=EXAMPLE_WORKING_JOB,
            submitter=self.user,
            requested_device_type=self.public_device_type1,
            priority=TestJob.HIGH,
        )
        medium = TestJob.objects.create(
            definition=EXAMPLE_WORKING_JOB,
            submitter=self.user,
            requested_device_type=self.public_device_type1,
            priority=TestJob.MEDIUM,
        )
        data = self.hit(
            self.adminclient,
            reverse("api-root", args=[self.version])
            + "jobs/?state=Submitted&ordering=-priority,submit_time",
        )
        # Same priority: oldest submission first
        assert [job["id"] for job in data["results"]] == [  # nosec - unit test support
            high.id,
            self.private_testjob1.id,
            self.public_testjob1.id,
            medium.id,
            low.id,
        ]

    def test_testjobs_metadata_filters(self):
        TestJob.objects.create(
            definition=EXAMPLE_WORKING_JOB,
            submitter=self.user,
            requested_device_type=self.public_device_type1,
            metadata={
                "build_id": "1234",
                "branch": "release/1.0",
                "build": {"id": "5678"},
            },
        )
        TestJob.objects.create(
            definition=EXAMPLE_WORKING_JOB,
            submitter=self.user,
            requested_device_type=self.public_device_type1,
            metadata={"build_id": "5678", "branch": "main"},
        )
        base_url = reverse("api-root", args=[self.version]) + "jobs/?"

        def count(**params):
            data = self.hit(self.adminclient, base_url + urlencode(params))
            return len(data["results"])

        # exact match, the default lookup
        assert count(metadata__build_id="1234") == 1  # nosec - unit test support
        assert count(metadata__build_id="9999") == 0  # nosec - unit test support
        # nested metadata
        assert count(metadata__build__id="5678") == 1  # nosec - unit test support
        # explicit lookups
        assert count(metadata__branch__startswith="release/") == 1  # nosec
        assert count(metadata__branch__icontains="MAIN") == 1  # nosec
        assert count(metadata__build_id__in="1234,5678") == 2  # nosec
        # lookups on the metadata dictionary itself
        assert count(metadata__has_key="branch") == 2  # nosec
        assert count(metadata__has_keys="branch,build_id") == 2  # nosec
        assert count(metadata__has_any_keys="branch,missing") == 2  # nosec
        assert count(metadata__contains='{"branch": "main"}') == 1  # nosec
        # several metadata parameters are combined with AND
        matching = count(metadata__build_id="1234", metadata__branch="release/1.0")
        assert matching == 1  # nosec - unit test support
        conflicting = count(metadata__build_id="1234", metadata__branch="main")
        assert conflicting == 0  # nosec - unit test support
        # the jobs created by setUp have no metadata at all
        assert count(metadata__build_id__isnull="false") == 2  # nosec

    def test_testjobs_metadata_filters_invalid(self):
        base_url = reverse("api-root", args=[self.version]) + "jobs/?"
        response = self.adminclient.get(
            base_url + urlencode({"metadata__contains": "not-json"})
        )
        assert response.status_code == 400  # nosec - unit test support

        response = self.adminclient.get(
            base_url + urlencode({"metadata__branch__isnull": "maybe"})
        )
        assert response.status_code == 400  # nosec - unit test support

    def test_testjobs_choice_filters_invalid(self):
        base_url = reverse("api-root", args=[self.version]) + "jobs/?"
        for params in [
            {"state": "NotAState"},
            {"state__in": "Running,NotAState"},
            {"health": "NotAHealth"},
            {"health__in": "Complete,NotAHealth"},
        ]:
            response = self.adminclient.get(base_url + urlencode(params))
            assert response.status_code == 400  # nosec - unit test support

    def test_devices_choice_filters_invalid(self):
        base_url = reverse("api-root", args=[self.version]) + "devices/?"
        for params in [
            {"state": "NotAState"},
            {"state__in": "Idle,NotAState"},
            {"health": "NotAHealth"},
            {"health__in": "Good,NotAHealth"},
            {"health__in": "Good,42"},
            {"state__in": "Idle,"},
        ]:
            response = self.adminclient.get(base_url + urlencode(params))
            assert response.status_code == 400  # nosec - unit test support

    def test_devices_list(self):
        data = self.hit(
            self.userclient,
            reverse("api-root", args=[self.version]) + "devices/?ordering=hostname",
        )
        assert len(data["results"]) == 4  # nosec - unit test support
        assert data["results"][0]["hostname"] == "device:.'][~;!"  # nosec - unit test support
        assert data["results"][1]["hostname"] == "public01"  # nosec - unit test support
        assert data["results"][2]["hostname"] == "public02"  # nosec - unit test support

    def test_devices_admin(self):
        data = self.hit(
            self.adminclient,
            reverse("api-root", args=[self.version]) + "devices/?ordering=hostname",
        )
        assert len(data["results"]) == 5  # nosec - unit test support
        assert data["results"][0]["hostname"] == "device:.'][~;!"  # nosec - unit test support
        assert data["results"][1]["hostname"] == "public01"  # nosec - unit test support
        assert data["results"][2]["hostname"] == "public02"  # nosec - unit test support
        assert data["results"][3]["hostname"] == "restricted_device1"  # nosec - unit test support

    def test_devices_retrieve(self):
        data = self.hit(
            self.userclient,
            reverse("api-root", args=[self.version]) + "devices/public01/",
        )
        assert data["hostname"] == "public01"  # nosec - unit test support
        assert data["device_type"] == "public_device_type1"  # nosec - unit test support

        # Test spec chars in URL
        data = self.hit(
            self.userclient,
            reverse("api-root", args=[self.version]) + "devices/device:.'][~;!/",
        )
        assert data["hostname"] == "device:.'][~;!"  # nosec - unit test support
        assert data["device_type"] == "public_device_type1"  # nosec - unit test support

    def test_devices_create_unauthorized(self):
        response = self.userclient.post(
            reverse("api-root", args=[self.version]) + "devices/",
            {
                "hostname": "public03",
                "device_type": "qemu",
                "health": "Idle",
                "pysical_owner": "admin",
            },
        )
        assert response.status_code == 403  # nosec - unit test support

    def test_devices_create(self):
        response = self.adminclient.post(
            reverse("api-root", args=[self.version]) + "devices/",
            {
                "hostname": "public03",
                "device_type": "public_device_type1",
                "health": "Good",
                "pysical_owner": "admin",
            },
        )
        assert response.status_code == 201  # nosec - unit test support

    def test_devices_delete_unauthorized(self):
        response = self.userclient.delete(
            reverse("api-root", args=[self.version]) + "devices/public02/"
        )
        assert response.status_code == 403  # nosec - unit test support

    def test_devices_delete(self):
        response = self.adminclient.delete(
            reverse("api-root", args=[self.version]) + "devices/public02/"
        )
        assert response.status_code == 204  # nosec - unit test support

    def test_devices_delete_spec(self):
        response = self.adminclient.delete(
            reverse("api-root", args=[self.version]) + "devices/device:.'][~;!/"
        )
        assert response.status_code == 204  # nosec - unit test support

    def test_devices_update_unauthorized(self):
        response = self.userclient.put(
            reverse("api-root", args=[self.version]) + "devices/public02/",
            {"device_type": "restricted_device_type1"},
        )
        assert response.status_code == 403  # nosec - unit test support

    def test_devices_update(self):
        # Set health
        response = self.adminclient.put(
            reverse("api-root", args=[self.version]) + "devices/public02/",
            {"device_type": "restricted_device_type1", "health": "Unknown"},
        )
        assert response.status_code == 200  # nosec - unit test support
        content = json.loads(response.content.decode("utf-8"))
        assert content["device_type"] == "restricted_device_type1"  # nosec - unit test support
        assert content["health"] == "Unknown"  # nosec - unit test support
        assert Device.objects.get(hostname="public02").get_health_display() == "Unknown"
        assert LavaLogEntryDevice.objects.filter(device_id="public02").count() == 1
        assert LavaLogEntryDevice.objects.get(device_id="public02").user == self.admin
        assert (
            LavaLogEntryDevice.objects.get(device_id="public02").change_message
            == "Maintenance → Unknown"
        )

        # Set health again
        response = self.adminclient.patch(
            reverse("api-root", args=[self.version]) + "devices/public02/",
            {"health": "Good"},
        )
        assert response.status_code == 200  # nosec - unit test support
        content = json.loads(response.content.decode("utf-8"))
        assert content["health"] == "Good"  # nosec - unit test support
        assert Device.objects.get(hostname="public02").get_health_display() == "Good"
        assert LavaLogEntryDevice.objects.filter(device_id="public02").count() == 2
        logentry = (
            LavaLogEntryDevice.objects.filter(device_id="public02")
            .order_by("action_time")
            .last()
        )
        assert logentry.user == self.admin
        assert logentry.change_message == "Unknown → Good"

        # Update spec
        response = self.adminclient.put(
            reverse("api-root", args=[self.version]) + "devices/device:.'][~;!/",
            {"device_type": "restricted_device_type1", "health": "Unknown"},
        )
        assert response.status_code == 200  # nosec - unit test support

    def test_devices_get_dictionary(self, tmp_path):
        # invalid context
        response = self.userclient.get(
            reverse("api-root", args=[self.version])
            + "devices/public01/dictionary/?context={{"
        )
        assert response.status_code == 400  # nosec

        # no device dict
        response = self.userclient.get(
            reverse("api-root", args=[self.version]) + "devices/public01/dictionary/"
        )
        assert response.status_code == 400  # nosec

        # success
        url_for_device_with_template = (
            reverse("api-root", args=[self.version])
            + f"devices/{self.device_with_template.hostname}/dictionary/"
        )
        raw_template_data = self.hit(
            self.userclient,
            url_for_device_with_template,  # Without HTTP query returns raw template
        )
        assert raw_template_data == self.device_with_template.load_configuration(
            output_format="raw"
        )
        yaml_data = self.hit(
            self.userclient,
            url_for_device_with_template
            + "?render=yes",  # render HTTP query must be added to return rendered YAML
        )
        device_dict = yaml_safe_load(yaml_data)
        assert device_dict == self.device_with_template.load_configuration(
            output_format="dict"
        )

    def test_devices_set_health(self):
        response = self.adminclient.post(
            reverse("api-root", args=[self.version]) + "devices/public01/set_health/",
            {"health": "Maintenance", "reason": "Foo"},
        )
        assert response.status_code == 202
        device_details_request = self.adminclient.get(
            reverse("api-root", args=[self.version]) + "devices/public01/"
        )
        assert device_details_request.status_code == 200
        device_details = device_details_request.json()
        assert device_details["health"] == "Maintenance"
        logentry = (
            LavaLogEntryDevice.objects.filter(device_id=device_details["hostname"])
            .order_by("-action_time")
            .first()
        )
        assert "Foo" in logentry.change_message

    def test_devices_set_health_reason_xss(self):
        response = self.adminclient.post(
            reverse("api-root", args=[self.version]) + "devices/public01/set_health/",
            {"health": "Maintenance", "reason": "<script>"},
            format="json",
        )
        assert response.status_code == 202
        logentry = (
            LavaLogEntryDevice.objects.filter(device_id="public01")
            .order_by("-action_time")
            .first()
        )
        # Stored raw; escaping happens at render time (LogEntryTable).
        assert "<script>" in logentry.change_message
        html = SingleDeviceLogEntryTable(
            LavaLogEntryDevice.objects.filter(pk=logentry.pk)
        ).as_html(RequestFactory().get("/"))
        assert "<script>" not in html
        assert "&lt;script&gt;" in html

    def test_workers_set_health_reason_xss(self):
        response = self.adminclient.post(
            reverse("api-root", args=[self.version]) + "workers/worker1/set_health/",
            {"health": "Maintenance", "reason": "<script>"},
            format="json",
        )
        assert response.status_code == 202
        logentry = (
            LavaLogEntryWorker.objects.filter(worker_id="worker1")
            .order_by("-action_time")
            .first()
        )
        # Stored raw; escaping happens at render time (LogEntryTable).
        assert "<script>" in logentry.change_message
        html = WorkersLogEntryTable(
            LavaLogEntryWorker.objects.filter(pk=logentry.pk)
        ).as_html(RequestFactory().get("/"))
        assert "<script>" not in html
        assert "&lt;script&gt;" in html

    def test_set_health_invalid(self):
        root = reverse("api-root", args=[self.version])
        for url in ["devices/public01/set_health/", "workers/worker1/set_health/"]:
            response = self.adminclient.post(
                root + url, {"health": 42, "reason": "Foo"}, format="json"
            )
            assert response.status_code == 400  # nosec - unit test support

    def test_devices_set_dictionary(self, monkeypatch, tmp_path):
        def save_configuration(self, data):
            assert data == "hello"  # nosec
            return True

        monkeypatch.setattr(Device, "save_configuration", save_configuration)

        response = self.adminclient.post(
            reverse("api-root", args=[self.version]) + "devices/public01/dictionary/",
            {"dictionary": "hello"},
        )
        assert response.status_code == 200  # nosec

        # No dictionary param.
        response = self.adminclient.post(
            reverse("api-root", args=[self.version]) + "devices/public01/dictionary/"
        )
        assert response.status_code == 400  # nosec

    def test_devices_validate(self):
        device_validate_url = (
            f"{reverse('api-root', args=[self.version])}devices/validate/"
        )
        not_allowed_response = self.userclient.post(
            device_validate_url,
            data=EXAMPLE_DEVICE,
            content_type="text/plain",
        )
        assert not_allowed_response.status_code == 403  # nosec - unit test support

        response = self.adminclient.post(
            device_validate_url,
            data=EXAMPLE_DEVICE,
            content_type="text/plain",
        )
        assert response.status_code == 200  # nosec - unit test support
        msg = json.loads(response.content)
        assert msg["message"] == "Device dictionary valid."

    def test_devices_filters(self):
        data = self.hit(
            self.adminclient,
            reverse("api-root", args=[self.version]) + "devices/?state=Idle",
        )
        assert len(data["results"]) == 4  # nosec - unit test support

        data = self.hit(
            self.adminclient,
            reverse("api-root", args=[self.version]) + "devices/?health=Retired",
        )
        assert len(data["results"]) == 0  # nosec - unit test support

        data = self.hit(
            self.adminclient,
            reverse("api-root", args=[self.version])
            + "devices/?all=True&health=Retired",
        )
        assert len(data["results"]) == 1  # nosec - unit test support

        data = self.hit(
            self.adminclient,
            reverse("api-root", args=[self.version])
            + "devices/?hostname__contains=public",
        )
        assert len(data["results"]) == 2  # nosec - unit test support

    def test_devices_in_filters(self):
        base_url = reverse("api-root", args=[self.version]) + "devices/?"
        self.public_device1.health = Device.HEALTH_GOOD
        self.public_device1.save()
        self.public_device2.health = Device.HEALTH_BAD
        self.public_device2.save()

        for query in [
            "health__in=Good,Bad",
            "health__in=good,BAD",
            "health__in=%d,%d" % (Device.HEALTH_GOOD, Device.HEALTH_BAD),
            "health__in=Good,%d" % Device.HEALTH_BAD,
        ]:
            data = self.hit(self.adminclient, base_url + query)
            hostnames = {d["hostname"] for d in data["results"]}
            assert hostnames == {"public01", "public02"}  # nosec - unit test support

        data = self.hit(
            self.adminclient, base_url + "state__in=%d" % Device.STATE_RUNNING
        )
        assert [d["hostname"] for d in data["results"]] == [  # nosec - unit test support
            "public02"
        ]

        data = self.hit(self.adminclient, base_url + "state__in=Idle,Running")
        assert len(data["results"]) == 5  # nosec - unit test support
        data = self.hit(self.adminclient, base_url + "state__in=Running")
        assert [d["hostname"] for d in data["results"]] == [  # nosec - unit test support
            "public02"
        ]

        # Retired devices still need ?all
        data = self.hit(self.adminclient, base_url + "health__in=Retired,Good")
        assert [d["hostname"] for d in data["results"]] == [  # nosec - unit test support
            "public01"
        ]
        data = self.hit(self.adminclient, base_url + "all=1&health__in=Retired,Good")
        hostnames = {d["hostname"] for d in data["results"]}
        assert hostnames == {"public01", "retired01"}  # nosec - unit test support

        # Visibility still applies
        data = self.hit(self.userclient, base_url + "health__in=Maintenance")
        hostnames = {d["hostname"] for d in data["results"]}
        assert "restricted_device1" not in hostnames  # nosec - unit test support

    def test_devicetypes_summary(self):
        TestJob.objects.create(
            definition=EXAMPLE_WORKING_JOB,
            submitter=self.admin,
            requested_device_type=self.public_device_type1,
            is_public=True,
        )
        TestJob.objects.create(
            definition=EXAMPLE_WORKING_JOB,
            submitter=self.admin,
            requested_device_type=self.public_device_type1,
            state=TestJob.STATE_RUNNING,
            is_public=True,
        )
        # Private to the admin
        TestJob.objects.create(
            definition=EXAMPLE_WORKING_JOB,
            submitter=self.admin,
            requested_device_type=self.public_device_type1,
        )
        url = reverse("api-root", args=[self.version]) + "devicetypes/summary/"

        def summary(client):
            return {dt.pop("name"): dt for dt in self.hit(client, url)}

        public = {
            "idle_devices": 3,
            "reserved_devices": 0,
            "running_devices": 1,
            "running_jobs": 1,
        }
        data = summary(self.adminclient)
        # Not displayed
        assert "invisible_device_type1" not in data  # nosec - unit test support
        assert data["public_device_type1"] == {  # nosec - unit test support
            **public,
            "queued_jobs": 3,
        }
        assert data["restricted_device_type1"] == {  # nosec - unit test support
            "idle_devices": 1,
            "reserved_devices": 0,
            "running_devices": 0,
            "queued_jobs": 1,
            "running_jobs": 0,
        }
        assert data["device_type!'.]~!"] == {  # nosec - unit test support
            "idle_devices": 0,
            "reserved_devices": 0,
            "running_devices": 0,
            "queued_jobs": 0,
            "running_jobs": 0,
        }

        # user1 submitted public_testjob1 but cannot see the admin's
        # private job nor the restricted device type.
        data = summary(self.userclient)
        assert set(data) == {  # nosec - unit test support
            "public_device_type1",
            "device_type!'.]~!",
        }
        assert data["public_device_type1"] == {  # nosec - unit test support
            **public,
            "queued_jobs": 2,
        }

        data = summary(self.anonymousclient)
        assert set(data) == {  # nosec - unit test support
            "public_device_type1",
            "device_type!'.]~!",
        }
        assert data["public_device_type1"] == {  # nosec - unit test support
            **public,
            "queued_jobs": 1,
        }

    def test_devicetypes(self):
        data = self.hit(
            self.userclient, reverse("api-root", args=[self.version]) + "devicetypes/"
        )
        assert len(data["results"]) == 3  # nosec - unit test support

    def test_devicetypes_admin(self):
        data = self.hit(
            self.adminclient, reverse("api-root", args=[self.version]) + "devicetypes/"
        )
        assert len(data["results"]) == 4  # nosec - unit test support

    def test_devicetypes_ordering(self):
        base_url = reverse("api-root", args=[self.version]) + "devicetypes/?"
        data = self.hit(self.userclient, base_url + urlencode({"ordering": "name"}))
        names = [dt["name"] for dt in data["results"]]
        assert names == sorted(names)  # nosec - unit test support

        # "health_denominator" is serialized from a model method: ordering by
        # the method name is not a database lookup and should be ignored.
        for ordering in ["get_health_denominator_display", "invalid"]:
            data = self.hit(
                self.userclient, base_url + urlencode({"ordering": ordering})
            )
            assert len(data["results"]) == 3  # nosec - unit test support

    def _snapshot(self, device_type, minutes_ago, **kwargs):
        fields = {
            "queued_jobs": 0,
            "running_jobs": 0,
            "available_devices": 0,
            "started_jobs": 0,
            "finished_jobs": 0,
        }
        fields.update(kwargs)
        return DeviceTypeQueueSnapshot.objects.create(
            device_type=device_type,
            timestamp=timezone.now() - timedelta(minutes=minutes_ago),
            **fields,
        )

    def test_devicetype_statistics(self):
        for minutes in (5, 10, 15):
            self._snapshot(
                self.public_device_type1,
                minutes,
                queued_jobs=2,
                running_jobs=1,
                available_devices=3,
                started_jobs=2,
                average_wait_time=timedelta(minutes=6),
                finished_jobs=4,
                average_duration=timedelta(minutes=9),
            )

        data = self.hit(
            self.userclient,
            reverse("api-root", args=[self.version])
            + "devicetypes/%s/statistics/" % self.public_device_type1.name,
        )
        assert data["device_type"] == "public_device_type1"  # nosec
        assert data["snapshots"] == 3  # nosec
        assert data["average_wait_time"] == "00:06:00"  # nosec
        assert data["average_wait_jobs"] == 6  # nosec
        assert data["average_duration"] == "00:09:00"  # nosec
        assert data["average_duration_jobs"] == 12  # nosec
        assert data["utilisation"] == 25.0  # nosec - 1 busy of 4 usable
        # The live figures come from the most recent sample.
        assert data["queued_jobs"] == 2  # nosec
        assert data["running_jobs"] == 1  # nosec

    def test_devicetype_statistics_without_samples(self):
        data = self.hit(
            self.userclient,
            reverse("api-root", args=[self.version])
            + "devicetypes/%s/statistics/" % self.public_device_type1.name,
        )
        assert data["snapshots"] == 0  # nosec
        assert data["average_wait_time"] is None  # nosec
        assert data["average_duration"] is None  # nosec
        assert data["utilisation"] is None  # nosec
        assert data["last_sample"] is None  # nosec

    def test_devicetype_statistics_days_window(self):
        # Inside the default window but outside a one-day one.
        self._snapshot(
            self.public_device_type1,
            60 * 24 * 3,
            started_jobs=1,
            average_wait_time=timedelta(minutes=30),
        )
        url = (
            reverse("api-root", args=[self.version])
            + "devicetypes/%s/statistics/" % self.public_device_type1.name
        )
        assert self.hit(self.userclient, url)["snapshots"] == 1  # nosec
        assert self.hit(self.userclient, url + "?days=1")["snapshots"] == 0  # nosec

    def test_devicetype_statistics_rejects_a_bad_window(self):
        url = (
            reverse("api-root", args=[self.version])
            + "devicetypes/%s/statistics/" % self.public_device_type1.name
        )
        assert self.userclient.get(url + "?days=nope").status_code == 400  # nosec
        assert self.userclient.get(url + "?days=0").status_code == 400  # nosec
        assert (  # nosec
            self.userclient.get(
                url + "?days=%d" % (settings.QUEUE_SNAPSHOT_RETENTION_DAYS + 1)
            ).status_code
            == 400
        )

    def test_devicetype_statistics_restricted(self):
        url = (
            reverse("api-root", args=[self.version])
            + "devicetypes/%s/statistics/" % self.restricted_device_type1.name
        )
        assert self.anonymousclient.get(url).status_code == 404  # nosec
        assert self.userclient.get(url).status_code == 404  # nosec
        assert self.adminclient.get(url).status_code == 200  # nosec

    def test_devicetype_snapshots_list(self):
        for minutes in (5, 10, 15):
            self._snapshot(self.public_device_type1, minutes, queued_jobs=minutes)
        self._snapshot(self.restricted_device_type1, 5, queued_jobs=99)

        data = self.hit(
            self.userclient,
            reverse("api-root", args=[self.version])
            + "devicetypes/%s/snapshots/" % self.public_device_type1.name,
        )
        assert len(data["results"]) == 3  # nosec
        # Newest first, and scoped to this device type only.
        assert [r["queued_jobs"] for r in data["results"]] == [5, 10, 15]  # nosec
        assert {r["device_type"] for r in data["results"]} == {  # nosec
            "public_device_type1"
        }

    def test_devicetype_snapshots_restricted(self):
        self._snapshot(self.restricted_device_type1, 5)
        url = (
            reverse("api-root", args=[self.version])
            + "devicetypes/%s/snapshots/" % self.restricted_device_type1.name
        )
        # 404 rather than 403, matching devicetypes/<name>/ so the nested
        # route does not confirm a device type the parent hides.
        assert self.anonymousclient.get(url).status_code == 404  # nosec
        assert self.userclient.get(url).status_code == 404  # nosec
        assert self.adminclient.get(url).status_code == 200  # nosec

    def test_devicetype_snapshots_unknown_device_type(self):
        url = (
            reverse("api-root", args=[self.version])
            + "devicetypes/does-not-exist/snapshots/"
        )
        assert self.userclient.get(url).status_code == 404  # nosec

    def test_devicetype_view(self):
        response = self.userclient.get(
            reverse("api-root", args=[self.version])
            + "devicetypes/%s/" % self.public_device_type1.name
        )
        assert response.status_code == 200  # nosec - unit test support

    def test_devicetype_view_spec(self):
        response = self.userclient.get(
            reverse("api-root", args=[self.version])
            + "devicetypes/%s/" % self.spec_device_type1.name
        )
        assert response.status_code == 200  # nosec - unit test support

    def test_devicetype_view_unauthorized(self):
        response = self.userclient.get(
            reverse("api-root", args=[self.version])
            + "devicetypes/%s/" % self.restricted_device_type1.name
        )
        assert response.status_code == 404  # nosec - unit test support

    def test_devicetype_view_admin(self):
        response = self.adminclient.get(
            reverse("api-root", args=[self.version])
            + "devicetypes/%s/" % self.restricted_device_type1.name
        )
        assert response.status_code == 200  # nosec - unit test support

    def test_devicetype_create_unauthorized(self):
        response = self.userclient.post(
            reverse("api-root", args=[self.version]) + "devicetypes/", {"name": "bbb"}
        )
        assert response.status_code == 403  # nosec - unit test support

    def test_devicetype_create_no_name(self):
        response = self.adminclient.post(
            reverse("api-root", args=[self.version]) + "devicetypes/", {}
        )
        assert response.status_code == 400  # nosec - unit test support

    def test_devicetype_create(self):
        response = self.adminclient.post(
            reverse("api-root", args=[self.version]) + "devicetypes/", {"name": "bbb"}
        )
        assert response.status_code == 201  # nosec - unit test support

    def test_devicetype_get_template(self, mocker, tmp_path):
        (tmp_path / "qemu.jinja2").write_text("hello", encoding="utf-8")
        mocker.patch(
            "lava_server.files.File.KINDS",
            {"device-type": ([str(tmp_path)], "{name}.jinja2")},
        )

        # 1. normal case
        qemu_device_type1 = DeviceType.objects.create(name="qemu")
        data = self.hit(
            self.userclient,
            reverse("api-root", args=[self.version])
            + "devicetypes/%s/template/" % qemu_device_type1.name,
        )
        data = yaml_safe_load(data)
        assert data == "hello"  # nosec

        # 2. Can't read the file
        bbb_device_type1 = DeviceType.objects.create(name="bbb")
        response = self.userclient.get(
            reverse("api-root", args=[self.version])
            + "devicetypes/%s/template/" % bbb_device_type1.name
        )
        assert response.status_code == 400  # nosec

    def test_devicetype_set_template(self, mocker, tmp_path):
        mocker.patch(
            "lava_server.files.File.KINDS",
            {"device-type": ([str(tmp_path)], "{name}.jinja2")},
        )

        # 1. normal case
        qemu_device_type1 = DeviceType.objects.create(name="qemu")
        response = self.adminclient.post(
            reverse("api-root", args=[self.version])
            + "devicetypes/%s/template/" % qemu_device_type1.name,
            {"template": "hello world"},
        )
        assert response.status_code == 204  # nosec - unit test support
        assert (tmp_path / "qemu.jinja2").read_text(encoding="utf-8") == "hello world"  # nosec

    def test_devicetype_get_health_check(self, mocker, tmp_path):
        (tmp_path / "qemu.yaml").write_text("hello", encoding="utf-8")
        mocker.patch(
            "lava_server.files.File.KINDS",
            {"health-check": ([str(tmp_path)], "{name}.yaml")},
        )

        # 1. normal case
        qemu_device_type1 = DeviceType.objects.create(name="qemu")
        data = self.hit(
            self.userclient,
            reverse("api-root", args=[self.version])
            + "devicetypes/%s/health_check/" % qemu_device_type1.name,
        )
        data = yaml_safe_load(data)
        assert data == "hello"  # nosec

        # 2. Can't read the health-check
        docker_device_type1 = DeviceType.objects.create(name="docker")
        response = self.userclient.get(
            reverse("api-root", args=[self.version])
            + "devicetypes/%s/health_check/" % docker_device_type1.name
        )
        assert response.status_code == 400  # nosec

    def test_devicetype_set_health_check(self, mocker, tmp_path):
        mocker.patch(
            "lava_server.files.File.KINDS",
            {"health-check": ([str(tmp_path)], "{name}.yaml")},
        )

        # 1. normal case
        qemu_device_type1 = DeviceType.objects.create(name="qemu")
        response = self.adminclient.post(
            reverse("api-root", args=[self.version])
            + "devicetypes/%s/health_check/" % qemu_device_type1.name,
            {"config": "hello world"},
        )
        assert response.status_code == 204  # nosec - unit test support
        assert (tmp_path / "qemu.yaml").read_text(encoding="utf-8") == "hello world"  # nosec

    def test_devicetype_filters(self):
        data = self.hit(
            self.adminclient,
            reverse("api-root", args=[self.version]) + "devicetypes/?display=True",
        )
        assert len(data["results"]) == 3  # nosec - unit test support

        data = self.hit(
            self.adminclient,
            reverse("api-root", args=[self.version])
            + "devicetypes/?display__in=True,False",
        )
        assert len(data["results"]) == 4  # nosec - unit test support

        data = self.hit(
            self.adminclient,
            reverse("api-root", args=[self.version])
            + "devicetypes/?name__contains=public",
        )
        assert len(data["results"]) == 1  # nosec - unit test support

        data = self.hit(
            self.adminclient,
            reverse("api-root", args=[self.version])
            + "devicetypes/?name__in=public_device_type1,restricted_device_type1",
        )
        assert len(data["results"]) == 2  # nosec - unit test support

    def test_workers_list(self):
        data = self.hit(
            self.userclient,
            reverse("api-root", args=[self.version]) + "workers/?ordering=hostname",
        )
        assert len(data["results"]) == 3  # nosec - unit test support
        assert data["results"][0]["hostname"] == "worker!~`@[].'"  # nosec - unit test support
        assert data["results"][0]["health"] == "Active"  # nosec - unit test support
        assert data["results"][0]["state"] == "Online"  # nosec - unit test support
        assert data["results"][1]["hostname"] == "worker1"  # nosec - unit test support
        assert data["results"][1]["health"] == "Active"  # nosec - unit test support
        assert data["results"][1]["state"] == "Online"  # nosec - unit test support

        assert data["results"][2]["hostname"] == "worker2"  # nosec - unit test support
        assert (  # nosec - unit test support
            data["results"][2]["health"] == "Maintenance"
        )
        assert data["results"][2]["state"] == "Offline"  # nosec - unit test support

    def test_workers_retrieve(self):
        data = self.hit(
            self.userclient,
            reverse("api-root", args=[self.version])
            + "workers/%s/" % self.worker1.hostname,
        )
        assert data["hostname"] == "worker1"  # nosec - unit test support
        assert data["state"] == "Online"  # nosec - unit test support
        assert data["health"] == "Active"  # nosec - unit test support

    def test_workers_retrieve_spec(self):
        data = self.hit(
            self.userclient,
            reverse("api-root", args=[self.version])
            + "workers/%s/" % self.spec_worker1.hostname,
        )
        assert data["hostname"] == "worker!~`@[].'"  # nosec - unit test support
        assert data["state"] == "Online"  # nosec - unit test support
        assert data["health"] == "Active"  # nosec - unit test support

    def test_workers_retrieve_with_dot(self):
        Worker.objects.create(
            hostname="example.com",
            state=Worker.STATE_OFFLINE,
            health=Worker.HEALTH_ACTIVE,
        )
        data = self.hit(
            self.userclient,
            reverse("api-root", args=[self.version]) + "workers/example.com/",
        )
        assert data["hostname"] == "example.com"  # nosec - unit test support
        assert data["state"] == "Offline"  # nosec - unit test support
        assert data["health"] == "Active"  # nosec - unit test support

    def test_workers_create_unauthorized(self):
        response = self.userclient.post(
            reverse("api-root", args=[self.version]) + "workers/",
            {"hostname": "worker3", "description": "description3"},
        )
        assert response.status_code == 403  # nosec - unit test support

    def test_workers_create(self):
        response = self.adminclient.post(
            reverse("api-root", args=[self.version]) + "workers/",
            {"hostname": "worker3", "description": "description3"},
        )
        assert response.status_code == 201  # nosec - unit test support

    def test_workers_delete_unauthorized(self):
        response = self.userclient.delete(
            reverse("api-root", args=[self.version])
            + "workers/%s/" % self.worker2.hostname
        )
        assert response.status_code == 403  # nosec - unit test support

    def test_workers_delete(self):
        response = self.adminclient.delete(
            reverse("api-root", args=[self.version])
            + "workers/%s/" % self.worker2.hostname
        )
        assert response.status_code == 204  # nosec - unit test support

    def test_workers_get_env(self, mocker, tmp_path):
        (tmp_path / "env.yaml").write_text("hello", encoding="utf-8")
        mocker.patch(
            "lava_server.files.File.KINDS",
            {"env": [str(tmp_path / "{name}/env.yaml"), str(tmp_path / "env.yaml")]},
        )

        data = self.hit(
            self.userclient,
            reverse("api-root", args=[self.version])
            + "workers/%s/env/" % self.worker1.hostname,
        )
        data = yaml_safe_load(data)
        assert data == "hello"  # nosec

        # worker does not exists
        response = self.userclient.get(
            reverse("api-root", args=[self.version]) + "workers/invalid_hostname/env/"
        )
        assert response.status_code == 404  # nosec

        # no configuration file
        (tmp_path / "env.yaml").unlink()
        response = self.userclient.get(
            reverse("api-root", args=[self.version])
            + "workers/%s/env/" % self.worker1.hostname
        )
        assert response.status_code == 400  # nosec

    def test_workers_get_config(self, mocker, tmp_path):
        (tmp_path / self.worker1.hostname).mkdir()
        (tmp_path / self.worker1.hostname / "dispatcher.yaml").write_text(
            "hello world", encoding="utf-8"
        )
        mocker.patch(
            "lava_server.files.File.KINDS",
            {
                "dispatcher": [
                    str(tmp_path / "{name}/dispatcher.yaml"),
                    str(tmp_path / "{name}.yaml"),
                ]
            },
        )
        data = self.hit(
            self.userclient,
            reverse("api-root", args=[self.version])
            + "workers/%s/config/" % self.worker1.hostname,
        )
        data = yaml_safe_load(data)
        assert data == "hello world"  # nosec

        # worker does not exists
        response = self.userclient.get(
            reverse("api-root", args=[self.version])
            + "workers/invalid_hostname/config/"
        )
        assert response.status_code == 404  # nosec

        # no configuration file
        (tmp_path / self.worker1.hostname / "dispatcher.yaml").unlink()
        (tmp_path / self.worker1.hostname).rmdir()
        response = self.userclient.get(
            reverse("api-root", args=[self.version])
            + "workers/%s/config/" % self.worker1.hostname
        )
        assert response.status_code == 400  # nosec

    def test_workers_set_env(self, mocker, tmp_path):
        mocker.patch(
            "lava_server.files.File.KINDS",
            {
                "env": [
                    str(tmp_path / "dispatcher.d/{name}/env.yaml"),
                    str(tmp_path / "env.yaml"),
                ]
            },
        )
        response = self.adminclient.post(
            reverse("api-root", args=[self.version])
            + "workers/%s/env/" % self.worker1.hostname,
            {"env": "hello"},
        )
        assert response.status_code == 200  # nosec
        assert File("env", self.worker1.hostname).read() == "hello"

        # worker does not exists
        response = self.adminclient.post(
            reverse("api-root", args=[self.version]) + "workers/invalid_hostname/env/",
            {"env": "hello"},
        )
        assert response.status_code == 404  # nosec

        # insufficient permissions
        response = self.userclient.post(
            reverse("api-root", args=[self.version])
            + "workers/%s/env/" % self.worker1.hostname,
            {"env": "hello"},
        )
        assert response.status_code == 403  # nosec

        # No env parameter
        response = self.adminclient.post(
            reverse("api-root", args=[self.version])
            + "workers/%s/env/" % self.worker1.hostname
        )
        assert response.status_code == 400  # nosec

    def test_workers_set_config(self, mocker, tmp_path):
        mocker.patch(
            "lava_server.files.File.KINDS",
            {
                "dispatcher": [
                    str(tmp_path / "{name}/dispatcher.yaml"),
                    str(tmp_path / "{name}.yaml"),
                ]
            },
        )
        response = self.adminclient.post(
            reverse("api-root", args=[self.version])
            + "workers/%s/config/" % self.worker1.hostname,
            {"config": "hello"},
        )
        assert response.status_code == 200  # nosec
        assert File("dispatcher", self.worker1.hostname).read() == "hello"

        # worker does not exists
        response = self.adminclient.post(
            reverse("api-root", args=[self.version])
            + "workers/invalid_hostname/config/",
            {"config": "hello"},
        )
        assert response.status_code == 404  # nosec

        # insufficient permissions
        response = self.userclient.post(
            reverse("api-root", args=[self.version])
            + "workers/%s/config/" % self.worker1.hostname,
            {"config": "hello"},
        )
        assert response.status_code == 403  # nosec

        # No config parameter
        response = self.adminclient.post(
            reverse("api-root", args=[self.version])
            + "workers/%s/config/" % self.worker1.hostname
        )
        assert response.status_code == 400  # nosec

    def test_workers_filters(self):
        data = self.hit(
            self.adminclient,
            reverse("api-root", args=[self.version]) + "workers/?health=Active",
        )
        assert len(data["results"]) == 2  # nosec - unit test support

        data = self.hit(
            self.adminclient,
            reverse("api-root", args=[self.version]) + "workers/?state=Online",
        )
        assert len(data["results"]) == 2  # nosec - unit test support

        data = self.hit(
            self.adminclient,
            reverse("api-root", args=[self.version]) + "workers/?hostname=worker1",
        )
        assert len(data["results"]) == 1  # nosec - unit test support

        data = self.hit(
            self.adminclient,
            reverse("api-root", args=[self.version])
            + "workers/?hostname=worker!~`@[].'",
        )
        assert len(data["results"]) == 1  # nosec - unit test support

    def test_workers_update_unauthorized(self):
        response = self.userclient.put(
            reverse("api-root", args=[self.version]) + "workers/worker2/",
            {"health": "Active"},
        )
        assert response.status_code == 403  # nosec - unit test support

    def test_workers_update(self):
        # Set health
        response = self.adminclient.put(
            reverse("api-root", args=[self.version]) + "workers/worker2/",
            {"health": "Active"},
        )
        assert response.status_code == 200  # nosec - unit test support
        content = json.loads(response.content.decode("utf-8"))
        assert content["health"] == "Active"  # nosec - unit test support
        assert Worker.objects.get(hostname="worker2").get_health_display() == "Active"
        assert LavaLogEntryWorker.objects.filter(worker_id="worker2").count() == 1
        assert LavaLogEntryWorker.objects.get(worker_id="worker2").user == self.admin
        assert (
            LavaLogEntryWorker.objects.get(worker_id="worker2").change_message
            == "Maintenance → Active"
        )

    def test_aliases_list(self):
        data = self.hit(
            self.userclient,
            reverse("api-root", args=[self.version]) + "aliases/?ordering=name",
        )
        # We have 4 aliases, but only 2 are visible
        assert len(data["results"]) == 2  # nosec - unit test support
        assert data["results"][0]["name"] == "test1"  # nosec - unit test support
        assert data["results"][1]["name"] == "test2"  # nosec - unit test support

    def test_aliases_retrieve(self):
        data = self.hit(
            self.userclient, reverse("api-root", args=[self.version]) + "aliases/test1/"
        )
        assert data["name"] == "test1"  # nosec - unit test support
        assert data["device_type"] == "public_device_type1"  # nosec - unit test support

    def test_aliases_create_unauthorized(self):
        response = self.userclient.post(
            reverse("api-root", args=[self.version]) + "aliases/",
            {"name": "test5", "device_type": "qemu"},
        )
        assert response.status_code == 403  # nosec - unit test support

    def test_aliases_create(self):
        response = self.adminclient.post(
            reverse("api-root", args=[self.version]) + "aliases/",
            {"name": "test5", "device_type": "public_device_type1"},
        )
        assert response.status_code == 201  # nosec - unit test support

    def test_aliases_delete_unauthorized(self):
        response = self.userclient.delete(
            reverse("api-root", args=[self.version]) + "aliases/test2/"
        )
        assert response.status_code == 403  # nosec - unit test support

    def test_aliases_delete(self):
        response = self.adminclient.delete(
            reverse("api-root", args=[self.version]) + "aliases/test2/"
        )
        assert response.status_code == 204  # nosec - unit test support

    def test_aliases_filters(self):
        data = self.hit(
            self.adminclient,
            reverse("api-root", args=[self.version]) + "aliases/?name=test2",
        )
        assert len(data["results"]) == 1  # nosec - unit test support

        data = self.hit(
            self.adminclient,
            reverse("api-root", args=[self.version]) + "aliases/?name__in=test1,test2",
        )
        assert len(data["results"]) == 2  # nosec - unit test support

        data = self.hit(
            self.adminclient,
            reverse("api-root", args=[self.version]) + "aliases/?name__contains=2",
        )
        assert len(data["results"]) == 1  # nosec - unit test support

    def test_submit_no_authentication(self):
        response = self.userclient_no_token.post(
            reverse("api-root", args=[self.version]) + "jobs/",
            {"definition": EXAMPLE_JOB},
        )
        assert response.status_code == 403  # nosec - unit test support

    def test_submit_unauthorized(self):
        response = self.userclient.post(
            reverse("api-root", args=[self.version]) + "jobs/",
            {"definition": EXAMPLE_WORKING_JOB_RESTRICTED_DEVICE_TYPE},
        )
        assert response.status_code == 400  # nosec - unit test support
        msg = json.loads(response.content)
        assert (
            msg["message"]
            == "Devices unavailable: Device type 'restricted_device_type1' is unavailable to user 'user1'"
        )

    def test_submit_authenticated(self):
        response = self.userclient.post(
            reverse("api-root", args=[self.version]) + "jobs/",
            {"definition": EXAMPLE_WORKING_JOB},
            format="json",
        )
        assert response.status_code == 201  # nosec - unit test support
        assert TestJob.objects.count() == 3  # nosec - unit test support

    def test_submit_bad_request_no_device_type(self):
        response = self.adminclient.post(
            reverse("api-root", args=[self.version]) + "jobs/",
            {"definition": EXAMPLE_JOB},
            format="json",
        )
        assert response.status_code == 400  # nosec - unit test support
        content = json.loads(response.content.decode("utf-8"))
        assert content["message"] == "job submission failed: 'device_type'."  # nosec - unit test support

    def test_submit_admin(self):
        response = self.adminclient.post(
            reverse("api-root", args=[self.version]) + "jobs/",
            {"definition": EXAMPLE_WORKING_JOB},
            format="json",
        )
        assert response.status_code == 201  # nosec - unit test support
        assert TestJob.objects.count() == 3  # nosec - unit test support

    def test_resubmit_unauthorized(self):
        response = self.userclient.post(
            reverse("api-root", args=[self.version])
            + "jobs/%s/resubmit/" % self.private_testjob1.id
        )
        assert response.status_code == 404  # nosec - unit test support

    def test_resubmit(self):
        response = self.adminclient.post(
            reverse("api-root", args=[self.version])
            + "jobs/%s/resubmit/" % self.public_testjob1.id
        )
        assert response.status_code == 201  # nosec - unit test support
        assert TestJob.objects.count() == 3  # nosec - unit test support

    def test_cancel(self, mocker):
        mocker.patch("lava_scheduler_app.models.TestJob.cancel")
        response = self.adminclient.post(
            reverse("api-root", args=[self.version])
            + "jobs/%s/cancel/" % self.public_testjob1.id
        )
        assert response.status_code == 200  # nosec - unit test support
        msg = json.loads(response.content)
        assert msg["message"] == "Job cancel signal sent."  # nosec - unit test support

    def test_cancel_404(self):
        response = self.adminclient.post(
            reverse("api-root", args=[self.version]) + "jobs/52022/cancel/"
        )
        assert response.status_code == 404
        msg = json.loads(response.content)
        assert msg["detail"] == "Not found."

    def test_batch_cancel(self, mocker):
        mocker.patch("lava_scheduler_app.models.TestJob.cancel")
        response = self.adminclient.post(
            reverse("api-root", args=[self.version]) + "jobs/batch_cancel/",
            {"job_ids": [self.public_testjob1.pk, self.private_testjob1.pk, -2]},
            format="json",
        )
        assert response.status_code == 200  # nosec - unit test support
        msg = json.loads(response.content)
        assert msg["message"] == "Job cancel signal sent for job ids."  # nosec - unit test support
        assert msg["job_ids"] == [self.public_testjob1.pk, self.private_testjob1.pk]
        assert msg["invalid_job_ids"] == [-2]

    def test_batch_cancel_multinode(self, mocker):
        mocker.patch("lava_scheduler_app.models.TestJob.cancel")
        jobs = [
            TestJob.objects.create(
                definition=EXAMPLE_WORKING_JOB,
                submitter=self.admin,
                requested_device_type=self.public_device_type1,
                target_group="target_group",
            )
            for _ in range(2)
        ]
        # multinode sub jobs are all named after the first job of the group
        for sub_id, job in enumerate(jobs):
            job.sub_id = f"{jobs[0].id}.{sub_id}"
            job.save()

        response = self.adminclient.post(
            reverse("api-root", args=[self.version]) + "jobs/batch_cancel/",
            {"job_ids": [job.sub_id for job in jobs]},
            format="json",
        )
        assert response.status_code == 200  # nosec - unit test support
        msg = json.loads(response.content)
        assert msg["job_ids"] == [job.sub_id for job in jobs]  # nosec - unit test support
        assert msg["invalid_job_ids"] == []  # nosec - unit test support

    def test_batch_cancel_invalid_job_ids(self, mocker):
        mocker.patch("lava_scheduler_app.models.TestJob.cancel")
        url = reverse("api-root", args=[self.version]) + "jobs/batch_cancel/"
        for data in [
            {},
            {"job_ids": "1,2"},
            {"job_ids": ["NaN"]},
            {"job_ids": ["1234."]},
            {"job_ids": ["1234.1.2"]},
            {"job_ids": [1234.1]},
        ]:
            response = self.adminclient.post(url, data, format="json")
            assert response.status_code == 400  # nosec - unit test support

    def test_tags_list(self):
        data = self.hit(
            self.userclient,
            reverse("api-root", args=[self.version]) + "tags/?ordering=name",
        )
        assert len(data["results"]) == 2  # nosec - unit test support
        assert data["results"][0]["name"] == "tag1"  # nosec - unit test support
        assert data["results"][1]["name"] == "tag2"  # nosec - unit test support

    def test_tags_retrieve(self):
        data = self.hit(
            self.userclient,
            reverse("api-root", args=[self.version]) + "tags/%s/" % self.tag1.id,
        )
        assert data["name"] == "tag1"  # nosec - unit test support
        assert data["description"] == "description1"  # nosec - unit test support

    def test_tags_create_unauthorized(self):
        response = self.userclient.post(
            reverse("api-root", args=[self.version]) + "tags/",
            {"name": "tag3", "description": "description3"},
        )
        assert response.status_code == 403  # nosec - unit test support

    def test_tags_create(self):
        response = self.adminclient.post(
            reverse("api-root", args=[self.version]) + "tags/",
            {"name": "tag3", "description": "description3"},
        )
        assert response.status_code == 201  # nosec - unit test support

    def test_tags_delete_unauthorized(self):
        response = self.userclient.delete(
            reverse("api-root", args=[self.version]) + "tags/%s/" % self.tag2.id
        )
        assert response.status_code == 403  # nosec - unit test support

    def test_tags_delete(self):
        response = self.adminclient.delete(
            reverse("api-root", args=[self.version]) + "tags/%s/" % self.tag2.id
        )
        assert response.status_code == 204  # nosec - unit test support

    def test_devicetype_permissions_list_unauthorized(self):
        response = self.userclient.get(
            reverse("api-root", args=[self.version]) + "permissions/devicetypes/"
        )
        assert response.status_code == 403  # nosec - unit test support

    def test_devicetype_permissions_list(self):
        data = self.hit(
            self.adminclient,
            reverse("api-root", args=[self.version])
            + "permissions/devicetypes/?ordering=id",
        )
        assert len(data["results"]) == 2  # nosec - unit test support
        assert data["results"][0]["devicetype"] == "restricted_device_type1"  # nosec - unit test support

    def test_devicetype_permissions_retrieve_unauthorized(self):
        response = self.userclient.get(
            reverse("api-root", args=[self.version]) + "permissions/devicetypes/1/"
        )
        assert response.status_code == 403  # nosec - unit test support

    def test_devicetype_permissions_retrieve(self):
        data = self.hit(
            self.adminclient,
            reverse("api-root", args=[self.version])
            + "permissions/devicetypes/%s/"
            % GroupDeviceTypePermission.objects.first().id,
        )
        assert data["id"] == GroupDeviceTypePermission.objects.first().id  # nosec - unit test support
        assert data["devicetype"] == "restricted_device_type1"  # nosec - unit test support

    def test_devicetype_permissions_create(self):
        response = self.adminclient.post(
            reverse("api-root", args=[self.version]) + "permissions/devicetypes/",
            {
                "group": "group1",
                "devicetype": "public_device_type1",
                "permission": "view_devicetype",
            },
        )
        assert response.status_code == 201  # nosec - unit test support

    def test_devicetype_permissions_delete_unauthorized(self):
        response = self.userclient.delete(
            reverse("api-root", args=[self.version])
            + "permissions/devicetypes/%s/"
            % GroupDeviceTypePermission.objects.first().id
        )
        assert response.status_code == 403  # nosec - unit test support

    def test_devicetype_permissions_delete(self):
        response = self.adminclient.delete(
            reverse("api-root", args=[self.version])
            + "permissions/devicetypes/%s/"
            % GroupDeviceTypePermission.objects.first().id
        )
        assert response.status_code == 204  # nosec - unit test support

    def test_device_permissions_list_unauthorized(self):
        response = self.userclient.get(
            reverse("api-root", args=[self.version]) + "permissions/devices/"
        )
        assert response.status_code == 403  # nosec - unit test support

    def test_device_permissions_list(self):
        data = self.hit(
            self.adminclient,
            reverse("api-root", args=[self.version])
            + "permissions/devices/?ordering=id",
        )
        assert len(data["results"]) == 2  # nosec - unit test support
        assert data["results"][0]["device"] == "restricted_device1"  # nosec - unit test support

    def test_device_permissions_retrieve_unauthorized(self):
        response = self.userclient.get(
            reverse("api-root", args=[self.version]) + "permissions/devices/1/"
        )
        assert response.status_code == 403  # nosec - unit test support

    def test_device_permissions_retrieve(self):
        data = self.hit(
            self.adminclient,
            reverse("api-root", args=[self.version])
            + "permissions/devices/%s/" % GroupDevicePermission.objects.first().id,
        )
        assert data["id"] == GroupDevicePermission.objects.first().id  # nosec - unit test support
        assert data["device"] == "restricted_device1"  # nosec - unit test support

    def test_device_permissions_create(self):
        response = self.adminclient.post(
            reverse("api-root", args=[self.version]) + "permissions/devices/",
            {"group": "group1", "device": "public01", "permission": "view_device"},
        )
        assert response.status_code == 201  # nosec - unit test support

    def test_device_permissions_delete_unauthorized(self):
        response = self.userclient.delete(
            reverse("api-root", args=[self.version])
            + "permissions/devices/%s/" % GroupDevicePermission.objects.first().id
        )
        assert response.status_code == 403  # nosec - unit test support

    def test_device_permissions_delete(self):
        response = self.adminclient.delete(
            reverse("api-root", args=[self.version])
            + "permissions/devices/%s/" % GroupDevicePermission.objects.first().id
        )
        assert response.status_code == 204  # nosec - unit test support

    def test_tags_filters(self):
        data = self.hit(
            self.adminclient,
            reverse("api-root", args=[self.version]) + "tags/?name=tag1",
        )
        assert len(data["results"]) == 1  # nosec - unit test support

        data = self.hit(
            self.adminclient,
            reverse("api-root", args=[self.version]) + "tags/?name__in=tag1,tag2",
        )
        assert len(data["results"]) == 2  # nosec - unit test support

        data = self.hit(
            self.adminclient,
            reverse("api-root", args=[self.version]) + "tags/?name__contains=2",
        )
        assert len(data["results"]) == 1  # nosec - unit test support

    def test_system_version(self):
        version = self.hit(
            self.userclient,
            reverse("api-root", args=[self.version]) + "system/version/",
        )
        assert version["version"] == __version__
        response = self.userclient_no_token.get(
            reverse("api-root", args=[self.version]) + "system/version/"
        )
        assert response.status_code == 200  # nosec
        assert response.json()["version"] == __version__  # nosec

    def test_system_whoami(self):
        response = self.hit(
            self.userclient, reverse("api-root", args=[self.version]) + "system/whoami/"
        )
        assert response["user"] == self.user.username
        response = self.userclient_no_token.get(
            reverse("api-root", args=[self.version]) + "system/whoami/"
        )
        assert response.status_code == 200  # nosec
        assert response.json()["user"] == ""  # nosec

    def test_system_master_config(self):
        response = self.hit(
            self.userclient,
            reverse("api-root", args=[self.version]) + "system/master_config/",
        )
        assert response["EVENT_SOCKET"] == settings.EVENT_SOCKET
        assert response["EVENT_TOPIC"] == settings.EVENT_TOPIC
        assert response["EVENT_NOTIFICATION"] == settings.EVENT_NOTIFICATION
        assert response["LOG_SIZE_LIMIT"] == settings.LOG_SIZE_LIMIT

        response = self.userclient_no_token.get(
            reverse("api-root", args=[self.version]) + "system/master_config/"
        )
        assert response.status_code == 200  # nosec

    def test_delete_not_authorized(self):
        response = self.userclient.delete(
            reverse("api-root", args=[self.version])
            + "jobs/%s/" % self.public_testjob1.id
        )
        assert response.status_code == 403  # nosec

    def test_delete_not_authenticated(self):
        response = self.userclient_no_token.delete(
            reverse("api-root", args=[self.version])
            + "jobs/%s/" % self.public_testjob1.id
        )
        assert response.status_code == 403  # nosec

    def test_view_root(self, client):
        ret = client.get(reverse("api-root", args=(self.version,)) + "?format=api")
        assert ret.status_code == 200

    def test_view_devices(self, client, db):
        ret = client.get(
            reverse("api-root", args=(self.version,)) + "devices/?format=api"
        )
        assert ret.status_code == 200

    def test_view_devicetypes(self, client, db):
        ret = client.get(
            reverse("api-root", args=(self.version,)) + "devicetypes/?format=api"
        )
        assert ret.status_code == 200

    def test_view_jobs(self, client, db):
        ret = client.get(reverse("api-root", args=(self.version,)) + "jobs/?format=api")
        assert ret.status_code == 200

    def test_view_workers(self, client, db):
        ret = client.get(
            reverse("api-root", args=(self.version,)) + "workers/?format=api"
        )
        assert ret.status_code == 200

    def _make_public_job(self, age_days):
        """Make public_testjob1 anonymously visible and age it."""
        self.public_testjob1.is_public = True
        self.public_testjob1.submit_time = timezone.now() - timedelta(days=age_days)
        self.public_testjob1.save()
        return self.public_testjob1

    def _anonymous_job_ids(self):
        data = self.hit(
            self.anonymousclient,
            reverse("api-root", args=(self.version,)) + "jobs/",
        )
        return [j["id"] for j in data["results"]]

    def test_public_job_window_unset_anonymous_sees_old_job(self, db):
        job = self._make_public_job(365)
        assert job.id in self._anonymous_job_ids()

    def test_public_job_window_anonymous_recent_job_visible(self, db, settings):
        settings.PUBLIC_JOB_WINDOW_DAYS = 3
        job = self._make_public_job(1)
        assert job.id in self._anonymous_job_ids()

    def test_public_job_window_anonymous_list_filtered(self, db, settings):
        settings.PUBLIC_JOB_WINDOW_DAYS = 3
        job = self._make_public_job(10)
        assert job.id not in self._anonymous_job_ids()

    def test_public_job_window_anonymous_detail_denied(self, db, settings):
        settings.PUBLIC_JOB_WINDOW_DAYS = 3
        job = self._make_public_job(10)
        ret = self.anonymousclient.get(
            reverse("api-root", args=(self.version,)) + "jobs/%s/" % job.id
        )
        assert ret.status_code == status.HTTP_404_NOT_FOUND

    def test_public_job_window_token_auth_unaffected(self, db, settings):
        settings.PUBLIC_JOB_WINDOW_DAYS = 3
        job = self._make_public_job(10)
        data = self.hit(
            self.userclient,
            reverse("api-root", args=(self.version,)) + "jobs/%s/" % job.id,
        )
        assert data["id"] == job.id

    def test_remote_artifact_tokens_list_unauthorized(self, db):
        ret = self.anonymousclient.get(
            reverse("api-root", args=(self.version,)) + "remote-artifact-tokens/"
        )
        assert ret.status_code == status.HTTP_403_FORBIDDEN

    def test_remote_artifact_tokens_list(self, db):
        data = self.hit(
            self.userclient,
            reverse("api-root", args=(self.version,)) + "remote-artifact-tokens/",
        )
        assert isinstance(data, dict)
        assert data["results"] == [
            {"name": "token1", "token": "value1"},
            {"name": "token2", "token": "value2"},
        ]

    def test_remote_artifact_tokens_retrieve_unauthorized(self, db):
        ret = self.anonymousclient.get(
            reverse("api-root", args=(self.version,)) + "remote-artifact-tokens/token1/"
        )
        assert ret.status_code == status.HTTP_403_FORBIDDEN

    def test_remote_artifact_tokens_retrieve(self, db):
        data = self.hit(
            self.userclient,
            reverse("api-root", args=(self.version,))
            + "remote-artifact-tokens/token1/",
        )
        assert data == {"name": "token1", "token": "value1"}

    def test_remote_artifact_tokens_create_unauthorized(self, db):
        ret = self.anonymousclient.post(
            reverse("api-root", args=[self.version]) + "remote-artifact-tokens/",
            {"name": "token3", "token": "value3"},
        )
        assert ret.status_code == status.HTTP_403_FORBIDDEN

    def test_remote_artifact_tokens_create(self, db):
        ret = self.userclient.post(
            reverse("api-root", args=[self.version]) + "remote-artifact-tokens/",
            {"name": "token3", "token": "value3"},
        )
        assert ret.status_code == status.HTTP_201_CREATED

    def test_remote_artifact_tokens_update_unauthorized(self, db):
        ret = self.anonymousclient.put(
            reverse("api-root", args=[self.version]) + "remote-artifact-tokens/token1/",
            {"name": "token1", "token": "value11"},
        )
        assert ret.status_code == status.HTTP_403_FORBIDDEN

    def test_remote_artifact_tokens_update_value(self, db):
        ret = self.userclient.put(
            reverse("api-root", args=[self.version]) + "remote-artifact-tokens/token1/",
            {"name": "token1", "token": "value11"},
        )
        assert ret.status_code == status.HTTP_200_OK

    def test_remote_artifact_tokens_update_name(self, db):
        ret = self.userclient.put(
            reverse("api-root", args=[self.version]) + "remote-artifact-tokens/token1/",
            {"name": "token11", "token": "value1"},
        )
        assert ret.status_code == status.HTTP_200_OK

    def test_remote_artifact_tokens_delete_unauthorized(self, db):
        ret = self.anonymousclient.delete(
            reverse("api-root", args=[self.version]) + "remote-artifact-tokens/token1/"
        )
        assert ret.status_code == status.HTTP_403_FORBIDDEN

    def test_remote_artifact_tokens_delete(self, db):
        ret = self.userclient.delete(
            reverse("api-root", args=[self.version]) + "remote-artifact-tokens/token1/"
        )
        assert ret.status_code == status.HTTP_204_NO_CONTENT


class TestGroupsApi:
    @pytest.fixture(autouse=True)
    def setUp(self, db):
        self.version = "v0.2"
        self.base_url = reverse("api-root", args=[self.version]) + "groups/"

        self.admin = User.objects.create(username="admin", is_superuser=True)
        admin_token = AuthToken.objects.create(user=self.admin, secret="adminkey")
        self.adminclient = APIClient()
        self.adminclient.credentials(HTTP_AUTHORIZATION="Token " + admin_token.secret)

        self.user = User.objects.create(username="user1")
        user_token = AuthToken.objects.create(user=self.user, secret="user1key")
        self.userclient = APIClient()
        self.userclient.credentials(HTTP_AUTHORIZATION="Token " + user_token.secret)

        self.staff = User.objects.create(
            username="staff", is_staff=True, is_superuser=False
        )
        staff_token = AuthToken.objects.create(user=self.staff, secret="staffkey")
        self.staffclient = APIClient()
        self.staffclient.credentials(HTTP_AUTHORIZATION="Token " + staff_token.secret)

        self.anonymousclient = APIClient()
        self.group = Group.objects.create(name="group1")

    @pytest.mark.parametrize("client", ["anonymousclient", "userclient", "staffclient"])
    @pytest.mark.parametrize(
        "method,suffix,data",
        [
            ("get", "", None),
            ("get", "{pk}/", None),
            ("post", "", {"name": "new-group"}),
            ("put", "{pk}/", {"name": "renamed"}),
            ("delete", "{pk}/", None),
        ],
    )
    def test_non_superuser_unauthorized(self, client, method, suffix, data):
        url = self.base_url + suffix.format(pk=self.group.pk)
        client = getattr(self, client)
        request_method = getattr(client, method)
        response = request_method(url, data)
        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_list(self):
        response = self.adminclient.get(self.base_url)
        assert response.status_code == status.HTTP_200_OK
        names = [g["name"] for g in response.json()["results"]]
        assert "group1" in names

    def test_retrieve(self):
        response = self.adminclient.get(f"{self.base_url}{self.group.pk}/")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["name"] == "group1"

    def test_create(self):
        response = self.adminclient.post(self.base_url, {"name": "group2"})
        assert response.status_code == status.HTTP_201_CREATED
        assert Group.objects.filter(name="group2").exists()

    def test_create_duplicated(self):
        response = self.adminclient.post(self.base_url, {"name": "group1"})
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_update(self):
        response = self.adminclient.put(
            f"{self.base_url}{self.group.pk}/", {"name": "renamed"}
        )
        assert response.status_code == status.HTTP_200_OK
        self.group.refresh_from_db()
        assert self.group.name == "renamed"

    def test_delete(self):
        response = self.adminclient.delete(f"{self.base_url}{self.group.pk}/")
        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not Group.objects.filter(pk=self.group.pk).exists()

    def test_filter_by_name(self):
        response = self.adminclient.get(f"{self.base_url}?name=group1")
        assert response.status_code == status.HTTP_200_OK
        results = response.json()["results"]
        assert len(results) == 1
        assert results[0]["name"] == "group1"


class TestUsersApi:
    @pytest.fixture(autouse=True)
    def setUp(self, db):
        self.version = "v0.2"
        self.base_url = reverse("api-root", args=[self.version]) + "users/"

        self.admin = User.objects.create(username="admin", is_superuser=True)
        admin_token = AuthToken.objects.create(user=self.admin, secret="adminkey")
        self.adminclient = APIClient()
        self.adminclient.credentials(HTTP_AUTHORIZATION="Token " + admin_token.secret)

        self.user = User.objects.create(username="user1")
        user_token = AuthToken.objects.create(user=self.user, secret="user1key")
        self.userclient = APIClient()
        self.userclient.credentials(HTTP_AUTHORIZATION="Token " + user_token.secret)

        self.staff = User.objects.create(
            username="staff", is_staff=True, is_superuser=False
        )
        staff_token = AuthToken.objects.create(user=self.staff, secret="staffkey")
        self.staffclient = APIClient()
        self.staffclient.credentials(HTTP_AUTHORIZATION="Token " + staff_token.secret)

        self.anonymousclient = APIClient()
        self.group = Group.objects.create(name="group1")

        self.user2 = User.objects.create(username="user2", email="user2@example.com")

    @pytest.mark.parametrize("client", ["anonymousclient", "userclient", "staffclient"])
    @pytest.mark.parametrize(
        "method,suffix,data",
        [
            ("get", "", None),
            ("get", "{pk}/", None),
            ("post", "", {"username": "user3", "password": "user3123"}),
            ("patch", "{pk}/", {"email": "x@x.com"}),
            ("delete", "{pk}/", None),
        ],
    )
    def test_non_superuser_unauthorized(self, client, method, suffix, data):
        url = self.base_url + suffix.format(pk=self.user2.pk)
        client = getattr(self, client)
        request_method = getattr(client, method)
        response = request_method(url, data)
        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_list(self):
        response = self.adminclient.get(self.base_url)
        assert response.status_code == status.HTTP_200_OK
        results = response.json()["results"]
        usernames = [u["username"] for u in results]
        assert "user2" in usernames
        for data in results:
            assert "password" not in data

    def test_retrieve(self):
        response = self.adminclient.get(f"{self.base_url}{self.user2.pk}/")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["username"] == "user2"
        assert data["email"] == "user2@example.com"
        assert "password" not in data

    def test_create(self):
        response = self.adminclient.post(
            self.base_url,
            {"username": "user3", "email": "user3@example.com", "password": "user3123"},
        )
        assert response.status_code == status.HTTP_201_CREATED
        created = User.objects.get(username="user3")
        assert created.check_password("user3123")

    def test_create_without_password(self):
        response = self.adminclient.post(self.base_url, {"username": "user3"})
        assert response.status_code == status.HTTP_201_CREATED
        user3 = User.objects.get(username="user3")
        assert not user3.has_usable_password()

    def test_create_with_groups(self):
        response = self.adminclient.post(
            self.base_url,
            {"username": "user3", "groups": [self.group.name]},
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED
        user3 = User.objects.get(username="user3")
        assert self.group in user3.groups.all()

    def test_create_duplicated(self):
        response = self.adminclient.post(self.base_url, {"username": "user2"})
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_update_email(self):
        response = self.adminclient.patch(
            f"{self.base_url}{self.user2.pk}/", {"email": "updated@example.com"}
        )
        assert response.status_code == status.HTTP_200_OK
        self.user2.refresh_from_db()
        assert self.user2.email == "updated@example.com"

    def test_update_password_is_hashed(self):
        response = self.adminclient.patch(
            f"{self.base_url}{self.user2.pk}/", {"password": "newpassword"}
        )
        assert response.status_code == status.HTTP_200_OK
        self.user2.refresh_from_db()
        assert self.user2.check_password("newpassword")

    def test_update_groups(self):
        response = self.adminclient.patch(
            f"{self.base_url}{self.user2.pk}/",
            {"groups": [self.group.name]},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        assert self.group in self.user2.groups.all()

    def test_delete(self):
        pk = self.user2.pk
        response = self.adminclient.delete(f"{self.base_url}{pk}/")
        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not User.objects.filter(pk=pk).exists()

    def test_filter_by_username(self):
        response = self.adminclient.get(f"{self.base_url}?username=user2")
        assert response.status_code == status.HTTP_200_OK
        results = response.json()["results"]
        assert len(results) == 1
        assert results[0]["username"] == "user2"

    def test_filter_by_is_active_false(self):
        self.user2.is_active = False
        self.user2.save()
        response = self.adminclient.get(f"{self.base_url}?is_active=False")
        assert response.status_code == status.HTTP_200_OK
        usernames = [u["username"] for u in response.json()["results"]]
        assert usernames == ["user2"]

    def test_filter_by_is_superuser_false(self):
        response = self.adminclient.get(f"{self.base_url}?is_superuser=False")
        assert response.status_code == status.HTTP_200_OK
        usernames = [u["username"] for u in response.json()["results"]]
        assert "admin" not in usernames

    def test_filter_by_is_superuser_true(self):
        response = self.adminclient.get(f"{self.base_url}?is_superuser=True")
        assert response.status_code == status.HTTP_200_OK
        usernames = [u["username"] for u in response.json()["results"]]
        assert usernames == ["admin"]


def test_serializers_partial():
    # make sure TestJob, Worker and Device serializers are always instantiated
    # with partial argument set to True
    worker_serializer = serializers.WorkerSerializer()
    assert worker_serializer.partial is True

    testjob_serializer = serializers.TestJobSerializer()
    assert testjob_serializer.partial is True

    device_serializer = serializers.DeviceSerializer()
    assert device_serializer.partial is True
