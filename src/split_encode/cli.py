#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
3ステップ分離版（asyncio・レジューム・各ffmpegは1スレッド）

ステップ1: prep
  - 音声/字幕など非映像ストリームを demux（分割なし・-c copy）
  - 映像のみを `-f segment` + `-segment_list_type ffconcat` で「約 N 個」に分割（-c copy）
    - `-segment_list_type ffconcat` により ffconcat フォーマットのプレイリストを生成
    - セグ単体再生の完全な独立性が必要なら、分割前に `-force_key_frames "expr:gte(t,n_forced*SEG)"`
      などでキーフレームを強制して再エンコードする
  - ffconcat から各セグメントの開始時刻を算出
  - メタ情報を workdir/meta.json に保存

ステップ2: encode
  - セグメントごとに映像のみ再エンコード（P 並列、各プロセス -threads 1）
  - ffconcat 連結を前提とするため PTS 補正は不要
  - レジューム: 完了TSがあればスキップ、中間TSがあれば再エンコードのみ

ステップ3: merge
  - 入力0: -f concat で encoded_concat/index.ffconcat（映像のみ）
  - demux 済みの音声/字幕を -itsoffset で同期付けして多重化（-c copy）
  - MP4 非対応ストリームがあれば MKV へ自動切替（出力ファイル名も変更）

依存: ffmpeg / ffprobe, Python 3.8+
"""

import re
from collections import defaultdict
from collections import deque  # 追加
from typing import Iterable, List, Optional, Sequence
from tqdm import tqdm          # 追加
import argparse
import asyncio
import json
import math
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path
from shlex import quote as shlex_quote
from shlex import split as shlex_split

def make_ffmpeg_log_sink(write_fn, print_every_n: Optional[int] = None):
    """
    同一行は1回だけ表示。print_every_n を指定すると n 回ごとに再掲。
    """
    seen = defaultdict(int)
    # ffmpeg のメモリアドレスなどをならして重複判定を安定化
    addr_re = re.compile(r'\b0x[0-9a-fA-F]+\b|\b[0-9A-Fa-f]{12,}\b')

    def sink(line: str):
        norm = addr_re.sub('<ptr>', line)
        seen[norm] += 1
        c = seen[norm]
        if c == 1:
            write_fn(line)
        elif print_every_n and c % print_every_n == 0:
            write_fn(f"{line}  (repeated x{c})")
        # それ以外は黙る

    return sink

# ---------------- 共通ユーティリティ ----------------

def which_or_die(name: str) -> str:
    p = shutil.which(name)
    if not p:
        print(f"ERROR: '{name}' が見つかりません。PATH を確認してください。", file=sys.stderr)
        sys.exit(2)
    return p

def ensure_dirs(*paths: Path) -> None:
    for p in paths:
        p.mkdir(parents=True, exist_ok=True)

def is_nonempty(p: Path) -> bool:
    try:
        return p.exists() and p.stat().st_size > 0
    except FileNotFoundError:
        return False

def limit_thread_env():
    env = os.environ.copy()
    for k in ("OMP_NUM_THREADS","OPENBLAS_NUM_THREADS","MKL_NUM_THREADS","NUMEXPR_NUM_THREADS","VECLIB_MAXIMUM_THREADS"):
        env[k] = "1"
    return env

def safe_float(value, default=None):
    """Convert *value* to ``float`` while tolerating ``None``/invalid input."""

    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default

def build_command_from_template(template: str, context: dict) -> List[str]:
    """Expand a template string into argv for a custom encoder command.

    Each context entry with key ``foo`` becomes both ``{foo}`` (raw string)
    and ``{foo_quoted}`` (shell-escaped) so users can choose whichever suits
    their command line syntax.
    """
    if not template:
        raise ValueError("encoder command template is empty")

    fmt_values = {}
    for key, value in context.items():
        if value is None:
            value_str = ""
        else:
            value_str = str(value)
        fmt_values[key] = value_str
        if not key.endswith("_quoted"):
            fmt_values[f"{key}_quoted"] = shlex_quote(value_str)

    try:
        filled = template.format_map(fmt_values)
    except KeyError as exc:
        missing = exc.args[0]
        raise KeyError(f"encoder command placeholder '{missing}' is not available") from exc

    if not filled.strip():
        raise ValueError("encoder command template expanded to an empty string")

    return shlex_split(filled)

def load_meta(workdir: Path) -> dict:
    meta_file = workdir / "meta.json"
    if not meta_file.exists():
        raise FileNotFoundError(f"メタ情報が見つかりません: {meta_file}\n先に `prep` を実行してください。")
    with open(meta_file, "rt", encoding="utf-8") as fp:
        return json.load(fp)

def save_meta(workdir: Path, meta: dict):
    with open(workdir / "meta.json", "wt", encoding="utf-8") as fp:
        json.dump(meta, fp, indent=2, ensure_ascii=False)

# ---------------- asyncio サブプロセス ----------------

async def run_proc(args, *, env=None, capture_stdout=False) -> str:
    """asyncio で外部コマンドを実行（ffmpeg/ffprobe は静かな出力に）。"""
    if isinstance(args, (list, tuple)):
        argv = list(args)
    else:
        argv = shlex_split(args)

    binname = Path(argv[0]).name.lower()
    if binname in ("ffmpeg", "ffprobe"):
        argv = [argv[0], "-hide_banner", "-loglevel", "error", *argv[1:]]

    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdout=asyncio.subprocess.PIPE if capture_stdout else None,
        stderr=asyncio.subprocess.PIPE if capture_stdout else None,
        env=env,
        start_new_session=True,
    )
    out_b, err_b = await proc.communicate()
    if proc.returncode != 0:
        msg = ""
        if err_b:
            try: msg = err_b.decode(errors="ignore")
            except Exception: msg = str(err_b)
        raise RuntimeError(f"command failed ({proc.returncode}): {' '.join(argv)}\n{msg}")
    if capture_stdout and out_b is not None:
        try: return out_b.decode()
        except Exception: return out_b.decode(errors="ignore")
    return ""

# ---------------- ストリーミング実行（ffmpegの警告をtqdmへ） ----------------
async def run_proc_stream(
    args, *, env=None, on_stderr_line=None, on_stdout_line=None,
    ffmpeg_level: str = "error", ffprobe_level: str = "error", nostats: bool = True
):
    """
    ffmpeg/ffprobe を非同期で実行し、stderr/stdoutを行単位でコールバックへ流す。
    - ffmpeg: -hide_banner -loglevel error を自動付与（error以上のみ）
    - ffprobe: -hide_banner -loglevel error を自動付与（JSON汚染回避）
    失敗時は RuntimeError を送出（stderr の末尾を含む）。
    """
    if isinstance(args, (list, tuple)):
        argv = list(args)
    else:
        argv = shlex_split(args)

    binname = Path(argv[0]).stem.lower()
    if binname in ("ffmpeg", "ffprobe"):
        if binname == "ffmpeg":
            pre = ["-hide_banner"]
            if nostats:
                pre += ["-nostats"]
            pre += ["-loglevel", ffmpeg_level]
        else:  # ffprobe
            pre = ["-hide_banner", "-loglevel", ffprobe_level]
        argv = [argv[0], *pre, *argv[1:]]

    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdout=asyncio.subprocess.PIPE if on_stdout_line else None,
        stderr=asyncio.subprocess.PIPE if on_stderr_line else None,
        env=env,
        start_new_session=True,
    )

    err_tail = deque(maxlen=50)
    async def _pump(stream, cb, keep_tail):
        if stream is None or cb is None:
            return
        while True:
            line = await stream.readline()
            if not line:
                break
            s = line.decode(errors="ignore").rstrip("\r\n")
            keep_tail.append(s)
            cb(s)

    tasks = []
    tasks.append(asyncio.create_task(_pump(proc.stderr, on_stderr_line, err_tail)))
    tasks.append(asyncio.create_task(_pump(proc.stdout, on_stdout_line, deque(maxlen=1))))

    rc = await proc.wait()
    await asyncio.gather(*tasks, return_exceptions=True)

    if rc != 0:
        tail = "\n".join(err_tail)
        raise RuntimeError(f"command failed ({rc}): {' '.join(argv)}\n{tail}")

# ---------------- ffprobe / ffmpeg ラッパ ----------------

async def probe_duration(ffprobe: str, input_path: Path) -> float:
    out = await run_proc([
        ffprobe, "-v", "error",
        "-show_entries", "format=duration", "-of", "json", str(input_path)
    ], capture_stdout=True)
    data = json.loads(out or "{}")
    dur = float(data.get("format", {}).get("duration", 0.0) or 0.0)
    if not math.isfinite(dur) or dur <= 0:
        raise RuntimeError("動画の長さを取得できませんでした。")
    return dur

async def probe_streams(ffprobe: str, input_path: Path):
    """ストリーム一覧と start_time を取得。"""
    out = await run_proc([
        ffprobe, "-v", "error", "-show_streams", "-of", "json", str(input_path)
    ], capture_stdout=True)
    data = json.loads(out or "{}")
    streams = data.get("streams", [])

    v_stream = None
    a_streams = []
    s_streams = []

    a_order = s_order = 0
    for st in streams:
        ctype = st.get("codec_type")
        if ctype == "video" and v_stream is None:
            v_stream = st
        elif ctype == "audio":
            st["_order"] = a_order; a_order += 1
            a_streams.append(st)
        elif ctype == "subtitle":
            st["_order"] = s_order; s_order += 1
            s_streams.append(st)

    if v_stream is None:
        raise RuntimeError("映像ストリームが見つかりません。")

    def f(x):
        try: return float(x)
        except Exception: return 0.0

    video_start = f(v_stream.get("start_time", 0.0))

    def to_track(st):
        tags = st.get("tags", {}) or {}
        return {
            "order": st.get("_order", 0),
            "index": st.get("index", 0),
            "codec_name": (st.get("codec_name") or "").lower(),
            "start_time": f(st.get("start_time", 0.0)),
            "language": tags.get("language"),
            "title": tags.get("title"),
        }

    audios = [to_track(st) for st in a_streams]
    subs   = [to_track(st) for st in s_streams]
    return video_start, audios, subs


# ---------------- ステップ1: 非ビデオ demux + ビデオ分割 ----------------

async def demux_one_track(ffmpeg: str, input_path: Path, kind: str, order: int,
                          out_file: Path, resume: bool, log_write=None):
    if resume and is_nonempty(out_file):
        (log_write or print)(f"[skip] demux {kind}{order:02d} ({out_file.name})")
        return
    part = out_file.with_suffix(out_file.suffix + ".part")
    if part.exists():
        try: part.unlink()
        except: pass
    mapspec = f"0:{'a' if kind=='a' else 's'}:{order}"
    cmd = [
        ffmpeg, "-y", "-threads", "1",
        "-i", str(input_path),
        "-map", mapspec,
        "-c", "copy",
        str(part)
    ]
    # ffmpegをerrorレベルでpipeし、tqdmへ
    await run_proc_stream(cmd, on_stderr_line=log_write)
    os.replace(part, out_file)
    (log_write or print)(f"[demx] {out_file.name}")

async def stage1_prep(args):
    ffmpeg  = which_or_die(args.ffmpeg)
    ffprobe = which_or_die(args.ffprobe)

    in_path = Path(args.input).resolve()
    if not in_path.exists():
        raise FileNotFoundError(f"入力が見つかりません: {in_path}")

    workdir = Path(args.workdir).resolve()
    seg_dir      = workdir / "original_concat"
    enc_dir      = workdir / "encoded_concat"
    enc_tmp_dir  = workdir / "encoded_tmp"
    demux_dir    = workdir / "demux"
    aud_dir      = demux_dir / "audio"
    sub_dir      = demux_dir / "subs"
    ensure_dirs(workdir, seg_dir, enc_dir, enc_tmp_dir, aud_dir, sub_dir)

    print("== [prep] 入力ストリーム解析 ...")
    video_start, a_raw, s_raw = await probe_streams(ffprobe, in_path)
    for a in a_raw: a["offset"] = (a["start_time"] or 0.0) - video_start
    for s in s_raw: s["offset"] = (s["start_time"] or 0.0) - video_start

    for a in a_raw:
        a["file"] = str((aud_dir / f"a{a['order']:02d}.mka").resolve())
    for s in s_raw:
        s["file"] = str((sub_dir / f"s{s['order']:02d}.mks").resolve())

    # demux（progress + quiet log）
    print("== [prep] 音声・字幕を demux（分割なし・copy） ...")
    from tqdm import tqdm
    demux_total = len(a_raw) + len(s_raw)
    if demux_total > 0:
        pbar = tqdm(total=demux_total, unit="trk", desc="Demux tracks", dynamic_ncols=True)
        fflog_sink = make_ffmpeg_log_sink(pbar.write)
        for a in a_raw:
            await demux_one_track(ffmpeg, in_path, "a", a["order"], Path(a["file"]), args.resume, log_write=fflog_sink)
            pbar.update(1)
        for s in s_raw:
            await demux_one_track(ffmpeg, in_path, "s", s["order"], Path(s["file"]), args.resume, log_write=fflog_sink)
            pbar.update(1)
        pbar.close()

    # ffconcat 分割（映像のみ）
    print("== [prep] 映像のみを ffconcat セグメントに分割（copy） ...")
    concat_index = seg_dir / "index.ffconcat"
    duration = await probe_duration(ffprobe, in_path)
    seg_time = float(args.segment_time) if (args.segment_time and args.segment_time>0) else max(0.5, duration / max(1, args.num_segments))
    if args.resegment and concat_index.exists():
        shutil.rmtree(seg_dir, ignore_errors=True)
        seg_dir.mkdir(parents=True, exist_ok=True)

    split_bar = tqdm(total=1, unit="task", desc="Segment split (video)", dynamic_ncols=True)
    split_sink = make_ffmpeg_log_sink(split_bar.write)
    if not concat_index.exists():
        await segment_video_ffconcat(ffmpeg, in_path, seg_dir, seg_time, log_write=split_sink)
        split_bar.update(1)
    else:
        split_bar.write("   既存の分割を再利用します。")
        split_bar.update(1)
    split_bar.close()

    segs = normalize_segments(parse_ffconcat_for_offsets(concat_index, ffprobe=ffprobe))

    if not (enc_dir / "index.ffconcat").exists():
        shutil.copy2(concat_index, enc_dir / "index.ffconcat")

    meta = {
        "input": str(in_path),
        "workdir": str(workdir),
        "video_start": video_start,
        "segment_time": seg_time,
        "segments": segs,
        "audios": a_raw,
        "subs": s_raw,
        "ffmpeg": ffmpeg,
        "ffprobe": ffprobe,
    }
    save_meta(workdir, meta)
    print("== [prep] 完了。メタ情報を保存:", workdir / "meta.json")

# ---------------- ステップ2: ビデオ再エンコード ----------------

async def encode_segment_resumable_async(
    ffmpeg: str, ffprobe: str,
    in_ts: Path, out_ts: Path, tmp_ts: Path, offset_sec: float,
    vcodec: str, vopts: str,
    keep_tmp_final: bool, resume: bool,
    log_write=None,   # ← 追加: tqdm.write を渡す
    *,
    encoder_cmd: Optional[str] = None,
    segment_index: Optional[int] = None,
):
    env = limit_thread_env()
    out_part = out_ts.with_suffix(out_ts.suffix + ".part")
    tmp_part = tmp_ts.with_suffix(tmp_ts.suffix + ".part")

    def _log(msg):
        if log_write:
            log_write(msg)
        else:
            print(msg)

    # 完了済み？
    if resume and is_nonempty(out_ts):
        _log(f"[skip] {out_ts.name}")
        return "skip_done"

    # .part は破棄
    if out_part.exists():
        try: out_part.unlink()
        except: pass

    have_tmp = resume and is_nonempty(tmp_ts)

    # (1) encode（映像のみ）
    if not have_tmp:
        if tmp_part.exists():
            try: tmp_part.unlink()
            except: pass
        if encoder_cmd:
            seg_name = in_ts.name
            seg_stem = Path(seg_name).stem
            workdir_path = tmp_ts.parents[1] if len(tmp_ts.parents) > 1 else tmp_ts.parent
            context = {
                "input": in_ts,
                "input_name": seg_name,
                "input_dir": in_ts.parent,
                "input_stem": seg_stem,
                "output": tmp_part,
                "output_name": tmp_part.name,
                "output_dir": tmp_part.parent,
                "output_final": tmp_ts,
                "tmp": tmp_ts,
                "tmp_name": tmp_ts.name,
                "tmp_dir": tmp_ts.parent,
                "encoded": out_ts,
                "encoded_name": out_ts.name,
                "encoded_dir": out_ts.parent,
                "workdir": workdir_path,
                "offset": f"{offset_sec:.6f}",
                "offset_seconds": f"{offset_sec:.6f}",
                "offset_ms": f"{offset_sec * 1000.0:.3f}",
                "segment_offset": f"{offset_sec:.6f}",
                "segment_offset_seconds": f"{offset_sec:.6f}",
                "segment_offset_ms": f"{offset_sec * 1000.0:.3f}",
                "segment": seg_name,
                "segment_name": seg_name,
                "segment_stem": seg_stem,
                "segment_index": segment_index if segment_index is not None else "",
                "segment_index1": (segment_index + 1) if segment_index is not None else "",
                "index": segment_index if segment_index is not None else "",
                "index1": (segment_index + 1) if segment_index is not None else "",
                "vcodec": vcodec,
                "vopts": vopts,
                "ffmpeg": ffmpeg,
                "ffprobe": ffprobe,
            }
            try:
                cmd1 = build_command_from_template(encoder_cmd, context)
            except Exception as exc:
                raise RuntimeError(f"カスタムエンコーダーコマンドの構築に失敗しました: {exc}") from exc
            await run_proc_stream(cmd1, env=env, on_stderr_line=log_write, on_stdout_line=log_write)
        else:
            vopts_args = shlex_split(vopts) if vopts else []
            if (vcodec or "").lower() == "libx264":
                try:
                    x264_idx = next(i for i, opt in enumerate(vopts_args) if opt == "-x264-params")
                except StopIteration:
                    vopts_args += ["-x264-params", "threads=1"]
                else:
                    val_idx = x264_idx + 1
                    if val_idx >= len(vopts_args):
                        vopts_args.append("threads=1")
                    else:
                        params_val = vopts_args[val_idx] or ""
                        params = [p for p in params_val.split(":") if p]
                        replaced = False
                        for j, item in enumerate(params):
                            if item.startswith("threads="):
                                params[j] = "threads=1"
                                replaced = True
                                break
                        if not replaced:
                            params.append("threads=1")
                        vopts_args[val_idx] = ":".join(params)
            cmd1 = [
                ffmpeg, "-y", "-threads", "1",
                "-i", str(in_ts),
                "-map", "0:v:0",
                "-an", "-sn",
                "-c:v", vcodec, *vopts_args,
                "-f", "mpegts", str(tmp_part)
            ]
            # ffmpegのwarningのみをpipeで受けてtqdmへ
            await run_proc_stream(cmd1, env=env, on_stderr_line=log_write)

        if tmp_part.exists():
            os.replace(tmp_part, tmp_ts)
        elif not is_nonempty(tmp_ts):
            raise FileNotFoundError(f"カスタムエンコーダーが出力を生成しませんでした: {tmp_ts}")
        # _log(f"[enc ] {tmp_ts.name}")

    if not is_nonempty(tmp_ts):
        raise FileNotFoundError(f"再エンコード結果が見つかりません: {tmp_ts}")

    if keep_tmp_final:
        shutil.copy2(tmp_ts, out_part)
    else:
        os.replace(tmp_ts, out_part)

    os.replace(out_part, out_ts)
    # _log(f"[done] {out_ts.name}")

    return "done"

async def stage2_encode(args):
    workdir = Path(args.workdir).resolve()
    meta = load_meta(workdir)
    encoder_cmd = getattr(args, "encoder_cmd", None)

    ffmpeg  = which_or_die(meta.get("ffmpeg")  or args.ffmpeg)
    ffprobe = which_or_die(meta.get("ffprobe") or args.ffprobe)

    seg_dir = workdir / "original_concat"
    enc_dir = workdir / "encoded_concat"
    tmp_dir = workdir / "encoded_tmp"
    ensure_dirs(enc_dir, tmp_dir)

    # ffconcat → segs 再取得（meta が古い場合に備えて）
    concat_index = seg_dir / "index.ffconcat"
    if not concat_index.exists():
        raise FileNotFoundError(f"ffconcat プレイリストが見つかりません: {concat_index}\n先に `prep` を実行してください。")
    segs = normalize_segments(parse_ffconcat_for_offsets(concat_index, ffprobe=ffprobe))

    encoder_meta = meta.setdefault("encoder", {})
    encoder_meta["vcodec"] = args.vcodec
    encoder_meta["vopts"] = args.vopts
    if encoder_cmd:
        encoder_meta["command"] = encoder_cmd
    else:
        encoder_meta.pop("command", None)
    save_meta(workdir, meta)

    # encoded 側 ffconcat を用意
    enc_index = enc_dir / "index.ffconcat"
    if not enc_index.exists():
        shutil.copy2(concat_index, enc_index)

    # 既にできているセグメント数（resume をバーに反映）
    total = len(segs)
    already = sum(1 for seg in segs if is_nonempty(enc_dir / seg["file"]))
    todo = [
        (idx, seg["file"], seg.get("start", 0.0))
        for idx, seg in enumerate(segs)
        if not is_nonempty(enc_dir / seg["file"])
    ]

    # SIGINT/SIGTERM: 新規投入停止
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    sem = asyncio.Semaphore(max(1, args.parallel))

    # 進捗バー
    pbar = tqdm(total=total, initial=already, unit="seg", desc="Encoding segments", dynamic_ncols=True)
    pbar.write(f"== [encode] 映像を並列エンコード開始 (P={args.parallel}) ...")
    if encoder_cmd:
        pbar.write("   カスタムエンコーダーコマンドを使用します。")

    fflog_sink = make_ffmpeg_log_sink(pbar.write)  # 1回だけ表示

    async def worker(seg_index: int, segfn: str, pos: float):
        in_ts  = seg_dir / segfn
        out_ts = enc_dir / segfn
        tmp_ts = tmp_dir / (Path(segfn).stem + ".tmp.ts")
        if not in_ts.exists():
            pbar.write(f"[error] セグメントが見つかりません: {in_ts}")
            return
        async with sem:
            status = await encode_segment_resumable_async(
                ffmpeg=ffmpeg, ffprobe=ffprobe,
                in_ts=in_ts, out_ts=out_ts, tmp_ts=tmp_ts, offset_sec=pos,
                vcodec=args.vcodec, vopts=args.vopts,
                keep_tmp_final=args.keep_temp, resume=args.resume,
                log_write=fflog_sink,  # ← ここ
                encoder_cmd=encoder_cmd,
                segment_index=seg_index,
            )
            if status == "done":
                pbar.update(1)

    # 起動
    pending = set()
    it = iter(todo)
    try:
        while len(pending) < args.parallel:
            idx, fn, pos = next(it)
            pending.add(asyncio.create_task(worker(idx, fn, pos)))
    except StopIteration:
        pass

    while pending:
        done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
        if stop_event.is_set():
            # 中断要求が来たら新規投入しない
            continue
        try:
            while len(pending) < args.parallel:
                idx, fn, pos = next(it)
                pending.add(asyncio.create_task(worker(idx, fn, pos)))
        except StopIteration:
            pass

    pbar.write("== [encode] 完了")
    pbar.close()

# ---------------- ステップ3: 統合 ----------------

def mp4_compatible(audios, subs):
    mp4_audio_ok = {"aac", "mp3", "alac"}  # 安全側
    if any((a.get("codec_name","") or "").lower() not in mp4_audio_ok for a in audios):
        return False
    if any((s.get("codec_name","") or "").lower() != "mov_text" for s in subs):
        return False
    return True

async def stage3_merge(args):
    workdir = Path(args.workdir).resolve()
    meta = load_meta(workdir)

    ffmpeg  = which_or_die(meta.get("ffmpeg")  or args.ffmpeg)
    ffprobe = which_or_die(meta.get("ffprobe") or args.ffprobe)

    enc_dir = workdir / "encoded_concat"
    concat_index = enc_dir / "index.ffconcat"
    if not concat_index.exists():
        raise FileNotFoundError(f"エンコード済み ffconcat プレイリストが見つかりません: {concat_index}\n`encode` を先に実行してください。")

    segs = normalize_segments(meta.get("segments") or [])
    if not segs:
        segs = normalize_segments(parse_ffconcat_for_offsets(workdir / "original_concat" / "index.ffconcat", ffprobe=ffprobe))
    need = len(segs)
    have = sum(1 for seg in segs if is_nonempty(enc_dir / seg["file"]))
    if have < need and not args.merge_incomplete:
        raise RuntimeError(f"まだ {need-have}/{need} セグメントが未完了です。統合を保留します。")

    out_path = Path(args.output).resolve()
    container = (args.container or out_path.suffix.lstrip(".") or "mkv").lower()
    muxer_aliases = {
        # Windows builds (notably gyan.dev) do not accept "-f mkv" and expect
        # the canonical muxer name instead.
        "mkv": "matroska",
        "mka": "matroska",
        "mk3d": "matroska",
        "mks": "matroska",
    }
    if container == "mp4" and not mp4_compatible(meta.get("audios", []), meta.get("subs", [])):
        print("info: MP4 非対応ストリームを検出したため MKV に切替えます。", file=sys.stderr)
        container = "mkv"
        if out_path.suffix.lower() != ".mkv":
            new_out = out_path.with_suffix(".mkv")
            print(f"info: 出力ファイル名を {out_path.name} → {new_out.name} に変更します。", file=sys.stderr)
            out_path = new_out

    index = str(concat_index)
    cmd = [ffmpeg, "-y", "-threads", "1", "-f", "concat", "-safe", "0", "-i", index]

    audios = meta.get("audios", [])
    subs   = meta.get("subs", [])
    cmd += ["-map", "0:v:0"]
    inp_idx = 1
    a_out_idx = 0
    for a in audios:
        cmd += ["-itsoffset", f"{float(a.get('offset', 0.0) or 0.0):.6f}", "-i", str(a["file"])]
        cmd += ["-map", f"{inp_idx}:a:0"]
        if a.get("language"):
            cmd += ["-metadata:s:a:"+str(a_out_idx), f"language={a['language']}"]
        if a.get("title"):
            cmd += ["-metadata:s:a:"+str(a_out_idx), f"title={a['title']}"]
        inp_idx += 1
        a_out_idx += 1

    s_out_idx = 0
    for s in subs:
        cmd += ["-itsoffset", f"{float(s.get('offset', 0.0) or 0.0):.6f}", "-i", str(s["file"])]
        cmd += ["-map", f"{inp_idx}:s:0"]
        if s.get("language"):
            cmd += ["-metadata:s:s:"+str(s_out_idx), f"language={s['language']}"]
        if s.get("title"):
            cmd += ["-metadata:s:s:"+str(s_out_idx), f"title={s['title']}"]
        inp_idx += 1
        s_out_idx += 1

    cmd += ["-c", "copy"]
    if container == "mp4":
        def _needs_adtstoasc(track: dict) -> bool:
            suffix = Path(str(track.get("file", ""))).suffix.lower()
            return suffix in {".ts", ".aac", ".adts"}

        for i, a in enumerate(audios):
            if (a.get("codec_name","") or "").lower() == "aac" and _needs_adtstoasc(a):
                cmd += ["-bsf:a:"+str(i), "aac_adtstoasc"]
        cmd += ["-movflags", "+faststart"]

    # .part を拡張子の前へ
    out_part = out_path.with_name(out_path.stem + ".part" + out_path.suffix)
    if out_part.exists():
        try: out_part.unlink()
        except: pass

    # フォーマットを明示（ffmpeg の muxer 名に正規化）
    muxer_name = muxer_aliases.get(container, container) if container else ""
    if muxer_name:
        cmd += ["-f", muxer_name]
    cmd += [str(out_part)]

    from tqdm import tqdm
    pbar = tqdm(total=1, unit="task", desc="Merging", dynamic_ncols=True)
    sink = make_ffmpeg_log_sink(pbar.write)
    pbar.write("== [merge] 統合を開始 ...")
    await run_proc_stream(cmd, on_stderr_line=sink)
    os.replace(out_part, out_path)
    pbar.write(f"== [merge] 完了: {out_path}")
    pbar.update(1)
    pbar.close()

# ---------------- all（3ステップ順次実行） ----------------

async def stage_all(args):
    # prep
    prep_args = argparse.Namespace(
        input=args.input, workdir=args.workdir, num_segments=args.num_segments,
        segment_time=args.segment_time, resume=args.resume, resegment=args.resegment,
        ffmpeg=args.ffmpeg, ffprobe=args.ffprobe
    )
    await stage1_prep(prep_args)

    # encode
    enc_args = argparse.Namespace(
        workdir=args.workdir, parallel=args.parallel, vcodec=args.vcodec,
        vopts=args.vopts, keep_temp=args.keep_temp, resume=args.resume,
        ffmpeg=args.ffmpeg, ffprobe=args.ffprobe, encoder_cmd=args.encoder_cmd
    )
    await stage2_encode(enc_args)

    # merge
    mrg_args = argparse.Namespace(
        workdir=args.workdir, output=args.output, container=args.container,
        merge_incomplete=args.merge_incomplete, ffmpeg=args.ffmpeg
    )
    await stage3_merge(mrg_args)

# ---------------- CLI ----------------

def build_parser():
    p = argparse.ArgumentParser(
        description="3ステップ分離: (1)非ビデオ分離+ビデオ分割 → (2)ビデオ再エンコード → (3)統合（asyncio・各ffmpegは1スレッド）"
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    # 共通
    p.add_argument("--ffmpeg",  default="ffmpeg")
    p.add_argument("--ffprobe", default="ffprobe")

    # prep
    sp = sub.add_parser("prep", help="非ビデオ分離 + ビデオ分割")
    sp.add_argument("-i","--input", required=True, help="入力動画")
    sp.add_argument("-w","--workdir", required=True, help="作業ディレクトリ")
    sp.add_argument("-n","--num-segments", type=int, default=100, help="目標セグメント数（既定100）")
    sp.add_argument("--segment-time", type=float, default=None, help="セグメント長（秒）。未指定は duration/N")
    sp.add_argument("--resume", action="store_true", default=True, help=argparse.SUPPRESS)  # 既定ON
    sp.add_argument("--no-resume", dest="resume", action="store_false", help="既存 demux/分割を無視して作り直し")
    sp.add_argument("--resegment", action="store_true", help="ffconcat セグメントを作り直す")
    sp.set_defaults(func=stage1_prep)

    # encode
    se = sub.add_parser("encode", help="ビデオ再エンコード（並列P）")
    se.add_argument("-w","--workdir", required=True, help="作業ディレクトリ（prep 済み想定）")
    se.add_argument("-p","--parallel", type=int, default=max(1, (os.cpu_count() or 4)//2), help="同時実行プロセス数 P")
    se.add_argument("--vcodec", default="libx264", help="映像コーデック（libx264, h264_nvenc など）")
    se.add_argument("--vopts",  default="-crf 23 -preset medium", help='映像オプション（例: "-crf 20 -preset slow"）')
    se.add_argument(
        "--encoder-cmd",
        default=None,
        help="カスタムエンコーダーコマンド（{input}/{output} 等のプレースホルダー利用可。{input_quoted} なども利用可能）",
    )
    se.add_argument("--keep-temp", action="store_true", help="encoded_tmp/*.tmp.ts を残す")
    se.add_argument("--resume", action="store_true", default=True, help=argparse.SUPPRESS)
    se.add_argument("--no-resume", dest="resume", action="store_false", help="既存成果物を無視して再エンコード")
    se.set_defaults(func=stage2_encode)

    # merge
    sm = sub.add_parser("merge", help="統合（ffconcat映像 + demux音声/字幕）")
    sm.add_argument("-w","--workdir", required=True, help="作業ディレクトリ（prep/encode 済み想定）")
    sm.add_argument("-o","--output", required=True, help="出力ファイル（推奨: .mkv）")
    sm.add_argument("--container", choices=["mp4","mkv","ts"], default=None, help="希望コンテナ（未指定は拡張子から）")
    sm.add_argument("--merge-incomplete", action="store_true", help="未完成でも結合を試みる（通常は非推奨）")
    sm.set_defaults(func=stage3_merge)

    # all
    sa = sub.add_parser("all", help="3ステップを順次実行")
    sa.add_argument("-i","--input", required=True, help="入力動画")
    sa.add_argument("-o","--output", required=True, help="出力ファイル")
    sa.add_argument("-w","--workdir", required=True, help="作業ディレクトリ")
    sa.add_argument("-n","--num-segments", type=int, default=100)
    sa.add_argument("-p","--parallel", type=int, default=max(1, (os.cpu_count() or 4)//2))
    sa.add_argument("--segment-time", type=float, default=None)
    sa.add_argument("--vcodec", default="libx264")
    sa.add_argument("--vopts",  default="-crf 23 -preset medium")
    sa.add_argument(
        "--encoder-cmd",
        default=None,
        help="カスタムエンコーダーコマンド（{input}/{output} 等のプレースホルダー利用可。{input_quoted} なども利用可能）",
    )
    sa.add_argument("--container", choices=["mp4","mkv","ts"], default=None)
    sa.add_argument("--keep-temp", action="store_true")
    sa.add_argument("--merge-incomplete", action="store_true")
    sa.add_argument("--resume", action="store_true", default=True, help=argparse.SUPPRESS)
    sa.add_argument("--no-resume", dest="resume", action="store_false")
    sa.add_argument("--resegment", action="store_true")
    sa.set_defaults(func=stage_all)

    return p

def main():
    parser = build_parser()
    args = parser.parse_args()
    try:
        asyncio.run(args.func(args))
    except KeyboardInterrupt:
        print("\n中断を受け取りました。次回の再実行でレジュームされます。", file=sys.stderr)

if __name__ == "__main__":
    main()
async def segment_video_ffconcat(ffmpeg: str, input_path: Path, seg_dir: Path,
                                 target_seg_time: float, log_write=None):
    segpat = str(seg_dir / "%05d.ts")
    ffconcat = str(seg_dir / "index.ffconcat")
    await run_proc_stream([
        ffmpeg, "-y",
        "-threads", "1",
        "-i", str(input_path),
        "-map", "0:v:0",
        "-an", "-sn",
        "-c", "copy",
        "-f", "segment",
        "-segment_time", f"{target_seg_time:.6f}",
        "-segment_list_type", "ffconcat",
        "-segment_list", ffconcat,
        "-segment_format", "mpegts",
        "-reset_timestamps", "1",
        segpat,
    ], on_stderr_line=log_write)

def parse_ffconcat_for_offsets(ffconcat_path: Path, *, ffprobe: Optional[str] = None):
    entries = []
    cur: Optional[dict] = None

    with open(ffconcat_path, "rt", encoding="utf-8") as fp:
        for raw_line in fp:
            line = raw_line.strip()
            if not line or line.startswith("#") or line.startswith(";"):
                continue
            key, _, rest = line.partition(" ")
            key = key.strip().lower()
            rest = rest.strip()
            if key == "ffconcat":
                continue
            if key == "file":
                values = shlex_split(rest) if rest else []
                if not values:
                    raise RuntimeError("ffconcat の file 行を解釈できませんでした。")
                cur = {"file": values[0]}
                entries.append(cur)
            elif key in {"duration", "inpoint", "outpoint"}:
                if cur is None:
                    raise RuntimeError(f"{key} 行の位置が不正です。")
                values = shlex_split(rest) if rest else []
                if not values:
                    continue
                cur[key] = safe_float(values[0])
            else:
                continue

    if not entries:
        return []

    has_duration = any("duration" in e for e in entries)
    has_inout = any("inpoint" in e or "outpoint" in e for e in entries)
    segs: List[dict] = []

    if has_duration or has_inout:
        pos = 0.0
        for entry in entries:
            dur = None
            if entry.get("duration") is not None:
                dur = safe_float(entry.get("duration"), 0.0) or 0.0
            elif entry.get("outpoint") is not None:
                inpoint = safe_float(entry.get("inpoint"), 0.0) or 0.0
                dur = safe_float(entry.get("outpoint"), 0.0) or 0.0
                dur = max(0.0, dur - inpoint)
            segs.append({
                "file": entry["file"],
                "start": pos,
                "duration": dur,
            })
            if dur is not None:
                pos += dur
        return segs

    if ffprobe:
        try:
            seg_dir = ffconcat_path.parent

            def _probe_first_pts(seg_uri: str) -> float:
                if "://" in seg_uri:
                    raise RuntimeError("非ローカルパスはサポートされていません")
                uri_path = Path(seg_uri)
                seg_path = uri_path if uri_path.is_absolute() else (seg_dir / uri_path)
                if not seg_path.exists():
                    raise FileNotFoundError(f"セグメントが見つかりません: {seg_path}")
                cmd = [
                    ffprobe,
                    "-v",
                    "error",
                    "-select_streams",
                    "v:0",
                    "-read_intervals",
                    "%+#1",
                    "-show_packets",
                    "-show_entries",
                    "packet=pts_time",
                    "-of",
                    "csv=p=0",
                    str(seg_path),
                ]
                proc = subprocess.run(
                    cmd,
                    check=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                for ln in proc.stdout.splitlines():
                    s = ln.strip()
                    if not s or s == "N/A":
                        continue
                    return float(s)
                raise RuntimeError("PTS を取得できませんでした")

            pts_entries = [(entry["file"], _probe_first_pts(entry["file"])) for entry in entries]
            if pts_entries:
                base = pts_entries[0][1]
                for entry, (_, pts) in zip(entries, pts_entries):
                    offset = pts - base
                    if offset < 0 and abs(offset) < 1e-6:
                        offset = 0.0
                    segs.append({
                        "file": entry["file"],
                        "start": offset,
                        "duration": entry.get("duration"),
                    })
                return segs
        except Exception:
            pass

    pos = 0.0
    for entry in entries:
        dur = safe_float(entry.get("duration"), None)
        segs.append({
            "file": entry["file"],
            "start": pos,
            "duration": dur,
        })
        if dur is not None:
            pos += dur
    return segs

def normalize_segments(segs: Iterable[Sequence]) -> List[dict]:
    """Normalize various segment entry formats into dicts."""

    normalized: List[dict] = []
    for entry in segs or []:
        if isinstance(entry, dict):
            file_name = entry.get("file") or entry.get("uri") or ""
            start = safe_float(entry.get("start"), 0.0) or 0.0
            duration = safe_float(entry.get("duration"), None)
        elif isinstance(entry, (list, tuple)):
            file_name = entry[0] if entry else ""
            start = safe_float(entry[1] if len(entry) > 1 else 0.0, 0.0) or 0.0
            duration = safe_float(entry[2] if len(entry) > 2 else None, None)
        else:
            file_name = str(entry)
            start = 0.0
            duration = None
        normalized.append({
            "file": file_name,
            "start": start,
            "duration": duration,
        })
    return normalized
