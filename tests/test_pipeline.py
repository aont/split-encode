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


def _venv_executable(venv_dir: Path, name: str) -> Path:
    suffix = ".exe" if os.name == "nt" else ""
    bindir = venv_dir / ("Scripts" if os.name == "nt" else "bin")
    return bindir / f"{name}{suffix}"


@pytest.fixture(scope="session")
def installed_cli(tmp_path_factory):
    venv_dir = tmp_path_factory.mktemp("venv")
    subprocess.run([sys.executable, "-m", "venv", str(venv_dir)], check=True)

    pip_exe = _venv_executable(venv_dir, "pip")
    base_env = os.environ.copy()
    base_env.pop("PYTHONPATH", None)

    subprocess.run([str(pip_exe), "install", "."], check=True, cwd=PROJECT_ROOT, env=base_env)

    return {
        "venv": venv_dir,
        "python": _venv_executable(venv_dir, "python"),
        "split_encode": _venv_executable(venv_dir, "split-encode"),
        "split_encode_generator": _venv_executable(venv_dir, "split-encode-generator"),
        "split_encode_compare": _venv_executable(venv_dir, "split-encode-compare"),
        "env": base_env,
    }


def _run(cmd, *, env=None, cwd=None):
    cmd = [str(c) for c in cmd]
    subprocess.run(cmd, check=True, cwd=cwd, env=env)


@pytest.mark.parametrize("use_custom_encoder", [False, True])
def test_generator_and_split_encode(tmp_path, use_custom_encoder, installed_cli):
    source = tmp_path / "source.mp4"

    generator_env = installed_cli["env"].copy()
    generator_env.update({
        "DURATION": "2",
        "SIZE": "160x120",
        "FRAMERATE": "15",
        "OUTPUT": str(source),
    })

    _run([installed_cli["split_encode_generator"]], env=generator_env, cwd=tmp_path)
    assert source.exists() and source.stat().st_size > 0

    workdir = tmp_path / "work"
    output = tmp_path / "result.mkv"
    encoder_cmd = None
    command = [
        installed_cli["split_encode"],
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
            f"{ffmpeg_bin} -y -threads 1 -i "
            "{input_quoted} "
            "-map 0:v:0 -an -sn -c:v libx264 -crf 30 -preset veryfast "
            "-f mpegts {output_quoted}"
        )
        command += ["--encoder-cmd", encoder_cmd]

    _run(command, cwd=tmp_path, env=installed_cli["env"])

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

    diff_csv = tmp_path / "frame_deltas.csv"
    compare_cmd = [
        installed_cli["split_encode_compare"],
        "--csv",
        str(diff_csv),
        "--tolerance",
        "0.001",
        "--fail-on-mismatch",
        str(source),
        str(output),
    ]

    _run(compare_cmd, cwd=tmp_path, env=installed_cli["env"])
    assert diff_csv.exists() and diff_csv.stat().st_size > 0
