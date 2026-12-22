# Copyright (C) 2026 Qualcomm Inc.
#
# SPDX-License-Identifier: GPL-2.0-or-later

import pytest
from django.contrib.auth.models import Group, User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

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


@pytest.mark.django_db
def test_device_page_shows_photos(client, devices):
    public, private, admin = devices
    url = reverse("lava.scheduler.device.detail", args=[public.hostname])
    ret = client.get(url)
    assert ret.status_code == 200
    assert b"<h3>Photos</h3>" not in ret.content

    photo = save_photo(
        public, admin, SimpleUploadedFile("p.png", PNG), "<b>front</b> panel"
    )
    photo_url = reverse("lava.scheduler.device.photo", args=[public.hostname, photo.id])
    ret = client.get(url)
    assert ret.status_code == 200
    assert b"<h3>Photos</h3>" in ret.content
    assert f'src="{photo_url}"'.encode() in ret.content
    # Captions are escaped
    assert b"&lt;b&gt;front&lt;/b&gt; panel" in ret.content
    assert b"admin, " in ret.content

    ret = client.get(photo_url)
    assert ret.status_code == 200
    assert ret["Content-Type"] == "image/png"
    assert ret["X-Content-Type-Options"] == "nosniff"
    assert b"".join(ret.streaming_content) == PNG

    # Unknown photo, or a photo asked for under another device
    assert client.get(photo_url.replace(str(photo.id), "999")).status_code == 404
    other = reverse("lava.scheduler.device.photo", args=[private.hostname, photo.id])
    client.force_login(admin)
    assert client.get(other).status_code == 404


@pytest.mark.django_db
def test_photo_of_a_private_device(client, devices):
    _, private, admin = devices
    photo = save_photo(private, admin, SimpleUploadedFile("p.png", PNG))
    url = reverse("lava.scheduler.device.photo", args=[private.hostname, photo.id])
    assert client.get(url).status_code == 403
    client.force_login(User.objects.create(username="user"))
    assert client.get(url).status_code == 403
    client.force_login(admin)
    assert client.get(url).status_code == 200


@pytest.mark.django_db
def test_missing_file(client, devices, tmp_path):
    public, _, admin = devices
    photo = save_photo(public, admin, SimpleUploadedFile("p.png", PNG))
    (tmp_path / photo.image.name).unlink()
    url = reverse("lava.scheduler.device.photo", args=[public.hostname, photo.id])
    assert client.get(url).status_code == 404
    api = reverse("api-root", args=["v0.2"]) + f"devices/{public.hostname}/photos/"
    assert client.get(f"{api}{photo.id}/image/").status_code == 404
    # The rest of the photo is still listed
    assert client.get(api).json()[0]["id"] == photo.id
