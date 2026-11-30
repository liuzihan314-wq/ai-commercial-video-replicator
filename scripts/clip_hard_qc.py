#!/usr/bin/env python3
"""零 API 费用的确定性视频硬质检门禁（仅依赖本机 ffmpeg / ffprobe）。

检测范围：
  1. 首尾帧配对：分辨率严格一致、宽高为偶数、文件未损坏；
  2. 分段视频：有效视频流、时长 >= 0.5s、非 0 字节；
  3. 黑帧 / 纯黑死帧占比异常（blackdetect）；
  4. 静止冻结帧占比异常（freezedetect）；
  5. 中段（避开首尾各 0.3s）异常硬切 / 卷帘突变（select scene + showinfo）；
  6. 音频削波 / 爆音（volumedetect max_volume 逼近 0 dBFS）。

兼容新旧任务目录：优先 `03_frames / 04_videos`，回退 `keyframes / generated`，
并自动排除合片 `merged_*.mp4`。

用法：
    python scripts/clip_hard_qc.py clip <mp4>
    python scripts/clip_hard_qc.py task --task-dir <dir>

退出码：0 = 无 REWORK（允许 WARNING）；1 = 存在 REWORK；2 = 工具执行错误。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Callable

DEFAULT_MAX_PEAK_DB = -0.3
DEFAULT_FREEZE_RATIO_LIMIT = 0.45
DEFAULT_CUT_SCENE_THRESHOLD = 0.45
DEFAULT_BLACK_RATIO_LIMIT = 0.2
DEFAULT_MIN_DURATION = 0.5

# 中段硬切判定：距首尾各排除 0.3s；出现 1 处报 WARNING，2 处及以上报 REWORK。
MID_CUT_EDGE_MARGIN = 0.3
MID_CUT_REWORK_COUNT = 2

SEVERITY_DEDUCTION = {"REWORK": 20, "WARNING": 5}
MAX_SCORE_DEDUCTION = 100

_FRAME_PATTERN = re.compile(r"^(shot\d+)_(sf|ef)\.(?:jpe?g|png|webp)$", re.IGNORECASE)
_PTS_TIME_PATTERN = re.compile(r"pts_time:\s*(\d+(?:\.\d+)?)")
_BLACK_DURATION_PATTERN = re.compile(r"black_duration:\s*(\d+(?:\.\d+)?)")
_FREEZE_START_PATTERN = re.compile(r"freeze_start:\s*(\d+(?:\.\d+)?)")
_FREEZE_DURATION_PATTERN = re.compile(r"freeze_duration:\s*(\d+(?:\.\d+)?)")
_FREEZE_END_PATTERN = re.compile(r"freeze_end:\s*(\d+(?:\.\d+)?)")
_MAX_VOLUME_PATTERN = re.compile(r"max_volume:\s*(-?\d+(?:\.\d+)?)\s*dB")


def ffmpeg_bin() -> str:
    """ffmpeg 可执行文件（支持项目 `.env` 约定的 FFMPEG_BIN 覆盖）。"""
    return os.environ.get("FFMPEG_BIN") or "ffmpeg"


def ffprobe_bin() -> str:
    """ffprobe 可执行文件（支持项目 `.env` 约定的 FFPROBE_BIN 覆盖）。"""
    return os.environ.get("FFPROBE_BIN") or "ffprobe"


def _run(cmd: list[str], timeout: float = 180.0) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _issue(rule: str, severity: str, message: str, **extra: object) -> dict:
    issue = {"rule": rule, "severity": severity, "message": message}
    issue.update(extra)
    return issue


def _verdict(issues: list[dict]) -> str:
    severities = {issue["severity"] for issue in issues}
    if "REWORK" in severities:
        return "REWORK"
    if "WARNING" in severities:
        return "WARNING"
    return "PASS"


def _probe_media(path: Path) -> dict:
    """ffprobe 读取 streams/format；失败时抛出带 stderr 摘要的异常。"""
    completed = _run(
        [
            ffprobe_bin(),
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_streams",
            "-show_format",
            str(path),
        ],
        timeout=60.0,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "ffprobe 执行失败").strip()
        raise RuntimeError(detail.splitlines()[-1] if detail else "ffprobe 执行失败")
    try:
        data = json.loads(completed.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"ffprobe 输出不是合法 JSON：{exc}") from exc
    if not data.get("streams") and not data.get("format"):
        raise RuntimeError("ffprobe 未返回任何媒体信息")
    return data


def _first_video_stream(data: dict) -> dict | None:
    for stream in data.get("streams") or []:
        if stream.get("codec_type") == "video":
            return stream
    return None


def _has_audio_stream(data: dict) -> bool:
    return any(stream.get("codec_type") == "audio" for stream in data.get("streams") or [])


def _media_duration(stream: dict, fmt: dict) -> float:
    raw = stream.get("duration") or fmt.get("duration")
    try:
        return float(raw or 0)
    except (TypeError, ValueError):
        return 0.0


def _safe_detect(
    label: str,
    func: Callable[[], object],
    issues: list[dict],
) -> object | None:
    """执行单个 ffmpeg 检测；失败降级为 WARNING，不中断整条质检。"""
    try:
        return func()
    except Exception as exc:  # noqa: BLE001 - 外部进程失败需要降级而非崩溃
        issues.append(_issue("analysis_failed", "WARNING", f"{label}检测失败：{exc}"))
        return None


def _detect_black_duration(path: Path) -> float:
    completed = _run(
        [
            ffmpeg_bin(),
            "-hide_banner",
            "-nostats",
            "-nostdin",
            "-v",
            "info",
            "-i",
            str(path),
            "-vf",
            "blackdetect=d=0.15:pix_th=0.10",
            "-an",
            "-f",
            "null",
            "-",
        ]
    )
    if completed.returncode != 0:
        raise RuntimeError(_last_stderr_line(completed.stderr))
    return sum(float(match.group(1)) for match in _BLACK_DURATION_PATTERN.finditer(completed.stderr))


def _detect_freeze_duration(path: Path, media_duration: float) -> float:
    completed = _run(
        [
            ffmpeg_bin(),
            "-hide_banner",
            "-nostats",
            "-nostdin",
            "-v",
            "info",
            "-i",
            str(path),
            "-vf",
            "freezedetect=n=-60dB:d=0.3",
            "-an",
            "-f",
            "null",
            "-",
        ]
    )
    if completed.returncode != 0:
        raise RuntimeError(_last_stderr_line(completed.stderr))
    return _sum_freeze_segments(completed.stderr, media_duration)


def _sum_freeze_segments(stderr: str, media_duration: float) -> float:
    """累加 freezedetect 冻结时长；兼容结尾处只打印 freeze_start 的开放区间。"""
    total = 0.0
    current_start: float | None = None
    current_duration: float | None = None
    for line in stderr.splitlines():
        start_match = _FREEZE_START_PATTERN.search(line)
        if start_match:
            current_start = float(start_match.group(1))
            current_duration = None
            continue
        duration_match = _FREEZE_DURATION_PATTERN.search(line)
        if duration_match and current_start is not None:
            current_duration = float(duration_match.group(1))
            continue
        end_match = _FREEZE_END_PATTERN.search(line)
        if end_match and current_start is not None:
            end = float(end_match.group(1))
            total += current_duration if current_duration is not None else max(0.0, end - current_start)
            current_start = None
            current_duration = None
    if current_start is not None:
        total += current_duration if current_duration is not None else max(0.0, media_duration - current_start)
    return total


def _detect_mid_cuts(path: Path, threshold: float, media_duration: float) -> list[float]:
    completed = _run(
        [
            ffmpeg_bin(),
            "-hide_banner",
            "-nostats",
            "-nostdin",
            "-v",
            "info",
            "-i",
            str(path),
            "-filter:v",
            f"select='gt(scene,{threshold})',showinfo",
            "-an",
            "-f",
            "null",
            "-",
        ]
    )
    if completed.returncode != 0:
        raise RuntimeError(_last_stderr_line(completed.stderr))
    timestamps = sorted({float(match.group(1)) for match in _PTS_TIME_PATTERN.finditer(completed.stderr)})
    interior_end = max(MID_CUT_EDGE_MARGIN, media_duration - MID_CUT_EDGE_MARGIN)
    return [
        timestamp
        for timestamp in timestamps
        if MID_CUT_EDGE_MARGIN < timestamp < interior_end
    ]


def _detect_max_volume(path: Path) -> float | None:
    completed = _run(
        [
            ffmpeg_bin(),
            "-hide_banner",
            "-nostats",
            "-nostdin",
            "-v",
            "info",
            "-i",
            str(path),
            "-vn",
            "-af",
            "volumedetect",
            "-f",
            "null",
            "-",
        ]
    )
    if completed.returncode != 0:
        raise RuntimeError(_last_stderr_line(completed.stderr))
    match = _MAX_VOLUME_PATTERN.search(completed.stderr)
    return float(match.group(1)) if match else None


def _last_stderr_line(stderr: str) -> str:
    lines = [line.strip() for line in (stderr or "").splitlines() if line.strip()]
    return lines[-1] if lines else "ffmpeg 执行失败"


def _empty_clip_result(path: Path) -> dict:
    return {
        "clip": str(path),
        "passed": False,
        "verdict": "PASS",
        "issues": [],
        "metrics": {
            "size_bytes": None,
            "duration": None,
            "width": None,
            "height": None,
            "has_audio": False,
            "black_duration": None,
            "black_ratio": None,
            "freeze_duration": None,
            "freeze_ratio": None,
            "max_volume_db": None,
            "mid_cuts": [],
        },
    }


def check_clip(
    clip_path: Path,
    *,
    max_peak_db: float = DEFAULT_MAX_PEAK_DB,
    freeze_ratio_limit: float = DEFAULT_FREEZE_RATIO_LIMIT,
    cut_scene_threshold: float = DEFAULT_CUT_SCENE_THRESHOLD,
    black_ratio_limit: float = DEFAULT_BLACK_RATIO_LIMIT,
    min_duration: float = DEFAULT_MIN_DURATION,
) -> dict:
    """对单个分段视频做 4 类机械硬伤质检，返回结构化结果（不抛异常）。"""
    path = Path(clip_path)
    result = _empty_clip_result(path)
    issues: list[dict] = []
    metrics = result["metrics"]

    def finish() -> dict:
        result["issues"] = issues
        result["verdict"] = _verdict(issues)
        result["passed"] = not issues
        return result

    if not path.is_file():
        issues.append(_issue("missing_file", "REWORK", f"视频文件不存在：{path}"))
        return finish()

    size_bytes = path.stat().st_size
    metrics["size_bytes"] = size_bytes
    if size_bytes == 0:
        issues.append(_issue("empty_file", "REWORK", f"视频文件为 0 字节：{path}"))
        return finish()

    try:
        data = _probe_media(path)
    except Exception as exc:  # noqa: BLE001 - 损坏文件需要报告而非中断批量扫描
        issues.append(_issue("probe_failed", "REWORK", f"ffprobe 无法解析视频（可能已损坏）：{exc}"))
        return finish()

    video = _first_video_stream(data)
    if video is None:
        issues.append(_issue("no_video_stream", "REWORK", "文件中不存在有效视频流"))
        return finish()

    width = int(video.get("width") or 0)
    height = int(video.get("height") or 0)
    duration = _media_duration(video, data.get("format") or {})
    has_audio = _has_audio_stream(data)
    metrics.update(
        {
            "duration": round(duration, 4),
            "width": width,
            "height": height,
            "has_audio": has_audio,
        }
    )

    if width <= 0 or height <= 0:
        issues.append(_issue("invalid_resolution", "REWORK", f"视频分辨率非法：{width}x{height}"))
    if duration <= 0:
        issues.append(_issue("invalid_duration", "REWORK", "无法读取有效视频时长"))
    elif duration < min_duration:
        issues.append(
            _issue(
                "too_short",
                "REWORK",
                f"视频时长 {duration:.2f}s 低于最小要求 {min_duration:.2f}s",
            )
        )

    if duration > 0:
        black_duration = _safe_detect("黑帧", lambda: _detect_black_duration(path), issues)
        if black_duration is not None:
            black_ratio = black_duration / duration
            metrics["black_duration"] = round(float(black_duration), 4)
            metrics["black_ratio"] = round(black_ratio, 4)
            if black_ratio > black_ratio_limit:
                issues.append(
                    _issue(
                        "black_frames",
                        "REWORK",
                        f"黑帧占比 {black_ratio:.0%} 超过上限 {black_ratio_limit:.0%}",
                        ratio=round(black_ratio, 4),
                    )
                )

        freeze_duration = _safe_detect(
            "冻结帧", lambda: _detect_freeze_duration(path, duration), issues
        )
        if freeze_duration is not None:
            freeze_ratio = freeze_duration / duration
            metrics["freeze_duration"] = round(float(freeze_duration), 4)
            metrics["freeze_ratio"] = round(freeze_ratio, 4)
            if freeze_ratio > freeze_ratio_limit:
                issues.append(
                    _issue(
                        "frozen_frames",
                        "REWORK",
                        f"冻结帧占比 {freeze_ratio:.0%} 超过上限 {freeze_ratio_limit:.0%}",
                        ratio=round(freeze_ratio, 4),
                    )
                )

        mid_cuts = _safe_detect(
            "中段硬切",
            lambda: _detect_mid_cuts(path, cut_scene_threshold, duration),
            issues,
        )
        if mid_cuts is not None:
            rounded_cuts = [round(timestamp, 3) for timestamp in mid_cuts]
            metrics["mid_cuts"] = rounded_cuts
            if rounded_cuts:
                severity = "REWORK" if len(rounded_cuts) >= MID_CUT_REWORK_COUNT else "WARNING"
                joined = ", ".join(f"{timestamp:.2f}s" for timestamp in rounded_cuts)
                issues.append(
                    _issue(
                        "mid_hard_cut",
                        severity,
                        f"中段检测到 {len(rounded_cuts)} 处剧烈画面跳切：{joined}",
                        timestamps=rounded_cuts,
                    )
                )

    if has_audio:
        max_volume = _safe_detect("音频峰值", lambda: _detect_max_volume(path), issues)
        if max_volume is not None:
            metrics["max_volume_db"] = round(float(max_volume), 2)
            if max_volume >= max_peak_db:
                issues.append(
                    _issue(
                        "audio_peak",
                        "WARNING",
                        f"音频峰值 {max_volume:.1f} dBFS 达到削波告警线 {max_peak_db:.1f} dBFS",
                        max_volume_db=round(float(max_volume), 2),
                    )
                )

    return finish()


def check_keyframe_pair(sf_path: Path, ef_path: Path) -> dict:
    """检查同镜首尾帧：分辨率严格一致、宽高为偶数、文件未损坏。"""
    paths = {"sf": Path(sf_path), "ef": Path(ef_path)}
    labels = {"sf": "首帧", "ef": "尾帧"}
    issues: list[dict] = []
    infos: dict[str, dict] = {}

    for key in ("sf", "ef"):
        path = paths[key]
        label = labels[key]
        info = {"path": str(path), "width": None, "height": None, "size_bytes": None}
        infos[key] = info
        if not path.is_file():
            issues.append(_issue("missing_file", "REWORK", f"{label}文件不存在：{path}", frame=key))
            continue
        size_bytes = path.stat().st_size
        info["size_bytes"] = size_bytes
        if size_bytes == 0:
            issues.append(_issue("empty_file", "REWORK", f"{label}文件为 0 字节：{path}", frame=key))
            continue
        try:
            data = _probe_media(path)
        except Exception as exc:  # noqa: BLE001
            issues.append(
                _issue("probe_failed", "REWORK", f"{label}文件损坏或不是有效图像：{exc}", frame=key)
            )
            continue
        video = _first_video_stream(data)
        if video is None:
            issues.append(_issue("no_video_stream", "REWORK", f"{label}文件中不存在图像流", frame=key))
            continue
        width = int(video.get("width") or 0)
        height = int(video.get("height") or 0)
        info["width"] = width
        info["height"] = height
        if width <= 0 or height <= 0:
            issues.append(
                _issue("probe_failed", "REWORK", f"{label}无法读取图像尺寸（文件可能损坏）", frame=key)
            )
        elif width % 2 != 0 or height % 2 != 0:
            issues.append(
                _issue(
                    "odd_dimensions",
                    "REWORK",
                    f"{label}分辨率 {width}x{height} 的宽高必须为偶数",
                    frame=key,
                )
            )

    sf_info = infos["sf"]
    ef_info = infos["ef"]
    resolution = None
    if (sf_info["width"] and sf_info["height"]) and (ef_info["width"] and ef_info["height"]):
        sf_resolution = f"{sf_info['width']}x{sf_info['height']}"
        ef_resolution = f"{ef_info['width']}x{ef_info['height']}"
        resolution = sf_resolution
        if (sf_info["width"], sf_info["height"]) != (ef_info["width"], ef_info["height"]):
            issues.append(
                _issue(
                    "resolution_mismatch",
                    "REWORK",
                    f"首尾帧分辨率不一致：{sf_resolution} vs {ef_resolution}",
                    sf_resolution=sf_resolution,
                    ef_resolution=ef_resolution,
                )
            )

    return {
        "passed": not issues,
        "verdict": _verdict(issues),
        "issues": issues,
        "sf": sf_info,
        "ef": ef_info,
        "resolution": resolution,
    }


def _first_existing_dir(task_dir: Path, candidates: tuple[str, ...]) -> Path | None:
    for name in candidates:
        candidate = task_dir / name
        if candidate.is_dir():
            return candidate
    return None


def _natural_key(text: str) -> list[tuple[int, object]]:
    return [
        (0, int(token)) if token.isdigit() else (1, token.lower())
        for token in re.split(r"(\d+)", text)
        if token
    ]


def _scan_keyframe_pairs(frames_dir: Path) -> tuple[list[dict], int]:
    groups: dict[str, dict[str, Path]] = {}
    for entry in frames_dir.iterdir():
        if not entry.is_file():
            continue
        match = _FRAME_PATTERN.match(entry.name)
        if not match:
            continue
        shot = match.group(1).lower()
        groups.setdefault(shot, {})[match.group(2).lower()] = entry

    pairs: list[dict] = []
    unpaired = 0
    for shot in sorted(groups, key=_natural_key):
        files = groups[shot]
        if "sf" not in files or "ef" not in files:
            unpaired += 1
            continue
        pair_result = check_keyframe_pair(files["sf"], files["ef"])
        pairs.append({"shot": shot, **pair_result})
    return pairs, unpaired


def check_task(task_dir: Path) -> dict:
    """批量扫描任务目录的首尾帧配对与分段视频，输出结构化汇总。"""
    root = Path(task_dir)
    if not root.is_dir():
        raise FileNotFoundError(f"任务目录不存在：{root}")

    frames_dir = _first_existing_dir(root, ("03_frames", "keyframes"))
    videos_dir = _first_existing_dir(root, ("04_videos", "generated"))

    pairs: list[dict] = []
    unpaired = 0
    if frames_dir is not None:
        pairs, unpaired = _scan_keyframe_pairs(frames_dir)

    clips: list[dict] = []
    if videos_dir is not None:
        video_files = [
            entry
            for entry in videos_dir.iterdir()
            if entry.is_file()
            and entry.suffix.lower() == ".mp4"
            and not entry.name.lower().startswith("merged_")
        ]
        for entry in sorted(video_files, key=lambda item: _natural_key(item.name)):
            clip_result = check_clip(entry)
            clip_result["shot"] = entry.stem
            clips.append(clip_result)

    rework_shots: list[str] = []
    for pair in pairs:
        if pair["verdict"] == "REWORK" and pair["shot"] not in rework_shots:
            rework_shots.append(pair["shot"])
    for clip in clips:
        if clip["verdict"] == "REWORK" and clip["shot"] not in rework_shots:
            rework_shots.append(clip["shot"])

    deduction = 0
    warning_count = 0
    for item in [*pairs, *clips]:
        for issue in item["issues"]:
            deduction += SEVERITY_DEDUCTION.get(issue["severity"], 0)
            if issue["severity"] == "WARNING":
                warning_count += 1
    deduction = min(MAX_SCORE_DEDUCTION, deduction)

    ok = not rework_shots

    return {
        "task_dir": str(root),
        "frames_dir": str(frames_dir) if frames_dir is not None else None,
        "videos_dir": str(videos_dir) if videos_dir is not None else None,
        "ok": ok,
        "score_deduction": deduction,
        "rework_shots": rework_shots,
        "warning_count": warning_count,
        "summary": {
            "pairs_total": len(pairs),
            "pairs_passed": sum(1 for pair in pairs if pair["passed"]),
            "pairs_unpaired": unpaired,
            "clips_total": len(clips),
            "clips_passed": sum(1 for clip in clips if clip["verdict"] == "PASS"),
            "clips_warning": sum(1 for clip in clips if clip["verdict"] == "WARNING"),
            "clips_rework": sum(1 for clip in clips if clip["verdict"] == "REWORK"),
        },
        "details": {
            "keyframe_pairs": pairs,
            "clips": clips,
        },
    }


def cmd_clip(args: argparse.Namespace) -> tuple[dict, int]:
    result = check_clip(
        Path(args.clip),
        max_peak_db=args.max_peak_db,
        freeze_ratio_limit=args.freeze_ratio_limit,
        cut_scene_threshold=args.cut_scene_threshold,
    )
    return result, 1 if result["verdict"] == "REWORK" else 0


def cmd_task(args: argparse.Namespace) -> tuple[dict, int]:
    result = check_task(Path(args.task_dir))
    return result, 0 if result["ok"] else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="零 API 费用的确定性视频硬质检门禁")
    subparsers = parser.add_subparsers(dest="subcmd", required=True)

    clip_parser = subparsers.add_parser("clip", help="硬质检单个分段视频")
    clip_parser.add_argument("clip", help="视频文件路径（.mp4）")
    clip_parser.add_argument(
        "--max-peak-db",
        type=float,
        default=DEFAULT_MAX_PEAK_DB,
        help=f"音频削波告警线，默认 {DEFAULT_MAX_PEAK_DB} dBFS",
    )
    clip_parser.add_argument(
        "--freeze-ratio-limit",
        type=float,
        default=DEFAULT_FREEZE_RATIO_LIMIT,
        help=f"冻结帧占比上限，默认 {DEFAULT_FREEZE_RATIO_LIMIT}",
    )
    clip_parser.add_argument(
        "--cut-scene-threshold",
        type=float,
        default=DEFAULT_CUT_SCENE_THRESHOLD,
        help=f"中段硬切 scene 阈值，默认 {DEFAULT_CUT_SCENE_THRESHOLD}",
    )
    clip_parser.set_defaults(func=cmd_clip)

    task_parser = subparsers.add_parser("task", help="批量扫描任务目录（首尾帧 + 分段视频）")
    task_parser.add_argument("--task-dir", required=True, help="任务目录，如 data/<片名>_<ID>")
    task_parser.set_defaults(func=cmd_task)

    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, OSError, ValueError):
            pass

    args = build_parser().parse_args(argv)
    try:
        payload, exit_code = args.func(args)
    except Exception as exc:  # noqa: BLE001 - CLI 层统一转为错误 JSON
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2

    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
