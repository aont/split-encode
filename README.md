# Video Split Encoding Toolkit

## Overview
This repository contains a proof-of-concept pipeline for splitting a video into
`ffconcat`-friendly MPEG-TS segments, re-encoding each segment individually,
and then stitching the results back together while preserving presentation
timestamps. The accompanying `main.py` script orchestrates a three-stage flow
that keeps non-video streams intact, tracks basic metadata, and can resume
interrupted work.

Why `ffconcat`? The format lets `ffmpeg` concatenate segments while respecting
their declared durations, so the video timeline naturally stays continuous.
This removes the need for explicit `-copyts`/`-output_ts_offset` corrections
that were required in the earlier HLS-based prototype.

## Features
- **Three-stage workflow** (`prep`, `encode`, `merge`) that can be run
  individually or via a single `all` command.
- **Audio/subtitle preservation** by demuxing non-video streams once and copying
  them back into the final container.
- **Timestamp stability** without a second correction pass thanks to the
  `ffconcat` playlist describing segment durations.
- **Parallel processing** of video segments with per-process `ffmpeg -threads 1`
  and environment safeguards for thread-limited libraries.
- **Resume support** that skips already completed steps and makes retries safe.
- **Automatic container selection** with fallbacks from MP4 to MKV when the
  stream combination requires it.

## Requirements
- Python 3.8+
- `ffmpeg` and `ffprobe` available on the `PATH`
- Python packages: [`tqdm`](https://github.com/tqdm/tqdm)

Optional tools:
- `qrcode` and `Pillow` if you want to generate the synthetic QR-code test video
  described in `SPEC.md`
- A font file plus `ffmpeg`'s `testsrc` filter for the `generator.py` sample
  script

## Installation

Install the toolkit directly from the Git repository:

```bash
pip install git+https://github.com/aont/split-encode.git
```

This installs the `split-encode` command along with the optional
`split-encode-generator` helper used in the examples below.

## Quick start
1. Run the full pipeline:
   ```bash
   split-encode all \
     --input original.mp4 \
     --output encoded.mkv \
     --workdir work \
     --num-segments 120 \
     --vcodec h264_nvenc \
     --vopts "-preset p4 -cq 18"
   ```
   The command performs preparation, encoding, and merging in sequence. Adjust
   the codec and options to match your encoder.

## Workflow details
### 1. Preparation (`prep`)
- Demuxes every non-video stream (audio, subtitles, etc.) into
  `work/demux/audio/` and `work/demux/subs/` using `-c copy`.
- Splits the input video into approximately *N* segments with
  `-f segment -segment_list_type ffconcat` (default `N=100`). You can specify
  `--segment-time` instead of `--num-segments` to control the segment length
  directly.
- Records segment offsets, stream metadata, and tool paths in `work/meta.json`.

Example:
```bash
split-encode prep \
  --input original.mp4 \
  --workdir work \
  --num-segments 80
```

### 2. Encoding (`encode`)
- Re-encodes each `.ts` segment under `work/original_concat/` into
  `work/encoded_tmp/` using your chosen codec and options (`--vcodec`,
  `--vopts`).
- If you prefer an external encoder such as [QSVEnc](https://github.com/rigaya/QSVEnc),
  supply `--encoder-cmd` with a template command. Placeholders like `{input}` /
  `{output}` (and their shell-escaped variants `{input_quoted}` etc.) expand to
  the current segment paths. The command must write an MPEG-TS file to the
  provided output path so that the resulting file can be copied into the
  concatenation directory.
- Writes finished segments to `work/encoded_concat/` and, because `ffconcat`
  handles durations, does not need a second timestamp-adjustment pass.
- Runs multiple segments in parallel (`--parallel`, default ~half the CPU core
  count) while forcing single-threaded `ffmpeg` processes to avoid
  oversubscription.

Example:
```bash
split-encode encode \
  --workdir work \
  --parallel 4 \
  --vcodec libx264 \
  --vopts "-crf 20 -preset slow"
```

### 3. Merging (`merge`)
- Reads `work/encoded_concat/index.ffconcat` and remuxes the video with the
  demuxed audio/subtitle tracks.
- Applies stored time offsets so everything lines up on the original timeline.
- Emits `.part` files during processing and atomically renames them once
  successful to protect against partial outputs.
- Chooses the container automatically unless overridden with `--container`. If
  MP4 cannot host a track (e.g., certain subtitle codecs), the command switches
  to MKV and updates the file extension for you.

Example:
```bash
split-encode merge \
  --workdir work \
  --output encoded.mkv
```

## Resuming and re-running work
- Most commands enable resume mode by default (`--resume`/`--no-resume`).
- `prep` reuses existing demuxed tracks and ffconcat segments unless you pass
  `--no-resume` or `--resegment`.
- `encode` skips segments that already have finished outputs and reuses
  temporary files unless `--no-resume` is supplied.
- `merge` can refuse to run if some segments are missing; override the safety
  check with `--merge-incomplete` if you deliberately want to proceed.

## Directory layout
Running `prep` creates a workspace resembling:
```
work/
├── demux/
│   ├── audio/
│   └── subs/
├── encoded_concat/
│   └── index.ffconcat
├── encoded_tmp/
├── meta.json
└── original_concat/
    └── index.ffconcat
```
Subsequent stages populate `encoded_tmp/` and `encoded_concat/` with `.ts`
segment files.

## Tips
- Use `--segment-time` together with forced keyframes when necessary to guarantee
  independent segments, especially if you start from a highly compressed source.
- When targeting MP4, AAC audio stored in MPEG-TS/ADTS form triggers automatic
  `aac_adtstoasc` bitstream filtering.
- Consider GPU codecs (e.g., `h264_nvenc`) for faster encoding; the script leaves
  `--vcodec`/`--vopts` fully customizable.

## License
This repository does not currently declare a license. Check with the author
before distributing derivatives.
