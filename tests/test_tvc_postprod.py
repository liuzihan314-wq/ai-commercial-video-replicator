"""tvc_postprod 单测：调色预设纯度、BGM 自动查找、真实 ffmpeg 渲染全路径、字幕、QC 幂等追加。"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import tvc_postprod as t  # noqa: E402

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
needs_ffmpeg = pytest.mark.skipif(
    not (FFMPEG and FFPROBE), reason="本机缺少 ffmpeg / ffprobe"
)


# ---------------------------------------------------------------------------
# 测试素材合成
# ---------------------------------------------------------------------------

def _make_clip(path: Path, color: str = "0x334455", freq: int = 440, duration: float = 1.2) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            FFMPEG, "-y", "-v", "error",
            "-f", "lavfi", "-i", f"color=c={color}:s=320x180:d={duration}:r=24",
            "-f", "lavfi", "-i", f"sine=frequency={freq}:duration={duration}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
            str(path),
        ],
        check=True,
        capture_output=True,
    )


def _make_bgm(path: Path, freq: int = 330, duration: float = 6.0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            FFMPEG, "-y", "-v", "error",
            "-f", "lavfi", "-i", f"sine=frequency={freq}:duration={duration}",
            "-ac", "2", "-ar", "48000", str(path),
        ],
        check=True,
        capture_output=True,
    )


def _write_subtitles(path: Path) -> None:
    cues = []
    for i in range(4):
        start = round(0.05 + i * 0.3, 2)
        cues.append(
            {
                "start": start,
                "end": round(start + 0.25, 2),
                "kind": "line",
                "text": {"zh": f"第{i + 1}句", "en": f"LINE {i + 1}"},
            }
        )
    path.write_text(
        json.dumps({"langs": ["zh"], "cues": cues}, ensure_ascii=False),
        encoding="utf-8",
    )


@pytest.fixture()
def task_dir(tmp_path: Path) -> Path:
    """新规范任务目录：2 段分段视频（带原生环境音）+ 干净纯 BGM。"""
    task = tmp_path / "task_bgm"
    _make_clip(task / "04_videos" / "01_shot1.mp4", "0x334455", 440)
    _make_clip(task / "04_videos" / "02_shot2.mp4", "0x554433", 520)
    _make_bgm(task / "01_source" / "bgm.wav")
    return task


@pytest.fixture()
def silent_task(tmp_path: Path) -> Path:
    """无 BGM 的任务目录，验证保留原生环境音的回退路径。"""
    task = tmp_path / "task_nobgm"
    _make_clip(task / "04_videos" / "01_shot1.mp4")
    _make_clip(task / "04_videos" / "02_shot2.mp4", "0x443355", 500)
    return task


# ---------------------------------------------------------------------------
# 调色预设与 BGM 查找
# ---------------------------------------------------------------------------

def test_color_presets_are_pure_video_filters() -> None:
    assert set(t.COLOR_PRESETS) == {"none", "tvc_film", "warm_forest"}
    assert t.COLOR_PRESETS["none"] == ""
    assert t.COLOR_PRESETS["tvc_film"] == "eq=contrast=0.88:saturation=0.82:brightness=0.01"
    for preset_filter in t.COLOR_PRESETS.values():
        assert "drawtext" not in preset_filter.lower()


def test_find_clean_bgm_priority(tmp_path: Path) -> None:
    task = tmp_path / "task"
    (task / "01_source").mkdir(parents=True)
    (task / "source").mkdir()
    (task / "source" / "bgm.wav").write_bytes(b"x")
    (task / "01_source" / "clean_bgm.wav").write_bytes(b"x")
    assert t.find_clean_bgm(task).name == "clean_bgm.wav"
    (task / "01_source" / "bgm.wav").write_bytes(b"x")
    assert t.find_clean_bgm(task).name == "bgm.wav"
    assert t.find_clean_bgm(tmp_path / "missing") is None


def test_unknown_preset_rejected(task_dir: Path) -> None:
    with pytest.raises(ValueError):
        t.render_postprod(task_dir, color_preset="nope")


# ---------------------------------------------------------------------------
# 真实渲染全路径
# ---------------------------------------------------------------------------

@needs_ffmpeg
@pytest.mark.parametrize("preset", ["none", "tvc_film", "warm_forest"])
def test_render_presets_with_auto_bgm(task_dir: Path, tmp_path: Path, preset: str) -> None:
    result = t.render_postprod(
        task_dir, output_dir=tmp_path / f"out_{preset}", color_preset=preset
    )
    output = Path(result["output"])
    assert result["ok"] and output.is_file()
    assert result["clip_count"] == 2
    assert result["bgm"] and "bgm.wav" in result["bgm"]
    assert (result["width"], result["height"]) == (320, 180)
    assert abs(result["duration"] - 1.4) < 0.5
    assert t.has_audio(output)


@needs_ffmpeg
def test_render_with_explicit_bgm_volume(task_dir: Path, tmp_path: Path) -> None:
    out = tmp_path / "out_vol"
    result = t.render_postprod(
        task_dir,
        output_dir=out,
        color_preset="tvc_film",
        bgm_path=task_dir / "01_source" / "bgm.wav",
        bgm_volume=0.2,
    )
    assert Path(result["output"]).is_file()
    assert result["bgm_volume"] == 0.2
    assert result["output"].startswith(str(out))


@needs_ffmpeg
def test_render_with_subtitles(task_dir: Path, tmp_path: Path) -> None:
    template = tmp_path / "subtitles.json"
    _write_subtitles(template)
    out = tmp_path / "out_sub"
    result = t.render_postprod(
        task_dir,
        output_dir=out,
        color_preset="none",
        lang="zh",
        subtitle_template=template,
    )
    final = Path(result["output"])
    assert final.is_file() and final.name.endswith(".zh.mp4")
    assert result["ass"] and Path(result["ass"]).is_file()
    assert "Dialogue:" in Path(result["ass"]).read_text(encoding="utf-8")
    assert t.has_audio(final)
    # 中间无字幕成片在烧录成功后清理
    assert not (out / f"_postprod_{result['task_id']}_nosub.mp4").exists()


@needs_ffmpeg
def test_render_without_bgm_falls_back(silent_task: Path, tmp_path: Path) -> None:
    assert t.find_clean_bgm(silent_task) is None
    result = t.render_postprod(silent_task, output_dir=tmp_path / "out_plain", color_preset="none")
    assert result["bgm"] is None
    assert Path(result["output"]).is_file()
    # 无 BGM 仍保留各镜原生环境音（测试片段自带 sine 音轨）
    assert t.has_audio(result["output"])


@needs_ffmpeg
def test_write_qc_note_is_idempotent(tmp_path: Path) -> None:
    task = tmp_path / "task_qc"
    _make_clip(task / "04_videos" / "01_shot1.mp4")
    note = task / "qc_report.md"
    note.write_text("# 质检报告\n\n已有历史内容，不得覆盖。\n", encoding="utf-8")

    t.render_postprod(task, output_dir=tmp_path / "o1", color_preset="none", write_qc_note=True)
    t.render_postprod(task, output_dir=tmp_path / "o2", color_preset="none", write_qc_note=True)

    text = note.read_text(encoding="utf-8")
    assert "已有历史内容，不得覆盖。" in text
    assert text.count(t.QC_MARKER_START) == 1
    assert text.count(t.QC_MARKER_END) == 1


@needs_ffmpeg
def test_cli_render_json(task_dir: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc = t.main(
        [
            "render",
            "--task-dir", str(task_dir),
            "--preset", "none",
            "--out-dir", str(tmp_path / "cli_out"),
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert payload["ok"] is True
    assert Path(payload["output"]).is_file()
