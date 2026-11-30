#!/usr/bin/env python3
"""
三模编排状态机（sandbox / semi / api），零第三方依赖。

一条命令跑通：
  硬校验 -> 多 Agent 盲审重试 -> ffmpeg 黄金区间合片 -> 故事字幕烧录 -> 6 帧质检图

用法：
    python scripts/pipeline_runner.py run --task-dir examples/taofeng_demo \\
        --mode sandbox --lang th --out-dir .tmp/goal1/sandbox_run
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import app_config  # noqa: E402
import qc_compare  # noqa: E402
import subtitle_artist  # noqa: E402
try:
    import clip_hard_qc  # noqa: E402
except ImportError:
    clip_hard_qc = None  # type: ignore[assignment]

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_THRESHOLD = 8.5
DEFAULT_MAX_RETRIES = 3
DEFAULT_SUBTITLE_FALLBACK = PROJECT_ROOT / "assets" / "subtitles" / "taofeng_haifeng.json"
VALID_MODES = ("sandbox", "semi", "api")
GEMINI_DEFAULT_MODEL = "gemini-2.5-flash"
GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------

@dataclass
class CriticResult:
    """单个审片 Agent 对某一镜、某一次尝试的评分结果。"""

    stage: str
    target_id: str
    attempt: int
    score: float
    passed: bool
    issues: list[str]
    revision_prompt: str
    cut_range: str | None = None


@dataclass
class PipelineEvent:
    """写入 run_events.jsonl 的单条流水线事件。"""

    ts: str
    stage: str
    status: str
    message: str
    payload: dict = field(default_factory=dict)


@dataclass
class PipelineResult:
    """run_pipeline 的最终产出摘要。"""

    ok: bool
    mode: str
    task_id: str
    out_dir: str
    merged_video: str | None
    subtitled_video: str | None
    qc_image: str | None
    events_file: str
    summary: dict


class PipelineError(RuntimeError):
    """流水线可预期的业务错误（缺素材、ffmpeg 失败等）。"""


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class EventLogger:
    """逐条追加 JSONL 事件；每推进一小步立即落盘，便于前端轮询。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # 每次运行覆盖旧事件，保证回放对应本次运行。
        self.path.write_text("", encoding="utf-8")

    def emit(self, stage: str, status: str, message: str, payload: dict | None = None) -> None:
        event = PipelineEvent(
            ts=_now_iso(),
            stage=stage,
            status=status,
            message=message,
            payload=payload or {},
        )
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(asdict(event), ensure_ascii=False) + "\n")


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
        raise PipelineError(f"找不到 {hint}，请先安装并加入 PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise PipelineError(f"{hint} 执行超时（{timeout:.0f}s）") from exc


def _probe_video(path: Path) -> dict:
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
        raise PipelineError(f"ffprobe 读取失败（{path.name}）：{proc.stderr.strip()[:500]}")
    try:
        data = json.loads(proc.stdout or "{}")
        stream = (data.get("streams") or [{}])[0]
        fmt = data.get("format") or {}
        duration = float(stream.get("duration") or fmt.get("duration") or 0.0)
        num, _, den = str(stream.get("r_frame_rate") or "24/1").partition("/")
        fps = float(num) / float(den) if den and float(den) != 0 else float(num or 24)
        width, height = int(stream.get("width") or 0), int(stream.get("height") or 0)
    except (ValueError, IndexError, TypeError, json.JSONDecodeError) as exc:
        raise PipelineError(f"无法解析 ffprobe 输出（{path.name}）") from exc
    if width <= 0 or height <= 0 or duration <= 0:
        raise PipelineError(f"视频参数无效（{path.name}）：{width}x{height}, {duration}s")
    return {"width": width, "height": height, "fps": fps or 24.0, "duration": duration}


def _has_audio(path: Path) -> bool:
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


def _source_video(task_dir: Path) -> Path | None:
    """返回原片路径，优先新规范 01_source/，兼容旧目录 source/。"""
    base = Path(task_dir)
    for sub in ("01_source", "source"):
        sdir = base / sub
        if not sdir.is_dir():
            continue
        direct = sdir / "video.mp4"
        if direct.is_file():
            return direct
        mp4s = sorted(sdir.glob("*.mp4"))
        if mp4s:
            return mp4s[0]
    return None


def _bgm_audio(task_dir: Path) -> Path | None:
    """返回专用干净纯 BGM 音频路径（优先 bgm.* / clean_bgm.*），避免混入原片杂音。"""
    base = Path(task_dir)
    for sub in ("01_source", "source"):
        sdir = base / sub
        if not sdir.is_dir():
            continue
        for stem in ("bgm", "clean_bgm"):
            for ext in (".mp3", ".m4a", ".wav", ".aac"):
                cand = sdir / f"{stem}{ext}"
                if cand.is_file():
                    return cand
    return None


def _discover_clips(task_dir: Path) -> list[Path]:
    generated = _videos_dir(task_dir)
    if not generated.is_dir():
        return []
    return sorted(p for p in generated.glob("*.mp4") if p.is_file() and not p.name.startswith("merged_"))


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


def _default_range(duration: float) -> str:
    """默认首尾各微裁，返回 `start-end` 字符串。"""
    start = 0.2 if duration > 1.0 else 0.0
    end = duration - start
    if end - start < 0.3:
        start, end = 0.0, duration
    return f"{start:.2f}-{max(end, start + 0.1):.2f}"


def _parse_range(text: str | None, duration: float) -> tuple[float, float]:
    if not text:
        start_s, end_s = _default_range(duration).split("-")
        return float(start_s), float(end_s)
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*-\s*(\d+(?:\.\d+)?)\s*", str(text))
    if not match:
        raise PipelineError(f"裁切区间格式非法：{text!r}（应为 start-end，如 0.25-2.80）")
    start, end = float(match.group(1)), float(match.group(2))
    if start < 0 or end <= start:
        raise PipelineError(f"裁切区间无效：{text!r}")
    return start, min(end, max(duration - 0.02, start + 0.1))


def _keyframes_dir(task_dir: Path) -> Path | None:
    """返回首尾帧目录，优先新规范 03_frames/，兼容旧目录 keyframes/。"""
    base = Path(task_dir)
    for sub in ("03_frames", "keyframes"):
        cand = base / sub
        if cand.is_dir():
            return cand
    return None


def _shot_number(shot_id: str) -> int | None:
    """从 01_shot1 / shot02 / clip_03 等命名中提取镜号整数。"""
    m = re.search(r"shot[_-]?0*(\d+)", shot_id, flags=re.I)
    if m:
        return int(m.group(1))
    m = re.match(r"0*(\d+)", shot_id)
    return int(m.group(1)) if m else None


def _find_keyframe_pair(task_dir: Path, shot_num: int | None) -> tuple[Path | None, Path | None]:
    """定位指定镜号的首尾帧图片 (sf, ef)，兼容两位数补零与非补零命名。"""
    if shot_num is None:
        return None, None
    fdir = _keyframes_dir(task_dir)
    if not fdir:
        return None, None

    def _pick(suffix: str) -> Path | None:
        for prefix in (f"shot{shot_num:02d}_{suffix}", f"shot{shot_num}_{suffix}"):
            for ext in (".jpg", ".jpeg", ".png", ".webp"):
                cand = fdir / f"{prefix}{ext}"
                if cand.is_file():
                    return cand
        return None

    return _pick("sf"), _pick("ef")


def _parse_shot_guidance(task_dir: Path) -> dict[int, dict[str, str]]:
    """解析 analysis.md 中每个 Shot 的导演卡与英文微动作词，供视觉 Critic 复验。"""
    analysis = Path(task_dir) / "analysis.md"
    if not analysis.is_file():
        return {}
    text = analysis.read_text(encoding="utf-8", errors="replace")
    # 匹配 **Shot N（...）** 或 ### Shot N ... 分段
    headers = list(re.finditer(r"(?m)^(?:\*\*|#{2,4}\s*)Shot\s+0*(\d+)\b[^\n]*", text))
    guidance: dict[int, dict[str, str]] = {}
    for idx, match in enumerate(headers):
        num = int(match.group(1))
        start = match.start()
        end = headers[idx + 1].start() if idx + 1 < len(headers) else len(text)
        block = text[start:end]
        header_line = match.group(0).strip("*# \t")

        card_m = re.search(r"导演卡[：:]\s*([^\n]+)", block)
        director_card = card_m.group(1).strip() if card_m else ""

        motion_m = re.search(
            r"微动作词[^\n]*\n+```(?:text)?\s*\n(.*?)\n```",
            block,
            flags=re.S,
        )
        motion_prompt = motion_m.group(1).strip() if motion_m else ""

        guidance[num] = {
            "header": header_line,
            "director_card": director_card,
            "motion_prompt": motion_prompt,
        }
    return guidance


# ---------------------------------------------------------------------------
# 零 API 确定性硬质检门禁 & 切点边界对照表
# ---------------------------------------------------------------------------

def inspect_clip_hard_qc(clip: Path) -> dict:
    """对单条生成视频执行零 API 确定性硬质检（跳切 / 冻结 / 黑帧 / 爆音 / 规格）。"""
    info = _probe_video(clip)
    dur = info["duration"]
    issues: list[str] = []
    warnings: list[str] = []
    metrics: dict = {
        "width": info["width"],
        "height": info["height"],
        "fps": round(info["fps"], 2),
        "duration": round(dur, 2),
        "scene_jumps": [],
        "freezes": [],
        "black_segments": [],
        "max_volume_db": None,
    }

    if dur < 0.5:
        issues.append(f"片段时长过短（{dur:.2f}s < 0.5s）")
    if min(info["width"], info["height"]) < 360:
        warnings.append(f"分辨率偏低（{info['width']}x{info['height']}）")

    # 1) 镜内异常跳切 / 卷帘硬切检测（避开首尾 0.25s，抓中间突变）
    proc_sc = _run(
        [
            _ffmpeg_bin(), "-v", "info", "-i", str(clip),
            "-vf", "select='gt(scene,0.38)',showinfo",
            "-an", "-f", "null", "-",
        ],
        hint="ffmpeg",
        timeout=60,
    )
    jumps = [
        round(float(m.group(1)), 2)
        for m in re.finditer(r"pts_time:(\d+(?:\.\d+)?)", proc_sc.stderr or "")
        if 0.25 < float(m.group(1)) < max(0.26, dur - 0.25)
    ]
    metrics["scene_jumps"] = jumps
    if jumps:
        issues.append(f"镜内检测到异常跳切/卷帘突变（pts={jumps}s）")

    # 2) 静止死帧 / 卡顿冻结检测
    proc_frz = _run(
        [
            _ffmpeg_bin(), "-v", "info", "-i", str(clip),
            "-vf", "freezedetect=n=-50dB:d=0.6",
            "-an", "-f", "null", "-",
        ],
        hint="ffmpeg",
        timeout=60,
    )
    freezes = [
        round(float(m.group(1)), 2)
        for m in re.finditer(r"freeze_duration:\s*(\d+(?:\.\d+)?)", proc_frz.stderr or "")
    ]
    metrics["freezes"] = freezes
    if freezes:
        warnings.append(f"存在静止冻结段（时长 {freezes}s，建议裁切避开）")

    # 3) 黑帧检测
    proc_blk = _run(
        [
            _ffmpeg_bin(), "-v", "info", "-i", str(clip),
            "-vf", "blackdetect=d=0.15:pix_th=0.10",
            "-an", "-f", "null", "-",
        ],
        hint="ffmpeg",
        timeout=60,
    )
    blacks = [
        round(float(m.group(1)), 2)
        for m in re.finditer(r"black_duration:(\d+(?:\.\d+)?)", proc_blk.stderr or "")
    ]
    metrics["black_segments"] = blacks
    if blacks:
        issues.append(f"检测到黑帧段（时长 {blacks}s）")

    # 4) 音轨削波爆音检测
    if _has_audio(clip):
        proc_vol = _run(
            [
                _ffmpeg_bin(), "-v", "info", "-i", str(clip),
                "-af", "volumedetect",
                "-vn", "-f", "null", "-",
            ],
            hint="ffmpeg",
            timeout=60,
        )
        m_max = re.search(r"max_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", proc_vol.stderr or "")
        if m_max:
            max_db = float(m_max.group(1))
            metrics["max_volume_db"] = max_db
            if max_db >= -0.8:
                warnings.append(f"音轨峰值过高（{max_db:.1f} dB），存在削波爆音风险")

    return {
        "clip": clip.name,
        "passed": len(issues) == 0,
        "issues": issues,
        "warnings": warnings,
        "metrics": metrics,
    }


def _image_rgb_sample(path: Path) -> tuple[int, int, bytes] | None:
    """用 ffmpeg 将图片缩放到 64x64 RGB24，便于零依赖计算位移差与色温漂移。"""
    info = _probe_video(path)
    raw_proc = subprocess.run(
        [
            _ffmpeg_bin(), "-v", "error", "-i", str(path),
            "-vf", "scale=64:64:flags=area",
            "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
        ],
        capture_output=True,
        check=False,
        timeout=30,
    )
    if raw_proc.returncode != 0 or len(raw_proc.stdout) != 64 * 64 * 3:
        return None
    return info["width"], info["height"], raw_proc.stdout


def inspect_keyframe_pair_qc(sf: Path, ef: Path) -> dict:
    """零 API 校验首尾帧分辨率一致性、动作位移差与整体亮度/色温突变。"""
    issues: list[str] = []
    warnings: list[str] = []
    s_data = _image_rgb_sample(sf)
    e_data = _image_rgb_sample(ef)
    if not s_data or not e_data:
        return {"sf": sf.name, "ef": ef.name, "passed": True, "issues": [], "warnings": ["首尾帧采样跳过"]}

    sw, sh, s_rgb = s_data
    ew, eh, e_rgb = e_data
    if (sw, sh) != (ew, eh):
        issues.append(f"首尾帧分辨率不一致（{sw}x{sh} vs {ew}x{eh}）")

    mad = sum(abs(a - b) for a, b in zip(s_rgb, e_rgb)) / len(s_rgb)
    s_luma = sum(s_rgb) / len(s_rgb)
    e_luma = sum(e_rgb) / len(e_rgb)
    luma_diff = abs(s_luma - e_luma)

    if mad < 4.5:
        warnings.append(f"首尾帧像素平均差过小（MAD={mad:.1f}），可能位移不足导致站桩")
    if luma_diff > 45.0:
        warnings.append(f"首尾帧整体亮度跳变过大（Δ={luma_diff:.1f}），可能光影/色温漂移")

    return {
        "sf": sf.name,
        "ef": ef.name,
        "passed": len(issues) == 0,
        "issues": issues,
        "warnings": warnings,
        "metrics": {"mad": round(mad, 2), "luma_diff": round(luma_diff, 2)},
    }


def run_hard_qc(task_dir: Path, shots: list[Path], logger: EventLogger | None = None) -> dict:
    """对任务全部镜头与首尾帧执行零 API 确定性硬质检门禁。"""
    if logger:
        logger.emit("hard_qc", "running", f"执行零 API 确定性硬质检（{len(shots)} 镜）")
    clip_reports: list[dict] = []
    keyframe_reports: list[dict] = []
    issue_count = 0
    warning_count = 0

    for clip in shots:
        rep = inspect_clip_hard_qc(clip)
        clip_reports.append(rep)
        issue_count += len(rep["issues"])
        warning_count += len(rep["warnings"])

        shot_num = _shot_number(clip.stem)
        sf, ef = _find_keyframe_pair(task_dir, shot_num)
        if sf and ef:
            kf_rep = inspect_keyframe_pair_qc(sf, ef)
            kf_rep["shot_id"] = clip.stem
            keyframe_reports.append(kf_rep)
            issue_count += len(kf_rep["issues"])
            warning_count += len(kf_rep["warnings"])

    result = {
        "passed": issue_count == 0,
        "issue_count": issue_count,
        "warning_count": warning_count,
        "clips": clip_reports,
        "keyframes": keyframe_reports,
    }
    if logger:
        status = "ok" if issue_count == 0 else "warning"
        logger.emit(
            "hard_qc",
            status,
            f"确定性硬质检完成：{len(shots)} 镜，{issue_count} 项硬伤、{warning_count} 项提醒",
            {"issue_count": issue_count, "warning_count": warning_count},
        )
    return result


def build_cut_boundary_audit(
    assets: list[dict],
    out_dir: Path,
    task_id: str,
    logger: EventLogger | None = None,
) -> Path | None:
    """生成相邻镜头切点边界对照大图（左=上一镜裁切尾帧｜右=下一镜裁切首帧）。"""
    if len(assets) < 2:
        return None
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir = out_dir / "_cut_boundary_tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    row_imgs: list[Path] = []
    try:
        for idx in range(len(assets) - 1):
            prev_item = assets[idx]
            next_item = assets[idx + 1]
            prev_clip = Path(prev_item["clip"])
            next_clip = Path(next_item["clip"])
            prev_info = _probe_video(prev_clip)
            next_info = _probe_video(next_clip)
            _, prev_end = _parse_range(prev_item.get("cut_range"), prev_info["duration"])
            next_start, _ = _parse_range(next_item.get("cut_range"), next_info["duration"])

            t_prev = max(0.0, prev_end - 0.08)
            t_next = min(max(0.0, next_info["duration"] - 0.05), next_start + 0.08)

            f_left = tmp_dir / f"cut_{idx:02d}_L.jpg"
            f_right = tmp_dir / f"cut_{idx:02d}_R.jpg"
            f_row = tmp_dir / f"cut_{idx:02d}_row.jpg"

            p1 = _run(
                [
                    _ffmpeg_bin(), "-y", "-v", "error",
                    "-ss", f"{t_prev:.3f}", "-i", str(prev_clip),
                    "-frames:v", "1",
                    "-vf", "scale=270:480:force_original_aspect_ratio=decrease,pad=270:480:(ow-iw)/2:(oh-ih)/2",
                    str(f_left),
                ],
                hint="ffmpeg",
                timeout=30,
            )
            p2 = _run(
                [
                    _ffmpeg_bin(), "-y", "-v", "error",
                    "-ss", f"{t_next:.3f}", "-i", str(next_clip),
                    "-frames:v", "1",
                    "-vf", "scale=270:480:force_original_aspect_ratio=decrease,pad=270:480:(ow-iw)/2:(oh-ih)/2",
                    str(f_right),
                ],
                hint="ffmpeg",
                timeout=30,
            )
            if p1.returncode == 0 and p2.returncode == 0 and f_left.is_file() and f_right.is_file():
                pr = _run(
                    [
                        _ffmpeg_bin(), "-y", "-v", "error",
                        "-i", str(f_left), "-i", str(f_right),
                        "-filter_complex", "[0:v][1:v]hstack=inputs=2[row]",
                        "-map", "[row]", "-q:v", "3", str(f_row),
                    ],
                    hint="ffmpeg",
                    timeout=30,
                )
                if pr.returncode == 0 and f_row.is_file():
                    row_imgs.append(f_row)

        if not row_imgs:
            return None

        audit_path = out_dir / f"cut_boundary_audit_{task_id}.jpg"
        if len(row_imgs) == 1:
            row_imgs[0].replace(audit_path)
        else:
            # 每 2 组切点并排成 1 行（4 格宽），避免 14 个切点纵向过长
            cols = 2
            grid_rows: list[Path] = []
            for r_idx in range(0, len(row_imgs), cols):
                chunk = row_imgs[r_idx : r_idx + cols]
                if len(chunk) == 1:
                    # 补齐右侧空白使宽度一致
                    padded = tmp_dir / f"grid_r{r_idx}.jpg"
                    _run(
                        [
                            _ffmpeg_bin(), "-y", "-v", "error",
                            "-i", str(chunk[0]),
                            "-vf", "pad=1092:480:0:0:color=0x1e1e1e",
                            "-q:v", "3", str(padded),
                        ],
                        hint="ffmpeg",
                        timeout=30,
                    )
                    if padded.is_file():
                        grid_rows.append(padded)
                else:
                    merged_r = tmp_dir / f"grid_r{r_idx}.jpg"
                    _run(
                        [
                            _ffmpeg_bin(), "-y", "-v", "error",
                            "-i", str(chunk[0]), "-i", str(chunk[1]),
                            "-filter_complex",
                            "[0:v]pad=iw+12:ih:0:0:color=0x1e1e1e[a];[a][1:v]hstack=inputs=2[r]",
                            "-map", "[r]", "-q:v", "3", str(merged_r),
                        ],
                        hint="ffmpeg",
                        timeout=30,
                    )
                    if merged_r.is_file():
                        grid_rows.append(merged_r)

            if len(grid_rows) == 1:
                grid_rows[0].replace(audit_path)
            else:
                cmd = [_ffmpeg_bin(), "-y", "-v", "error"]
                for gr in grid_rows:
                    cmd += ["-i", str(gr)]
                vstack_in = "".join(f"[{i}:v]" for i in range(len(grid_rows)))
                cmd += [
                    "-filter_complex", f"{vstack_in}vstack=inputs={len(grid_rows)}[out]",
                    "-map", "[out]", "-q:v", "3", str(audit_path),
                ]
                _run(cmd, hint="ffmpeg", timeout=60)

        if audit_path.is_file():
            if logger:
                logger.emit(
                    "cut_boundary_audit",
                    "ok",
                    f"跨镜切点边界对照表完成：{audit_path.name}（{len(row_imgs)} 处切点）",
                    {"path": str(audit_path), "cuts": len(row_imgs)},
                )
            return audit_path
        return None
    finally:
        for p in tmp_dir.glob("*"):
            p.unlink(missing_ok=True)
        try:
            tmp_dir.rmdir()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Provider：三种生成/审片模式
# ---------------------------------------------------------------------------

class GenerationProvider(ABC):
    """生成与盲审的统一抽象；runner 只依赖该接口。"""

    mode_name: str = ""
    skip_critique = False

    def list_shots(self, task_dir: Path) -> list[Path]:
        return _discover_clips(task_dir)

    @abstractmethod
    def generate_keyframes(self, task_dir: Path, shot_id: str, attempt: int, revision_prompt: str) -> dict:
        ...

    @abstractmethod
    def critique_keyframes(self, task_dir: Path, shot_id: str, attempt: int, asset_info: dict) -> CriticResult:
        ...

    @abstractmethod
    def generate_clip(self, task_dir: Path, shot_id: str, attempt: int, revision_prompt: str) -> Path:
        ...

    @abstractmethod
    def critique_clip(self, task_dir: Path, shot_id: str, attempt: int, clip_path: Path) -> CriticResult:
        ...


class ReplaySandboxProvider(GenerationProvider):
    """零 API Key 演示模式：回放已有镜头，确定性模拟多 Agent 盲审打回重抽。"""

    mode_name = "sandbox"

    # 第 2 镜固定复现「首抽 7.6 REWORK -> 二抽 9.1 PASS」叙事。
    KEYFRAME_SCORES = {1: 9.2, 3: 8.9, 4: 9.4, 5: 9.0, 6: 8.8}
    CLIP_SCORES = {1: 9.3, 2: 9.1, 3: 8.9, 4: 9.2, 5: 8.8, 6: 9.0}
    SHOT2_REVISION_PROMPT = (
        "Keep both hands clearly on the bell strap with exactly five fingers each; "
        "return to an eye-level medium shot; match the clay wall texture and warm "
        "side light from the previous frame."
    )

    def __init__(self, max_shots: int | None = None, threshold: float = DEFAULT_THRESHOLD) -> None:
        self.max_shots = max_shots
        self.threshold = threshold

    def list_shots(self, task_dir: Path) -> list[Path]:
        clips = _discover_clips(task_dir)
        if self.max_shots is not None and self.max_shots >= 0:
            clips = clips[: self.max_shots]
        return clips

    def _index(self, shot_id: str, task_dir: Path) -> int:
        names = [p.stem for p in _discover_clips(task_dir)]
        return names.index(shot_id) + 1 if shot_id in names else 0

    def generate_keyframes(self, task_dir: Path, shot_id: str, attempt: int, revision_prompt: str) -> dict:
        clip = _videos_dir(task_dir) / f"{shot_id}.mp4"
        if not clip.is_file():
            raise PipelineError(f"找不到镜头文件：{clip}")
        return {
            "shot_id": shot_id,
            "index": self._index(shot_id, Path(task_dir)),
            "attempt": attempt,
            "clip": str(clip),
            "revision_prompt": revision_prompt,
        }

    def critique_keyframes(self, task_dir: Path, shot_id: str, attempt: int, asset_info: dict) -> CriticResult:
        index = int(asset_info.get("index") or self._index(shot_id, Path(task_dir)))
        if index == 2 and attempt == 1:
            return CriticResult(
                stage="keyframe",
                target_id=shot_id,
                attempt=attempt,
                score=7.6,
                passed=False,
                issues=[
                    "右手握铃绳处出现第三根手指",
                    "首帧视线偏出画外，与尾帧构图不连续",
                ],
                revision_prompt=self.SHOT2_REVISION_PROMPT,
            )
        score = 9.1 if index == 2 else self.KEYFRAME_SCORES.get(index, 8.8)
        return CriticResult(
            stage="keyframe",
            target_id=shot_id,
            attempt=attempt,
            score=score,
            passed=score >= self.threshold,
            issues=[],
            revision_prompt="",
        )

    def generate_clip(self, task_dir: Path, shot_id: str, attempt: int, revision_prompt: str) -> Path:
        clip = _videos_dir(task_dir) / f"{shot_id}.mp4"
        if not clip.is_file():
            raise PipelineError(f"找不到镜头文件：{clip}")
        return clip

    def critique_clip(self, task_dir: Path, shot_id: str, attempt: int, clip_path: Path) -> CriticResult:
        index = self._index(shot_id, Path(task_dir))
        info = _probe_video(clip_path)
        start = 0.25 if info["duration"] > 1.0 else 0.0
        end = max(info["duration"] - start, start + 0.1)
        cut_range = f"{start:.2f}-{end:.2f}"
        score = self.CLIP_SCORES.get(index, 8.8)
        return CriticResult(
            stage="clip",
            target_id=shot_id,
            attempt=attempt,
            score=score,
            passed=score >= self.threshold,
            issues=[],
            revision_prompt="",
            cut_range=cut_range,
        )


class SemiAutoProvider(GenerationProvider):
    """半自动画布投喂模式：不调用远端 API，只校验生成片段是否存在。"""

    mode_name = "semi"
    skip_critique = True

    def __init__(self, threshold: float = DEFAULT_THRESHOLD) -> None:
        self.threshold = threshold

    def require_shots(self, task_dir: Path) -> list[Path]:
        clips = self.list_shots(Path(task_dir))
        if not clips:
            raise PipelineError(
                "未找到生成片段：请先在画布投喂 Google Flow / Muse 生成镜头，"
                f"把 mp4 放入 {Path(task_dir) / 'generated'} 后重新运行 semi 模式。"
            )
        return clips

    def generate_keyframes(self, task_dir: Path, shot_id: str, attempt: int, revision_prompt: str) -> dict:
        clip = _videos_dir(task_dir) / f"{shot_id}.mp4"
        if not clip.is_file():
            raise PipelineError(f"找不到镜头文件：{clip}")
        return {"shot_id": shot_id, "attempt": attempt, "clip": str(clip)}

    def critique_keyframes(self, task_dir: Path, shot_id: str, attempt: int, asset_info: dict) -> CriticResult:
        return CriticResult("keyframe", shot_id, attempt, 9.0, True, [], "")

    def generate_clip(self, task_dir: Path, shot_id: str, attempt: int, revision_prompt: str) -> Path:
        return Path(self.generate_keyframes(task_dir, shot_id, attempt, revision_prompt)["clip"])

    def critique_clip(self, task_dir: Path, shot_id: str, attempt: int, clip_path: Path) -> CriticResult:
        info = _probe_video(clip_path)
        start, end = _parse_range(None, info["duration"])
        return CriticResult(
            "clip", shot_id, attempt, 9.0, True, [], "", f"{start:.2f}-{end:.2f}"
        )


KEYFRAME_SYSTEM_PROMPT = (
    "你是独立的 Keyframe Critic（首尾帧与跨镜连续性质检 Agent），只审查：① 首尾帧人物/道具一致性、手部结构、"
    "DP 构图六要素与大尺度位移差；② 与上一镜尾帧的跨镜承接（朝向/动线/配饰如发卡与道具状态演进是否连贯）。"
    "不要参考生成者的解释。严格只输出 JSON 对象，字段："
    '{"score": 0-10 的数字, "issues": ["中文问题"], "revision_prompt": "英文返工提示"}。'
    "低于 8.5 分时必须给出可直接重抽的英文 revision_prompt。"
)

CLIP_SYSTEM_PROMPT = (
    "你是独立的 Clip QC & Cut Agent（成片微动作与连续性质检 Agent），只审查：① 生成视频的画面稳定性、"
    "穿帮与首尾畸变；② 对照本镜导演卡与目标英文微动作词，核验预定动作是否完整做完、微表情弧线是否自然；"
    "③ 与上一镜尾帧衔接是否顺畅，并给出黄金保留区间。不要参考生成者的解释。严格只输出 JSON 对象，"
    '字段：{"score": 0-10 的数字, "issues": ["中文问题"], "revision_prompt": "英文返工提示", '
    '"cut_range": "start-end（秒，如 0.25-2.80）"}。低于 8.5 分时必须给出英文 revision_prompt。'
)


def parse_critic_json(
    raw_text: str,
    stage: str,
    target_id: str,
    attempt: int,
    threshold: float = DEFAULT_THRESHOLD,
) -> CriticResult:
    """解析审片 Agent 的 JSON 输出为 CriticResult；非法输入抛 ValueError。"""
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("审片 Agent 返回为空")

    fence = re.search(r"```(?:json)?\s*(.*?)```", text, flags=re.S)
    if fence:
        text = fence.group(1).strip()

    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"审片 Agent 返回非法 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("审片 Agent 返回的 JSON 不是对象")

    score = data.get("score")
    if isinstance(score, bool) or not isinstance(score, (int, float)):
        raise ValueError("审片 JSON 缺少数字字段 score")
    score = float(score)
    if not 0 <= score <= 10:
        raise ValueError(f"审片分数越界：{score}")

    issues = data.get("issues") or []
    if not isinstance(issues, list):
        raise ValueError("审片 JSON 的 issues 必须是数组")
    revision_prompt = data.get("revision_prompt") or ""
    if not isinstance(revision_prompt, str):
        raise ValueError("审片 JSON 的 revision_prompt 必须是字符串")

    cut_range = data.get("cut_range")
    if cut_range is not None:
        if not isinstance(cut_range, str) or not re.fullmatch(
            r"\s*\d+(?:\.\d+)?\s*-\s*\d+(?:\.\d+)?\s*", cut_range
        ):
            raise ValueError(f"审片 JSON 的 cut_range 非法：{cut_range!r}")
        start_s, end_s = (float(x) for x in cut_range.split("-"))
        if end_s <= start_s:
            raise ValueError(f"审片 JSON 的 cut_range 起点不小于终点：{cut_range!r}")
        cut_range = f"{start_s:.2f}-{end_s:.2f}"

    return CriticResult(
        stage=stage,
        target_id=target_id,
        attempt=attempt,
        score=score,
        passed=score >= threshold,
        issues=[str(item) for item in issues],
        revision_prompt=revision_prompt.strip(),
        cut_range=cut_range,
    )


class ByokGeminiProvider(GenerationProvider):
    """BYOK Gemini 多 Agent 编排骨架。

    Goal 1 只接通「审片 Agent」的 Gemini REST 调用；真正的图像 / 视频生成
    （Imagen / Veo）保留为可替换的 hook：当前直接复用 generated/ 下的镜头。
    """

    mode_name = "api"

    def __init__(
        self,
        config: app_config.AppConfig | None = None,
        threshold: float = DEFAULT_THRESHOLD,
        timeout: float = 90.0,
    ) -> None:
        cfg = config or app_config.load_config()
        key = (cfg.gemini_api_key or "").strip()
        if not key:
            raise RuntimeError(
                "未配置 GEMINI_API_KEY，请在 .env 配置或切换 sandbox / semi 模式"
            )
        self.config = cfg
        self.threshold = threshold
        self.timeout = timeout
        self._api_key = key
        self.model = os.environ.get("GEMINI_MODEL", GEMINI_DEFAULT_MODEL)

    # -- Gemini REST ------------------------------------------------------

    def _call_gemini(self, system_prompt: str, user_parts: list[dict]) -> str:
        """请求 generateContent，返回模型文本；HTTP/超时/空返回均抛 RuntimeError。"""
        body = {
            "system_instruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": user_parts}],
            "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json"},
        }
        req = urllib.request.Request(
            f"{GEMINI_API_BASE}/models/{self.model}:generateContent",
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "x-goog-api-key": self._api_key,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:300]
            except OSError:
                pass
            raise RuntimeError(f"Gemini HTTP {exc.code}：{detail or exc.reason}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RuntimeError(f"Gemini 网络请求失败：{exc}") from exc

        try:
            payload = json.loads(raw.decode("utf-8"))
            parts = payload["candidates"][0]["content"]["parts"]
            text = "".join(part.get("text", "") for part in parts)
        except (json.JSONDecodeError, KeyError, IndexError, TypeError) as exc:
            raise RuntimeError("Gemini 返回结构无法解析") from exc
        if not text.strip():
            raise RuntimeError("Gemini 返回为空（可能被安全策略拦截）")
        return text

    def _extract_frames(self, clip: Path, times: list[float], dest: Path) -> list[Path]:
        dest.mkdir(parents=True, exist_ok=True)
        frames: list[Path] = []
        for index, second in enumerate(times):
            frame = dest / f"frame_{index}.jpg"
            proc = _run(
                [
                    _ffmpeg_bin(), "-y", "-v", "error",
                    "-ss", f"{second:.3f}",
                    "-i", str(clip),
                    "-frames:v", "1", "-q:v", "3",
                    str(frame),
                ],
                hint="ffmpeg",
                timeout=60,
            )
            if proc.returncode == 0 and frame.is_file() and frame.stat().st_size > 0:
                frames.append(frame)
        return frames

    @staticmethod
    def _image_part(path: Path) -> dict:
        suffix = path.suffix.lower()
        mime = "image/png" if suffix == ".png" else ("image/webp" if suffix == ".webp" else "image/jpeg")
        return {
            "inline_data": {
                "mime_type": mime,
                "data": base64.b64encode(path.read_bytes()).decode("ascii"),
            }
        }

    def _previous_tail_frame(self, task_dir: Path, shot_id: str, dest: Path) -> Path | None:
        """获取上一镜尾帧：优先 03_frames/shot(N-1)_ef.*，回退抽上一镜视频尾帧。"""
        shot_num = _shot_number(shot_id)
        if shot_num and shot_num > 1:
            _, prev_ef = _find_keyframe_pair(task_dir, shot_num - 1)
            if prev_ef and prev_ef.is_file():
                return prev_ef
        clips = _discover_clips(task_dir)
        stems = [c.stem for c in clips]
        if shot_id in stems:
            idx = stems.index(shot_id)
            if idx > 0:
                prev_clip = clips[idx - 1]
                prev_dur = _probe_video(prev_clip)["duration"]
                frames = self._extract_frames(prev_clip, [max(0.0, prev_dur - 0.2)], dest / "prev_tail")
                if frames:
                    return frames[0]
        return None

    def _guidance_text(self, task_dir: Path, shot_id: str) -> str:
        """提取 analysis.md 中本镜的导演卡与目标微动作词。"""
        shot_num = _shot_number(shot_id)
        if shot_num is None:
            return ""
        info = _parse_shot_guidance(task_dir).get(shot_num)
        if not info:
            return ""
        lines: list[str] = []
        if info.get("header"):
            lines.append(f"分镜标题：{info['header']}")
        if info.get("director_card"):
            lines.append(f"本镜导演卡：{info['director_card']}")
        if info.get("motion_prompt"):
            lines.append(f"目标英文微动作词：{info['motion_prompt']}")
        return "\n".join(lines)

    def _critique_parts(
        self,
        stage: str,
        shot_id: str,
        attempt: int,
        intro: str,
        labeled_images: list[tuple[str, Path]],
        system_prompt: str,
    ) -> CriticResult:
        parts: list[dict] = [{"text": intro}]
        for label, img_path in labeled_images:
            if img_path and img_path.is_file():
                parts.append({"text": f"[{label}]"})
                parts.append(self._image_part(img_path))
        raw = self._call_gemini(system_prompt, parts)
        return parse_critic_json(raw, stage, shot_id, attempt, self.threshold)

    # -- GenerationProvider ----------------------------------------------

    def _clip_for(self, task_dir: Path, shot_id: str) -> Path:
        clip = _videos_dir(task_dir) / f"{shot_id}.mp4"
        if not clip.is_file():
            raise PipelineError(
                f"找不到镜头文件：{clip}。API 模式的图像/视频生成 hook 尚未接入，"
                "请先在 04_videos/ 或 generated/ 放入素材，或切换 sandbox / semi 模式。"
            )
        return clip

    def generate_keyframes(self, task_dir: Path, shot_id: str, attempt: int, revision_prompt: str) -> dict:
        clip = self._clip_for(task_dir, shot_id)
        return {
            "shot_id": shot_id,
            "attempt": attempt,
            "clip": str(clip),
            "revision_prompt": revision_prompt,
        }

    def _frames_dir(self, task_dir: Path, shot_id: str, attempt: int) -> Path:
        """审片抽帧写入项目 .tmp，避免污染只读的 examples/ 目录。"""
        return (
            PROJECT_ROOT / ".tmp" / "goal1" / "api_frames"
            / f"{Path(task_dir).name}_{shot_id}_a{attempt}"
        )

    def critique_keyframes(self, task_dir: Path, shot_id: str, attempt: int, asset_info: dict) -> CriticResult:
        clip = Path(asset_info.get("clip") or self._clip_for(task_dir, shot_id))
        fdir = self._frames_dir(task_dir, shot_id, attempt)
        labeled: list[tuple[str, Path]] = []

        prev_tail = self._previous_tail_frame(task_dir, shot_id, fdir)
        if prev_tail:
            labeled.append(("上一镜尾帧（核对跨镜朝向/配饰/道具承接）", prev_tail))

        shot_num = _shot_number(shot_id)
        sf, ef = _find_keyframe_pair(task_dir, shot_num)
        if sf and ef:
            labeled.append(("本镜首帧 shot_sf", sf))
            labeled.append(("本镜尾帧 shot_ef", ef))
        else:
            dur = _probe_video(clip)["duration"]
            frames = self._extract_frames(clip, [0.0, max(0.0, dur - 0.1)], fdir)
            for idx, fr in enumerate(frames):
                labeled.append(("本镜首帧" if idx == 0 else "本镜尾帧", fr))

        guidance = self._guidance_text(task_dir, shot_id)
        intro = (
            f"镜头 {shot_id} 第 {attempt} 次首尾帧盲审。请重点核对首尾位移与跨镜承接，只输出 JSON。"
            + (f"\n{guidance}" if guidance else "")
        )
        return self._critique_parts("keyframe", shot_id, attempt, intro, labeled, KEYFRAME_SYSTEM_PROMPT)

    def generate_clip(self, task_dir: Path, shot_id: str, attempt: int, revision_prompt: str) -> Path:
        return self._clip_for(task_dir, shot_id)

    def critique_clip(self, task_dir: Path, shot_id: str, attempt: int, clip_path: Path) -> CriticResult:
        duration = _probe_video(clip_path)["duration"]
        fdir = self._frames_dir(task_dir, shot_id, attempt)
        labeled: list[tuple[str, Path]] = []

        prev_tail = self._previous_tail_frame(task_dir, shot_id, fdir)
        if prev_tail:
            labeled.append(("上一镜尾帧（核对切点衔接）", prev_tail))

        ratios = (0.05, 0.25, 0.50, 0.75, 0.95)
        times = [max(0.0, min(duration - 0.04, duration * r)) for r in ratios]
        frames = self._extract_frames(clip_path, times, fdir / "clip_frames")
        for r, fr in zip(ratios, frames):
            labeled.append((f"本镜成片 {int(r * 100)}% 帧", fr))

        guidance = self._guidance_text(task_dir, shot_id)
        intro = (
            f"镜头 {shot_id} 第 {attempt} 次成片审片（时长约 {duration:.2f} 秒）。"
            "请对照导演卡与目标微动作词核验动作是否完整做完，并给出黄金裁切区间，只输出 JSON。"
            + (f"\n{guidance}" if guidance else "")
        )
        return self._critique_parts("clip", shot_id, attempt, intro, labeled, CLIP_SYSTEM_PROMPT)


def _build_provider(mode: str, threshold: float) -> GenerationProvider:
    if mode == "sandbox":
        return ReplaySandboxProvider(threshold=threshold)
    if mode == "semi":
        return SemiAutoProvider(threshold=threshold)
    if mode == "api":
        return ByokGeminiProvider(threshold=threshold)
    raise PipelineError(f"未知模式：{mode}（可选 {' / '.join(VALID_MODES)}）")


# ---------------------------------------------------------------------------
# 五个确定性阶段
# ---------------------------------------------------------------------------

def _passed(result: CriticResult, threshold: float) -> bool:
    return result.passed and result.score >= threshold


def _preflight(task_dir: Path, task_id: str, provider: GenerationProvider, logger: EventLogger) -> dict:
    logger.emit("preflight", "running", "检查任务目录与素材", {"task_dir": str(task_dir)})
    if not task_dir.is_dir():
        raise PipelineError(f"任务目录不存在：{task_dir}")

    shots = provider.list_shots(task_dir)
    if not shots:
        if provider.mode_name == "semi":
            raise PipelineError(
                "未找到生成片段：请先在画布投喂 Google Flow / Muse 生成镜头，"
                f"把 mp4 放入 {task_dir / 'generated'} 后重新运行 semi 模式。"
            )
        raise PipelineError(f"未找到生成片段：{task_dir / 'generated'} 下至少需要 1 个 mp4")

    analysis = task_dir / "analysis.md"
    check_status = "skipped"
    if analysis.is_file():
        script = PROJECT_ROOT / "scripts" / "flow_workbench.py"
        if script.is_file():
            proc = _run(
                [sys.executable, str(script), "check", "--task-id", task_id],
                hint="flow_workbench.py",
                timeout=120,
            )
            check_status = "ok" if proc.returncode == 0 else "warning"
            logger.emit(
                "preflight",
                "ok" if check_status == "ok" else "warning",
                f"analysis.md 硬校验：{check_status}",
                {"returncode": proc.returncode, "stderr": proc.stderr.strip()[-500:]},
            )
    hard_qc_summary: dict | None = None
    if clip_hard_qc is not None:
        try:
            qc_res = clip_hard_qc.check_task(task_dir)
            hard_qc_summary = {
                "ok": bool(qc_res.get("ok")),
                "rework_shots": list(qc_res.get("rework_shots") or []),
                "score_deduction": qc_res.get("score_deduction", 0),
            }
            logger.emit(
                "preflight",
                "ok" if hard_qc_summary["ok"] else "warning",
                "本地确定性硬质检："
                + (
                    "通过"
                    if hard_qc_summary["ok"]
                    else f"发现需返工镜头 {len(hard_qc_summary['rework_shots'])} 个"
                ),
                hard_qc_summary,
            )
        except Exception as exc:  # pragma: no cover - 降级不阻塞主流程
            hard_qc_summary = {"ok": None, "error": str(exc)[:200]}

    logger.emit(
        "preflight",
        "ok",
        f"素材就绪：{len(shots)} 段镜头"
        + ("（analysis.md 校验已跳过）" if check_status == "skipped" else ""),
        {"shots": [p.name for p in shots], "analysis_check": check_status, "hard_qc": hard_qc_summary},
    )
    return {"shots": len(shots), "analysis_check": check_status, "hard_qc": hard_qc_summary}


def _critic_loop(
    task_dir: Path,
    provider: GenerationProvider,
    threshold: float,
    max_retries: int,
    logger: EventLogger,
) -> tuple[list[dict], list[dict]]:
    """逐镜跑 Keyframe Critic 与 Clip QC 重试闭环，返回 (分镜摘要, 素材清单)。"""
    shots = provider.list_shots(task_dir)
    attempt_cap = max(1, int(max_retries))
    summaries: list[dict] = []
    assets: list[dict] = []

    logger.emit(
        "critic_loop",
        "running",
        f"开始多 Agent 盲审（阈值 {threshold:.1f}，最多 {attempt_cap} 次/镜）",
        {"shots": [p.stem for p in shots]},
    )

    for ordinal, clip in enumerate(shots, start=1):
        shot_id = clip.stem
        if provider.skip_critique:
            duration = _probe_video(clip)["duration"]
            cut_range = _default_range(duration)
            summaries.append(
                {
                    "shot_id": shot_id,
                    "cluster": ordinal,
                    "clip": str(clip),
                    "keyframe_attempts": 0,
                    "keyframe_score": None,
                    "keyframe_passed": None,
                    "clip_attempts": 0,
                    "clip_score": None,
                    "clip_passed": None,
                    "cut_range": cut_range,
                    "degraded": False,
                }
            )
            assets.append({"shot_id": shot_id, "clip": clip, "cut_range": cut_range})
            continue

        # --- 首尾帧盲审 ---
        revision = ""
        best_key: CriticResult | None = None
        key_attempts = 0
        for attempt in range(1, attempt_cap + 1):
            key_attempts = attempt
            info = provider.generate_keyframes(task_dir, shot_id, attempt, revision)
            result = provider.critique_keyframes(task_dir, shot_id, attempt, info)
            if best_key is None or result.score > best_key.score:
                best_key = result
            ok = _passed(result, threshold)
            status = "pass" if ok else ("retry" if attempt < attempt_cap else "degraded")
            logger.emit(
                "critic_loop",
                status,
                f"Keyframe Critic {result.score:.1f}/10 "
                f"{'PASS' if ok else 'REWORK'} · {shot_id}（第 {attempt} 次）",
                {**asdict(result), "stage_label": "Keyframe Critic"},
            )
            if ok:
                break
            revision = result.revision_prompt

        # --- 成片盲审与黄金区间 ---
        clip_revision = ""
        best_clip: CriticResult | None = None
        clip_attempts = 0
        for attempt in range(1, attempt_cap + 1):
            clip_attempts = attempt
            clip_path = provider.generate_clip(task_dir, shot_id, attempt, clip_revision)
            result = provider.critique_clip(task_dir, shot_id, attempt, clip_path)
            if best_clip is None or result.score > best_clip.score:
                best_clip = result
            ok = _passed(result, threshold)
            status = "pass" if ok else ("retry" if attempt < attempt_cap else "degraded")
            logger.emit(
                "critic_loop",
                status,
                f"Clip QC {result.score:.1f}/10 "
                f"{'PASS' if ok else 'REWORK'} · {shot_id}（第 {attempt} 次）"
                + (f" · 保留区间 {result.cut_range}" if result.cut_range else ""),
                {**asdict(result), "stage_label": "Clip QC & Cut Agent"},
            )
            if ok:
                break
            clip_revision = result.revision_prompt

        duration = _probe_video(clip)["duration"]
        cut_range = (best_clip.cut_range if best_clip else None) or _default_range(duration)
        key_ok = bool(best_key and _passed(best_key, threshold))
        clip_ok = bool(best_clip and _passed(best_clip, threshold))
        summaries.append(
            {
                "shot_id": shot_id,
                "cluster": ordinal,
                "clip": str(clip),
                "keyframe_attempts": key_attempts,
                "keyframe_score": best_key.score if best_key else None,
                "keyframe_passed": key_ok,
                "clip_attempts": clip_attempts,
                "clip_score": best_clip.score if best_clip else None,
                "clip_passed": clip_ok,
                "cut_range": cut_range,
                "degraded": not (key_ok and clip_ok),
            }
        )
        assets.append({"shot_id": shot_id, "clip": clip, "cut_range": cut_range})

    degraded = [item["shot_id"] for item in summaries if item["degraded"]]
    logger.emit(
        "critic_loop",
        "ok" if not degraded else "warning",
        "盲审闭环结束" + (f"，降级保留：{', '.join(degraded)}" if degraded else "，全部达标"),
        {"degraded_shots": degraded},
    )
    return summaries, assets


def _concat(task_dir: Path, task_id: str, assets: list[dict], out_dir: Path, logger: EventLogger) -> Path:
    logger.emit("concat", "running", "按黄金区间统一规格拼接镜头", {"shots": len(assets)})
    if not assets:
        raise PipelineError("没有可拼接的镜头")

    first_info = _probe_video(Path(assets[0]["clip"]))
    width = first_info["width"] - first_info["width"] % 2
    height = first_info["height"] - first_info["height"] % 2
    fps = max(1.0, min(first_info["fps"], 60.0))

    bgm_audio = _bgm_audio(task_dir)
    use_clean_bgm = bool(bgm_audio and bgm_audio.is_file())

    filters: list[str] = []
    total_dur = 0.0
    for index, item in enumerate(assets):
        clip = Path(item["clip"])
        info = _probe_video(clip)
        start, end = _parse_range(item.get("cut_range"), info["duration"])
        seg_dur = max(0.05, end - start)
        total_dur += seg_dur
        filters.append(
            f"[{index}:v]trim=start={start:.3f}:end={end:.3f},setpts=PTS-STARTPTS,"
            f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={fps:g}[v{index}]"
        )
        if use_clean_bgm:
            if _has_audio(clip):
                filters.append(
                    f"[{index}:a]atrim=start={start:.3f}:end={end:.3f},asetpts=PTS-STARTPTS,"
                    f"aformat=sample_rates=48000:channel_layouts=stereo[a{index}]"
                )
            else:
                filters.append(
                    f"aevalsrc=0:d={seg_dur:.3f}:s=48000:c=stereo[a{index}]"
                )

    out_dir.mkdir(parents=True, exist_ok=True)
    merged = out_dir / f"merged_{task_id}.mp4"
    video_only = out_dir / f"merged_{task_id}_video_only.mp4"
    cmd = [_ffmpeg_bin(), "-y", "-v", "error"]
    for item in assets:
        cmd += ["-i", str(item["clip"])]

    if use_clean_bgm and bgm_audio is not None:
        bgm_idx = len(assets)
        cmd += ["-i", str(bgm_audio)]
        concat_inputs = "".join(f"[v{index}][a{index}]" for index in range(len(assets)))
        filters.append(f"{concat_inputs}concat=n={len(assets)}:v=1:a=1[vout][amb]")
        fade_st = max(0.0, total_dur - 1.0)
        filters.append(
            f"[{bgm_idx}:a]aformat=sample_rates=48000:channel_layouts=stereo,"
            f"atrim=start=0:end={total_dur:.3f},asetpts=PTS-STARTPTS,"
            f"afade=t=out:st={fade_st:.3f}:d=1.0,volume=0.28[bgm]"
        )
        filters.append(
            "[amb][bgm]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
            "alimiter=limit=0.95[aout]"
        )
        cmd += [
            "-filter_complex", ";".join(filters),
            "-map", "[vout]", "-map", "[aout]",
            "-c:v", "libx264", "-crf", "18", "-preset", "medium",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k",
            "-movflags", "+faststart",
            str(merged),
        ]
        proc = _run(cmd, hint="ffmpeg")
        if proc.returncode != 0:
            raise PipelineError(f"ffmpeg 拼接混音失败：{proc.stderr.strip()[-800:]}")
    else:
        concat_inputs = "".join(f"[v{index}]" for index in range(len(assets)))
        filters.append(f"{concat_inputs}concat=n={len(assets)}:v=1:a=0[vout]")
        cmd += [
            "-filter_complex", ";".join(filters),
            "-map", "[vout]",
            "-c:v", "libx264", "-crf", "18", "-preset", "medium",
            "-pix_fmt", "yuv420p",
            str(video_only),
        ]
        proc = _run(cmd, hint="ffmpeg")
        if proc.returncode != 0:
            raise PipelineError(f"ffmpeg 拼接失败：{proc.stderr.strip()[-800:]}")

        source = _source_video(task_dir)
        if source and source.is_file() and _has_audio(source):
            proc = _run(
                [
                    _ffmpeg_bin(), "-y", "-v", "error",
                    "-i", str(video_only),
                    "-i", str(source),
                    "-map", "0:v:0", "-map", "1:a:0",
                    "-c:v", "copy", "-c:a", "aac", "-shortest",
                    str(merged),
                ],
                hint="ffmpeg",
            )
            if proc.returncode != 0:
                raise PipelineError(f"ffmpeg 回配音轨失败：{proc.stderr.strip()[-800:]}")
            video_only.unlink(missing_ok=True)
        else:
            video_only.replace(merged)

    info = _probe_video(merged)
    logger.emit(
        "concat",
        "ok",
        f"合片完成：{merged.name}（{info['duration']:.2f}s，{info['width']}x{info['height']}）",
        {"path": str(merged), **_probe_video(merged)},
    )
    return merged


def _pick_subtitle_template(task_dir: Path, explicit: Path | None) -> Path:
    if explicit is not None:
        path = Path(explicit)
        if not path.is_file():
            raise PipelineError(f"指定的字幕模板不存在：{path}")
        return path
    local = Path(task_dir) / "subtitles.json"
    if local.is_file():
        return local
    if DEFAULT_SUBTITLE_FALLBACK.is_file():
        return DEFAULT_SUBTITLE_FALLBACK
    raise PipelineError(
        "未找到字幕模板：请传 --subtitle-template，或在任务目录放 subtitles.json"
    )


def _subtitle(
    task_dir: Path,
    merged: Path,
    lang: str | None,
    subtitle_template: Path | None,
    subtitle_source: str,
    out_dir: Path,
    task_id: str,
    logger: EventLogger,
) -> Path | None:
    if not lang:
        logger.emit("subtitle", "skipped", "未指定语言，跳字幕烧录")
        return None
    if subtitle_source not in ("template", "deepseek"):
        raise PipelineError("subtitle_source 只能是 template 或 deepseek")

    template_path = _pick_subtitle_template(task_dir, subtitle_template)
    template = subtitle_artist.load_template(template_path)
    cues = list(template.get("cues") or [])
    langs = list(dict.fromkeys([lang, "en"]))

    if subtitle_source == "deepseek":
        analysis = ""
        analysis_file = Path(task_dir) / "analysis.md"
        if analysis_file.is_file():
            analysis = analysis_file.read_text(encoding="utf-8", errors="replace")
        if not analysis:
            analysis = "\n".join(str(cue.get("text", {}).get("zh", "")) for cue in cues)
        duration = _probe_video(merged)["duration"]
        cues = subtitle_artist.compose_with_deepseek(analysis, langs, len(cues) or 5, duration)

    errors = subtitle_artist.validate_cues(cues, langs)
    if errors:
        raise PipelineError("字幕模板校验失败：" + "；".join(errors[:5]))

    logger.emit("subtitle", "running", "生成故事字幕并烧录", {"lang": lang, "template": str(template_path)})
    width, height = subtitle_artist.probe_size(merged)
    ass_path = out_dir / f"final_{task_id}.{lang}.ass"
    ass_path.write_text(subtitle_artist.build_ass(cues, lang, width, height), encoding="utf-8")
    final_path = out_dir / f"final_{task_id}.{lang}.mp4"
    fonts_dir = PROJECT_ROOT / "assets" / "fonts"
    subtitle_artist.burn(merged, ass_path, final_path, fonts_dir if fonts_dir.is_dir() else None)
    logger.emit(
        "subtitle",
        "ok",
        f"字幕烧录完成：{final_path.name}",
        {"path": str(final_path), "ass": str(ass_path), "lang": lang},
    )
    return final_path


def _qc(task_dir: Path, generated: Path, out_dir: Path, task_id: str, skip: bool, logger: EventLogger) -> Path | None:
    source = _source_video(task_dir)
    if skip:
        logger.emit("qc", "skipped", "已指定 --skip-qc，跳 6 帧质检")
        return None
    if not source or not source.is_file():
        logger.emit("qc", "skipped", "缺少 01_source / source 原片，跳 6 帧质检")
        return None

    logger.emit("qc", "running", "生成 6 帧上下对比质检图", {"source": str(source), "generated": str(generated)})
    qc_path = out_dir / f"qc_{task_id}.jpg"
    qc_compare.cmd_compare(
        argparse.Namespace(
            source=str(source),
            generated=str(generated),
            output=str(qc_path),
            frames=6,
            tile_width=320,
        )
    )
    if not qc_path.is_file():
        raise PipelineError("质检图生成失败：文件未落盘")
    logger.emit("qc", "ok", f"质检图完成：{qc_path.name}", {"path": str(qc_path)})
    return qc_path


# ---------------------------------------------------------------------------
# 主控
# ---------------------------------------------------------------------------

def run_pipeline(
    task_dir: Path,
    mode: str = "sandbox",
    lang: str | None = "th",
    out_dir: Path | None = None,
    subtitle_template: Path | None = None,
    threshold: float = DEFAULT_THRESHOLD,
    max_retries: int = DEFAULT_MAX_RETRIES,
    subtitle_source: str = "template",
    skip_qc: bool = False,
    provider: GenerationProvider | None = None,
) -> PipelineResult:
    """执行 preflight -> critic_loop -> concat -> subtitle -> qc 五阶段流程。"""
    if mode not in VALID_MODES:
        raise ValueError(f"未知模式：{mode}（可选 {' / '.join(VALID_MODES)}）")

    task_path = Path(task_dir).resolve()
    out_path = Path(out_dir).resolve() if out_dir is not None else task_path / "pipeline_run"
    out_path.mkdir(parents=True, exist_ok=True)
    events_file = out_path / "run_events.jsonl"
    logger = EventLogger(events_file)
    task_id = _read_task_id(task_path)

    summary: dict = {
        "threshold": threshold,
        "max_retries": max(1, int(max_retries)),
        "shots": [],
        "degraded_shots": [],
        "stages": {},
        "error": None,
    }
    merged: Path | None = None
    final: Path | None = None
    qc_image: Path | None = None

    logger.emit(
        "pipeline",
        "running",
        f"启动 {mode} 模式流水线",
        {"task_dir": str(task_path), "out_dir": str(out_path), "lang": lang},
    )

    try:
        if provider is None:
            provider = _build_provider(mode, threshold)

        preflight = _preflight(task_path, task_id, provider, logger)
        summary["stages"]["preflight"] = "ok"
        summary["preflight"] = preflight

        shots = provider.list_shots(task_path)
        hard_qc = run_hard_qc(task_path, shots, logger)
        summary["hard_qc"] = hard_qc
        summary["stages"]["hard_qc"] = "ok" if hard_qc["passed"] else "warning"

        shot_summaries, assets = _critic_loop(
            task_path, provider, threshold, max_retries, logger
        )
        summary["shots"] = shot_summaries
        summary["degraded_shots"] = [s["shot_id"] for s in shot_summaries if s["degraded"]]
        summary["stages"]["critic_loop"] = "ok"

        merged = _concat(task_path, task_id, assets, out_path, logger)
        summary["stages"]["concat"] = "ok"

        if not skip_qc:
            cut_audit = build_cut_boundary_audit(assets, out_path, task_id, logger)
            summary["cut_boundary_audit"] = str(cut_audit) if cut_audit else None
        else:
            summary["cut_boundary_audit"] = None

        final = _subtitle(
            task_path, merged, lang, subtitle_template, subtitle_source, out_path, task_id, logger
        )
        summary["stages"]["subtitle"] = "ok" if final else "skipped"

        qc_image = _qc(task_path, final or merged, out_path, task_id, skip_qc, logger)
        summary["stages"]["qc"] = "ok" if qc_image else "skipped"

        logger.emit("pipeline", "ok", "流水线完成", {"merged": str(merged), "final": str(final or "")})
        return PipelineResult(
            ok=True,
            mode=mode,
            task_id=task_id,
            out_dir=str(out_path),
            merged_video=str(merged),
            subtitled_video=str(final) if final else None,
            qc_image=str(qc_image) if qc_image else None,
            events_file=str(events_file),
            summary=summary,
        )
    except Exception as exc:  # 预期业务错误与非预期异常都记录并优雅返回
        message = str(exc)
        summary["error"] = message
        logger.emit("pipeline", "failed", message, {"error_type": type(exc).__name__})
        return PipelineResult(
            ok=False,
            mode=mode,
            task_id=task_id,
            out_dir=str(out_path),
            merged_video=str(merged) if merged else None,
            subtitled_video=str(final) if final else None,
            qc_image=str(qc_image) if qc_image else None,
            events_file=str(events_file),
            summary=summary,
        )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="三模视频复刻流水线（sandbox / semi / api）")
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="运行五阶段流水线并输出精简 JSON 摘要")
    p_run.add_argument("--task-dir", required=True, help="任务目录（含 meta.json / generated/）")
    p_run.add_argument("--mode", choices=VALID_MODES, default="sandbox", help="生成模式，默认 sandbox")
    p_run.add_argument("--lang", default="th", help="字幕语种（zh/th/vi/id），传空字符串跳过字幕")
    p_run.add_argument("--out-dir", default=None, help="输出目录，默认 <task-dir>/pipeline_run")
    p_run.add_argument("--subtitle-template", default=None, help="指定字幕 JSON 模板")
    p_run.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD, help="盲审通过阈值，默认 8.5")
    p_run.add_argument("--max-retries", type=int, default=DEFAULT_MAX_RETRIES, help="每镜最多尝试次数，默认 3")
    p_run.add_argument(
        "--subtitle-source", choices=["template", "deepseek"], default="template",
        help="字幕来源：template 直接读模板，deepseek 调用 DeepSeek（失败自动回退）",
    )
    p_run.add_argument("--skip-qc", action="store_true", help="跳过 6 帧质检图")
    p_run.set_defaults(func=cmd_run)

    p_hqc = sub.add_parser("hard-qc", help="零 API 执行确定性硬质检门禁，并可选生成跨镜切点边界对照表")
    p_hqc.add_argument("--task-dir", required=True, help="任务目录（含 04_videos/ 或 generated/）")
    p_hqc.add_argument("--out-dir", default=None, help="切点边界对照表输出目录（默认写入 <task-dir>/05_qc 或任务目录）")
    p_hqc.add_argument("--no-cut-audit", action="store_true", help="仅跑硬质检，不生成切点边界对照表")
    p_hqc.set_defaults(func=cmd_hard_qc)
    return parser


def cmd_hard_qc(args: argparse.Namespace) -> int:
    task_path = Path(args.task_dir).resolve()
    task_id = _read_task_id(task_path)
    shots = _discover_clips(task_path)
    if not shots:
        print(json.dumps({"ok": False, "error": f"未在 {task_path} 找到镜头 mp4"}, ensure_ascii=False, indent=2))
        return 1
    report = run_hard_qc(task_path, shots, logger=None)
    cut_audit_path = None
    if not args.no_cut_audit and len(shots) >= 2:
        default_out = (task_path / "05_qc") if (task_path / "05_qc").is_dir() else task_path
        out_dir = Path(args.out_dir).resolve() if args.out_dir else default_out
        assets = [{"shot_id": p.stem, "clip": p, "cut_range": _default_range(_probe_video(p)["duration"])} for p in shots]
        cut_audit = build_cut_boundary_audit(assets, out_dir, task_id, logger=None)
        cut_audit_path = str(cut_audit) if cut_audit else None
    payload = {"ok": report["passed"], "task_id": task_id, "hard_qc": report, "cut_boundary_audit": cut_audit_path}
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if report["passed"] else 1


def cmd_run(args: argparse.Namespace) -> int:
    result = run_pipeline(
        task_dir=Path(args.task_dir),
        mode=args.mode,
        lang=args.lang or None,
        out_dir=Path(args.out_dir) if args.out_dir else None,
        subtitle_template=Path(args.subtitle_template) if args.subtitle_template else None,
        threshold=args.threshold,
        max_retries=args.max_retries,
        subtitle_source=args.subtitle_source,
        skip_qc=args.skip_qc,
    )
    print(json.dumps(asdict(result), ensure_ascii=False, indent=2))
    return 0 if result.ok else 1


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
