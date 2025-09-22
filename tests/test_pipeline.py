import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]

if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
    pytest.skip("ffmpeg/ffprobe が必要です", allow_module_level=True)

def run(cmd, *, env=None, cwd=PROJECT_ROOT):
    subprocess.run(cmd, check=True, cwd=cwd, env=env)

@pytest.mark.parametrize("use_custom_encoder", [False, True])
def test_generator_and_split_encode(tmp_path, use_custom_encoder):
    source = tmp_path / "source.mp4"
    env = os.environ.copy()
    env.update({
        "DURATION": "2",
        "SIZE": "160x120",
        "FRAMERATE": "15",
        "OUTPUT": str(source),
    })

    run([sys.executable, str(PROJECT_ROOT / "generator.py")], env=env)
    assert source.exists() and source.stat().st_size > 0

    workdir = tmp_path / "work"
    output = tmp_path / "result.mkv"
    encoder_cmd = None
    command = [
        sys.executable,
        str(PROJECT_ROOT / "main.py"),
        "all",
        "-i",
        str(source),
        "-o",
        str(output),
        "-w",
        str(workdir),
        "--num-segments",
        "3",
        "--parallel",
        "1",
        "--segment-time",
        "1",
        "--keep-temp",
    ]

    if use_custom_encoder:
        ffmpeg_bin = shutil.which("ffmpeg")
        assert ffmpeg_bin is not None
        encoder_cmd = (
            f"{ffmpeg_bin} -y -threads 1 -i {{input_quoted}} "
            "-map 0:v:0 -an -sn -c:v libx264 -crf 30 -preset veryfast "
            "-f mpegts {output_quoted}"
        )
        command += ["--encoder-cmd", encoder_cmd]

    run(command)

    assert output.exists() and output.stat().st_size > 0

    meta_path = workdir / "meta.json"
    assert meta_path.exists()

    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta.get("segments"), "segments should not be empty"

    first_segment = Path(meta["segments"][0][0])
    encoded_segment = workdir / "encoded_hls" / first_segment
    assert encoded_segment.exists() and encoded_segment.stat().st_size > 0

    encoder_meta = meta.get("encoder", {})
    assert encoder_meta.get("vcodec")
    assert encoder_meta.get("vopts")
    if use_custom_encoder:
        assert encoder_meta.get("command") == encoder_cmd
    else:
        assert "command" not in encoder_meta
