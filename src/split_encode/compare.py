"""Utilities for comparing frame timestamps between two video files.

The :func:`main` entry point exposes a small command line tool that
leverages ``ffprobe`` to inspect per-frame timestamps of a reference video
and a comparison target.  The script reports summary statistics as well as
optional CSV output listing each frame's timestamp delta.

Example usage::

    split-encode-compare --csv diff.csv original.mp4 encoded.mp4

The command prints a human readable report to stdout and writes a CSV file
containing the timestamps and deltas for each frame when ``--csv`` is
specified.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import subprocess
import sys
from dataclasses import dataclass
from itertools import zip_longest
from pathlib import Path
from statistics import mean
from typing import Iterable, List, Optional, Sequence, Tuple


@dataclass
class FrameTimestamps:
    """Container for timestamps reported by ``ffprobe`` for a frame.

    ``ffprobe`` may provide several flavours of timestamps.  ``pkt_pts_time``
    is the most reliable when available, but we fall back to
    ``best_effort_timestamp_time`` and ``pkt_dts_time`` when necessary.  When
    no usable timestamp is exposed we record ``None`` so that the comparison
    step can flag the missing value.
    """

    index: int
    timestamp: Optional[float]


def _run_ffprobe_frames(ffprobe: str, input_path: Path) -> Sequence[FrameTimestamps]:
    """Return per-frame timestamps for *input_path* using ``ffprobe``.

    The function invokes ``ffprobe`` with JSON output and extracts the first
    usable timestamp for each frame.  Missing or ``N/A`` timestamps are
    represented as ``None``.
    """

    cmd = [
        ffprobe,
        "-hide_banner",
        "-loglevel",
        "error",
        "-select_streams",
        "v:0",
        "-show_frames",
        "-print_format",
        "json",
        str(input_path),
    ]

    proc = subprocess.run(cmd, check=True, stdout=subprocess.PIPE, text=True)
    data = json.loads(proc.stdout or "{}")
    frames = data.get("frames", [])

    def _pick_timestamp(frame: dict) -> Optional[float]:
        for key in ("pkt_pts_time", "best_effort_timestamp_time", "pkt_dts_time"):
            raw = frame.get(key)
            if raw in (None, "N/A"):
                continue
            try:
                return float(raw)
            except (TypeError, ValueError):
                continue
        return None

    return [FrameTimestamps(index=i, timestamp=_pick_timestamp(frame)) for i, frame in enumerate(frames)]


def _calculate_differences(
    reference: Sequence[FrameTimestamps],
    target: Sequence[FrameTimestamps],
) -> Tuple[List[Tuple[int, Optional[float], Optional[float], Optional[float]]], dict]:
    """Compute per-frame timestamp deltas and summary statistics.

    Returns a tuple consisting of a list of row tuples ``(index, ref, tgt,
    delta)`` and a dictionary with aggregate metrics such as the number of
    frames compared, missing timestamps, and error statistics.
    """

    rows: List[Tuple[int, Optional[float], Optional[float], Optional[float]]] = []
    missing_reference = 0
    missing_target = 0
    deltas: List[float] = []

    for ref, tgt in zip_longest(reference, target):
        if ref is None:
            # The target has more frames than the reference.  We treat the
            # missing reference timestamp as ``None`` to highlight the issue.
            idx = tgt.index  # type: ignore[union-attr]
            ref_ts = None
            tgt_ts = getattr(tgt, "timestamp", None)
        elif tgt is None:
            idx = ref.index
            ref_ts = ref.timestamp
            tgt_ts = None
        else:
            idx = ref.index
            ref_ts = ref.timestamp
            tgt_ts = tgt.timestamp

        if ref_ts is None:
            missing_reference += 1
        if tgt_ts is None:
            missing_target += 1

        if ref_ts is not None and tgt_ts is not None:
            delta = tgt_ts - ref_ts
            deltas.append(delta)
        else:
            delta = None

        rows.append((idx, ref_ts, tgt_ts, delta))

    stats = {
        "total_frames": len(rows),
        "missing_reference": missing_reference,
        "missing_target": missing_target,
        "max_abs_delta": max((abs(d) for d in deltas), default=0.0),
        "mean_delta": mean(deltas) if deltas else 0.0,
        "mean_abs_delta": mean((abs(d) for d in deltas)) if deltas else 0.0,
    }

    return rows, stats


def _format_seconds(value: Optional[float]) -> str:
    if value is None:
        return "N/A"
    if not math.isfinite(value):
        return str(value)
    return f"{value:.6f}"


def _write_csv(path: Path, rows: Iterable[Tuple[int, Optional[float], Optional[float], Optional[float]]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as fp:
        writer = csv.writer(fp)
        writer.writerow(["frame", "reference_ts", "target_ts", "delta"])
        for row in rows:
            idx, ref_ts, tgt_ts, delta = row
            writer.writerow([idx, "" if ref_ts is None else ref_ts, "" if tgt_ts is None else tgt_ts, "" if delta is None else delta])


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Compare per-frame timestamps between two video files using ffprobe.",
    )
    parser.add_argument("reference", type=Path, help="Path to the reference/original video")
    parser.add_argument("target", type=Path, help="Path to the comparison target video")
    parser.add_argument("--ffprobe", default="ffprobe", help="ffprobe executable to use")
    parser.add_argument(
        "--csv",
        type=Path,
        default=None,
        help="Optional path to write per-frame timestamps and deltas as CSV",
    )
    parser.add_argument(
        "--tolerance",
        type=float,
        default=1e-3,
        help="Tolerance in seconds before a frame is considered mismatched",
    )
    parser.add_argument(
        "--fail-on-mismatch",
        action="store_true",
        help="Exit with a non-zero status when any frame exceeds the tolerance",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    reference = args.reference
    target = args.target

    if not reference.exists():
        parser.error(f"reference video does not exist: {reference}")
    if not target.exists():
        parser.error(f"target video does not exist: {target}")

    reference_frames = _run_ffprobe_frames(args.ffprobe, reference)
    target_frames = _run_ffprobe_frames(args.ffprobe, target)

    rows, stats = _calculate_differences(reference_frames, target_frames)

    if args.csv is not None:
        _write_csv(args.csv, rows)

    print(f"Frames compared      : {stats['total_frames']}")
    print(f"Missing reference PTS: {stats['missing_reference']}")
    print(f"Missing target PTS   : {stats['missing_target']}")
    print(f"Mean delta (s)       : {_format_seconds(stats['mean_delta'])}")
    print(f"Mean |delta| (s)     : {_format_seconds(stats['mean_abs_delta'])}")
    print(f"Max |delta| (s)      : {_format_seconds(stats['max_abs_delta'])}")

    tolerance = abs(args.tolerance)
    mismatches = [row for row in rows if row[3] is not None and abs(row[3]) > tolerance]
    if mismatches:
        print(f"Frames exceeding tolerance ({tolerance:.6f}s): {len(mismatches)}")
        if args.fail_on_mismatch:
            return 1
    else:
        print("All frame deltas within tolerance.")

    return 0


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    raise SystemExit(main())
