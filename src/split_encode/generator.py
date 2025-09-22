#!/usr/bin/env python3
"""Generate a synthetic video stream using ffmpeg's ``testsrc`` filter.

This Python port replicates the behaviour of the previous Bash script. It
selects a font file when ``FONTFILE`` is not provided, allows duration/size
configuration through environment variables, and invokes ``ffmpeg`` to render
an MP4 file with frame numbers overlaid.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Optional


FONT_DETECTION_ERROR = "FONTFILE を自動検出できませんでした。環境変数 FONTFILE を指定してください。"


def _env_with_default(name: str, default: str) -> str:
    value = os.environ.get(name)
    if value:
        return value
    return default


def _detect_fontfile() -> str:
    env_font = os.environ.get("FONTFILE")
    if env_font:
        return env_font

    uname_s = ""
    try:
        completed = subprocess.run(
            ["uname", "-s"],
            check=False,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        pass
    else:
        uname_s = completed.stdout.strip()

    uname_upper = uname_s.upper()
    if (
        uname_upper.startswith(("CYGWIN", "MINGW", "MSYS"))
        or uname_upper == "WINDOWS_NT"
        or os.name == "nt"
        or sys.platform.startswith("win")
    ):
        return "c:/Windows/Fonts/yumin.ttf"

    default_font = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")
    if default_font.exists():
        return str(default_font)

    fontfile = _run_fc_match()
    if fontfile:
        return fontfile

    raise RuntimeError(FONT_DETECTION_ERROR)


def _run_fc_match() -> Optional[str]:
    try:
        completed = subprocess.run(
            ["fc-match", "-f", "%{file}"],
            check=True,
            capture_output=True,
            text=True,
        )
    except (FileNotFoundError, subprocess.CalledProcessError):
        return None

    fontfile = completed.stdout.strip()
    if fontfile:
        return fontfile
    return None


def main() -> int:
    try:
        fontfile = _detect_fontfile()
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    duration = _env_with_default("DURATION", "3600")
    size = _env_with_default("SIZE", "320x180")
    framerate = _env_with_default("FRAMERATE", "30")
    output = _env_with_default("OUTPUT", "out.mp4")

    cmd = [
        "ffmpeg",
        "-f",
        "lavfi",
        "-i",
        f"testsrc=duration={duration}:size={size}:rate={framerate}",
        "-vf",
        (
            "drawtext="
            f"fontfile={fontfile}:"
            "text=%{n}:"
            "x=10:"
            "y=10:"
            "fontsize=96:"
            "fontcolor=white:"
            "box=1:"
            "boxcolor=0x00000099"
        ),
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-preset",
        "veryfast",
        "-crf",
        "23",
        output,
    ]

    subprocess.run(cmd, check=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

