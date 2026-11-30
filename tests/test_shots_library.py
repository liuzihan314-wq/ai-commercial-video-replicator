"""shots_library.py 单元测试：脱敏、解析、幂等入库、检索与骨架导出。"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

import shots_library as lib

NOTION_ID = '\x300000000000000000000000000000000'
AUTHOR = "SecretAuthor"

META = {
    "task_id": "demo_rich",
    "author": AUTHOR,
    "notion_page_id": NOTION_ID,
    "task_dir": '\x64:\x5csample-project\x5cdata\x5cdemo_rich',
    "local_video": '\x64:\x5csample-project\x5cdata\x5cdemo_rich\x5c01_source\x5cvideo.mp4',
    "title": "演示任务",
}

QC_REPORT = """# 成片质检报告

- 综合判定：9.1/10
- 部分镜头 8.8/10
- 规格：55.5s，720x960
"""

RICH_ANALYSIS = '# \u6f14\u793a\u4efb\u52a1\u5206\u6790\n\n## 1. \u539f\u7247\u6838\u5bf9\u4e0e\u4fe1\u606f\n\n- \u4f5c\u8005\uff1aSecretAuthor\n- Notion \u9875\u9762\uff1a`\x300000000000000000000000000000000`\n- \u672c\u5730\u539f\u7247\uff1a`\x64:\x5csample-project\x5cdata\x5cdemo_rich\x5c01_source\x5cvideo.mp4`\n\n## 3. \u9010\u79d2\u5206\u955c\u62c6\u89e3\n\n- `00:00-00:02`\uff1a\u6f14\u793a\u955c\u5934\u3002\n\n## 4. \u4e3b\u63d0\u793a\u8bcd\uff08\u5546\u4e1a\u5927\u7247\u7cbe\u54c1\u8f68 \xb7 2 \u955c\u6f14\u793a\uff09\n\n**Shot 1\uff08\u6210\u7247\u53d6 1.8s\uff5c9:16\uff5c\u9996\u5e27\u6302\uff1a\u57ab\u56fe 1\uff1a0\xb0 \u8d34\u77f3\u9762\u5e73\u62cd\u5355\u94c3\u7279\u5199 \xb7 \u5fc5\u9501\u53cc\u5e27\uff09**\n\n- \u5bfc\u6f14\u5361\uff1a\u52a8\u4f5c\u52a8\u673a=\u4f38\u624b\u62fe\u8d77\u9676\u94c3\uff5c\u60c5\u7eea\u4e0e\u89c6\u7ebf=\u7531\u5e73\u9759\u8fc7\u6e21\u5230\u4e13\u6ce8\uff5c\u673a\u4f4d\u4e0e\u52a8\u7ebf=0\xb0 \u8d34\u77f3\u9762\u5e73\u62cd\uff0c\u4eba\u7269\u4f4d\u4e8e\u53f3\u4e0a\u540e\u666f\n\n\u9996\u5e27\u56fe\u8bcd\uff08\u56fe\u7247 \xb7 \u514d\u8d39\uff09\uff1a\n\n```text\nVertical 9:16 editorial still, locked-off close-up of a ceramic bell, slight dolly-in.\n```\n- \u4e2d\u6587\u7ffb\u8bd1\uff1a\u7ad6\u5c4f 9:16 \u56fa\u5b9a\u8fd1\u666f\u3002\n\n\u5c3e\u5e27\u56fe\u8bcd\uff08\u56fe\u7247 \xb7 \u514d\u8d39\uff09\uff1a\n\n```text\nExact same close-up with wide framing, over-the-shoulder bokeh.\n```\n- \u4e2d\u6587\u7ffb\u8bd1\uff1a\u4fdd\u6301\u8fd1\u666f\u3002\n\n\u5fae\u52a8\u4f5c\u8bcd\uff08\u89c6\u9891 \xb7 \u5e27\u6a21\u5f0f\uff09\uff1a\n\n```text\nSteady low-angle over-the-shoulder shot with a slow dolly-in as she lifts the ceramic bell. Local reference \x64:\x5csample-project\x5cdata\x5cdemo_rich\x5c03_frames\x5cshot01_sf.jpg by SecretAuthor, notion page \x300000000000000000000000000000000, source https://example.com/item/\x300000000000000000000000000000000\n```\n- \u4e2d\u6587\u7ffb\u8bd1\uff1a\u7a33\u5b9a\u7684\u4f4e\u89d2\u5ea6\u8fc7\u80a9\u955c\u5934\uff0c\u7f13\u6162\u63a8\u8fd1\uff0c\u5c11\u5973\u62fe\u8d77\u9676\u94c3\u3002\n\n**Shot 2\uff08\u6210\u7247\u53d6 2.4s\uff5c9:16\uff5c\u9996\u5e27\u6302\uff1a\u57ab\u56fe 2\uff1a60\xb0 \u4fef\u62cd\u624b\u90e8\u7279\u5199 \xb7 \u5fc5\u9501\u53cc\u5e27\uff09**\n\n- \u5bfc\u6f14\u5361\uff1a\u52a8\u4f5c\u52a8\u673a=\u5c06\u9676\u94c3\u5f52\u4f4d\uff5c\u60c5\u7eea\u4e0e\u89c6\u7ebf=\u4e13\u6ce8\u5e73\u9759\uff5c\u673a\u4f4d\u4e0e\u52a8\u7ebf=60\xb0 \u9ad8\u89d2\u5ea6\u4fef\u62cd\uff0c\u624b\u81ea\u53f3\u4e0a\u63a2\u5165\n\n\u5fae\u52a8\u4f5c\u8bcd\uff08\u89c6\u9891 \xb7 \u5e27\u6a21\u5f0f\uff09\uff1a\n\n```text\nHigh-angle crane pullback with a wide handheld shot of the tabletop.\n```\n- \u4e2d\u6587\u7ffb\u8bd1\uff1a\u9ad8\u89d2\u5ea6\u6447\u81c2\u540e\u62c9\u5e7f\u89d2\u624b\u6301\u684c\u9762\u955c\u5934\u3002\n\n## 5. \u4e2d\u6587\u5bf9\u7167\u63d0\u793a\u8bcd\n\n- **Shot 1\uff08\u6210\u7247\u53d6 1.8s\uff5c\u5fc5\u9501\u53cc\u5e27\uff09**\uff1a0\xb0 \u8d34\u77f3\u9762\u5e73\u62cd\u5355\u94c3\u7279\u5199\uff0c\u5c11\u5973\u62fe\u8d77\u9676\u94c3\u3002\n- **Shot 2\uff08\u6210\u7247\u53d6 2.4s\uff5c\u5fc5\u9501\u53cc\u5e27\uff09**\uff1a60\xb0 \u4fef\u62cd\u624b\u90e8\u5c06\u9676\u94c3\u5f52\u4f4d\u3002\n\n## 6. \u5176\u4f59\u5907\u9009\u4e8c\u521b\u65b9\u5411\n'

MUSE_CLIP_ANALYSIS = """# Muse 演示

## 4. Muse 主提示词（二创成品版，1 条 10s 主 Clip）

**Clip 1（0–10s｜16:9｜1 镜连续跟拍｜免垫图：海边背影跟拍回眸）**

```text
Handheld tracking shot follows a woman walking along a sunset beach and turning back with a smile.
```

## 5. 中文对照提示词

- **Clip 1（0–10s｜16:9｜1 镜连续跟拍）**：手持跟拍少女沿海边行走并回眸甜笑。
"""

FLOW_CLIP_ANALYSIS = """# Flow 演示

## 4. Google Flow 主提示词（二创成品版，1 条 10s 主 Clip）

**Clip 1（0–10s｜9:16｜1 镜连续穿行｜免垫图：雨夜老街穿行）**

```text
FPV aerial drone shot diving through a rainy neon alley with a slow crane lift at the end.
```

## 5. 中文对照提示词

- **Clip 1（0–10s｜9:16｜1 镜连续穿行）**：FPV 无人机俯冲穿越雨夜霓虹小巷，末端摇臂拉升。
"""

CHINESE_TAG_ANALYSIS = """# 中文标签演示

## 4. 主提示词（商业大片精品轨）

**Shot 1（成片取 2s｜9:16｜过肩中近景 · 摇臂拉升 · 手持跟拍）**

- 导演卡：动作动机=演示｜情绪与视线=平静｜机位与动线=鱼眼广角微距特写

微动作词（视频 · 帧模式）：

```text
固定机位，缓慢推镜。
```
- 中文翻译：固定机位缓慢推镜。

## 5. 中文对照提示词

- **Shot 1（成片取 2s）**：演示。
"""

NO_SHOTS_ANALYSIS = """# 无分镜任务

## 1. 原片核对与信息

- 只有元信息，没有第 4 节提示词。
"""


def _write_task(
    root: Path,
    name: str,
    analysis: str,
    *,
    qc: str | None = QC_REPORT,
    meta: dict | None = None,
) -> Path:
    task_dir = root / name
    task_dir.mkdir(parents=True, exist_ok=True)
    (task_dir / "analysis.md").write_text(analysis, encoding="utf-8")
    meta_data = dict(META)
    meta_data["task_id"] = name
    if meta:
        meta_data.update(meta)
    (task_dir / "meta.json").write_text(
        json.dumps(meta_data, ensure_ascii=False), encoding="utf-8"
    )
    if qc is not None:
        (task_dir / "qc_report.md").write_text(qc, encoding="utf-8")
    return task_dir


@pytest.fixture()
def rich_task(tmp_path: Path) -> Path:
    return _write_task(tmp_path / "data", "demo_rich", RICH_ANALYSIS)


def test_extract_rich_cards_and_fields(rich_task: Path) -> None:
    cards = lib.extract_shots_from_task(rich_task)

    assert len(cards) == 2
    card = cards[0]
    assert set(card) == {
        "card_id",
        "source_slug",
        "track",
        "shot_no",
        "director_card",
        "camera_tags",
        "motion_prompt_en",
        "motion_prompt_zh",
        "qc_score",
        "extracted_at",
    }
    assert card["shot_no"] == 1
    assert card["source_slug"] == "demo_rich"
    assert card["track"] == lib.TRACK_COMMERCIAL
    assert card["qc_score"] == 9.1
    assert re.fullmatch(r"[0-9a-f]{16}", card["card_id"])

    director = card["director_card"]
    assert director["motive"] == "伸手拾起陶铃"
    assert "专注" in director["emotion"]
    assert "0°" in director["composition"]

    tags = card["camera_tags"]
    for expected in ("OTS", "close-up", "wide", "dolly", "low-angle", "static"):
        assert expected in tags
    assert "Steady low-angle over-the-shoulder shot" in card["motion_prompt_en"]
    assert "稳定的低角度" in card["motion_prompt_zh"]

    second_tags = cards[1]["camera_tags"]
    for expected in ("high-angle", "crane", "wide", "handheld"):
        assert expected in second_tags


def test_low_score_task_is_skipped(tmp_path: Path) -> None:
    task = _write_task(
        tmp_path / "data", "demo_low", RICH_ANALYSIS, qc="- 综合判定：7.4/10\n"
    )
    assert lib.extract_shots_from_task(task) == []
    assert lib.extract_shots_from_task(task, include_unscored=True)
    assert len(lib.extract_shots_from_task(task, min_score=9.9)) == 0


def test_unscored_task_requires_flag(tmp_path: Path) -> None:
    task = _write_task(tmp_path / "data", "demo_unscored", RICH_ANALYSIS, qc=None)

    assert lib.extract_shots_from_task(task) == []
    cards = lib.extract_shots_from_task(task, include_unscored=True)
    assert len(cards) == 2
    assert all(card["qc_score"] is None for card in cards)


def test_clip_formats_and_track_detection(tmp_path: Path) -> None:
    root = tmp_path / "data"
    muse = _write_task(root, "demo_muse", MUSE_CLIP_ANALYSIS)
    flow = _write_task(root, "demo_flow", FLOW_CLIP_ANALYSIS)

    muse_cards = lib.extract_shots_from_task(muse)
    assert len(muse_cards) == 1
    assert muse_cards[0]["track"] == lib.TRACK_MUSE
    assert muse_cards[0]["shot_no"] == 1
    assert "Handheld tracking" in muse_cards[0]["motion_prompt_en"]
    assert "手持跟拍" in muse_cards[0]["motion_prompt_zh"]
    assert "handheld" in muse_cards[0]["camera_tags"]

    flow_cards = lib.extract_shots_from_task(flow)
    assert len(flow_cards) == 1
    assert flow_cards[0]["track"] == lib.TRACK_FLOW_CONTINUOUS
    for expected in ("aerial", "crane"):
        assert expected in flow_cards[0]["camera_tags"]


def test_camera_tags_support_chinese_terms(tmp_path: Path) -> None:
    task = _write_task(tmp_path / "data", "demo_zh_tags", CHINESE_TAG_ANALYSIS)
    cards = lib.extract_shots_from_task(task)

    assert len(cards) == 1
    tags = set(cards[0]["camera_tags"])
    for expected in (
        "OTS",
        "medium close-up",
        "close-up",
        "wide-angle",
        "fisheye",
        "macro",
        "crane",
        "handheld",
        "tracking",
        "static",
        "dolly",
    ):
        assert expected in tags


def test_no_shots_task_yields_empty(tmp_path: Path) -> None:
    task = _write_task(tmp_path / "data", "demo_empty", NO_SHOTS_ANALYSIS)
    assert lib.extract_shots_from_task(task, include_unscored=True) == []


def test_build_is_desensitized(tmp_path: Path) -> None:
    rich_task = _write_task(tmp_path / "data", "demo_rich", RICH_ANALYSIS)
    out = tmp_path / "library.jsonl"

    summary = lib.build_library(tmp_path / "data", out)
    assert summary["total_cards"] == 2
    raw = out.read_text(encoding="utf-8")

    for forbidden in (
        AUTHOR,
        NOTION_ID,
        '\x64:\x5cmuse',
        '\x44:\x5cmuse',
        "example.com",
        "notion_page_id",
        "task_dir",
        "local_video",
    ):
        assert forbidden not in raw
    for marker in (
        "[路径已脱敏]",
        "[作者已脱敏]",
        "[ID已脱敏]",
        "[链接已脱敏]",
    ):
        assert marker in raw

    stored = [json.loads(line) for line in raw.splitlines() if line.strip()]
    assert all("source_slug" in card and card["source_slug"] == "demo_rich" for card in stored)
    # 原始任务目录内的 meta.json 不受影响
    assert NOTION_ID in (rich_task / "meta.json").read_text(encoding="utf-8")


def test_build_idempotent_and_updates_changed_card(tmp_path: Path) -> None:
    task = _write_task(tmp_path / "data", "demo_rich", RICH_ANALYSIS)
    out = tmp_path / "library.jsonl"

    first = lib.build_library(tmp_path / "data", out)
    assert first["added"] == 2 and first["total_cards"] == 2

    second = lib.build_library(tmp_path / "data", out)
    assert second["added"] == 0
    assert second["updated"] == 0
    assert second["unchanged"] == 2
    assert second["total_cards"] == 2

    original_ids = {card["shot_no"]: card["card_id"] for card in lib.load_library(out)}

    updated_text = RICH_ANALYSIS.replace(
        "Steady low-angle over-the-shoulder shot with a slow dolly-in",
        "Wide crane tracking shot",
    )
    (task / "analysis.md").write_text(updated_text, encoding="utf-8")

    third = lib.build_library(tmp_path / "data", out)
    assert third["added"] == 0
    assert third["updated"] == 1
    assert third["unchanged"] == 1
    assert third["total_cards"] == 2

    cards = lib.load_library(out)
    assert len(cards) == 2
    assert len({card["card_id"] for card in cards}) == 2
    assert cards[0]["shot_no"] == 1
    assert cards[0]["card_id"] != original_ids[1]
    assert "crane" in cards[0]["camera_tags"]


def test_build_skips_low_and_unscored(tmp_path: Path) -> None:
    root = tmp_path / "data"
    _write_task(root, "demo_high", RICH_ANALYSIS)
    _write_task(root, "demo_low", RICH_ANALYSIS, qc="- 综合判定：7.2/10\n")
    _write_task(root, "demo_unscored", RICH_ANALYSIS, qc=None)

    out = tmp_path / "library.jsonl"
    summary = lib.build_library(root, out)

    assert summary["scanned_tasks"] == 3
    assert summary["included_tasks"] == ["demo_high"]
    assert summary["skipped_low_score"] == ["demo_low"]
    assert summary["skipped_unscored"] == ["demo_unscored"]
    assert summary["total_cards"] == 2

    out_all = tmp_path / "library_all.jsonl"
    summary_all = lib.build_library(root, out_all, include_unscored=True)
    assert len(summary_all["included_tasks"]) == 3
    assert summary_all["total_cards"] == 6


def test_search_library_multidim(tmp_path: Path) -> None:
    root = tmp_path / "data"
    _write_task(root, "demo_rich", RICH_ANALYSIS)
    _write_task(root, "demo_muse", MUSE_CLIP_ANALYSIS, qc="- 综合判定：9.5/10\n")
    out = tmp_path / "library.jsonl"
    lib.build_library(root, out)

    by_keyword = lib.search_library(out, query="陶铃", limit=10)
    assert len(by_keyword) == 2
    assert {card["source_slug"] for card in by_keyword} == {"demo_rich"}

    by_track = lib.search_library(out, track="muse")
    assert len(by_track) == 1
    assert by_track[0]["source_slug"] == "demo_muse"

    by_tag = lib.search_library(out, tag="OTS")
    assert len(by_tag) == 1
    assert by_tag[0]["shot_no"] == 1

    by_partial_tag = lib.search_library(out, tag="overhe")
    assert len(by_partial_tag) == 1
    assert by_partial_tag[0]["shot_no"] == 2

    assert len(lib.search_library(out, query="陶铃", limit=1)) == 1
    assert lib.search_library(out, query="不存在的关键词") == []
    assert lib.search_library(out, limit=0) == []


def test_export_skeleton_is_original_and_desensitized(tmp_path: Path) -> None:
    root = tmp_path / "data"
    _write_task(root, "demo_rich", RICH_ANALYSIS)
    out = tmp_path / "library.jsonl"
    lib.build_library(root, out)

    markdown = lib.export_skeleton(out, limit=2)
    assert "# 原创分镜参考骨架" in markdown
    assert "导演卡骨架" in markdown
    assert "动作动机：伸手拾起陶铃" in markdown
    assert "运镜参考" in markdown
    assert "你的原创改写" in markdown
    # 不复制原始英文提示词，避免直接搬运语料
    assert "Steady low-angle over-the-shoulder shot" not in markdown
    for forbidden in (AUTHOR, NOTION_ID, '\x64:\x5cmuse', "example.com"):
        assert forbidden not in markdown

    empty = lib.export_skeleton(out, query="没有这个镜头")
    assert "没有匹配的镜头卡片" in empty


def test_library_stats(tmp_path: Path) -> None:
    root = tmp_path / "data"
    _write_task(root, "demo_rich", RICH_ANALYSIS)
    _write_task(root, "demo_muse", MUSE_CLIP_ANALYSIS, qc="- 综合判定：9.5/10\n")
    out = tmp_path / "library.jsonl"
    lib.build_library(root, out)

    stats = lib.library_stats(out)
    assert stats["total_cards"] == 3
    assert stats["by_track"]["commercial"] == 2
    assert stats["by_track"]["muse"] == 1
    assert stats["scored_cards"] == 3
    assert stats["max_score"] == 9.5
    assert stats["average_score"] == pytest.approx(9.23, abs=0.01)
    assert stats["top_tags"]


def test_sanitize_text_units() -> None:
    raw = (
        'see \x64:\x5csample-project\x5cdata\x5cx\x5ca.jpg and \x5c\x5cserver\x5cshare\x5cb.mp4 '
        'and \x2fUsers/alice/clip.mp4 plus https://x.cn/y '
        "userId: 6342b1a1000000001901e906 page "
        f"{NOTION_ID} by {AUTHOR}"
    )
    clean = lib.sanitize_text(raw, AUTHOR)

    assert AUTHOR not in clean
    assert NOTION_ID not in clean
    assert "6342b1a1000000001901e906" not in clean
    assert '\x64:\x5cmuse' not in clean
    assert "\\\\server" not in clean
    assert '\x2fUsers/alice' not in clean
    assert "https://" not in clean
    assert "[路径已脱敏]" in clean
    assert "[ID已脱敏]" in clean
    assert "[用户ID已脱敏]" in clean


def test_cli_build_search_stats(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = tmp_path / "data"
    _write_task(root, "demo_rich", RICH_ANALYSIS)
    out = tmp_path / "library.jsonl"

    assert lib.main(["build", "--data-dir", str(root), "--out", str(out)]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["total_cards"] == 2

    assert lib.main(["search", "--library", str(out), "--query", "陶铃", "--limit", "1"]) == 0
    results = json.loads(capsys.readouterr().out)
    assert len(results) == 1

    assert lib.main(["stats", "--library", str(out)]) == 0
    stats = json.loads(capsys.readouterr().out)
    assert stats["total_cards"] == 2

    assert lib.main(["export-skeleton", "--library", str(out), "--limit", "1"]) == 0
    markdown = capsys.readouterr().out
    assert "# 原创分镜参考骨架" in markdown

    assert lib.main(["build", "--data-dir", str(tmp_path / "missing"), "--out", str(out)]) == 1
