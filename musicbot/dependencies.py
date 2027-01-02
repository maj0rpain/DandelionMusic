import subprocess
import sys
from subprocess import CalledProcessError, check_output

from discord import opus


def check_dependencies():
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        check_output(("ffmpeg", "-version"), text=True, creationflags=flags)
    except (FileNotFoundError, CalledProcessError) as e:
        raise RuntimeError(
            "ffmpeg was not found. Install ffmpeg and make sure it is"
            " on PATH."
        ) from e

    try:
        opus.Encoder.get_opus_version()
    except opus.OpusNotLoaded as e:
        raise RuntimeError("opus was not found") from e
