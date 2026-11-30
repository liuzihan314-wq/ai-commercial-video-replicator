#!/usr/bin/env python3
"""
视频质检与前后处理工具（依赖本机 ffmpeg / ffprobe）：
  1. compare : 原片与成片各均匀抽 6 帧，拼成「上原片、下成片」对比长图用于 AI 审片验收
  2. mute    : 去除参考视频音轨（可选裁切时长 <=10s），防 Gemini API 上传带音轨被拒
  3. mux     : 将原片音轨回配到无声成片中
  4. trim    : 按 veo-video-director 规范裁掉首尾畸变帧（默认首尾各 12 帧）
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path


def run_cmd(cmd: list[str]) -> str:
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"命令执行失败 ({proc.returncode}): {' '.join(cmd)}\n{proc.stderr.strip()}")
    return proc.stdout


def probe_video(video_path: Path) -> dict:
    out = run_cmd([
        "ffprobe", "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=width,height,r_frame_rate,duration",
        "-show_entries", "format=duration,size",
        "-of", "json",
        str(video_path),
    ])
    data = json.loads(out)
    stream = (data.get("streams") or [{}])[0]
    fmt = data.get("format") or {}
    duration = float(stream.get("duration") or fmt.get("duration") or 0)
    fps_str = stream.get("r_frame_rate") or "24/1"
    num, _, den = fps_str.partition("/")
    fps = float(num) / float(den) if den and float(den) != 0 else float(num or 24)
    return {
        "width": int(stream.get("width") or 0),
        "height": int(stream.get("height") or 0),
        "duration": duration,
        "fps": fps,
        "size": int(fmt.get("size") or 0),
    }


def cmd_compare(args: argparse.Namespace) -> dict:
    src = Path(args.source).resolve()
    gen = Path(args.generated).resolve()
    out = Path(args.output).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)

    n = args.frames
    tile_w = args.tile_width
    s_info = probe_video(src)
    g_info = probe_video(gen)
    if s_info["duration"] <= 0 or g_info["duration"] <= 0:
        raise ValueError("原片或成片时长无效，无法抽帧对比")

    s_fps = n / s_info["duration"]
    g_fps = n / g_info["duration"]

    # 上排原片 6 帧，下排成片 6 帧，统一等比缩放到相同宽度并上下堆叠
    filter_complex = (
        f"[0:v]fps={s_fps:.6f},scale={tile_w}:-2:flags=lanczos,tile={n}x1:padding=4:color=black[top];"
        f"[1:v]fps={g_fps:.6f},scale={tile_w}:-2:flags=lanczos,tile={n}x1:padding=4:color=black[bot];"
        f"[top][bot]vstack=inputs=2[out]"
    )
    run_cmd([
        "ffmpeg", "-y", "-v", "error",
        "-i", str(src),
        "-i", str(gen),
        "-filter_complex", filter_complex,
        "-map", "[out]",
        "-frames:v", "1",
        "-q:v", "2",
        str(out),
    ])
    return {
        "status": "ok",
        "command": "compare",
        "output": str(out),
        "source_info": s_info,
        "generated_info": g_info,
        "frames_per_row": n,
    }


def cmd_mute(args: argparse.Namespace) -> dict:
    inp = Path(args.input).resolve()
    out = Path(args.output).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(inp), "-an"]
    if args.max_seconds and args.max_seconds > 0:
        cmd += ["-t", str(args.max_seconds)]
    cmd += ["-c:v", "copy", str(out)]
    run_cmd(cmd)
    return {"status": "ok", "command": "mute", "output": str(out)}


def cmd_mux(args: argparse.Namespace) -> dict:
    vid = Path(args.video).resolve()
    aud = Path(args.audio_from).resolve()
    out = Path(args.output).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    run_cmd([
        "ffmpeg", "-y", "-v", "error",
        "-i", str(vid),
        "-i", str(aud),
        "-map", "0:v:0",
        "-map", "1:a:0?",
        "-c:v", "copy",
        "-c:a", "aac",
        "-shortest",
        str(out),
    ])
    return {"status": "ok", "command": "mux", "output": str(out)}


def cmd_trim(args: argparse.Namespace) -> dict:
    inp = Path(args.input).resolve()
    out = Path(args.output).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    info = probe_video(inp)
    fps = info["fps"] or 24.0
    cut_sec = args.cut_frames / fps
    new_dur = info["duration"] - 2 * cut_sec
    if new_dur <= 0.5:
        raise ValueError(f"视频太短 ({info['duration']:.2f}s)，无法首尾各裁 {args.cut_frames} 帧")
    run_cmd([
        "ffmpeg", "-y", "-v", "error",
        "-ss", f"{cut_sec:.4f}",
        "-i", str(inp),
        "-t", f"{new_dur:.4f}",
        "-c:v", "libx264", "-crf", "18", "-preset", "fast",
        "-c:a", "aac",
        str(out),
    ])
    return {
        "status": "ok",
        "command": "trim",
        "output": str(out),
        "cut_frames_each_end": args.cut_frames,
        "new_duration_seconds": round(new_dur, 2),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="爆款复刻视频质检与 ffmpeg 前后处理工具")
    sub = parser.add_subparsers(dest="subcmd", required=True)

    p_cmp = sub.add_parser("compare", help="原片与成片各抽 N 帧生成上下对比图")
    p_cmp.add_argument("--source", required=True, help="原片路径")
    p_cmp.add_argument("--generated", required=True, help="成片路径")
    p_cmp.add_argument("--output", required=True, help="输出对比图路径 (.jpg/.png)")
    p_cmp.add_argument("--frames", type=int, default=6, help="每排抽帧数，默认 6")
    p_cmp.add_argument("--tile-width", type=int, default=320, help="单帧宽度，默认 320")
    p_cmp.set_defaults(func=cmd_compare)

    p_mute = sub.add_parser("mute", help="剥离参考视频音轨（可选限制时长）")
    p_mute.add_argument("--input", required=True)
    p_mute.add_argument("--output", required=True)
    p_mute.add_argument("--max-seconds", type=float, default=0)
    p_mute.set_defaults(func=cmd_mute)

    p_mux = sub.add_parser("mux", help="将原片音轨回配到无声成片")
    p_mux.add_argument("--video", required=True)
    p_mux.add_argument("--audio-from", required=True)
    p_mux.add_argument("--output", required=True)
    p_mux.set_defaults(func=cmd_mux)

    p_trim = sub.add_parser("trim", help="裁掉首尾畸变帧（默认各 12 帧）")
    p_trim.add_argument("--input", required=True)
    p_trim.add_argument("--output", required=True)
    p_trim.add_argument("--cut-frames", type=int, default=12)
    p_trim.set_defaults(func=cmd_trim)

    args = parser.parse_args()
    res = args.func(args)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(1)
