# Copyright (C) 2026 Qualcomm Inc.
#
# SPDX-License-Identifier: GPL-2.0-or-later

import pytest
from django.contrib.auth.models import Group, Permission, User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from rest_framework.test import APIClient

from lava_scheduler_app.models import (
    Device,
    DevicePhoto,
    DeviceType,
    GroupDevicePermission,
)

JPEG = b"\xff\xd8\xff\xe0" + b"\0" * 60
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 60
WEBP = b"RIFF\x40\0\0\0WEBPVP8 " + b"\0" * 60


def upload(data, name="photo.jpg", content_type="image/jpeg"):
    return SimpleUploadedFile(name, data, content_type=content_type)


@pytest.fixture
def setup(db, settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path)
    dt = DeviceType.objects.create(name="dt")
    public = Device.objects.create(hostname="public-01", device_type=dt)
    private = Device.objects.create(hostname="private-01", device_type=dt)
    viewers = Group.objects.create(name="viewers")
    GroupDevicePermission.objects.assign_perm(Device.VIEW_PERMISSION, viewers, private)
    changers = Group.objects.create(name="changers")
    GroupDevicePermission.objects.assign_perm(
        Device.CHANGE_PERMISSION, changers, public
    )

    def client(user):
        api = APIClient()
        if user is not None:
            api.force_authenticate(user)
        return api

    admin = User.objects.create(username="admin", is_superuser=True)
    user = User.objects.create(username="user")
    viewer = User.objects.create(username="viewer")
    viewer.groups.add(viewers)
    changer = User.objects.create(username="changer")
    changer.groups.add(changers)
    return {
        "tmp_path": tmp_path,
        "public": public,
        "private": private,
        "admin": client(admin),
        "admin_user": admin,
        "user": client(user),
        "viewer": client(viewer),
        "changer": client(changer),
        "anonymous": client(None),
    }


def photos_url(hostname):
    return reverse("api-root", args=["v0.2"]) + f"devices/{hostname}/photos/"


def add_photo(device, user, data=JPEG, caption=""):
    photo = DevicePhoto(
        device=device,
        content_type="image/jpeg",
        size=len(data),
        caption=caption,
        uploaded_by=user,
    )
    photo.image.save("photo.jpg", upload(data), save=False)
    photo.save()
    return photo


@pytest.mark.django_db
def test_upload_list_fetch_delete(setup, django_capture_on_commit_callbacks):
    url = photos_url("public-01")
    ret = setup["admin"].post(
        url, {"image": upload(PNG, "x.jpg"), "caption": "front, rack 3"}
    )
    assert ret.status_code == 201
    photo = ret.json()
    assert photo["caption"] == "front, rack 3"
    # The type comes from the content, not the name
    assert photo["content_type"] == "image/png"
    assert photo["size"] == len(PNG)
    assert photo["uploaded_by"] == "admin"
    assert photo["url"] == f"http://testserver{url}{photo['id']}/"
    assert photo["image_url"] == f"http://testserver{url}{photo['id']}/image/"
    stored = DevicePhoto.objects.get(pk=photo["id"])
    assert stored.image.name.startswith("device-photos/")
    assert stored.image.name.endswith(".png")

    # Anyone who can see the device can see its photos
    ret = setup["anonymous"].get(url)
    assert ret.status_code == 200
    assert [p["id"] for p in ret.json()] == [photo["id"]]
    ret = setup["user"].get(photo["url"])
    assert ret.status_code == 200
    assert ret.json() == photo
    ret = setup["user"].get(photo["image_url"])
    assert ret.status_code == 200
    assert ret["Content-Type"] == "image/png"
    assert ret["X-Content-Type-Options"] == "nosniff"
    assert b"".join(ret.streaming_content) == PNG

    path = setup["tmp_path"] / stored.image.name
    assert path.read_bytes() == PNG
    with django_capture_on_commit_callbacks(execute=True):
        ret = setup["admin"].delete(photo["url"])
    assert ret.status_code == 204
    assert not DevicePhoto.objects.exists()
    assert not path.exists()
    assert setup["admin"].get(photo["url"]).status_code == 404


@pytest.mark.django_db
def test_upload_types(setup):
    url = photos_url("public-01")
    for data, content_type in [
        (JPEG, "image/jpeg"),
        (PNG, "image/png"),
        (WEBP, "image/webp"),
    ]:
        ret = setup["admin"].post(url, {"image": upload(data)})
        assert ret.status_code == 201
        assert ret.json()["content_type"] == content_type

    for data in [
        b"<svg xmlns='http://www.w3.org/2000/svg'/>",
        b"GIF89a" + b"\0" * 20,
        b"RIFF\x40\0\0\0WAVEfmt ",
        b"",
    ]:
        ret = setup["admin"].post(url, {"image": upload(data, "x.png")})
        assert ret.status_code in (400, 415)
    assert DevicePhoto.objects.count() == 3


@pytest.mark.django_db
def test_upload_limits(setup, settings):
    url = photos_url("public-01")
    settings.DEVICE_PHOTO_MAX_SIZE = len(JPEG) - 1
    ret = setup["admin"].post(url, {"image": upload(JPEG)})
    assert ret.status_code == 413

    settings.DEVICE_PHOTO_MAX_SIZE = len(JPEG)
    settings.DEVICE_PHOTO_MAX_COUNT = 1
    assert setup["admin"].post(url, {"image": upload(JPEG)}).status_code == 201
    ret = setup["admin"].post(url, {"image": upload(JPEG)})
    assert ret.status_code == 409
    assert DevicePhoto.objects.count() == 1
    # Refused uploads leave no file behind
    assert len(list((setup["tmp_path"] / "device-photos").iterdir())) == 1


@pytest.mark.django_db
def test_upload_and_delete_permissions(setup, django_capture_on_commit_callbacks):
    url = photos_url("public-01")
    photo = add_photo(setup["public"], None)
    photo_url = f"{url}{photo.id}/"

    for client in ["anonymous", "user", "viewer"]:
        ret = setup[client].post(url, {"image": upload(JPEG)})
        assert ret.status_code in (401, 403)
        ret = setup[client].delete(photo_url)
        assert ret.status_code in (401, 403)
    assert DevicePhoto.objects.count() == 1

    # change_device on the device is enough
    assert setup["changer"].post(url, {"image": upload(JPEG)}).status_code == 201
    with django_capture_on_commit_callbacks(execute=True):
        assert setup["changer"].delete(photo_url).status_code == 204
    # but not on another device
    ret = setup["changer"].post(photos_url("private-01"), {"image": upload(JPEG)})
    assert ret.status_code == 404


@pytest.mark.django_db
def test_photos_of_a_private_device(setup):
    photo = add_photo(setup["private"], setup["admin_user"])
    url = photos_url("private-01")
    for path in ["", f"{photo.id}/", f"{photo.id}/image/"]:
        for client in ["anonymous", "user"]:
            assert setup[client].get(url + path).status_code == 404
        assert setup["viewer"].get(url + path).status_code == 200

    # A photo is only found under its own device
    ret = setup["admin"].get(photos_url("public-01") + f"{photo.id}/")
    assert ret.status_code == 404


@pytest.mark.django_db
def test_deleting_the_device_removes_the_files(
    setup, django_capture_on_commit_callbacks
):
    photos = [add_photo(setup["public"], None) for _ in range(2)]
    paths = [setup["tmp_path"] / photo.image.name for photo in photos]
    assert all(path.exists() for path in paths)
    with django_capture_on_commit_callbacks(execute=True):
        setup["public"].delete()
    assert not DevicePhoto.objects.exists()
    assert not any(path.exists() for path in paths)


@pytest.mark.django_db
def test_uploader_removed(setup):
    user = User.objects.create(username="gone")
    user.user_permissions.add(Permission.objects.get(codename="change_device"))
    photo = add_photo(setup["public"], user)
    user.delete()
    photo.refresh_from_db()
    assert photo.uploaded_by is None
    ret = setup["user"].get(photos_url("public-01") + f"{photo.id}/")
    assert ret.json()["uploaded_by"] is None
