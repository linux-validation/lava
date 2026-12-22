# Device photos

A device can have photos attached, for example to find it in the lab or to
record which boards, cables and probes are connected to it.

Anyone who can see a device can see its photos, on the device page and from
the REST API. Adding or removing a photo needs the permission to change the
device: a superuser, or a user with `change_device` on the device or its
device-type.

!!! warning "Location data"
    LAVA stores photos exactly as uploaded. Photos taken with a phone often
    carry the GPS location where they were taken in their EXIF data. Remove it
    before uploading if that location should not be shared, for example with
    `exiftool -gps:all= photo.jpg`.

## Uploading

Photos are uploaded with the REST API, as a multipart `POST` with the image in
`image` and an optional `caption`:

```shell
curl -H "Authorization: Token $LAVA_TOKEN" \
     -F image=@rack3-front.jpg -F caption="Front, rack 3" \
     https://lava.example.com/api/v0.2/devices/<hostname>/photos/
```

Only JPEG, PNG and WebP images are accepted. The type is read from the file's
content, not its name.

## REST API

| Request | Answer |
| ------- | ------ |
| `GET devices/<hostname>/photos/` | The device's photos, oldest first |
| `POST devices/<hostname>/photos/` | Upload a photo, answering `201` and the photo |
| `GET devices/<hostname>/photos/<id>/` | One photo |
| `GET devices/<hostname>/photos/<id>/image/` | The image itself |
| `DELETE devices/<hostname>/photos/<id>/` | Remove the photo and its file, answering `204` |

Each photo has an `id`, `caption`, `content_type`, `size` (in bytes),
`uploaded_by` (a username, or `null`), `created`, `url` and `image_url`.

A device that the user cannot see answers `404`, as for the rest of
`devices/`. As there, add `?all=1` to reach a retired device.

## Limits

The server refuses:

* a photo larger than `DEVICE_PHOTO_MAX_SIZE` bytes (10 MiB by default), with
  `413`;
* a photo for a device that already has `DEVICE_PHOTO_MAX_COUNT` photos (50 by
  default), with `409`;
* a file that is not a JPEG, PNG or WebP image, with `415`.

A web server in front of LAVA may refuse large uploads first, for example with
Apache's `LimitRequestBody`.

## Storage

The images are stored in `device-photos/` under `MEDIA_ROOT`
(`/var/lib/lava-server/default/media/` by default). That directory is not
served by the web server directly, so the images are only ever sent after
checking that the user can see the device. Removing a photo, or the device,
removes the file.
