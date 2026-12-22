# Copyright (C) 2026 Qualcomm Inc.
#
# SPDX-License-Identifier: GPL-2.0-or-later

import pytest
from django.contrib.auth.models import Group, User
from django.core.files.uploadedfile import SimpleUploadedFile

from lava_scheduler_app.device_photos import PhotoRefused, image_type, save_photo
from lava_scheduler_app.models import (
    Device,
    DevicePhoto,
    DeviceType,
    GroupDevicePermission,
)

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 60


@pytest.fixture
def devices(db, settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path)
    dt = DeviceType.objects.create(name="dt")
    public = Device.objects.create(hostname="public-01", device_type=dt)
    private = Device.objects.create(hostname="private-01", device_type=dt)
    GroupDevicePermission.objects.assign_perm(
        Device.VIEW_PERMISSION, Group.objects.create(name="viewers"), private
    )
    admin = User.objects.create(username="admin", is_superuser=True)
    return public, private, admin


def test_image_type():
    assert image_type(b"\xff\xd8\xff\xdb") == ("image/jpeg", ".jpg")
    assert image_type(PNG[:12]) == ("image/png", ".png")
    assert image_type(b"RIFF\0\0\0\0WEBP") == ("image/webp", ".webp")
    assert image_type(b"RIFF\0\0\0\0WAVE") is None
    assert image_type(b"<svg") is None
    assert image_type(b"") is None


@pytest.mark.django_db
def test_save_photo_refused(devices):
    public, _, admin = devices
    with pytest.raises(PhotoRefused) as exc:
        save_photo(public, admin, SimpleUploadedFile("x.png", b"GIF89a"))
    assert exc.value.status == 415
    assert not DevicePhoto.objects.exists()
