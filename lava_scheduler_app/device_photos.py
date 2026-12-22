# Copyright (C) 2026 Qualcomm Inc.
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""
Photos of a device, uploaded by its admins.

The files are kept under MEDIA_ROOT, which is not served directly, so they are
only ever sent by views that check that the user can see the device.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.conf import settings
from django.db import transaction

from lava_scheduler_app.models import Device, DevicePhoto

if TYPE_CHECKING:
    from django.contrib.auth.models import User
    from django.core.files.uploadedfile import UploadedFile


class PhotoRefused(Exception):
    """The photo cannot be stored; status is the HTTP status to answer."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def image_type(head: bytes) -> tuple[str, str] | None:
    """The content type and extension of an image, from its first bytes."""
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", ".jpg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", ".png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp", ".webp"
    return None


def can_change_photos(device: Device, user: User) -> bool:
    return user.is_authenticated and (user.is_superuser or device.can_change(user))


def save_photo(
    device: Device, user: User, upload: UploadedFile, caption: str = ""
) -> DevicePhoto:
    if upload.size > settings.DEVICE_PHOTO_MAX_SIZE:
        raise PhotoRefused(
            413, f"Photo larger than {settings.DEVICE_PHOTO_MAX_SIZE} bytes"
        )

    upload.seek(0)
    detected = image_type(upload.read(12))
    upload.seek(0)
    if detected is None:
        raise PhotoRefused(415, "Only JPEG, PNG and WebP photos are accepted")
    content_type, extension = detected

    with transaction.atomic():
        # Lock the device so that two uploads cannot both pass the count.
        Device.objects.select_for_update().get(pk=device.pk)
        if device.photos.count() >= settings.DEVICE_PHOTO_MAX_COUNT:
            raise PhotoRefused(
                409, f"Device already has {settings.DEVICE_PHOTO_MAX_COUNT} photos"
            )
        photo = DevicePhoto(
            device=device,
            content_type=content_type,
            size=upload.size,
            caption=caption,
            uploaded_by=user,
        )
        photo.image.save(f"photo{extension}", upload, save=False)
        try:
            photo.save()
        except Exception:
            photo.image.delete(save=False)
            raise
    return photo


def delete_photo_file(sender, instance: DevicePhoto, **kwargs) -> None:
    # Also runs when the device is deleted, through the cascade. Wait for the
    # commit so that a rolled back delete keeps its file.
    storage, name = instance.image.storage, instance.image.name
    if name:
        transaction.on_commit(lambda: storage.delete(name))
