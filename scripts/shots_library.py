#!/usr/bin/env python3
"""高分复刻镜头语料库（M1.3 沉淀与检索）。

从任务目录的 ``analysis.md`` / ``meta.json`` / 可选 ``qc_report.md`` 中提取脱敏
结构化镜头卡片，增量写入 ``shots_library.jsonl``，并提供多维检索、统计与原创
分镜参考骨架导出。

设计约束：
  * 仅使用 Python 标准库，零第三方依赖；
  * 所有落盘文本显式 UTF-8；
  * 严格脱敏：个人 Notion ID、本地绝对路径、作者用户名、URL 一律不写入语料库。

CLI::

    python scripts/shots_library.py build  --data-dir data --out data/_library/shots_library.jsonl
    python scripts/shots_library.py search --library data/_library/shots_library.jsonl --query 陶铃
    python scripts/shots_library.py stats  --library data/_library/shots_library.jsonl
    python scripts/shots_library.py export-skeleton --library data/_library/shots_library.jsonl
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

TRACK_COMMERCIAL = "commercial"
TRACK_FLOW_CONTINUOUS = "flow_continuous"
TRACK_MUSE = "muse"
TRACKS = (TRACK_COMMERCIAL, TRACK_FLOW_CONTINUOUS, TRACK_MUSE)

DEFAULT_MIN_SCORE = 8.5
DEFAULT_LIBRARY = "data/_library/shots_library.jsonl"

# ---------------------------------------------------------------------------
# Markdown 解析
# ---------------------------------------------------------------------------

_SECTION_RE = re.compile(r"(?m)^##\s*(\d+)\s*[.、]\s*(.*)$")
_SHOT_HEADER_RE = re.compile(r"(?m)^\*\*Shot\s+(\d+)\s*[（(](.+?)[）)]\*\*\s*$")
_CLIP_HEADER_RE = re.compile(r"(?m)^\*\*Clip\s+(\d+)\s*[（(](.+?)[）)]\*\*\s*$")
_SHOT_ZH_RE = re.compile(
    r"(?m)^\s*[-*]\s*\*\*Shot\s+(\d+)\s*[（(][^\n]*?[）)]\*\*\s*[：:]\s*(.+)$"
)
_CLIP_ZH_RE = re.compile(
    r"(?m)^\s*[-*]\s*\*\*Clip\s+(\d+)\s*[（(][^\n]*?[）)]\*\*\s*[：:]\s*(.+)$"
)
_DIRECTOR_RE = re.compile(r"(?m)^\s*[-*]\s*导演卡\s*[：:]\s*(.+)$")
_MOTION_LABEL_RE = re.compile(r"微动作词|视频提示词|动作提示词|Motion\s*prompt", re.IGNORECASE)
_FENCE_RE = re.compile(
    r"```[ \t]*(?:text|txt|markdown)?[ \t]*\r?\n(.*?)\r?\n[ \t]*```", re.DOTALL
)
_ZH_TRANSLATION_RE = re.compile(r"(?m)^\s*[-*]?\s*中文翻译\s*[：:]\s*(.+)$")
_QC_SCORE_RE = re.compile(r"(?<![\d.])(\d{1,2}(?:\.\d+)?)\s*/\s*10(?![\d.])")

# 运镜 / 景别标签：英文为主，兼容分析稿中的中文术语；按规范顺序输出，保证稳定。
_CAMERA_TAG_RULES: tuple[tuple[str, str], ...] = (
    ("OTS", r"\bover[\s-]+the[\s-]+shoulder\b|\bOTS\b|过肩|越肩"),
    ("extreme close-up", r"\bextreme\s+close[\s-]?up\b|大特写|极特写"),
    ("medium close-up", r"\bmedium\s+close[\s-]?up\b|中近景"),
    ("close-up", r"\bclose[\s-]?up\b|特写|近景"),
    ("medium shot", r"\bmedium\s+shot\b|中景"),
    ("wide-angle", r"\bwide[\s-]angle\b|广角"),
    ("wide", r"\bwide\b|全景|远景"),
    ("dolly", r"\bdolly\b|推镜|推近"),
    ("crane", r"\bcrane\b|\bjib\b|摇臂|升降臂"),
    ("tracking", r"\btrack(?:ing)?\b|跟拍|跟随拍摄"),
    ("handheld", r"\bhand[\s-]?held\b|手持"),
    ("static", r"\bstatic\b|\blocked[\s-]?off\b|\btripod\b|固定机位|定机位|三脚架"),
    ("pan", r"\bpan(?:ning|s|ned)?\b|横摇"),
    ("tilt", r"\btilt(?:ing|s|ed)?\b|俯仰"),
    ("zoom", r"\bzoom(?:ing)?\b|变焦"),
    ("aerial", r"\baerial\b|\bbird'?s[\s-]eye\b|\bdrone\b|航拍|鸟瞰|无人机"),
    ("overhead", r"\boverhead\b|\btop[\s-]down\b|顶视|正俯|俯拍"),
    ("low-angle", r"\blow[\s-]angle\b|仰拍|低角度"),
    ("high-angle", r"\bhigh[\s-]angle\b|高角度"),
    ("fisheye", r"\bfish[\s-]?eye\b|鱼眼"),
    ("macro", r"\bmacro\b|微距"),
    ("push-in", r"\bpush(?:ing)?[\s-]?in\b"),
    ("pull-back", r"\bpull(?:ing)?[\s-]?back\b|后拉|拉远|拉升|拉镜"),
)

# ---------------------------------------------------------------------------
# 脱敏
# ---------------------------------------------------------------------------

_URL_RE = re.compile(r"https?://[^\s\"'`）)\]]+", re.IGNORECASE)
_UNC_PATH_RE = re.compile(r"\\\\[^\s\"'`）)\]]+")
_WIN_PATH_RE = re.compile(r"(?i)\b[a-z]:[\\/][^\s\"'`）)\]]+")
_POSIX_PATH_RE = re.compile(
    r"(?<![\w.])(/(?:Users|home|tmp|var|mnt|Volumes|opt|root|private)/[^\s\"'`）)\]]+)"
)
_NOTION_ID_RE = re.compile(r"(?<![0-9a-zA-Z])[0-9a-fA-F]{32}(?![0-9a-zA-Z])")
_USER_ID_RE = re.compile(
    r"(?i)\b(?:userId|user_id|uid|notion_page_id)\s*[:：=]\s*[\"'`]?[0-9a-zA-Z_-]{6,}"
)

_REDACT_PATH = "[路径已脱敏]"
_REDACT_ID = "[ID已脱敏]"
_REDACT_AUTHOR = "[作者已脱敏]"
_REDACT_URL = "[链接已脱敏]"
_REDACT_USER_ID = "[用户ID已脱敏]"


def sanitize_text(text: Any, author: str = "") -> str:
    """清除个人 Notion ID、本地绝对路径、作者名、URL 与用户 ID。"""
    if text is None:
        return ""
    value = str(text)
    author = (author or "").strip()
    if len(author) >= 2:
        for needle in (f"@{author}", author):
            value = value.replace(needle, _REDACT_AUTHOR)
    value = _USER_ID_RE.sub(_REDACT_USER_ID, value)
    value = _URL_RE.sub(_REDACT_URL, value)
    value = _UNC_PATH_RE.sub(_REDACT_PATH, value)
    value = _WIN_PATH_RE.sub(_REDACT_PATH, value)
    value = _POSIX_PATH_RE.sub(_REDACT_PATH, value)
    value = _NOTION_ID_RE.sub(_REDACT_ID, value)
    return value.strip()


# ---------------------------------------------------------------------------
# analysis.md 解析
# ---------------------------------------------------------------------------


def _split_sections(text: str) -> dict[int, tuple[str, str]]:
    matches = list(_SECTION_RE.finditer(text))
    sections: dict[int, tuple[str, str]] = {}
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        sections[int(match.group(1))] = (match.group(2).strip(), text[match.end():end])
    return sections


def _parse_zh_map(body: str, pattern: re.Pattern[str]) -> dict[int, str]:
    result: dict[int, str] = {}
    for match in pattern.finditer(body):
        result[int(match.group(1))] = match.group(2).strip()
    return result


def _header_summary(content: str) -> str:
    """从 Shot/Clip 标题中截取镜头描述尾段，作为导演卡摘要。"""
    segments = [seg.strip() for seg in re.split(r"[：:]", content) if seg.strip()]
    if not segments:
        return content.strip()
    tail = segments[-1]
    return tail if len(tail) >= 4 else content.strip()


def _parse_director_card(line: str | None) -> dict[str, str]:
    card = {"motive": "", "emotion": "", "composition": "", "summary": ""}
    if not line:
        return card
    leftovers: list[str] = []
    for raw_part in re.split(r"[｜|]", line):
        part = raw_part.strip().strip("`").strip()
        if not part:
            continue
        key, sep, value = part.partition("=")
        if not sep:
            leftovers.append(part)
            continue
        key = key.strip().strip("`")
        value = value.strip().strip("`").strip()
        if "动作动机" in key:
            card["motive"] = value
        elif "情绪" in key:
            card["emotion"] = value
        elif any(word in key for word in ("机位", "动线", "构图")):
            card["composition"] = value
        else:
            leftovers.append(f"{key}={value}")
    if leftovers and not (card["motive"] or card["emotion"] or card["composition"]):
        card["summary"] = "；".join(leftovers)
    return card


def _extract_camera_tags(text: str) -> list[str]:
    tags: list[str] = []
    for tag, pattern in _CAMERA_TAG_RULES:
        if re.search(pattern, text, re.IGNORECASE) and tag not in tags:
            tags.append(tag)
    return tags


def _extract_motion(block: str) -> tuple[str, str]:
    """返回 (英文动作提示词, 紧随其后的中文翻译)。"""
    prompt_en = ""
    prompt_zh = ""
    label = _MOTION_LABEL_RE.search(block)
    if label:
        fence = _FENCE_RE.search(block, label.end())
        if fence:
            prompt_en = fence.group(1).strip()
            zh_match = _ZH_TRANSLATION_RE.search(block[fence.end():])
            if zh_match:
                prompt_zh = zh_match.group(1).strip()
    if not prompt_en:
        fences = list(_FENCE_RE.finditer(block))
        if fences:
            prompt_en = fences[-1].group(1).strip()
            zh_match = _ZH_TRANSLATION_RE.search(block[fences[-1].end():])
            if zh_match:
                prompt_zh = zh_match.group(1).strip()
    return prompt_en, prompt_zh


def _parse_rich_shot(
    shot_no: int,
    header: str,
    block: str,
    zh_map: dict[int, str],
) -> dict[str, Any]:
    director_match = _DIRECTOR_RE.search(block)
    director_card = _parse_director_card(
        director_match.group(1) if director_match else None
    )
    summary = _header_summary(header)
    if summary and not director_card["summary"]:
        director_card["summary"] = summary
    prompt_en, prompt_zh = _extract_motion(block)
    if not prompt_zh:
        prompt_zh = zh_map.get(shot_no, "")
    return {
        "shot_no": shot_no,
        "motion_prompt_en": prompt_en,
        "motion_prompt_zh": prompt_zh,
        "director_card": director_card,
        "camera_tags": _extract_camera_tags(f"{header}\n{block}"),
    }


def _parse_clip(
    clip_no: int,
    header: str,
    block: str,
    zh_map: dict[int, str],
) -> dict[str, Any]:
    fences = list(_FENCE_RE.finditer(block))
    prompt_en = fences[0].group(1).strip() if fences else ""
    director_card = {
        "motive": "",
        "emotion": "",
        "composition": "",
        "summary": _header_summary(header),
    }
    return {
        "shot_no": clip_no,
        "motion_prompt_en": prompt_en,
        "motion_prompt_zh": zh_map.get(clip_no, ""),
        "director_card": director_card,
        "camera_tags": _extract_camera_tags(f"{header}\n{block}"),
    }


def detect_track(analysis_text: str, section4_title: str = "") -> str:
    heading = section4_title or ""
    if "商业大片" in heading or "商业精品" in heading:
        return TRACK_COMMERCIAL
    if re.search(r"(?i)\bmuse\b", heading):
        return TRACK_MUSE
    if "flow" in heading.lower():
        return TRACK_FLOW_CONTINUOUS
    if "商业大片" in analysis_text or "商业精品轨" in analysis_text:
        return TRACK_COMMERCIAL
    if re.search(r"(?i)muse\s*(?:主提示词|定时任务|成品版)", analysis_text):
        return TRACK_MUSE
    if re.search(r"(?i)google\s*flow", analysis_text) or "Flow" in analysis_text:
        return TRACK_FLOW_CONTINUOUS
    return TRACK_MUSE


def parse_analysis(analysis_text: str) -> dict[str, Any]:
    """解析 analysis.md：优先逐镜 Shot 块，回退到 Clip 块。"""
    sections = _split_sections(analysis_text)
    title4, body4 = sections.get(4, ("", analysis_text))
    body5 = sections.get(5, ("", ""))[1]
    track = detect_track(analysis_text, title4)

    shot_headers = list(_SHOT_HEADER_RE.finditer(body4))
    shots: list[dict[str, Any]] = []
    if shot_headers:
        zh_map = _parse_zh_map(body5, _SHOT_ZH_RE)
        for index, header in enumerate(shot_headers):
            end = (
                shot_headers[index + 1].start()
                if index + 1 < len(shot_headers)
                else len(body4)
            )
            block = body4[header.end():end]
            shots.append(
                _parse_rich_shot(
                    int(header.group(1)), header.group(2), block, zh_map
                )
            )
    else:
        clip_headers = list(_CLIP_HEADER_RE.finditer(body4))
        zh_map = _parse_zh_map(body5, _CLIP_ZH_RE)
        for index, header in enumerate(clip_headers):
            end = (
                clip_headers[index + 1].start()
                if index + 1 < len(clip_headers)
                else len(body4)
            )
            block = body4[header.end():end]
            shots.append(
                _parse_clip(int(header.group(1)), header.group(2), block, zh_map)
            )
    return {"track": track, "shots": shots}


# ---------------------------------------------------------------------------
# 任务读取与卡片生成
# ---------------------------------------------------------------------------


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _load_meta(task_dir: Path) -> dict[str, Any]:
    meta_path = task_dir / "meta.json"
    if not meta_path.is_file():
        return {}
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def highest_qc_score(qc_text: str) -> float | None:
    scores: list[float] = []
    for match in _QC_SCORE_RE.finditer(qc_text or ""):
        try:
            value = float(match.group(1))
        except ValueError:
            continue
        if 0.0 <= value <= 10.0:
            scores.append(value)
    return max(scores) if scores else None


def _make_cards(
    task_dir: Path,
    meta: dict[str, Any],
    parsed: dict[str, Any],
    qc_score: float | None,
) -> list[dict[str, Any]]:
    author = str(meta.get("author") or "")
    slug = sanitize_text(task_dir.name, author)
    track = str(parsed.get("track") or TRACK_MUSE)
    extracted_at = datetime.now().astimezone().isoformat(timespec="seconds")
    cards: list[dict[str, Any]] = []
    for shot in parsed.get("shots", []):
        source = shot.get("director_card") or {}
        director_card = {
            key: sanitize_text(source.get(key, ""), author)
            for key in ("motive", "emotion", "composition", "summary")
        }
        prompt_en = sanitize_text(shot.get("motion_prompt_en", ""), author)
        prompt_zh = sanitize_text(shot.get("motion_prompt_zh", ""), author)
        payload = json.dumps(
            {
                "source_slug": slug,
                "track": track,
                "shot_no": shot.get("shot_no"),
                "motion_prompt_en": prompt_en,
                "motion_prompt_zh": prompt_zh,
                "director_card": director_card,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        card_id = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
        cards.append(
            {
                "card_id": card_id,
                "source_slug": slug,
                "track": track,
                "shot_no": shot.get("shot_no"),
                "director_card": director_card,
                "camera_tags": list(shot.get("camera_tags") or []),
                "motion_prompt_en": prompt_en,
                "motion_prompt_zh": prompt_zh,
                "qc_score": qc_score,
                "extracted_at": extracted_at,
            }
        )
    return cards


def _task_cards(
    task_dir: Path,
    min_score: float,
    include_unscored: bool,
) -> tuple[list[dict[str, Any]], str, dict[str, Any], float | None]:
    """返回 (卡片, 状态, meta, 最高质检分)。

    状态：included / low_score / unscored / no_analysis / no_shots。
    """
    analysis_path = task_dir / "analysis.md"
    if not analysis_path.is_file():
        return [], "no_analysis", {}, None
    meta = _load_meta(task_dir)
    qc_path = task_dir / "qc_report.md"
    qc_score = highest_qc_score(_read_text(qc_path)) if qc_path.is_file() else None

    if not include_unscored:
        if qc_score is None:
            return [], "unscored", meta, None
        if qc_score < min_score:
            return [], "low_score", meta, qc_score

    parsed = parse_analysis(_read_text(analysis_path))
    if not parsed.get("shots"):
        return [], "no_shots", meta, qc_score
    return _make_cards(task_dir, meta, parsed, qc_score), "included", meta, qc_score


def extract_shots_from_task(
    task_dir: Path,
    *,
    min_score: float = DEFAULT_MIN_SCORE,
    include_unscored: bool = False,
) -> list[dict[str, Any]]:
    """从单个任务目录提取脱敏镜头卡片；低分或未评分任务默认返回空列表。"""
    cards, _, _, _ = _task_cards(Path(task_dir), min_score, include_unscored)
    return cards


# ---------------------------------------------------------------------------
# 语料库构建与检索
# ---------------------------------------------------------------------------


def load_library(library_jsonl: Path) -> list[dict[str, Any]]:
    path = Path(library_jsonl)
    if not path.is_file():
        return []
    cards: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict) and item.get("card_id"):
            cards.append(item)
    return cards


def _same_card_content(left: dict[str, Any], right: dict[str, Any]) -> bool:
    a = {k: v for k, v in left.items() if k != "extracted_at"}
    b = {k: v for k, v in right.items() if k != "extracted_at"}
    return a == b


def _sort_key(card: dict[str, Any]) -> tuple[str, int]:
    try:
        shot_no = int(card.get("shot_no") or 0)
    except (TypeError, ValueError):
        shot_no = 0
    return str(card.get("source_slug") or ""), shot_no


def build_library(
    data_root: Path,
    output_jsonl: Path,
    *,
    min_score: float = DEFAULT_MIN_SCORE,
    include_unscored: bool = False,
) -> dict[str, Any]:
    """增量扫描任务目录，按 card_id 幂等合并写入 shots_library.jsonl。"""
    data_root = Path(data_root)
    output_jsonl = Path(output_jsonl)
    if not data_root.is_dir():
        raise FileNotFoundError(f"数据目录不存在：{data_root}")

    existing = load_library(output_jsonl)
    all_cards: dict[str, dict[str, Any]] = {
        card["card_id"]: card for card in existing if card.get("card_id")
    }
    key_to_id: dict[tuple[str, int], str] = {}
    for card in existing:
        if not card.get("card_id"):
            continue
        try:
            shot_no = int(card.get("shot_no") or 0)
        except (TypeError, ValueError):
            shot_no = 0
        key_to_id[(str(card.get("source_slug") or ""), shot_no)] = card["card_id"]

    scanned = 0
    included: list[str] = []
    low_score: list[str] = []
    unscored: list[str] = []
    no_shots: list[str] = []
    added = updated = unchanged = 0

    for task_dir in sorted(
        (path for path in data_root.iterdir() if path.is_dir()),
        key=lambda path: path.name,
    ):
        if not (task_dir / "analysis.md").is_file():
            continue
        scanned += 1
        cards, status, _meta, _score = _task_cards(
            task_dir, min_score, include_unscored
        )
        if status == "low_score":
            low_score.append(task_dir.name)
            continue
        if status == "unscored":
            unscored.append(task_dir.name)
            continue
        if status == "no_shots":
            no_shots.append(task_dir.name)
            continue
        included.append(task_dir.name)
        for card in cards:
            card_id = card["card_id"]
            shot_no = int(card.get("shot_no") or 0)
            key = (str(card.get("source_slug") or ""), shot_no)
            previous_id = key_to_id.get(key)
            if previous_id and previous_id != card_id:
                all_cards.pop(previous_id, None)
                all_cards[card_id] = card
                key_to_id[key] = card_id
                updated += 1
            elif card_id in all_cards:
                if _same_card_content(all_cards[card_id], card):
                    unchanged += 1
                else:
                    all_cards[card_id] = card
                    updated += 1
            else:
                all_cards[card_id] = card
                key_to_id[key] = card_id
                added += 1

    records = sorted(all_cards.values(), key=_sort_key)
    output_jsonl.parent.mkdir(parents=True, exist_ok=True)
    payload = "".join(
        json.dumps(card, ensure_ascii=False) + "\n" for card in records
    )
    tmp_path = output_jsonl.with_name(output_jsonl.name + ".tmp")
    tmp_path.write_text(payload, encoding="utf-8")
    tmp_path.replace(output_jsonl)

    return {
        "data_root": str(data_root),
        "output_jsonl": str(output_jsonl),
        "min_score": min_score,
        "include_unscored": include_unscored,
        "scanned_tasks": scanned,
        "included_tasks": included,
        "skipped_low_score": low_score,
        "skipped_unscored": unscored,
        "skipped_no_shots": no_shots,
        "added": added,
        "updated": updated,
        "unchanged": unchanged,
        "total_cards": len(records),
    }


def _card_search_text(card: dict[str, Any]) -> str:
    parts: list[str] = [
        str(card.get("source_slug") or ""),
        str(card.get("shot_no") or ""),
        str(card.get("motion_prompt_en") or ""),
        str(card.get("motion_prompt_zh") or ""),
        " ".join(str(tag) for tag in card.get("camera_tags") or []),
    ]
    director = card.get("director_card") or {}
    if isinstance(director, dict):
        parts.extend(str(value) for value in director.values() if value)
    return "\n".join(parts).casefold()


def search_library(
    library_jsonl: Path,
    *,
    query: str = "",
    track: str = "",
    tag: str = "",
    limit: int = 10,
) -> list[dict[str, Any]]:
    """按关键词、轨道、镜头标签多维检索；query 内多个词为 AND 语义。"""
    cards = load_library(library_jsonl)
    terms = [term for term in re.split(r"\s+", query.strip().casefold()) if term]
    track_filter = track.strip().casefold()
    tag_filter = tag.strip().casefold()

    scored: list[tuple[int, dict[str, Any]]] = []
    for card in cards:
        if track_filter and str(card.get("track") or "").casefold() != track_filter:
            continue
        if tag_filter:
            tags = " ".join(str(t) for t in card.get("camera_tags") or []).casefold()
            if tag_filter not in tags:
                continue
        haystack = _card_search_text(card)
        if terms and not all(term in haystack for term in terms):
            continue
        score = sum(haystack.count(term) for term in terms) if terms else 0
        scored.append((score, card))

    def _rank(pair: tuple[int, dict[str, Any]]) -> tuple[int, float, str, int]:
        score, card = pair
        try:
            qc = float(card.get("qc_score") or 0.0)
        except (TypeError, ValueError):
            qc = 0.0
        slug, shot_no = _sort_key(card)
        return (-score, -qc, slug, shot_no)

    scored.sort(key=_rank)
    if limit <= 0:
        return []
    return [card for _, card in scored[:limit]]


def export_skeleton(
    library_jsonl: Path,
    *,
    query: str = "",
    track: str = "",
    tag: str = "",
    limit: int = 10,
) -> str:
    """导出脱敏原创分镜参考骨架 Markdown（不复制原始英文提示词）。"""
    cards = search_library(
        library_jsonl, query=query, track=track, tag=tag, limit=limit
    )
    lines = [
        "# 原创分镜参考骨架",
        "",
        "> 由高分复刻镜头语料库脱敏提炼，仅保留镜头语言骨架；请替换人物、场景、道具与动作对象，形成原创分镜。",
        "",
    ]
    if not cards:
        lines.append("_语料库中没有匹配的镜头卡片。_")
        return "\n".join(lines) + "\n"
    for index, card in enumerate(cards, start=1):
        director = card.get("director_card") or {}
        tags = "、".join(str(t) for t in card.get("camera_tags") or []) or "（无）"
        lines.extend(
            [
                f"## {index}. {card.get('source_slug', '')} · Shot {card.get('shot_no', '')}",
                "",
                f"- 轨道：`{card.get('track', '')}`",
                f"- 镜头标签：{tags}",
            ]
        )
        if card.get("qc_score") is not None:
            lines.append(f"- 参考质检分：{card.get('qc_score')}/10")
        lines.extend(
            [
                "- 导演卡骨架：",
                f"  - 动作动机：{director.get('motive') or '______'}",
                f"  - 情绪弧线：{director.get('emotion') or '______'}",
                f"  - 构图衔接：{director.get('composition') or '______'}",
                "- 你的原创改写：",
                "  - 主角与场景：______",
                "  - 动作与情绪：______",
                f"  - 运镜参考：{tags}",
                "",
            ]
        )
    return "\n".join(lines).rstrip() + "\n"


def library_stats(library_jsonl: Path) -> dict[str, Any]:
    cards = load_library(library_jsonl)
    track_counts = Counter(str(card.get("track") or "") for card in cards)
    tag_counts: Counter[str] = Counter()
    scores: list[float] = []
    for card in cards:
        for tag in card.get("camera_tags") or []:
            tag_counts[str(tag)] += 1
        try:
            if card.get("qc_score") is not None:
                scores.append(float(card["qc_score"]))
        except (TypeError, ValueError):
            continue
    return {
        "total_cards": len(cards),
        "by_track": dict(track_counts.most_common()),
        "top_tags": tag_counts.most_common(10),
        "scored_cards": len(scores),
        "average_score": round(sum(scores) / len(scores), 2) if scores else None,
        "max_score": max(scores) if scores else None,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _ensure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            encoding = (getattr(stream, "encoding", "") or "").lower().replace("-", "")
            if encoding not in ("", "utf8"):
                stream.reconfigure(encoding="utf-8")
        except Exception:  # pragma: no cover - 捕获测试环境中的非标准流
            pass


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="高分复刻镜头语料库：脱敏沉淀、检索、统计与骨架导出"
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    build = subparsers.add_parser("build", help="增量构建 shots_library.jsonl")
    build.add_argument("--data-dir", default="data", help="任务数据根目录")
    build.add_argument(
        "--out", default=DEFAULT_LIBRARY, help="输出 jsonl 路径"
    )
    build.add_argument(
        "--min-score", type=float, default=DEFAULT_MIN_SCORE, help="最低质检分"
    )
    build.add_argument(
        "--include-unscored", action="store_true", help="纳管未评分与低分任务"
    )

    search = subparsers.add_parser("search", help="多维检索镜头卡片")
    search.add_argument("--library", default=DEFAULT_LIBRARY)
    search.add_argument("--query", default="")
    search.add_argument("--track", default="", choices=("", *TRACKS))
    search.add_argument("--tag", default="")
    search.add_argument("--limit", type=int, default=10)

    stats = subparsers.add_parser("stats", help="统计语料库")
    stats.add_argument("--library", default=DEFAULT_LIBRARY)

    skeleton = subparsers.add_parser(
        "export-skeleton", help="导出脱敏原创分镜参考骨架"
    )
    skeleton.add_argument("--library", default=DEFAULT_LIBRARY)
    skeleton.add_argument("--query", default="")
    skeleton.add_argument("--track", default="", choices=("", *TRACKS))
    skeleton.add_argument("--tag", default="")
    skeleton.add_argument("--limit", type=int, default=10)
    skeleton.add_argument("--out", default="", help="写入 Markdown 路径（留空则打印）")
    return parser


def main(argv: list[str] | None = None) -> int:
    _ensure_utf8_stdio()
    args = _build_parser().parse_args(argv)
    try:
        if args.command == "build":
            summary = build_library(
                Path(args.data_dir),
                Path(args.out),
                min_score=args.min_score,
                include_unscored=args.include_unscored,
            )
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            return 0
        if args.command == "search":
            results = search_library(
                Path(args.library),
                query=args.query,
                track=args.track,
                tag=args.tag,
                limit=args.limit,
            )
            print(json.dumps(results, ensure_ascii=False, indent=2))
            return 0
        if args.command == "stats":
            print(json.dumps(library_stats(Path(args.library)), ensure_ascii=False, indent=2))
            return 0
        if args.command == "export-skeleton":
            markdown = export_skeleton(
                Path(args.library),
                query=args.query,
                track=args.track,
                tag=args.tag,
                limit=args.limit,
            )
            if args.out:
                out_path = Path(args.out)
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_text(markdown, encoding="utf-8")
                print(json.dumps({"output": str(out_path)}, ensure_ascii=False))
            else:
                print(markdown, end="")
            return 0
    except (FileNotFoundError, OSError, ValueError) as exc:
        print(
            json.dumps({"error": str(exc)}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
