"""When an AVCHD clip (.MTS / .M2TS, camcorders 2008-2016) was recorded.

ffprobe doesn't see it: the camera writes it inside the H.264 stream, in a block of user data
tagged "MDPM" (the same thing exiftool reads as DateTimeOriginal). Tag 0x18 holds the time zone,
year and month, tag 0x19 the day, hour, minute and second, all in BCD. The block repeats through
the clip; the first one, in the first MB or two, is when recording started.
"""
from pathlib import Path

HEAD = 4 << 20  # bytes read from the start of the file


def _bcd(b: int) -> int:
    return (b >> 4) * 10 + (b & 0x0F)


def recorded(path: Path) -> str | None:
    """"2019-05-12T16:09:51-04:00" (the camera's wall clock, with its time zone), or None."""
    try:
        with open(path, "rb") as f:
            data = f.read(HEAD)
    except OSError:
        return None
    at = data.find(b"MDPM")
    while at >= 0:
        n = data[at + 4] if at + 4 < len(data) else 0
        tags = {}
        for i in range(n):
            p = at + 5 + i * 5
            if p + 5 > len(data):
                break
            tags[data[p]] = data[p + 1:p + 5]
        if 0x18 in tags and 0x19 in tags:
            tz, y1, y2, mo = tags[0x18]
            d, h, mi, s = tags[0x19]
            try:
                year, month, day = _bcd(y1) * 100 + _bcd(y2), _bcd(mo), _bcd(d)
                hour, minute, sec = _bcd(h), _bcd(mi), _bcd(s)
                if not (1990 < year < 2100 and 1 <= month <= 12 and 1 <= day <= 31 and hour < 24 and minute < 60
                        and sec < 61):
                    raise ValueError
            except ValueError:
                at = data.find(b"MDPM", at + 4)
                continue
            # Time zone byte (as exiftool reads it): 0x20 = west of UTC, (b >> 1) & 0x0F hours,
            # 0x01 = half an hour more. 0x80 set means no zone recorded.
            zone = ""
            if not tz & 0x80:
                mins = ((tz >> 1) & 0x0F) * 60 + (30 if tz & 0x01 else 0)
                zone = f"{'-' if tz & 0x20 else '+'}{mins // 60:02d}:{mins % 60:02d}"
            return f"{year:04d}-{month:02d}-{day:02d}T{hour:02d}:{minute:02d}:{sec:02d}{zone}"
        at = data.find(b"MDPM", at + 4)
    return None
