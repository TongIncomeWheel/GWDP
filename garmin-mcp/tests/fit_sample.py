"""Builds small made-up FIT files with Garmin's own encoder."""

import io
import zipfile
from datetime import UTC, datetime, timedelta

from garmin_fit_sdk import Encoder, Profile

START = datetime(2026, 1, 15, 0, 0, tzinfo=UTC)
NUM = Profile["mesg_num"]


def make_fit(seconds):
    encoder = Encoder()
    encoder.write_mesg(
        {"mesg_num": NUM["FILE_ID"], "type": "activity", "manufacturer": "garmin", "time_created": START}
    )
    for i in range(seconds):
        encoder.write_mesg(
            {
                "mesg_num": NUM["RECORD"],
                "timestamp": START + timedelta(seconds=i),
                "heart_rate": 100 + i % 60,
                "distance": i * 3.0,
                "position_lat": int(1.35 / 180 * 2**31),
                "position_long": int(103.8 / 180 * 2**31),
            }
        )
    encoder.write_mesg(
        {
            "mesg_num": NUM["SESSION"],
            "timestamp": START,
            "start_time": START,
            "sport": "running",
            "total_distance": seconds * 3.0,
        }
    )
    return bytes(encoder.close())


def make_zip(content, name="42_ACTIVITY.fit", copies=1):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for i in range(copies):
            archive.writestr(name if i == 0 else f"{i}-{name}", content)
    return buffer.getvalue()
