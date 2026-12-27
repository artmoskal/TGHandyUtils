"""A JPEG without what the camera wrote about it: place, time and device."""

from __future__ import annotations

import re
import struct

_MARKER = re.compile(rb"\xff[^\x00\x01\xd0-\xd7\xff]")  # any that starts a block or ends the picture
_START_OF_SCAN, _END, _COMMENT = 0xDA, 0xD9, 0xFE
_EXIF = b"Exif\0\0"
_KEPT = (b"JFIF\0", b"ICC_PROFILE\0", b"Adobe")  # without these the colours can come out wrong


def without_metadata(photo: bytes) -> bytes:
    """The same picture, not encoded again. Of the metadata only the rotation stays.

    Phones put a second picture behind the first one; it goes too. A file that is not built like a JPEG comes back as it is.
    """
    view, kept, at, scanning = memoryview(photo), [photo[:2]], 2, False
    while found := _MARKER.search(photo, at):
        if scanning:  # the picture's own data, up to the next marker
            kept.append(view[at:found.start()])
        start, marker = found.start(), photo[found.start() + 1]
        if marker == _END:
            return b"".join([*kept, photo[start:start + 2]]) if scanning else photo
        at = start + 2 + int.from_bytes(view[start + 2:start + 4])
        head = photo[start + 4:start + 16]
        if marker == _COMMENT or 0xE0 <= marker <= 0xEF:
            if head.startswith(_EXIF):
                kept.append(_only_rotation(photo[start + 10:at]))
            elif head.startswith(_KEPT):
                kept.append(view[start:at])
        else:
            kept.append(view[start:at])
        scanning = scanning or marker == _START_OF_SCAN
    return photo


def _only_rotation(tiff: bytes) -> bytes:
    """A new Exif block with the rotation of this one; nothing when it has none or cannot be read."""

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
    block = _EXIF + struct.pack(">2sHIHHHIHHI", b"MM", 42, 8, 1, 0x0112, 3, 1, rotation, 0, 0)
    return b"\xff\xe1" + (len(block) + 2).to_bytes(2) + block
