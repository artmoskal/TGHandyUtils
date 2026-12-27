"""A JPEG without what the camera wrote about it: place, time and device."""

from __future__ import annotations

import re
import struct

_MARKER = re.compile(rb"\xff[^\x00\x01\xd0-\xd7\xff]")  # any that starts a block, or starts or ends a picture
_START, _END, _SCAN = 0xD8, 0xD9, 0xDA
_PICTURE = {*range(0xC0, 0xD0), 0xDA, 0xDB, 0xDC, 0xDD}  # what a decoder needs
_EXIF = b"Exif\0\0"


class NotAJpeg(ValueError):
    """The file is not built like a JPEG, so nobody can tell the picture from the metadata."""


def without_metadata(photo: bytes) -> bytes:
    """The same picture, not encoded again. Of the metadata only the rotation and the colour profile stay.

    Blocks are kept because we know them; everything else goes, also the second picture that phones put behind the first.
    """
    view, kept, at, last, scanned = memoryview(photo), [photo[:2]], 2, None, False
    while found := _MARKER.search(photo, at):
        if last == _SCAN:  # the picture's own data, up to the next marker
            kept.append(view[at:found.start()])
        start, last = found.start(), photo[found.start() + 1]
        if last == _END and scanned:
            return b"".join([*kept, photo[start:start + 2]])
        length = int.from_bytes(view[start + 2:start + 4])
        at = start + 2 + length
        if last in (_START, _END) or length < 2 or at > len(photo):
            break
        if last in _PICTURE:
            kept.append(view[start:at])
        elif 0xE0 <= last <= 0xEF:
            kept.append(_known(last, photo[start + 4:at]))
        scanned = scanned or last == _SCAN
    raise NotAJpeg


def _known(marker: int, body: bytes) -> bytes:
    """The block with only what a decoder needs from it; nothing for all others."""

    if marker == 0xE0 and body.startswith(b"JFIF\0") and len(body) >= 14:
        body = body[:12] + b"\0\0"  # no small picture inside
    elif marker == 0xE1 and body.startswith(_EXIF):
        body = _only_rotation(body[len(_EXIF):])
    elif marker == 0xEE and body.startswith(b"Adobe") and len(body) >= 12:
        body = body[:12]  # how the colours are stored
    elif not (marker == 0xE2 and body.startswith(b"ICC_PROFILE\0")):
        body = b""
    return bytes([0xFF, marker]) + (len(body) + 2).to_bytes(2) + body if body else b""


def _only_rotation(tiff: bytes) -> bytes:
    """New Exif data with the rotation of this one; nothing when it has none or cannot be read."""

    order = {b"II": "<", b"MM": ">"}.get(tiff[:2], "")
    try:
        first, = struct.unpack_from(order + "I", tiff, 4)
        count, = struct.unpack_from(order + "H", tiff, first)
        entries = (struct.unpack_from(order + "HHIH", tiff, first + 2 + 12 * i) for i in range(count))
        rotation = next((value for tag, _, _, value in entries if tag == 0x0112), 1)
    except struct.error:
        return b""
    if not 2 <= rotation <= 8:
        return b""
    return _EXIF + struct.pack(">2sHIHHHIHHI", b"MM", 42, 8, 1, 0x0112, 3, 1, rotation, 0, 0)
