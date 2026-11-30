"""subtitle_artist 单测：模板校验、ASS 结构、路径转义、DeepSeek 回退、真实烧录。"""

from __future__ import annotations

import copy
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import subtitle_artist as sa  # noqa: E402

TEMPLATE_PATH = ROOT / "assets" / "subtitles" / "taofeng_haifeng.json"
ALL_LANGS = ["zh", "th", "vi", "id"]


@pytest.fixture()
def template() -> dict:
    return sa.load_template(TEMPLATE_PATH)


def make_cues(n: int) -> list[dict]:
    cues = []
    for i in range(n):
        start = 1.0 + i * 5
        cues.append(
            {
                "start": start,
                "end": start + 4,
                "kind": "line",
                "text": {
                    "zh": f"第{i + 1}句",
                    "th": f"ประโยคที่ {i + 1}",
                    "vi": f"Câu {i + 1}",
                    "id": f"Kalimat {i + 1}",
                    "en": f"LINE {i + 1}",
                },
            }
        )
    return cues


# ---------------------------------------------------------------------------
# 模板校验
# ---------------------------------------------------------------------------

def test_template_valid(template: dict) -> None:
    assert sa.validate_cues(template["cues"], template["langs"]) == []


def test_validate_too_few() -> None:
    errors = sa.validate_cues(make_cues(3), ALL_LANGS)
    assert any("4–6" in err for err in errors)


def test_validate_too_many() -> None:
    errors = sa.validate_cues(make_cues(7), ALL_LANGS)
    assert any("4–6" in err for err in errors)


def test_validate_overlap() -> None:
    cues = make_cues(4)
    cues[2]["start"] = cues[1]["end"] - 1
    errors = sa.validate_cues(cues, ALL_LANGS)
    assert any("重叠" in err for err in errors)


def test_validate_missing_lang() -> None:
    cues = make_cues(4)
    del cues[1]["text"]["th"]
    errors = sa.validate_cues(cues, ALL_LANGS)
    assert any("th" in err for err in errors)


def test_validate_title_not_last() -> None:
    cues = make_cues(4)
    cues[0]["kind"] = "title"
    errors = sa.validate_cues(cues, ALL_LANGS)
    assert any("最后" in err for err in errors)


def test_validate_two_titles() -> None:
    cues = make_cues(4)
    cues[0]["kind"] = "title"
    cues[-1]["kind"] = "title"
    errors = sa.validate_cues(cues, ALL_LANGS)
    assert any("至多 1 条" in err for err in errors)


# ---------------------------------------------------------------------------
# ASS 生成
# ---------------------------------------------------------------------------

def _style_line(ass: str, name: str) -> list[str]:
    line = next(x for x in ass.splitlines() if x.startswith(f"Style: {name},"))
    return line.split(",")


def test_ass_header_resolution_and_colors(template: dict) -> None:
    ass = sa.build_ass(template["cues"], "zh", 1080, 1920)
    assert "PlayResX: 1080" in ass
    assert "PlayResY: 1920" in ass
    main = _style_line(ass, "Main")
    assert main[3] == "&H00EBF4F7"  # 奶白 #F7F4EB
    assert main[16] == "0" and main[17] == "0"  # Outline=0, Shadow=0
    shadow = _style_line(ass, "Shadow")
    assert shadow[3] == "&H99000000"  # 黑色约 60% 透明


def test_ass_two_layer_soft_shadow(template: dict) -> None:
    ass = sa.build_ass(template["cues"], "th", 1080, 1920)
    dialogues = [x for x in ass.splitlines() if x.startswith("Dialogue:")]
    assert len(dialogues) == 2 * len(template["cues"])
    shadows = [x for x in dialogues if x.startswith("Dialogue: 0,")]
    mains = [x for x in dialogues if x.startswith("Dialogue: 1,")]
    assert all("\\blur6" in x for x in shadows)
    assert all("\\blur6" not in x for x in mains)
    assert all("\\fad(600,600)" in x or "\\fad(900,1400)" in x for x in mains)


def test_ass_title_centered(template: dict) -> None:
    ass = sa.build_ass(template["cues"], "vi", 1080, 1920)
    title_lines = [x for x in ass.splitlines() if "TitleMain" in x and x.startswith("Dialogue:")]
    assert len(title_lines) == 1
    assert "\\an5" in title_lines[0]
    assert "\\fad(900,1400)" in title_lines[0]
    assert "TitleShadow" in ass


def test_ass_font_mapping(template: dict) -> None:
    expected = {
        "zh": "Noto Serif SC",
        "th": "Noto Serif Thai",
        "vi": "Be Vietnam Pro",
        "id": "Cormorant Garamond",
    }
    for lang, font in expected.items():
        ass = sa.build_ass(template["cues"], lang, 1080, 1920)
        assert _style_line(ass, "Main")[1] == font
    assert "\\fnCormorant Garamond" in ass  # 英文副行
    assert "\\fsp" in ass
    assert "THE WIND COMES FROM THE HILLS" in ass  # 副行全大写


def test_ass_font_size_portrait_landscape(template: dict) -> None:
    portrait = sa.build_ass(template["cues"], "zh", 1080, 1920)
    assert _style_line(portrait, "Main")[2] == str(round(0.040 * 1920))
    landscape = sa.build_ass(template["cues"], "zh", 1920, 1080)
    assert _style_line(landscape, "Main")[2] == str(round(0.055 * 1080))


def test_ass_unknown_preset(template: dict) -> None:
    with pytest.raises(ValueError):
        sa.build_ass(template["cues"], "zh", 1080, 1920, preset="nope")


# ---------------------------------------------------------------------------
# 路径转义
# ---------------------------------------------------------------------------

def test_escape_windows_chinese_space_path() -> None:
    raw = '\x44:\x5c\u7d20\u6750 \u76ee\u5f55\x5c\u6210\u7247\'s.ass'
    escaped = sa.escape_filter_path(raw)
    assert escaped == r"D\\:/素材 目录/成片\\\'s.ass"
    # 去掉已知的两处转义后，不应再残留裸反斜杠（确认已全部转正斜杠）
    assert "\\" not in escaped.replace(r"\\:", "").replace(r"\\\'", "")


# ---------------------------------------------------------------------------
# DeepSeek 回退
# ---------------------------------------------------------------------------

def test_deepseek_without_key_falls_back(monkeypatch, capsys) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    cues = sa.compose_with_deepseek("一段分镜分析", ["th"], 5, 38.0)
    assert len(cues) == 5
    assert sa.validate_cues(cues, ALL_LANGS) == []
    assert "DEEPSEEK_API_KEY" in capsys.readouterr().err


def test_deepseek_invalid_json_falls_back(monkeypatch, capsys) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-0000")
    payload = {"choices": [{"message": {"content": "这不是 JSON"}}]}

    class _Resp:
        def read(self) -> bytes:
            return json.dumps(payload).encode("utf-8")

    monkeypatch.setattr(sa.urllib.request, "urlopen", lambda *a, **k: _Resp())
    cues = sa.compose_with_deepseek("一段分镜分析", ["th"], 5, 38.0)
    assert len(cues) == 5
    assert sa.validate_cues(cues, ALL_LANGS) == []
    assert "非法 JSON" in capsys.readouterr().err


def test_deepseek_invalid_schema_falls_back(monkeypatch, capsys) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-0000")
    payload = {"choices": [{"message": {"content": json.dumps({"cues": make_cues(2)})}}]}

    class _Resp:
        def read(self) -> bytes:
            return json.dumps(payload).encode("utf-8")

    monkeypatch.setattr(sa.urllib.request, "urlopen", lambda *a, **k: _Resp())
    cues = sa.compose_with_deepseek("一段分镜分析", ["th"], 5, 38.0)
    assert len(cues) == 5
    assert "校验" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# 真实烧录（ffmpeg + libass）
# ---------------------------------------------------------------------------

def test_real_burn_with_chinese_space_paths(template: dict) -> None:
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        pytest.skip("本机缺少 ffmpeg / ffprobe")

    work = ROOT / ".tmp" / "goal1" / "中文 烧录 测试"
    work.mkdir(parents=True, exist_ok=True)
    video = work / "源 视频.mp4"
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "color=c=0x334455:s=640x360:d=3:r=24",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            str(video),
        ],
        check=True,
        capture_output=True,
    )

    cues = copy.deepcopy(template["cues"][:1])
    ass_path = work / "字幕'文件.ass"
    ass_path.write_text(sa.build_ass(cues, "zh", 640, 360), encoding="utf-8")

    out = sa.burn(video, ass_path, work / "输出 成片.mp4")
    assert out.is_file() and out.stat().st_size > 0
    assert sa.probe_size(out) == (640, 360)
