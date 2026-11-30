"""clip_hard_qc 单元测试：用 ffmpeg lavfi 动态合成 5 类测试素材。"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import clip_hard_qc as qc

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "clip_hard_qc.py"


def _resolvable(bin_name: str) -> bool:
    candidate = Path(bin_name)
    return candidate.is_file() or shutil.which(bin_name) is not None


FFMPEG_AVAILABLE = _resolvable(qc.ffmpeg_bin()) and _resolvable(qc.ffprobe_bin())
pytestmark = pytest.mark.skipif(not FFMPEG_AVAILABLE, reason="需要本机 ffmpeg / ffprobe")


def _ffmpeg(args: list[str]) -> None:
    completed = subprocess.run(
        [qc.ffmpeg_bin(), "-y", "-v", "error", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr


@pytest.fixture(scope="module")
def samples(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """动态合成正常 / 纯黑 / 冻结 / 中段硬切 / 削波爆音素材。"""
    base = tmp_path_factory.mktemp("clip_hard_qc_samples")
    paths = {
        "normal": base / "normal.mp4",
        "black": base / "black.mp4",
        "freeze": base / "freeze.mp4",
        "cut": base / "cut.mp4",
        "loud": base / "loud.mp4",
        "short": base / "short.mp4",
        "sf_ok": base / "sf_ok.png",
        "ef_ok": base / "ef_ok.png",
        "ef_odd": base / "ef_odd.png",
        "ef_mismatch": base / "ef_mismatch.png",
    }

    # 正常视频：动态 testsrc2 + 低音量正弦波（-17 dB 左右，不触发削波告警）
    _ffmpeg(
        [
            "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24:duration=2",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=2",
            "-map", "0:v:0", "-map", "1:a:0", "-shortest",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
            str(paths["normal"]),
        ]
    )
    # 纯黑死帧视频（无音轨）
    _ffmpeg(
        [
            "-f", "lavfi", "-i", "color=black:size=320x240:rate=24:duration=2",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            str(paths["black"]),
        ]
    )
    # 静态冻结视频：SMPTE 彩条全程零运动（非纯黑，只触发冻结规则）
    _ffmpeg(
        [
            "-f", "lavfi", "-i", "smptebars=size=320x240:rate=24:duration=2",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            str(paths["freeze"]),
        ]
    )
    # 中段硬切视频：前 1s testsrc2 动态图案 + 后 1s mandelbrot 动态图案，1.0s 处剧烈跳切
    _ffmpeg(
        [
            "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24:duration=1",
            "-f", "lavfi", "-i", "mandelbrot=size=320x240:rate=24",
            "-filter_complex",
            (
                "[0:v]trim=0:1,setpts=PTS-STARTPTS[v0];"
                "[1:v]trim=0:1,setpts=PTS-STARTPTS[v1];"
                "[v0][v1]concat=n=2:v=1:a=0[v]"
            ),
            "-map", "[v]", "-c:v", "libx264", "-pix_fmt", "yuv420p",
            str(paths["cut"]),
        ]
    )
    # 削波爆音视频：正弦波推高 18dB 后编码，峰值贴近 0 dBFS
    _ffmpeg(
        [
            "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24:duration=2",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=2",
            "-filter_complex", "[1:a]volume=18dB[a]",
            "-map", "0:v:0", "-map", "[a]", "-shortest",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
            str(paths["loud"]),
        ]
    )
    # 过短视频：0.3s
    _ffmpeg(
        [
            "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24:duration=0.3",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            str(paths["short"]),
        ]
    )

    # 首尾帧图像：320x240 合法、321x241 奇数、640x480 尺寸不一致
    _ffmpeg(["-f", "lavfi", "-i", "color=c=blue:s=320x240:d=1", "-frames:v", "1", str(paths["sf_ok"])])
    _ffmpeg(["-f", "lavfi", "-i", "color=c=red:s=320x240:d=1", "-frames:v", "1", str(paths["ef_ok"])])
    _ffmpeg(["-f", "lavfi", "-i", "color=c=red:s=321x241:d=1", "-frames:v", "1", str(paths["ef_odd"])])
    _ffmpeg(["-f", "lavfi", "-i", "color=c=red:s=640x480:d=1", "-frames:v", "1", str(paths["ef_mismatch"])])
    return paths


def _rules(result: dict) -> set[str]:
    return {issue["rule"] for issue in result["issues"]}


# ---------- check_clip：5 类规则 ----------


def test_normal_clip_passes_all_rules(samples: dict[str, Path]) -> None:
    result = qc.check_clip(samples["normal"])
    assert result["passed"] is True
    assert result["verdict"] == "PASS"
    assert result["issues"] == []
    metrics = result["metrics"]
    assert (metrics["width"], metrics["height"]) == (320, 240)
    assert metrics["has_audio"] is True
    assert metrics["black_ratio"] == 0
    assert metrics["freeze_ratio"] < 0.45
    assert metrics["max_volume_db"] < -0.3
    assert metrics["mid_cuts"] == []


def test_black_clip_flags_dead_frames(samples: dict[str, Path]) -> None:
    result = qc.check_clip(samples["black"])
    assert result["verdict"] == "REWORK"
    assert result["passed"] is False
    assert "black_frames" in _rules(result)
    assert result["metrics"]["black_ratio"] > 0.5
    # 无音轨时不得误报削波
    assert "audio_peak" not in _rules(result)


def test_frozen_clip_flags_freeze(samples: dict[str, Path]) -> None:
    result = qc.check_clip(samples["freeze"])
    assert result["verdict"] == "REWORK"
    assert "frozen_frames" in _rules(result)
    assert result["metrics"]["freeze_ratio"] > 0.45
    # SMPTE 彩条非纯黑，不应误报黑帧
    assert "black_frames" not in _rules(result)


def test_mid_hard_cut_flags_warning_with_timestamp(samples: dict[str, Path]) -> None:
    result = qc.check_clip(samples["cut"])
    cut_issues = [issue for issue in result["issues"] if issue["rule"] == "mid_hard_cut"]
    assert len(cut_issues) == 1
    assert cut_issues[0]["severity"] == "WARNING"
    assert result["verdict"] == "WARNING"
    assert any(abs(timestamp - 1.0) <= 0.2 for timestamp in cut_issues[0]["timestamps"])


def test_loud_audio_flags_peak(samples: dict[str, Path]) -> None:
    result = qc.check_clip(samples["loud"])
    audio_issues = [issue for issue in result["issues"] if issue["rule"] == "audio_peak"]
    assert len(audio_issues) == 1
    assert audio_issues[0]["severity"] == "WARNING"
    assert result["verdict"] == "WARNING"
    assert result["metrics"]["max_volume_db"] >= -0.3


def test_too_short_clip_flags_rework(samples: dict[str, Path]) -> None:
    result = qc.check_clip(samples["short"])
    assert result["verdict"] == "REWORK"
    assert "too_short" in _rules(result)


def test_missing_empty_and_corrupt_clips(tmp_path: Path) -> None:
    missing = qc.check_clip(tmp_path / "nope.mp4")
    assert missing["verdict"] == "REWORK"
    assert "missing_file" in _rules(missing)

    empty = tmp_path / "empty.mp4"
    empty.write_bytes(b"")
    empty_result = qc.check_clip(empty)
    assert empty_result["verdict"] == "REWORK"
    assert "empty_file" in _rules(empty_result)

    corrupt = tmp_path / "corrupt.mp4"
    corrupt.write_bytes(b"this is definitely not a video")
    corrupt_result = qc.check_clip(corrupt)
    assert corrupt_result["verdict"] == "REWORK"
    assert "probe_failed" in _rules(corrupt_result)


# ---------- check_keyframe_pair ----------


def test_keyframe_pair_ok(samples: dict[str, Path]) -> None:
    result = qc.check_keyframe_pair(samples["sf_ok"], samples["ef_ok"])
    assert result["passed"] is True
    assert result["verdict"] == "PASS"
    assert result["resolution"] == "320x240"
    assert result["issues"] == []


def test_keyframe_pair_odd_dimensions(samples: dict[str, Path]) -> None:
    result = qc.check_keyframe_pair(samples["sf_ok"], samples["ef_odd"])
    assert result["passed"] is False
    assert "odd_dimensions" in _rules(result)


def test_keyframe_pair_resolution_mismatch(samples: dict[str, Path]) -> None:
    result = qc.check_keyframe_pair(samples["sf_ok"], samples["ef_mismatch"])
    assert result["passed"] is False
    assert "resolution_mismatch" in _rules(result)


def test_keyframe_pair_corrupt_file(samples: dict[str, Path], tmp_path: Path) -> None:
    corrupt = tmp_path / "shot01_ef.jpg"
    corrupt.write_bytes(b"broken image bytes")
    result = qc.check_keyframe_pair(samples["sf_ok"], corrupt)
    assert result["passed"] is False
    assert "probe_failed" in _rules(result)


# ---------- check_task ----------


def _copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)


def test_check_task_scans_pairs_and_excludes_merged(samples: dict[str, Path], tmp_path: Path) -> None:
    task = tmp_path / "task"
    videos = task / "04_videos"
    frames = task / "03_frames"
    _copy(samples["normal"], videos / "01_shot1.mp4")
    _copy(samples["black"], videos / "02_shot2.mp4")
    _copy(samples["black"], videos / "merged_all.mp4")
    _copy(samples["sf_ok"], frames / "shot01_sf.png")
    _copy(samples["ef_ok"], frames / "shot01_ef.png")

    result = qc.check_task(task)

    assert result["ok"] is False
    clip_names = [clip["shot"] for clip in result["details"]["clips"]]
    assert clip_names == ["01_shot1", "02_shot2"]
    assert "02_shot2" in result["rework_shots"]
    assert result["score_deduction"] > 0
    pair = result["details"]["keyframe_pairs"][0]
    assert pair["shot"] == "shot01"
    assert pair["passed"] is True
    assert result["summary"]["pairs_total"] == 1
    assert result["summary"]["clips_total"] == 2


def test_check_task_legacy_dirs_and_clean_pass(samples: dict[str, Path], tmp_path: Path) -> None:
    task = tmp_path / "legacy_task"
    _copy(samples["normal"], task / "generated" / "01_shot1.mp4")

    result = qc.check_task(task)

    assert result["frames_dir"] is None
    assert result["videos_dir"] == str(task / "generated")
    assert result["ok"] is True
    assert result["score_deduction"] == 0
    assert result["rework_shots"] == []
    assert [clip["shot"] for clip in result["details"]["clips"]] == ["01_shot1"]


def test_check_task_missing_dir_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        qc.check_task(tmp_path / "not_exists")


# ---------- CLI ----------


def _cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )


def test_cli_clip_pass(samples: dict[str, Path]) -> None:
    completed = _cli("clip", str(samples["normal"]))
    assert completed.returncode == 0, completed.stderr
    payload = json.loads(completed.stdout)
    assert payload["verdict"] == "PASS"


def test_cli_clip_rework(samples: dict[str, Path]) -> None:
    completed = _cli("clip", str(samples["black"]))
    assert completed.returncode == 1, completed.stderr
    payload = json.loads(completed.stdout)
    assert payload["verdict"] == "REWORK"


def test_cli_task_pass(samples: dict[str, Path], tmp_path: Path) -> None:
    task = tmp_path / "cli_task"
    _copy(samples["normal"], task / "04_videos" / "01_shot1.mp4")

    completed = _cli("task", "--task-dir", str(task))
    assert completed.returncode == 0, completed.stderr
    payload = json.loads(completed.stdout)
    assert payload["ok"] is True
    assert payload["summary"]["clips_total"] == 1


def test_cli_task_rework(samples: dict[str, Path], tmp_path: Path) -> None:
    task = tmp_path / "cli_task_rework"
    _copy(samples["black"], task / "04_videos" / "01_shot1.mp4")

    completed = _cli("task", "--task-dir", str(task))
    assert completed.returncode == 1, completed.stderr
    payload = json.loads(completed.stdout)
    assert payload["ok"] is False
    assert "01_shot1" in payload["rework_shots"]
