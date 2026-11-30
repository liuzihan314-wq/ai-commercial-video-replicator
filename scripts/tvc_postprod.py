#!/usr/bin/env python3
"""
半自动一键后期封装：纯 BGM + TVC 胶片调色 + 故事字幕（零第三方依赖）。

能力：
  1. 自动扫描任务目录有序分段视频（01_shot1.mp4 ...），掐头去尾后拼接，保留各镜原生环境音。
  2. 检测到干净纯 BGM 时按 1.0 : bgm_volume 柔和混音，末尾 1.0s 淡出，alimiter 防削波。
  3. 内置 none / tvc_film / warm_forest 三档调色预设（仅 ffmpeg 滤镜，不叠加任何文字水印）。
  4. 指定 lang 时调用 subtitle_artist 生成 ASS 并烧录双语故事字幕。
  5. 可选把本次渲染规格幂等追加到 qc_report.md，不覆盖已有质检内容。

用法：
    python scripts/tvc_postprod.py render --task-dir examples/taofeng_demo \\
        --preset tvc_film --lang zh --out-dir .tmp/postprod
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import subtitle_artist  # noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SUBTITLE_FALLBACK = PROJECT_ROOT / "assets" / "subtitles" / "taofeng_haifeng.json"
VALID_LANGS = ("zh", "th", "vi", "id")
AUDIO_EXTS = (".mp3", ".m4a", ".wav", ".aac", ".flac", ".ogg")

# 仅画面调色，严禁任何 drawtext / 片名 / 水印叠字。
COLOR_PRESETS: dict[str, str] = {
    "none": "",
    "tvc_film": "eq=contrast=0.88:saturation=0.82:brightness=0.01",
    "warm_forest": (
        "eq=contrast=0.94:brightness=0.012:saturation=0.86:gamma_r=1.03:gamma_b=0.98,"
        "colorbalance=rs=0.02:gs=0.005:bs=-0.02"
    ),
}

QC_MARKER_START = "<!-- tvc_postprod:start -->"
QC_MARKER_END = "<!-- tvc_postprod:end -->"


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------

def _ffmpeg_bin() -> str:
    return os.environ.get("FFMPEG_BIN", "ffmpeg")


def _ffprobe_bin() -> str:
    return os.environ.get("FFPROBE_BIN", "ffprobe")


def _run(cmd: list[str], *, hint: str, timeout: float = 300.0) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(f"找不到 {hint}，请先安装并加入 PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"{hint} 执行超时（{timeout:.0f}s）") from exc


def probe_media(path: Path | str) -> dict:
    """读取首条视频流的分辨率、帧率与总时长。"""
    proc = _run(
        [
            _ffprobe_bin(), "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "stream=width,height,r_frame_rate:format=duration",
            "-of", "json",
            str(path),
        ],
        hint="ffprobe",
        timeout=60,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe 读取失败（{Path(path).name}）：{proc.stderr.strip()[:500]}")
    try:
        data = json.loads(proc.stdout or "{}")
        stream = (data.get("streams") or [{}])[0]
        fmt = data.get("format") or {}
        duration = float(stream.get("duration") or fmt.get("duration") or 0.0)
        num, _, den = str(stream.get("r_frame_rate") or "24/1").partition("/")
        fps = float(num) / float(den) if den and float(den) != 0 else float(num or 24)
        width, height = int(stream.get("width") or 0), int(stream.get("height") or 0)
    except (ValueError, IndexError, TypeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"无法解析 ffprobe 输出（{Path(path).name}）") from exc
    if width <= 0 or height <= 0 or duration <= 0:
        raise RuntimeError(f"视频参数无效（{Path(path).name}）：{width}x{height}, {duration}s")
    return {"width": width, "height": height, "fps": fps or 24.0, "duration": duration}


def has_audio(path: Path | str) -> bool:
    proc = _run(
        [
            _ffprobe_bin(), "-v", "error",
            "-select_streams", "a:0",
            "-show_entries", "stream=index",
            "-of", "csv=p=0",
            str(path),
        ],
        hint="ffprobe",
        timeout=30,
    )
    return proc.returncode == 0 and bool(proc.stdout.strip())


def _videos_dir(task_dir: Path) -> Path:
    """返回生成视频目录，优先新规范 04_videos/，兼容旧目录 generated/。"""
    base = Path(task_dir)
    new_dir = base / "04_videos"
    if new_dir.is_dir():
        return new_dir
    return base / "generated"


def _discover_clips(task_dir: Path) -> list[Path]:
    """按文件名排序扫描分段视频，排除已合并/已后期成片。"""
    videos = _videos_dir(Path(task_dir))
    if not videos.is_dir():
        return []
    return sorted(
        p
        for p in videos.glob("*.mp4")
        if p.is_file() and not p.name.startswith(("merged_", "postprod_", "_postprod_"))
    )


def _read_task_id(task_dir: Path) -> str:
    meta = Path(task_dir) / "meta.json"
    if meta.is_file():
        try:
            data = json.loads(meta.read_text(encoding="utf-8"))
            task_id = str(data.get("task_id") or "").strip()
            if task_id:
                return task_id
        except (OSError, json.JSONDecodeError):
            pass
    return Path(task_dir).name


# ---------------------------------------------------------------------------
# BGM
# ---------------------------------------------------------------------------

def find_clean_bgm(task_dir: Path) -> Path | None:
    """按固定优先级查找干净纯 BGM：01_source/bgm.* -> clean_bgm.* -> source/...。"""
    base = Path(task_dir)
    for sub in ("01_source", "source"):
        sdir = base / sub
        if not sdir.is_dir():
            continue
        for stem in ("bgm", "clean_bgm"):
            for ext in AUDIO_EXTS:
                cand = sdir / f"{stem}{ext}"
                if cand.is_file():
                    return cand
    return None


# ---------------------------------------------------------------------------
# 渲染
# ---------------------------------------------------------------------------

def _clip_range(info: dict, trim_start: float, trim_end: float) -> tuple[float, float]:
    duration = info["duration"]
    start = max(0.0, float(trim_start))
    end = duration - max(0.0, float(trim_end))
    if end - start < 0.1:
        return 0.0, duration
    return start, end


def _resolve_subtitle_template(task_dir: Path, explicit: Path | None) -> Path:
    if explicit is not None:
        path = Path(explicit)
        if not path.is_file():
            raise RuntimeError(f"指定的字幕模板不存在：{path}")
        return path
    local = Path(task_dir) / "subtitles.json"
    if local.is_file():
        return local
    if DEFAULT_SUBTITLE_FALLBACK.is_file():
        return DEFAULT_SUBTITLE_FALLBACK
    raise RuntimeError("未找到字幕模板：请传 subtitle_template，或在任务目录放 subtitles.json")


def _build_filtergraph(
    infos: list[dict],
    *,
    width: int,
    height: int,
    fps: float,
    preset_filter: str,
    bgm_index: int | None,
    bgm_volume: float,
) -> tuple[str, str, float]:
    """构造拼接 + 保留环境音 + 可选 BGM 混音的 filter_complex，返回 (graph, 音频标签, 总时长)。"""
    filters: list[str] = []
    total_dur = 0.0

    for index, info in enumerate(infos):
        start, end = info["start"], info["end"]
        seg_dur = max(0.05, end - start)
        total_dur += seg_dur

        chain = (
            f"[{index}:v]trim=start={start:.3f}:end={end:.3f},setpts=PTS-STARTPTS,"
            f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={fps:g}"
        )
        if preset_filter:
            chain += f",{preset_filter}"
        filters.append(chain + f"[v{index}]")

        if info["has_audio"]:
            filters.append(
                f"[{index}:a]atrim=start={start:.3f}:end={end:.3f},asetpts=PTS-STARTPTS,"
                f"aformat=sample_rates=48000:channel_layouts=stereo[a{index}]"
            )
        else:
            filters.append(f"aevalsrc=0:d={seg_dur:.3f}:s=48000:c=stereo[a{index}]")

    pairs = "".join(f"[v{index}][a{index}]" for index in range(len(infos)))
    filters.append(f"{pairs}concat=n={len(infos)}:v=1:a=1[vcat][acat]")

    if bgm_index is None:
        return ";".join(filters), "[acat]", total_dur

    fade_st = max(0.0, total_dur - 1.0)
    filters.append(
        f"[{bgm_index}:a]aformat=sample_rates=48000:channel_layouts=stereo,"
        f"atrim=start=0:end={total_dur:.3f},asetpts=PTS-STARTPTS,"
        f"afade=t=out:st={fade_st:.3f}:d=1.0,volume={bgm_volume:g}[bgm]"
    )
    filters.append(
        "[acat][bgm]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
        "alimiter=limit=0.95[aout]"
    )
    return ";".join(filters), "[aout]", total_dur


def _write_qc_note(task_dir: Path, block_body: str) -> Path:
    """幂等写入 qc_report.md：有标记则整体替换该段，否则追加，绝不覆盖其他内容。"""
    note = Path(task_dir) / "qc_report.md"
    block = f"{QC_MARKER_START}\n{block_body.strip()}\n{QC_MARKER_END}"
    pattern = re.compile(
        re.escape(QC_MARKER_START) + r".*?" + re.escape(QC_MARKER_END),
        flags=re.S,
    )
    if note.is_file():
        text = note.read_text(encoding="utf-8", errors="replace")
        if pattern.search(text):
            text = pattern.sub(lambda _: block, text)
            note.write_text(text, encoding="utf-8")
            return note
        text = text.rstrip() + "\n\n" + block + "\n"
    else:
        text = block + "\n"
    note.write_text(text, encoding="utf-8")
    return note


def render_postprod(
    task_dir: Path,
    *,
    output_dir: Path | None = None,
    color_preset: str = "tvc_film",
    bgm_path: Path | None = None,
    bgm_volume: float = 0.28,
    trim_start: float = 0.25,
    trim_end: float = 0.25,
    lang: str | None = None,
    subtitle_template: Path | None = None,
    write_qc_note: bool = False,
) -> dict:
    """扫描分段视频，掐头去尾拼接，调色 + 可选 BGM 混音 + 可选字幕烧录。"""
    task_path = Path(task_dir)
    if color_preset not in COLOR_PRESETS:
        raise ValueError(f"未知调色预设：{color_preset}（可选 {' / '.join(COLOR_PRESETS)}）")
    if lang is not None and lang not in VALID_LANGS:
        raise ValueError(f"不支持的字幕语种：{lang}（可选 {' / '.join(VALID_LANGS)}）")
    if not task_path.is_dir():
        raise RuntimeError(f"任务目录不存在：{task_path}")

    clips = _discover_clips(task_path)
    if not clips:
        raise RuntimeError(f"未找到可拼接的分段视频：{_videos_dir(task_path)}")

    if bgm_path is not None:
        bgm = Path(bgm_path)
        if not bgm.is_file():
            raise RuntimeError(f"指定的 BGM 不存在：{bgm}")
    else:
        bgm = find_clean_bgm(task_path)

    infos: list[dict] = []
    for clip in clips:
        info = probe_media(clip)
        start, end = _clip_range(info, trim_start, trim_end)
        infos.append(
            {
                "path": clip,
                "media": info,
                "duration": info["duration"],
                "start": start,
                "end": end,
                "has_audio": has_audio(clip),
            }
        )

    first_media = infos[0]["media"]
    width = int(first_media["width"]) // 2 * 2
    height = int(first_media["height"]) // 2 * 2
    fps = max(1.0, min(float(first_media["fps"]), 60.0))

    out_dir = Path(output_dir) if output_dir is not None else task_path / "postprod"
    out_dir.mkdir(parents=True, exist_ok=True)
    task_id = _read_task_id(task_path)
    preset_filter = COLOR_PRESETS[color_preset]

    bgm_index = len(infos) if bgm is not None else None
    graph, audio_label, total_dur = _build_filtergraph(
        infos,
        width=width,
        height=height,
        fps=fps,
        preset_filter=preset_filter,
        bgm_index=bgm_index,
        bgm_volume=bgm_volume,
    )

    if lang:
        merged = out_dir / f"_postprod_{task_id}_nosub.mp4"
    else:
        merged = out_dir / f"postprod_{task_id}.mp4"

    cmd = [_ffmpeg_bin(), "-y", "-v", "error"]
    for info in infos:
        cmd += ["-i", str(info["path"])]
    if bgm is not None:
        cmd += ["-i", str(bgm)]
    cmd += [
        "-filter_complex", graph,
        "-map", "[vcat]", "-map", audio_label,
        "-c:v", "libx264", "-crf", "18", "-preset", "medium",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k",
        "-movflags", "+faststart",
        str(merged),
    ]
    proc = _run(cmd, hint="ffmpeg")
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg 后期拼接失败：{proc.stderr.strip()[-1200:]}")

    ass_path: Path | None = None
    final = merged
    if lang:
        template_path = _resolve_subtitle_template(task_path, subtitle_template)
        template = subtitle_artist.load_template(template_path)
        cues = list(template.get("cues") or [])
        errors = subtitle_artist.validate_cues(cues, [lang])
        if errors:
            raise RuntimeError("字幕模板校验失败：" + "；".join(errors[:5]))
        ass_path = out_dir / f"postprod_{task_id}.{lang}.ass"
        ass_path.write_text(
            subtitle_artist.build_ass(cues, lang, width, height),
            encoding="utf-8",
        )
        final = out_dir / f"postprod_{task_id}.{lang}.mp4"
        fonts_dir = PROJECT_ROOT / "assets" / "fonts"
        subtitle_artist.burn(
            merged, ass_path, final, fonts_dir if fonts_dir.is_dir() else None
        )
        merged.unlink(missing_ok=True)

    final_info = probe_media(final)

    qc_note_path: Path | None = None
    if write_qc_note:
        stamp = datetime.now().astimezone().isoformat(timespec="minutes")
        lines = [
            "## 后期渲染规格（tvc_postprod）",
            "",
            f"- 渲染时间：{stamp}",
            f"- 调色预设：{color_preset}",
            f"- 分段镜头：{len(infos)} 段（{', '.join(info['path'].name for info in infos)}）",
            f"- 掐头去尾：{trim_start:.2f}s / {trim_end:.2f}s",
            (
                f"- 纯 BGM：{bgm.name}（音量 {bgm_volume:g}，末尾 1.0s 淡出）"
                if bgm is not None
                else "- 纯 BGM：无（保留各镜原生环境音）"
            ),
            f"- 字幕：{lang if lang else '无'}",
            f"- 成片：{final.name}（{final_info['width']}x{final_info['height']}，"
            f"{final_info['duration']:.2f}s）",
        ]
        qc_note_path = _write_qc_note(task_path, "\n".join(lines))

    return {
        "ok": True,
        "task_id": task_id,
        "preset": color_preset,
        "clips": [info["path"].name for info in infos],
        "clip_count": len(infos),
        "bgm": str(bgm) if bgm is not None else None,
        "bgm_volume": bgm_volume,
        "trim_start": trim_start,
        "trim_end": trim_end,
        "lang": lang,
        "ass": str(ass_path) if ass_path is not None else None,
        "output": str(final),
        "duration": round(final_info["duration"], 2),
        "width": final_info["width"],
        "height": final_info["height"],
        "qc_note": str(qc_note_path) if qc_note_path is not None else None,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="半自动 TVC 后期：纯 BGM + 胶片调色 + 字幕封装")
    sub = parser.add_subparsers(dest="command", required=True)

    p_render = sub.add_parser("render", help="拼接分段视频并完成后处理，输出 JSON 摘要")
    p_render.add_argument("--task-dir", required=True, help="任务目录（含 04_videos/ 或 generated/）")
    p_render.add_argument(
        "--preset", choices=list(COLOR_PRESETS), default="tvc_film", help="调色预设，默认 tvc_film"
    )
    p_render.add_argument("--bgm", default=None, help="指定干净 BGM 音频；缺省自动查找")
    p_render.add_argument("--bgm-volume", type=float, default=0.28, help="BGM 混音音量，默认 0.28")
    p_render.add_argument("--trim-start", type=float, default=0.25, help="每段掐头秒数，默认 0.25")
    p_render.add_argument("--trim-end", type=float, default=0.25, help="每段去尾秒数，默认 0.25")
    p_render.add_argument("--lang", choices=list(VALID_LANGS), default=None, help="烧录字幕语种")
    p_render.add_argument("--subtitle-template", default=None, help="指定字幕 JSON 模板")
    p_render.add_argument("--out-dir", default=None, help="输出目录，默认 <task-dir>/postprod")
    p_render.add_argument("--write-qc-note", action="store_true", help="幂等追加渲染规格到 qc_report.md")
    p_render.set_defaults(func=cmd_render)
    return parser


def cmd_render(args: argparse.Namespace) -> int:
    try:
        result = render_postprod(
            Path(args.task_dir),
            output_dir=Path(args.out_dir) if args.out_dir else None,
            color_preset=args.preset,
            bgm_path=Path(args.bgm) if args.bgm else None,
            bgm_volume=args.bgm_volume,
            trim_start=args.trim_start,
            trim_end=args.trim_end,
            lang=args.lang,
            subtitle_template=Path(args.subtitle_template) if args.subtitle_template else None,
            write_qc_note=args.write_qc_note,
        )
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(errors="replace")
            except (ValueError, OSError):
                pass
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
