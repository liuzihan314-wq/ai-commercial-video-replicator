#!/usr/bin/env python3
"""
Google Flow / Muse 节点式无限画布工作台与成片一键拼接工具（零第三方依赖，复用本机 ffmpeg / qc_compare.py）：
  1. build  : 扫描 data/*/analysis.md 生成本地交互式 HTML 工作台（data/flow_workbench.html），
              采用 100% 清晰大字号宽卡片、卡片内直接一键展开「英文原词 + 中文翻译对照」（默认仅复制纯英文）、
              全白话中文界面与内置「❓ 界面说明书」、带方向箭头与中文图例的连线，以及一键自动剪辑合片与成片展示。
  2. serve  : 启动本地轻量微服务端（默认 http://127.0.0.1:8765）。
  3. list   : 列出所有已反推任务。
  4. copy   : 将指定任务的垫图词或第 N 条分镜写入系统剪贴板。
  5. concat : 将 data/<task-id>/generated/ 下的多段视频拼接为完整成片并生成 6 帧对比质检图。
"""

from __future__ import annotations

import argparse
import html
import json
import math
import mimetypes
import os
import re
import socket
import subprocess
import sys
import urllib.parse
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"
QC_SCRIPT = ROOT_DIR / "scripts" / "qc_compare.py"
DEFAULT_HTML_OUT = DATA_DIR / "flow_workbench.html"
FLOW_URL = "https://labs.google/fx/tools/flow"
DEFAULT_PORT = 8765

SYSTEM_DATA_DIRS = {"icons", "qc_inbox", "_pipeline_runs"}
SUBDIR_MAP: dict[str, tuple[str, str]] = {
    "source": ("01_source", "source"),
    "refs": ("02_refs", "refs"),
    "frames": ("03_frames", "keyframes"),
    "videos": ("04_videos", "generated"),
    "qc": ("05_qc", "keyframes"),
}
SUBDIR_ALIAS: dict[str, str] = {
    "source": "source",
    "01_source": "source",
    "refs": "refs",
    "02_refs": "refs",
    "frames": "frames",
    "keyframes": "frames",
    "03_frames": "frames",
    "videos": "videos",
    "generated": "videos",
    "04_videos": "videos",
    "qc": "qc",
    "05_qc": "qc",
}


def get_subdir(task_dir: Path, kind: str, for_write: bool = False) -> Path:
    """按逻辑类型返回任务子目录，优先新规范（01_source..05_qc），自动兼容旧目录名。"""
    canonical = SUBDIR_ALIAS.get(kind, "videos")
    new_name, legacy_name = SUBDIR_MAP[canonical]
    new_dir = task_dir / new_name
    legacy_dir = task_dir / legacy_name
    if new_dir.is_dir():
        return new_dir
    if legacy_dir.is_dir():
        return legacy_dir
    return new_dir


def resolve_task_dir(task_id: str) -> Path | None:
    """支持按新目录名（如 山下有松_e40c87）、旧 32 位 Notion ID 或尾 6 位短 ID 定位任务目录。"""
    tid = (task_id or "").strip()
    if not tid or not DATA_DIR.is_dir():
        return None
    direct = DATA_DIR / tid
    if direct.is_dir() and direct.name not in SYSTEM_DATA_DIRS:
        return direct
    suffix = f"_{tid[-6:]}" if len(tid) >= 6 else ""
    for entry in sorted(DATA_DIR.iterdir()):
        if not entry.is_dir() or entry.name.startswith(".") or entry.name in SYSTEM_DATA_DIRS:
            continue
        meta_path = entry / "meta.json"
        if meta_path.is_file():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                if meta.get("notion_page_id") == tid or meta.get("task_id") == tid:
                    return entry
            except Exception:
                pass
        if suffix and entry.name.endswith(suffix):
            return entry
    return None


def media_http_url(task_dir: Path, subdir_name: str, filename: str, mtime: int | None = None) -> str:
    url = f"/media/{urllib.parse.quote(task_dir.name)}/{urllib.parse.quote(subdir_name)}/{urllib.parse.quote(filename)}"
    return f"{url}?t={mtime}" if mtime is not None else url


def extract_section(md: str, start_num: int, end_num: int | None = None) -> str:
    start_pat = re.compile(rf"^##\s+{start_num}\.", re.MULTILINE)
    m_start = start_pat.search(md)
    if not m_start:
        return ""
    rest = md[m_start.start():]
    if end_num is not None:
        end_pat = re.compile(rf"^##\s+{end_num}\.", re.MULTILINE)
        m_end = end_pat.search(rest[4:])
        if m_end:
            return rest[: m_end.start() + 4]
    else:
        next_h2 = re.search(r"^##\s+\d+\.", rest[4:], re.MULTILINE)
        if next_h2:
            return rest[: next_h2.start() + 4]
    return rest


def parse_ref_prompts(sec2: str) -> list[dict]:
    """从第 2 节提取 1–6 张编号独立垫图词（含中文对照）。"""
    if not sec2:
        return []

    refs: list[dict] = []
    numbered_pat = re.compile(
        r"\*\*(垫图\s*\d+[^*\n]*)\*\*[^\n]*\n+(?:>[^\n]*\n)*```(?:text|markdown|prompt)?\s*\n(.*?)```",
        re.DOTALL,
    )
    matches = list(numbered_pat.finditer(sec2))
    if matches:
        for idx, m in enumerate(matches, start=1):
            title = m.group(1).strip()
            en_text = m.group(2).strip()
            if not en_text:
                continue
            next_start = matches[idx].start() if idx < len(matches) else len(sec2)
            between = sec2[m.end():next_start]
            cn_text = ""
            m_cn_blk = re.search(r"中文(?:对照|翻译)[^\n]*\n+```(?:text|markdown)?\s*\n(.*?)```", between, re.DOTALL)
            if m_cn_blk:
                cn_text = m_cn_blk.group(1).strip()
            else:
                m_cn_line = re.search(r"中文(?:对照|翻译)[：:]\s*(.+)", between)
                if m_cn_line:
                    cn_text = m_cn_line.group(1).strip()
            refs.append({
                "index": idx,
                "title": title,
                "prompt": en_text,
                "word_count": len(re.findall(r"[A-Za-z0-9'-]+", en_text)),
                "cn": cn_text,
            })
        if refs:
            return refs

    en_prompt = ""
    cn_prompt = ""
    anchor = re.search(r"独立[^\n]*设定词[^\n]*\n", sec2)
    tail = sec2[anchor.end():] if anchor else sec2

    code_blocks = re.findall(r"```(?:text|markdown|prompt)?\s*\n(.*?)```", tail, re.DOTALL)
    if code_blocks:
        en_prompt = code_blocks[0].strip()
        if len(code_blocks) >= 2:
            cn_prompt = code_blocks[1].strip()
    else:
        quotes: list[str] = []
        buf: list[str] = []
        for line in tail.splitlines():
            stripped = line.lstrip()
            if stripped.startswith(">"):
                buf.append(stripped[1:].strip())
            else:
                if buf:
                    quotes.append(" ".join(buf).strip())
                    buf = []
        if buf:
            quotes.append(" ".join(buf).strip())
        if quotes:
            en_prompt = quotes[0]
        if len(quotes) >= 2:
            cn_prompt = quotes[1]

    if en_prompt:
        refs.append({
            "index": 1,
            "title": "垫图 1（角色 / 设定词）",
            "prompt": en_prompt,
            "word_count": len(re.findall(r"[A-Za-z0-9'-]+", en_prompt)),
            "cn": cn_prompt,
        })
    return refs


def parse_clip_meta(title: str, fallback_aspect: str = "") -> tuple[str, str, str, str]:
    duration = ""
    m_dur = re.search(r"建议时长\s*([0-9]+(?:\.[0-9]+)?\s*s)", title, re.IGNORECASE)
    if m_dur:
        duration = m_dur.group(1).replace(" ", "")
    else:
        m_range = re.search(r"(\d+)\s*[–\-]\s*(\d+)\s*s", title, re.IGNORECASE)
        if m_range:
            diff = int(m_range.group(2)) - int(m_range.group(1))
            if diff > 0:
                duration = f"{diff}s"

    aspect = ""
    m_ar = re.search(r"\b(16:9|9:16|3:4|4:3|1:1)\b", title)
    if m_ar:
        aspect = m_ar.group(1)
    elif fallback_aspect:
        aspect = fallback_aspect

    granularity = ""
    m_gran = re.search(r"(\d+\s*镜\s*\d*\s*词|\d+\s*镜[^｜：:）)]*|\d+\s*Beat[^｜：:）)]*)", title, re.IGNORECASE)
    if m_gran:
        granularity = m_gran.group(1).strip()

    attach = ""
    m_att = re.search(r"(附[：:][^｜：:）)]+|免垫图)", title)
    if m_att:
        attach = m_att.group(1).strip()

    return duration, aspect, granularity, attach


def extract_ref_indices(attach_str: str) -> list[int]:
    if not attach_str or "免垫图" in attach_str:
        return []
    nums = [int(x) for x in re.findall(r"垫图\s*(\d+)", attach_str)]
    return sorted(set(nums))


def extract_short_summary(title: str) -> str:
    m_inner = re.search(r"[（(](.+)[）)]$", title)
    if not m_inner:
        return title
    inner = m_inner.group(1)
    parts = [p.strip() for p in inner.split("｜")]
    last_part = parts[-1] if parts else inner
    last_part = re.sub(r"^(?:首帧挂|附)[：:][^：:]+[：:]\s*", "", last_part)
    last_part = re.sub(r"\s*·\s*(?:必锁双帧|可选双帧|首尾帧双锁)\s*$", "", last_part)
    return last_part.strip() or title


def parse_keyframe_shots(sec4: str, sec5: str, fallback_aspect: str = "", default_attach: str = "") -> list[dict]:
    """解析商业大片精品轨（Keyframe-First）的 Shot N（①首帧图词 + ②尾帧图词 + ③微动作词，含各自中文翻译）。"""
    shot_headers = list(re.finditer(r"^\*\*(Shot\s+\d+[^*\n]*)\*\*\s*$", sec4, re.MULTILINE))
    if not shot_headers:
        return []

    cn_map: dict[int, str] = {}
    if sec5:
        for m in re.finditer(r"^\s*[-*]\s*\*\*Shot\s+(\d+)[^*]*\*\*[：:]\s*(.+)$", sec5, re.MULTILINE):
            cn_map[int(m.group(1))] = m.group(2).strip()

    shots: list[dict] = []
    code_pat = re.compile(r"```(?:text|markdown|prompt)?\s*\n(.*?)```", re.DOTALL)
    for i, hdr in enumerate(shot_headers):
        title = hdr.group(1).strip()
        start = hdr.end()
        end = shot_headers[i + 1].start() if i + 1 < len(shot_headers) else len(sec4)
        body = sec4[start:end]
        matches = [m for m in code_pat.finditer(body) if m.group(1).strip()]
        if not matches:
            continue

        keyframe_prompt = ""
        keyframe_cn = ""
        endframe_prompt = ""
        endframe_cn = ""
        endframe_attach = ""
        lock_level = "required"
        motion_prompt = ""
        motion_cn = ""
        prev_end = 0
        for idx_b, m_b in enumerate(matches):
            label = body[prev_end:m_b.start()].strip()
            content = m_b.group(1).strip()
            next_block_pos = matches[idx_b + 1].start() if idx_b + 1 < len(matches) else len(body)
            after_text = body[m_b.end():next_block_pos]
            m_sub_cn = re.search(r"[-*]\s*中文(?:翻译|对照)[：:]\s*(.+)", after_text)
            sub_cn = m_sub_cn.group(1).strip() if m_sub_cn else ""
            prev_end = m_b.end()
            if re.search(r"尾帧图词|末帧图词|end\s*frame", label, re.IGNORECASE):
                endframe_prompt = content
                endframe_cn = sub_cn
                if re.search(r"可选双帧", label) or re.search(r"可选双帧", title):
                    lock_level = "optional"
                elif re.search(r"必锁双帧", label) or re.search(r"必锁双帧", title):
                    lock_level = "required"
                m_ef_att = re.search(r"(?:尾帧挂|挂)[：:]\s*([^｜）)\n]+)", label)
                if m_ef_att:
                    endframe_attach = m_ef_att.group(1).strip().rstrip("：:")
            elif re.search(r"微动作词|动作词|视频", label, re.IGNORECASE):
                motion_prompt = content
                motion_cn = sub_cn
            elif re.search(r"首帧图词|首帧", label, re.IGNORECASE) or idx_b == 0:
                keyframe_prompt = content
                keyframe_cn = sub_cn
            elif not motion_prompt:
                motion_prompt = content
                motion_cn = sub_cn

        if not keyframe_prompt:
            keyframe_prompt = matches[0].group(1).strip()
        if not motion_prompt and len(matches) >= 2:
            motion_prompt = matches[-1].group(1).strip()

        if re.search(r"可选双帧", title):
            lock_level = "optional"
        elif re.search(r"必锁双帧", title):
            lock_level = "required"

        m_num = re.search(r"Shot\s+(\d+)", title)
        idx = int(m_num.group(1)) if m_num else (i + 1)

        m_dur = re.search(r"(?:建议时长|成片取|建议生成)\s*([0-9]+(?:\.[0-9]+)?\s*s)", title, re.IGNORECASE)
        duration = m_dur.group(1).replace(" ", "") if m_dur else ""

        m_ar = re.search(r"\b(16:9|9:16|3:4|4:3|1:1)\b", title)
        aspect = m_ar.group(1) if m_ar else fallback_aspect

        m_att = re.search(r"((?:首帧挂|附)[：:][^｜：:）)]+|免垫图)", title)
        attach = m_att.group(1).strip() if m_att else default_attach

        if endframe_prompt and not endframe_attach:
            base_refs = re.sub(r"^(?:首帧挂|附)[：:]\s*", "", attach).strip() if attach and attach != "免垫图" else ""
            endframe_attach = f"①首帧图 + {base_refs}" if base_refs else "①首帧图"

        is_faceless = bool(re.search(r"不露脸|空镜|Zero\s+faces|No\s+face\s+visible", title + " " + keyframe_prompt, re.IGNORECASE))
        short_summary = extract_short_summary(title)
        ref_indices = extract_ref_indices(attach)
        overall_cn = cn_map.get(idx, "")

        shots.append({
            "kind": "keyframe_shot",
            "index": idx,
            "title": title,
            "short_summary": short_summary,
            "duration": duration,
            "aspect": aspect,
            "lock_level": lock_level if endframe_prompt else "single",
            "is_faceless": is_faceless,
            "granularity": ("必锁双帧" if lock_level == "required" else "可选双帧") if endframe_prompt else "单首帧",
            "attach": attach,
            "ref_indices": ref_indices,
            "endframe_attach": endframe_attach,
            "keyframe_prompt": keyframe_prompt,
            "keyframe_cn": keyframe_cn or (f"【首帧构图】{overall_cn}" if overall_cn else short_summary),
            "endframe_prompt": endframe_prompt,
            "endframe_cn": endframe_cn or (f"【动作完成定格尾帧】{overall_cn}" if overall_cn else ""),
            "prompt": motion_prompt or keyframe_prompt,
            "motion_cn": motion_cn or (f"【帧模式视频动作】{overall_cn}" if overall_cn else short_summary),
            "word_count": len(re.findall(r"[A-Za-z0-9'-]+", motion_prompt or keyframe_prompt)),
            "keyframe_words": len(re.findall(r"[A-Za-z0-9'-]+", keyframe_prompt)),
            "endframe_words": len(re.findall(r"[A-Za-z0-9'-]+", endframe_prompt)) if endframe_prompt else 0,
            "cn": overall_cn,
        })
    return shots


def parse_clips(sec4: str, sec5: str, fallback_aspect: str = "", default_attach: str = "") -> list[dict]:
    if not sec4:
        return []

    shots = parse_keyframe_shots(sec4, sec5, fallback_aspect=fallback_aspect, default_attach=default_attach)
    if shots:
        return shots

    cn_map: dict[int, str] = {}
    if sec5:
        for m in re.finditer(r"^\s*[-*]\s*\*\*Clip\s+(\d+)[^*]*\*\*[：:]\s*(.+)$", sec5, re.MULTILINE):
            cn_map[int(m.group(1))] = m.group(2).strip()
        if not cn_map:
            cn_blocks = re.findall(r"```(?:text|markdown)?\s*\n(.*?)```", sec5, re.DOTALL)
            for idx, blk in enumerate(cn_blocks, start=1):
                cn_map[idx] = blk.strip()

    clips: list[dict] = []
    pattern = re.compile(r"```(?:text|markdown|prompt)?\s*\n(.*?)```", re.DOTALL)
    for idx, match in enumerate(pattern.finditer(sec4), start=1):
        prompt_text = match.group(1).strip()
        if not prompt_text:
            continue
        prefix = sec4[: match.start()].rstrip()
        title = f"Clip {idx}"
        for line in reversed(prefix.splitlines()):
            s = line.strip()
            if not s:
                continue
            m_bold = re.match(r"^\*\*(.+?)\*\*$", s)
            if m_bold:
                title = m_bold.group(1).strip()
            break

        duration, aspect, granularity, attach = parse_clip_meta(title, fallback_aspect=fallback_aspect)
        if not attach and default_attach:
            attach = default_attach
        word_count = len(re.findall(r"[A-Za-z0-9'-]+", prompt_text))
        clips.append({
            "kind": "clip",
            "index": idx,
            "title": title,
            "short_summary": extract_short_summary(title),
            "duration": duration,
            "aspect": aspect,
            "granularity": granularity,
            "attach": attach,
            "ref_indices": extract_ref_indices(attach),
            "prompt": prompt_text,
            "word_count": word_count,
            "cn": cn_map.get(idx, ""),
        })
    return clips


def detect_model(sec1: str, sec4: str) -> str:
    m_route = re.search(
        r"(?:目标模型路由|自动路由目标模型|自动路由判断)[：:]\s*([^\n（(-]+)",
        sec1,
    )
    if m_route:
        val = m_route.group(1)
        if re.search(r"Google\s+Flow", val, re.IGNORECASE):
            return "Google Flow"
        if re.search(r"Muse", val, re.IGNORECASE):
            return "Muse"
    sec4_head = sec4.splitlines()[0] if sec4 else ""
    if re.search(r"Google\s+Flow", sec4_head, re.IGNORECASE):
        return "Google Flow"
    if re.search(r"Muse", sec4_head, re.IGNORECASE):
        return "Muse"
    return "未知"


def detect_needs_ref(sec1: str, ref_prompt: str) -> bool:
    if re.search(r"需要垫图\s*[=：:]\s*(?:是|True|勾选)|已勾选\s*`?需要垫图`?|必须先垫图|建议先垫", sec1):
        return True
    if re.search(r"免垫图|需要垫图\s*[=：:]\s*否", sec1):
        return False
    return bool(ref_prompt)


def find_source_video(task_dir: Path) -> Path | None:
    src_dir = get_subdir(task_dir, "source")
    if not src_dir.is_dir():
        return None
    for ext in ("*.mp4", "*.mov", "*.mkv", "*.webm"):
        files = sorted(src_dir.glob(ext))
        if files:
            return files[0]
    return None


def parse_routes(
    sec4: str,
    sec6: str,
    refs: list[dict],
    clips: list[dict],
    fallback_aspect: str,
    needs_ref: bool,
) -> list[dict]:
    routes: list[dict] = []

    name_a = "方案 A（默认主路线）"
    desc_a = ""
    if sec6:
        m_a = re.search(r"已采用为主提示词的方向[：:]\s*\*\*(.+?)\*\*[：:]?\s*(.*)", sec6)
        if m_a:
            name_a = m_a.group(1).strip()
            desc_a = m_a.group(2).strip().lstrip("- ").strip()
    if name_a == "方案 A（默认主路线）" and sec4:
        m_a4 = re.search(r"方案\s*[A1][：:（(]\s*([^）)\n*]+)", sec4)
        if m_a4:
            name_a = f"方案 A：{m_a4.group(1).strip()}"

    routes.append({
        "code": "A",
        "name": name_a,
        "summary": desc_a,
        "expanded": True,
        "refs": refs,
        "clips": clips,
    })

    if not sec6:
        return routes

    sub_blocks: dict[str, str] = {}
    sub_matches = list(re.finditer(r"^###\s+.*?(?:方案|路线)\s*([BC])[^\n]*$", sec6, re.MULTILINE))
    for i, m in enumerate(sub_matches):
        code = m.group(1).upper()
        end_pos = sub_matches[i + 1].start() if i + 1 < len(sub_matches) else len(sec6)
        sub_blocks[code] = sec6[m.start():end_pos]

    for code in ("B", "C"):
        m_item = re.search(
            rf"备选方案\s*{code}[（(]?\s*\*\*([^*\n]+)\*\*[）)]?[：:]\s*(.+)",
            sec6,
        )
        if not m_item:
            m_item = re.search(
                rf"\*\*备选方案\s*{code}[（(]([^）)\n]+)[）)]\*\*[：:]\s*(.+)",
                sec6,
            )
        r_name = f"方案 {code}：{m_item.group(1).strip()}" if m_item else ""
        r_summary = m_item.group(2).strip() if m_item else ""

        sub_md = sub_blocks.get(code, "")
        if sub_md:
            if not r_name:
                first_line = sub_md.splitlines()[0].lstrip("#").strip()
                r_name = first_line
            sub_refs = parse_ref_prompts(sub_md)
            def_att = " + ".join(f"垫图 {r['index']}" for r in sub_refs)
            def_att = f"附：{def_att}" if (needs_ref and def_att) else ("免垫图" if not needs_ref else "")
            sub_clips = parse_clips(sub_md, "", fallback_aspect=fallback_aspect, default_attach=def_att)
            routes.append({
                "code": code,
                "name": r_name,
                "summary": r_summary,
                "expanded": bool(sub_clips),
                "refs": sub_refs,
                "clips": sub_clips,
            })
        elif r_name:
            routes.append({
                "code": code,
                "name": r_name,
                "summary": r_summary,
                "expanded": False,
                "refs": [],
                "clips": [],
            })

    return routes


def load_task(task_dir: Path) -> dict | None:
    analysis_path = task_dir / "analysis.md"
    if not analysis_path.is_file():
        return None

    md = analysis_path.read_text(encoding="utf-8", errors="replace")
    meta_path = task_dir / "meta.json"
    meta: dict = {}
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            meta = {}

    sec1 = extract_section(md, 1, 2)
    sec2 = extract_section(md, 2, 3)
    sec4 = extract_section(md, 4, 5)
    sec5 = extract_section(md, 5, 6)
    sec6 = extract_section(md, 6, 7)

    spec = ""
    m_spec = re.search(r"(?:原片规格|视频规格)[：:]\s*(.+)", sec1)
    if m_spec:
        spec = m_spec.group(1).strip()
    m_ar = re.search(r"\b(16:9|9:16|3:4|4:3|1:1)\b", spec)
    fallback_aspect = m_ar.group(1) if m_ar else ""

    model = detect_model(sec1, sec4)
    refs = parse_ref_prompts(sec2)
    ref_prompt = refs[0]["prompt"] if refs else ""
    ref_cn = refs[0]["cn"] if refs else ""
    needs_ref = detect_needs_ref(sec1, ref_prompt)
    default_attach = " + ".join(f"垫图 {r['index']}" for r in refs)
    default_attach = f"附：{default_attach}" if (needs_ref and default_attach) else ("免垫图" if not needs_ref else "")
    clips = parse_clips(sec4, sec5, fallback_aspect=fallback_aspect, default_attach=default_attach)
    routes = parse_routes(sec4, sec6, refs, clips, fallback_aspect, needs_ref)

    title = meta.get("title") or meta.get("text", "").splitlines()[0][:40] if meta else ""
    if not title:
        m_title = re.search(r"原帖标题[：:]\s*(.+)", sec1)
        if m_title:
            title = m_title.group(1).strip()
    if not title:
        m_plan = re.search(r"方案\s*[A1][：:（(]\s*([^）)\n]+)", sec4)
        title = m_plan.group(1).strip() if m_plan else task_dir.name

    author = meta.get("author") or ""
    if not author:
        m_author = re.search(r"(?:平台与作者|作者)[：:]\s*(.+)", sec1)
        if m_author:
            author = m_author.group(1).strip()

    gen_dir = get_subdir(task_dir, "videos")
    gen_files = sorted(gen_dir.glob("*.mp4")) if gen_dir.is_dir() else []
    clip_files = sorted(
        [f for f in gen_files if not f.name.startswith("merged_")],
        key=lambda p: (p.stat().st_mtime, p.name),
    )
    merged_files = sorted(
        [f for f in gen_files if f.name.startswith("merged_")],
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    ordered_gen = merged_files + clip_files
    generated_videos = [
        {
            "name": f.name,
            "uri": f.resolve().as_uri(),
            "http_url": media_http_url(task_dir, gen_dir.name, f.name, int(f.stat().st_mtime)),
            "is_merged": f.name.startswith("merged_"),
            "mtime": int(f.stat().st_mtime),
        }
        for f in ordered_gen
    ]
    segment_videos = [
        {
            "name": f.name,
            "uri": f.resolve().as_uri(),
            "http_url": media_http_url(task_dir, gen_dir.name, f.name, int(f.stat().st_mtime)),
        }
        for f in clip_files
    ]
    qc_dir = get_subdir(task_dir, "qc")
    qc_images = [
        {
            "name": f.name,
            "uri": f.resolve().as_uri(),
            "http_url": media_http_url(task_dir, qc_dir.name, f.name, int(f.stat().st_mtime)),
        }
        for f in (sorted(qc_dir.glob("qc_*.jpg"), key=lambda p: p.stat().st_mtime, reverse=True) if qc_dir.is_dir() else [])
    ]

    # 扫描本地已生成的垫图（02_refs / refs）与首尾帧（03_frames / keyframes）
    # 规范主文件名（无 _v1/_old 后缀）优先级最高，绝不被旧版备份覆盖
    ref_images: dict[str, dict] = {}
    refs_dir = get_subdir(task_dir, "refs")
    if refs_dir.is_dir():
        ref_files = sorted(
            [p for p in refs_dir.iterdir() if p.is_file() and p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp")],
            key=lambda p: (1 if re.fullmatch(r"ref0*\d+", p.stem, re.IGNORECASE) else 0, p.stat().st_mtime, p.name),
        )
        for img in ref_files:
            m_ref = re.match(r"^ref0*(\d+)(?:_.*)?$", img.stem, re.IGNORECASE)
            if m_ref:
                key = str(int(m_ref.group(1)))
                ref_images[key] = {
                    "name": img.name,
                    "uri": img.resolve().as_uri(),
                    "http_url": media_http_url(task_dir, refs_dir.name, img.name, int(img.stat().st_mtime)),
                }

    shot_images: dict[str, dict] = {}
    kf_dir = get_subdir(task_dir, "frames")
    if kf_dir.is_dir():
        kf_files = sorted(
            [p for p in kf_dir.iterdir() if p.is_file() and p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp")],
            key=lambda p: (1 if re.fullmatch(r"shot0*\d+_(sf|ef)", p.stem, re.IGNORECASE) else 0, p.stat().st_mtime, p.name),
        )
        for img in kf_files:
            m_kf = re.match(r"^shot0*(\d+)_(sf|ef)(?:_.*)?$", img.stem, re.IGNORECASE)
            if m_kf:
                skey = str(int(m_kf.group(1)))
                kind_key = m_kf.group(2).lower()
                shot_images.setdefault(skey, {})[kind_key] = {
                    "name": img.name,
                    "uri": img.resolve().as_uri(),
                    "http_url": media_http_url(task_dir, kf_dir.name, img.name, int(img.stat().st_mtime)),
                }
    qc_report = task_dir / "qc_report.md"
    qc_info = parse_qc_report(qc_report)
    source_video = find_source_video(task_dir)
    is_kf_track = any(c.get("kind") == "keyframe_shot" for c in clips)

    return {
        "task_id": task_dir.name,
        "notion_page_id": str(meta.get("notion_page_id") or ""),
        "title": title,
        "author": author,
        "spec": spec,
        "model": model,
        "is_kf_track": is_kf_track,
        "needs_ref": needs_ref,
        "refs": refs,
        "ref_images": ref_images,
        "shot_images": shot_images,
        "ref_prompt": ref_prompt,
        "ref_cn": ref_cn,
        "clips": clips,
        "routes": routes,
        "clip_files": [f.name for f in clip_files],
        "merged_files": [f.name for f in merged_files],
        "generated_videos": generated_videos,
        "segment_videos": segment_videos,
        "qc_images": qc_images,
        "has_qc": qc_report.is_file(),
        "qc_info": qc_info,
        "source_video": str(source_video) if source_video else "",
        "source_video_uri": source_video.resolve().as_uri() if source_video else "",
        "source_video_http": (
            media_http_url(task_dir, source_video.parent.name, source_video.name)
            if source_video
            else ""
        ),
        "analysis_path": str(analysis_path),
        "generated_dir": str(gen_dir),
        "mtime": analysis_path.stat().st_mtime,
    }


def parse_qc_report(qc_report_path: Path) -> dict:
    """解析 qc_report.md 中的最新质检评分、摘要与面向 Muse 的英文定向返工词（Revision Prompt）。"""
    empty = {"has_qc": False, "score": None, "status": "", "summary": "", "revision_prompt": ""}
    if not qc_report_path.is_file():
        return empty
    raw = qc_report_path.read_text(encoding="utf-8", errors="ignore").strip()
    if not raw:
        return empty

    score_matches = re.findall(r"(?<!\d)(\d(?:\.\d+)?|10(?:\.0)?)\s*/\s*10\b", raw)
    score = float(score_matches[-1]) if score_matches else None
    status = ""
    if score is not None:
        status = "passed" if score >= 8.5 else "rework"

    revision_prompt = ""
    # 1. 优先提取标准 [Revision Prompt] 代码块
    rev_blocks = re.findall(
        r"```(?:text|prompt)?\s*\n\s*\[Revision Prompt\]\s*(.*?)```",
        raw,
        flags=re.DOTALL | re.IGNORECASE,
    )
    if rev_blocks:
        revision_prompt = rev_blocks[-1].strip()
    else:
        # 2. 兼容历史报告中的「英文 Patch / Revision Prompt / 返工指令」反引号片段
        patch_hits = re.findall(
            r"(?:英文\s*Patch|Revision\s*Prompt|返工(?:指令|词))[^`\n]{0,20}`([^`\n]{15,})`",
            raw,
            flags=re.IGNORECASE,
        )
        if patch_hits:
            revision_prompt = patch_hits[-1].strip()

    summary = ""
    sum_hits = re.findall(
        r"(?:综合判定(?:与下一步)?|核心扣分|处理建议|真实瑕疵)[：:]\s*(.+)",
        raw,
    )
    if sum_hits:
        summary = re.sub(r"[*`]+", "", sum_hits[-1]).strip()[:140]

    return {
        "has_qc": True,
        "score": score,
        "status": status,
        "summary": summary,
        "revision_prompt": revision_prompt,
    }


def scan_tasks(only_flow: bool = True, task_id: str | None = None) -> list[dict]:
    tasks: list[dict] = []
    if not DATA_DIR.is_dir():
        return tasks

    if task_id:
        resolved = resolve_task_dir(task_id)
        entries = [resolved] if resolved else []
    else:
        entries = [
            entry for entry in sorted(DATA_DIR.iterdir())
            if entry.is_dir() and not entry.name.startswith(".") and entry.name not in SYSTEM_DATA_DIRS
        ]

    for entry in entries:
        task = load_task(entry)
        if not task:
            continue
        if only_flow and not task_id and task["model"] != "Google Flow":
            continue
        tasks.append(task)

    tasks.sort(key=lambda t: t["mtime"], reverse=True)
    return tasks


def copy_to_clipboard(text: str) -> None:
    if sys.platform == "win32":
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", "Set-Clipboard -Value ([Console]::In.ReadToEnd())"],
            input=text,
            text=True,
            encoding="utf-8",
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"写入剪贴板失败: {proc.stderr.strip()}")
    elif sys.platform == "darwin":
        subprocess.run(["pbcopy"], input=text, text=True, check=True)
    else:
        subprocess.run(["xclip", "-selection", "clipboard"], input=text, text=True, check=True)


def render_html(tasks: list[dict]) -> str:
    """渲染大字号、宽卡片、卡片内直接展开中英双语、带箭头与中文图例连线的全白话无限画布工作台。"""
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    tasks_json = json.dumps(tasks, ensure_ascii=False)

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>爆款视频复刻工作台（清晰大字双语画布版）</title>
  <style>
    :root {{
      --bg: #f3f3f1;
      --panel: #ffffff;
      --surface: #f7f7f5;
      --node: #ffffff;
      --node-done: #ffffff;
      --border: #e4e4e0;
      --border-strong: #d4d4ce;
      --text: #18181b;
      --sub: #3f3f46;
      --muted: #71717a;
      --accent: #18181b;
      --accent-blue: #2563eb;
      --purple: #6d28d9;
      --amber: #b45309;
      --ok: #059669;
      --rose: #be123c;
    }}
    * {{ box-sizing: border-box; }}
    html, body {{
      margin: 0; padding: 0; width: 100vw; height: 100vh; overflow: hidden;
      background: var(--bg); color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
      font-size: 14px; line-height: 1.55;
      -webkit-font-smoothing: antialiased;
    }}

    .app-root {{
      position: relative; width: 100vw; height: 100vh; display: flex; flex-direction: row; overflow: hidden;
    }}

    /* 左侧常驻极简影棚工具栏 */
    .left-rail {{
      width: 248px; flex-shrink: 0; height: 100vh;
      background: rgba(255, 255, 255, 0.96); backdrop-filter: blur(14px);
      border-right: 1px solid var(--border);
      padding: 14px 13px 16px; display: flex; flex-direction: column; gap: 12px;
      z-index: 50; overflow-y: auto; scrollbar-width: thin;
      box-shadow: 2px 0 16px rgba(15, 23, 42, 0.04);
      transition: width .18s ease, padding .18s ease, opacity .18s ease;
    }}
    .app-root.rail-collapsed .left-rail {{
      width: 0; padding: 0; border-right: none; overflow: hidden; opacity: 0; pointer-events: none;
    }}
    .rail-head {{
      display: flex; align-items: center; justify-content: space-between; gap: 6px;
      padding-bottom: 10px; border-bottom: 1px solid var(--border);
    }}
    .rail-brand {{ font-size: 14.5px; font-weight: 800; color: var(--text); letter-spacing: -0.2px; }}
    .rail-collapse-btn {{
      background: var(--surface); color: var(--muted); border: 1px solid var(--border);
      border-radius: 7px; padding: 3px 8px; font-size: 12px; font-weight: 600; cursor: pointer;
    }}
    .rail-collapse-btn:hover {{ color: var(--text); border-color: var(--border-strong); background: #ecece8; }}
    .rail-open-btn {{
      position: fixed; top: 14px; left: 14px; z-index: 60;
      display: none; align-items: center; gap: 6px;
      background: #ffffff; color: var(--text); border: 1px solid var(--border-strong);
      padding: 7px 13px; border-radius: 10px; font-size: 13px; font-weight: 700;
      cursor: pointer; box-shadow: 0 4px 16px rgba(15, 23, 42, 0.08);
    }}
    .rail-open-btn:hover {{ border-color: var(--text); }}
    .app-root.rail-collapsed .rail-open-btn {{ display: inline-flex; }}

    .rail-sec {{
      display: flex; flex-direction: column; gap: 7px;
      padding-bottom: 11px; border-bottom: 1px solid #efefe9;
    }}
    .rail-sec:last-child {{ border-bottom: none; padding-bottom: 0; margin-top: auto; }}
    .rail-lbl {{ font-size: 11px; font-weight: 700; color: #a1a1aa; letter-spacing: 0.6px; text-transform: uppercase; }}

    .project-btn {{
      width: 100%; background: var(--surface); color: var(--text); border: 1px solid var(--border-strong);
      padding: 8px 11px; border-radius: 9px; font-size: 13.5px; font-weight: 700;
      cursor: pointer; display: flex; align-items: center; justify-content: space-between; gap: 6px;
      text-align: left; transition: all .15s;
    }}
    .project-btn:hover {{ border-color: var(--text); background: #ffffff; }}
    .project-btn-txt {{ flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}

    .seg-box {{
      display: flex; width: 100%; background: #eeeeea; padding: 3px; border-radius: 9px;
      border: 1px solid var(--border); gap: 3px;
    }}
    .seg-item {{
      flex: 1; background: transparent; color: var(--muted); border: none; padding: 6px 6px;
      border-radius: 7px; font-size: 12.5px; font-weight: 600; cursor: pointer; white-space: nowrap; text-align: center;
      transition: all .14s;
    }}
    .seg-item.active {{ background: #ffffff; color: var(--text); box-shadow: 0 1px 4px rgba(0,0,0,0.08); }}

    .btn-bar {{
      background: #ffffff; color: var(--sub); border: 1px solid var(--border-strong);
      padding: 7px 12px; border-radius: 8px; font-size: 13px; font-weight: 600;
      cursor: pointer; display: inline-flex; align-items: center; justify-content: center; gap: 6px;
      white-space: nowrap; transition: all .15s;
    }}
    .left-rail .btn-bar {{ width: 100%; justify-content: flex-start; }}
    .btn-bar:hover {{ background: var(--surface); color: var(--text); border-color: #a1a1aa; }}
    .btn-bar.active {{ background: #18181b; color: #ffffff; border-color: #18181b; }}
    .btn-help {{
      background: #ffffff; color: var(--sub); border: 1px solid var(--border-strong);
    }}
    .btn-compare {{
      background: #ffffff; color: var(--text); border: 1px solid var(--border-strong);
    }}
    .btn-compare:hover {{ background: #f4f4f2; border-color: var(--text); }}

    .compare-modal {{
      position: fixed; inset: 0; background: rgba(24, 24, 27, 0.42); backdrop-filter: blur(8px);
      display: none; align-items: center; justify-content: center; z-index: 125; padding: 18px;
    }}
    .compare-modal.open {{ display: flex; }}
    .compare-card {{
      width: min(1120px, 96vw); max-height: 92vh; overflow-y: auto;
      background: #ffffff; border: 1px solid var(--border-strong); border-radius: 16px;
      padding: 20px 24px; box-shadow: 0 24px 64px rgba(15, 23, 42, 0.18);
      color: var(--text);
    }}
    .compare-head {{
      display: flex; justify-content: space-between; align-items: center; gap: 10px;
      flex-wrap: wrap; margin-bottom: 14px; padding-bottom: 12px; border-bottom: 1px solid var(--border);
    }}
    .compare-ctrl {{
      display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
      background: var(--surface); border: 1px solid var(--border); border-radius: 10px;
      padding: 10px 12px; margin-bottom: 14px;
    }}
    .compare-grid {{
      display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: 16px; align-items: start;
    }}
    .compare-pane {{
      min-width: 0; overflow: hidden;
      background: var(--surface); border: 1px solid var(--border); border-radius: 12px; padding: 12px 14px;
    }}
    .compare-pane-hd {{
      display: flex; justify-content: space-between; align-items: center; gap: 8px;
      margin-bottom: 8px; font-size: 13.5px; font-weight: 700; color: var(--text);
    }}
    .compare-vid {{
      width: 100%; max-height: 64vh; background: #18181b; border-radius: 9px;
      border: 1px solid var(--border); display: block;
    }}
    .btn-flow-go {{
      width: 100%; background: #18181b; color: #ffffff; text-decoration: none;
      padding: 9px 12px; border-radius: 9px; font-size: 13px; font-weight: 700;
      white-space: nowrap; display: flex; align-items: center; justify-content: center; gap: 5px;
      box-shadow: 0 2px 10px rgba(24, 24, 27, 0.14); transition: background .15s;
    }}
    .btn-flow-go:hover {{ background: #27272a; }}

    .prog-box {{
      display: flex; flex-direction: column; gap: 6px; background: var(--surface);
      padding: 9px 11px; border-radius: 9px; border: 1px solid var(--border);
    }}
    .prog-label {{ font-size: 12.5px; font-weight: 700; color: var(--text); }}
    .prog-track {{ width: 100%; height: 6px; background: #e4e4e0; border-radius: 999px; overflow: hidden; }}
    .prog-fill {{ height: 100%; background: #18181b; width: 0%; transition: width .25s; border-radius: 999px; }}

    /* 左边栏右侧弹出式项目列表 */
    .project-drawer {{
      position: fixed; top: 14px; left: 260px; width: 380px; max-height: calc(100vh - 28px);
      background: rgba(255, 255, 255, 0.98); backdrop-filter: blur(16px);
      border: 1px solid var(--border-strong); border-radius: 14px;
      box-shadow: 0 20px 50px rgba(15, 23, 42, 0.14);
      display: none; flex-direction: column; z-index: 90; overflow: hidden;
    }}
    .app-root.rail-collapsed .project-drawer {{ left: 16px; top: 58px; max-height: calc(100vh - 74px); }}
    .project-drawer.open {{ display: flex; }}
    .pd-head {{
      padding: 14px 16px; border-bottom: 1px solid var(--border);
      display: flex; justify-content: space-between; align-items: center; font-size: 14.5px; font-weight: 800; color: var(--text);
    }}
    .pd-filters {{ display: flex; gap: 6px; padding: 10px 14px; border-bottom: 1px solid var(--border); background: var(--surface); }}
    .pd-fbtn {{
      flex: 1; background: #ffffff; color: var(--muted); border: 1px solid var(--border);
      padding: 6px 0; border-radius: 7px; font-size: 12.5px; font-weight: 600; cursor: pointer;
    }}
    .pd-fbtn.active {{ background: #18181b; color: #ffffff; border-color: #18181b; }}
    .pd-list {{ flex: 1; overflow-y: auto; padding: 12px; display: flex; flex-direction: column; gap: 8px; }}
    .pd-item {{
      background: #ffffff; border: 1px solid var(--border); border-radius: 10px; padding: 11px 13px; cursor: pointer;
      transition: all .14s;
    }}
    .pd-item:hover {{ border-color: #a1a1aa; background: var(--surface); }}
    .pd-item.active {{ border-color: var(--text); background: var(--surface); box-shadow: 0 0 0 1px var(--text); }}
    .pd-item-title {{ font-size: 13.5px; font-weight: 700; color: var(--text); margin-bottom: 6px; }}
    .pd-item-meta {{ display: flex; gap: 6px; flex-wrap: wrap; }}

    /* 「❓ 界面功能与连线大白话说明书」弹窗 */
    .help-modal {{
      position: fixed; inset: 0; background: rgba(24, 24, 27, 0.42); backdrop-filter: blur(6px);
      display: none; justify-content: center; align-items: center; z-index: 120; padding: 20px;
    }}
    .help-modal.open {{ display: flex; }}
    .help-card {{
      width: 760px; max-width: 96vw; max-height: 88vh; overflow-y: auto;
      background: #ffffff; border: 1px solid var(--border-strong); border-radius: 16px;
      padding: 22px 26px; box-shadow: 0 24px 60px rgba(15, 23, 42, 0.16);
    }}
    .help-card h2 {{ margin: 0 0 14px; font-size: 18px; color: var(--text); display: flex; justify-content: space-between; align-items: center; }}
    .help-grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 12px; margin-bottom: 14px; }}
    @media (max-width: 700px) {{ .help-grid {{ grid-template-columns: 1fr; }} }}
    .help-item {{ background: var(--surface); border: 1px solid var(--border); border-radius: 10px; padding: 12px 14px; }}
    .help-item b {{ color: var(--text); font-size: 14px; display: block; margin-bottom: 4px; }}
    .help-item p {{ margin: 0; font-size: 13px; color: var(--sub); line-height: 1.55; }}

    /* 全屏影棚故事板无限画布（Figma 浅暖灰点阵） */
    .canvas-viewport {{
      flex: 1; width: 100%; position: relative; overflow: hidden;
      background-color: #f3f3f1;
      background-image:
        radial-gradient(#d4d4ce 1.25px, transparent 1.25px);
      background-size: 28px 28px;
      cursor: grab; user-select: none;
    }}
    .canvas-viewport.panning {{ cursor: grabbing; }}
    .canvas-stage {{
      position: absolute; top: 0; left: 0;
      width: 10000px; height: 7000px;
      transform-origin: 0 0;
    }}
    .wires-svg {{
      position: absolute; inset: 0; width: 100%; height: 100%;
      pointer-events: none; z-index: 2; overflow: visible;
    }}
    .wires-svg.hidden-wires {{ display: none; }}
    .nodes-layer {{
      position: absolute; inset: 0; width: 100%; height: 100%; z-index: 10;
    }}

    /* 画布顶部分区路牌 */
    .zone-banner {{
      position: absolute; font-size: 13.5px; font-weight: 700; color: var(--sub);
      background: rgba(255, 255, 255, 0.92); border: 1px solid var(--border-strong);
      padding: 6px 15px; border-radius: 999px; pointer-events: none;
      display: inline-flex; align-items: center; gap: 7px;
      box-shadow: 0 2px 10px rgba(15, 23, 42, 0.05);
    }}

    /* SVG 连线样式（浅色纸面克制连线） */
    .wf-wire {{
      fill: none; stroke: #cbd5e1; stroke-width: 2.2px;
      stroke-linejoin: round; stroke-linecap: round;
    }}
    .wf-wire.wire-done {{ stroke: #10b981; stroke-width: 2.5px; }}
    .wf-wire.wire-dep {{
      stroke: #8b5cf6; stroke-width: 2.2px; stroke-dasharray: 7 5;
      animation: wfDash .85s linear infinite;
    }}
    .wf-wire.wire-active {{
      stroke: #2563eb; stroke-width: 2.8px;
    }}
    .wire-label-bg {{ fill: #ffffff; stroke: #ddd6fe; stroke-width: 1.2px; rx: 6; }}
    .wire-label-txt {{ fill: #6d28d9; font-size: 11.5px; font-weight: 700; }}
    @keyframes wfDash {{ to {{ stroke-dashoffset: -24; }} }}

    /* 纯白纸感分镜卡片 */
    .wf-node {{
      position: absolute;
      width: 445px;
      background: var(--node);
      border: 1px solid var(--border-strong);
      border-radius: 14px;
      box-shadow: 0 4px 20px rgba(15, 23, 42, 0.055), 0 1px 3px rgba(15, 23, 42, 0.04);
      transition: border-color .15s, box-shadow .15s;
      user-select: text; cursor: default;
    }}
    .wf-node:hover {{
      border-color: #a1a1aa;
      box-shadow: 0 10px 28px rgba(15, 23, 42, 0.09);
    }}
    .wf-node.is-selected {{
      border-color: #2563eb !important;
      box-shadow: 0 0 0 3px rgba(37, 99, 235, 0.16), 0 14px 36px rgba(15, 23, 42, 0.12) !important;
      z-index: 25 !important;
    }}
    .wf-node.is-linked {{
      border-color: #8b5cf6 !important;
      box-shadow: 0 0 0 2.5px rgba(139, 92, 246, 0.16);
    }}
    .wf-node.is-next-todo {{
      border-color: #2563eb;
      box-shadow: 0 0 0 2px rgba(37, 99, 235, 0.14);
    }}
    /* 已完成卡片：保持纯白高级纸感，仅以细腻翡翠描边区分，不整卡变绿 */
    .wf-node.is-node-done {{
      background: #ffffff;
      border-color: #6ee7b7;
      box-shadow: 0 4px 18px rgba(16, 185, 129, 0.08);
    }}

    /* 左右连接圆点端口 */
    .port {{
      position: absolute; top: 24px; width: 12px; height: 12px; border-radius: 50%;
      background: #ffffff; border: 2px solid #a1a1aa; z-index: 12;
    }}
    .port-l {{ left: -6px; }}
    .port-r {{ right: -6px; }}
    .wf-node.is-node-done .port-r {{ background: #10b981; border-color: #10b981; }}

    /* 卡片头部 */
    .nh {{
      padding: 12px 15px; border-bottom: 1px solid #efefe9;
      display: flex; justify-content: space-between; align-items: flex-start; gap: 10px;
      cursor: move; user-select: none;
    }}
    .nh-l {{ display: flex; align-items: flex-start; gap: 8px; flex: 1; min-width: 0; }}
    .nh-r {{ display: flex; align-items: center; gap: 6px; flex-shrink: 0; }}
    .n-badge {{
      font-size: 12px; font-weight: 700; padding: 3px 8px; border-radius: 6px;
      white-space: nowrap; background: #f4f4f5; color: #3f3f46; border: 1px solid #e4e4e7;
    }}
    .wf-node.type-asset .n-badge {{ background: #f5f3ff; color: #5b21b6; border-color: #ddd6fe; }}
    .wf-node.type-source .n-badge {{ background: #eff6ff; color: #1d4ed8; border-color: #bfdbfe; }}
    .wf-node.type-concat .n-badge {{ background: #fffbeb; color: #92400e; border-color: #fde68a; }}
    .wf-node.type-output .n-badge {{ background: #ecfdf5; color: #047857; border-color: #a7f3d0; }}
    .wf-node.is-node-done .n-badge {{ background: #ecfdf5; color: #047857; border-color: #a7f3d0; }}

    .n-title {{
      font-size: 15px; font-weight: 700; color: var(--text); line-height: 1.4;
    }}

    .btn-done-toggle {{
      background: #ffffff; border: 1px solid var(--border-strong); color: var(--sub);
      padding: 4px 10px; border-radius: 999px; font-size: 12px; font-weight: 600;
      cursor: pointer; white-space: nowrap; transition: all .15s;
    }}
    .btn-done-toggle:hover {{ border-color: var(--ok); color: var(--ok); }}
    .wf-node.is-node-done .btn-done-toggle {{
      background: #ecfdf5; border-color: #6ee7b7; color: #047857;
    }}

    .nb {{ padding: 13px 15px 15px; }}
    .n-tags {{ display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 9px; }}
    .n-desc {{
      font-size: 13.5px; color: var(--sub); line-height: 1.55; margin-bottom: 12px;
      background: var(--surface); padding: 9px 11px; border-radius: 8px;
      border: 1px solid #ecece7;
    }}

    /* 完整无裁切的影棚相框缩略图（9:16 竖图完整展示头脚！） */
    .asset-preview-bar {{
      display: flex; gap: 10px; align-items: stretch; margin-bottom: 12px; flex-wrap: wrap;
    }}
    .asset-thumb-card {{
      flex: 1; min-width: 150px; background: var(--surface); border: 1px solid var(--border);
      border-radius: 10px; padding: 8px; display: flex; flex-direction: column; gap: 7px;
    }}
    .asset-thumb-head {{
      display: flex; justify-content: space-between; align-items: center; gap: 6px;
      font-size: 12px; color: var(--sub); font-weight: 600;
    }}
    .asset-thumb-img {{
      width: 100%; height: auto; max-height: 280px; object-fit: contain;
      background: #eaeae6; border-radius: 7px; cursor: zoom-in; display: block;
      border: 1px solid var(--border); transition: transform .15s, border-color .15s;
    }}
    .asset-thumb-img:hover {{ transform: scale(1.01); border-color: var(--accent-blue); }}
    .btn-open-subdir {{
      background: #ffffff; color: var(--sub); border: 1px solid var(--border-strong);
      border-radius: 6px; padding: 2px 7px; font-size: 11.5px; cursor: pointer; font-weight: 600;
      white-space: nowrap; flex-shrink: 0;
    }}
    .btn-open-subdir:hover {{ background: #18181b; color: #ffffff; border-color: #18181b; }}
    .img-lightbox {{
      position: fixed; inset: 0; background: rgba(24, 24, 27, 0.88); backdrop-filter: blur(8px); z-index: 9999;
      display: none; align-items: center; justify-content: center; flex-direction: column; gap: 12px; padding: 24px;
    }}
    .img-lightbox.open {{ display: flex; }}
    .img-lightbox-close {{
      position: fixed; top: 20px; right: 24px; z-index: 10000;
      background: rgba(255,255,255,0.95); color: #18181b; border: 1px solid #d4d4d8;
      border-radius: 9px; padding: 8px 16px; font-size: 13.5px; font-weight: 700; cursor: pointer;
      box-shadow: 0 6px 20px rgba(0,0,0,0.25);
    }}
    .img-lightbox-close:hover {{ background: #ef4444; color: #ffffff; border-color: #ef4444; }}
    .img-lightbox img {{
      max-width: 92vw; max-height: 82vh; border-radius: 10px; box-shadow: 0 20px 60px rgba(0,0,0,0.5);
      border: 1px solid rgba(255,255,255,0.2);
    }}
    .img-lightbox-cap {{ color: #f4f4f5; font-size: 14px; font-weight: 700; }}
    .img-lightbox-hint {{ color: #a1a1aa; font-size: 12.5px; }}

    /* 三行提示词操作条 */
    .step-rows {{ display: flex; flex-direction: column; gap: 8px; }}
    .step-card {{
      background: var(--surface); border: 1px solid var(--border); border-radius: 10px; padding: 9px 11px;
      transition: border-color .15s, background .15s;
    }}
    .step-card.is-step-done {{
      border-color: #a7f3d0; background: #f6fdf9;
    }}
    .step-top {{
      display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap;
    }}
    .step-info {{ display: flex; flex-direction: column; gap: 2px; min-width: 0; flex: 1; }}
    .step-name {{ font-size: 13.5px; font-weight: 700; color: var(--text); }}
    .sn-1 {{ color: #4c1d95; }}
    .sn-2 {{ color: #92400e; }}
    .sn-3 {{ color: #1d4ed8; }}
    .step-sub {{ font-size: 12px; color: var(--muted); }}

    .step-btns {{ display: flex; align-items: center; gap: 6px; flex-shrink: 0; }}
    .btn-copy-en {{
      background: #18181b; color: #ffffff; border: 1px solid #18181b;
      padding: 5px 11px; border-radius: 7px; font-size: 12.5px; font-weight: 600;
      cursor: pointer; white-space: nowrap; transition: all .14s;
    }}
    .btn-copy-en:hover {{ background: #27272a; }}
    .btn-copy-en.copied {{ background: #059669 !important; border-color: #059669 !important; color: #ffffff !important; }}

    .btn-expand-words {{
      background: #ffffff; color: var(--sub); border: 1px solid var(--border-strong);
      padding: 5px 10px; border-radius: 7px; font-size: 12.5px; font-weight: 600;
      cursor: pointer; white-space: nowrap;
    }}
    .btn-expand-words:hover {{ color: var(--text); border-color: var(--text); }}
    .step-card.open .btn-expand-words {{
      background: #eff6ff; color: #1d4ed8; border-color: #93c5fd;
    }}

    /* 卡片内双语对照面板 */
    .bilingual-drawer {{
      display: none; margin-top: 10px; padding-top: 10px; border-top: 1px dashed var(--border-strong);
      flex-direction: column; gap: 8px;
    }}
    .step-card.open .bilingual-drawer {{ display: flex; }}
    .bi-label {{
      font-size: 12px; font-weight: 700; color: var(--sub); margin-bottom: 3px;
      display: flex; justify-content: space-between; align-items: center;
    }}
    .bi-en-ta {{
      width: 100%; min-height: 110px; background: #ffffff; color: var(--text);
      border: 1px solid var(--border-strong); border-radius: 8px; padding: 9px 11px;
      font-family: ui-monospace, Consolas, "Courier New", monospace;
      font-size: 13px; line-height: 1.6; resize: vertical;
    }}
    .bi-en-ta:focus {{ outline: none; border-color: var(--accent-blue); box-shadow: 0 0 0 2px rgba(37,99,235,0.12); }}
    .bi-cn-box {{
      background: #fffbeb; border: 1px solid #fde68a;
      border-radius: 8px; padding: 9px 11px; font-size: 13px; color: #451a03; line-height: 1.6;
    }}
    .bi-cn-tag {{ color: #b45309; font-weight: 700; margin-right: 4px; }}

    /* 卡片底部 */
    .n-foot {{
      margin-top: 11px; padding-top: 9px; border-top: 1px dashed var(--border);
      display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap;
      font-size: 12.5px;
    }}
    .seg-status {{ color: #047857; font-weight: 700; }}
    .seg-status.empty {{ color: var(--muted); font-weight: 500; }}
    .cut-inp {{
      width: 96px; background: #ffffff; color: var(--text); border: 1px solid var(--border-strong);
      border-radius: 6px; padding: 4px 7px; font-size: 12.5px; font-family: monospace; text-align: center;
    }}

    /* 原片、垫图、合片、成片节点尺寸（左侧第 1 列统一 400px 齐整叠放） */
    .wf-node.type-source {{ width: 400px; }}
    .wf-node.type-asset {{ width: 400px; }}
    .wf-node.type-concat {{ width: 400px; border-color: #fcd34d; }}
    .wf-node.type-output {{ width: 400px; border-color: #6ee7b7; }}
    .node-vid {{ width: 100%; max-height: 280px; background: #18181b; border-radius: 9px; object-fit: contain; }}

    .btn-concat-big {{
      width: 100%; margin-top: 10px; padding: 11px 14px; border-radius: 9px;
      background: #18181b; color: #ffffff;
      border: 1px solid #18181b; font-size: 14px; font-weight: 700; cursor: pointer;
      box-shadow: 0 3px 12px rgba(24, 24, 27, 0.14); transition: background .15s;
    }}
    .btn-concat-big:hover {{ background: #27272a; }}
    .btn-concat-big:disabled {{ opacity: 0.55; cursor: wait; }}

    /* 左下角常驻缩放与图例 */
    .bottom-legend-bar {{
      position: fixed; bottom: 16px; left: 264px; right: 16px; z-index: 40;
      display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap;
      pointer-events: none; transition: left .18s ease;
    }}
    .app-root.rail-collapsed .bottom-legend-bar {{ left: 16px; }}
    .hud-pill {{
      pointer-events: auto;
      display: inline-flex; align-items: center; gap: 8px; flex-wrap: wrap;
      background: rgba(255, 255, 255, 0.94); backdrop-filter: blur(10px);
      border: 1px solid var(--border-strong); padding: 6px 14px; border-radius: 999px;
      box-shadow: 0 6px 20px rgba(15, 23, 42, 0.08); font-size: 12.5px; color: var(--sub);
    }}
    .legend-line {{ display: inline-block; width: 22px; height: 3px; vertical-align: middle; margin-right: 5px; border-radius: 2px; }}
    .ll-seq {{ background: #94a3b8; }}
    .ll-done {{ background: #10b981; }}
    .ll-dep {{ border-top: 2.5px dashed #8b5cf6; height: 0; background: transparent; }}

    .tag {{ display: inline-block; font-size: 11.5px; font-weight: 600; padding: 2px 9px; border-radius: 999px; white-space: nowrap; }}
    .t-rose {{ background: #fff1f2; color: #be123c; border: 1px solid #fecdd3; }}
    .t-blue {{ background: #eff6ff; color: #1d4ed8; border: 1px solid #dbeafe; }}
    .t-purple {{ background: #f5f3ff; color: #6d28d9; border: 1px solid #ede9fe; }}
    .t-amber {{ background: #fffbeb; color: #b45309; border: 1px solid #fde68a; }}
    .t-green {{ background: #ecfdf5; color: #047857; border: 1px solid #a7f3d0; }}
    .t-muted {{ background: #f4f4f5; color: #52525b; border: 1px solid #e4e4e7; }}

    .studio-select {{
      background: #ffffff; color: var(--text); border: 1px solid var(--border-strong);
      border-radius: 7px; padding: 6px 10px; font-size: 13px;
    }}
    /* 极简数字牌模式选择器（01 / 02 / 03） */
    .st-step-hd {{
      font-size: 12.5px; font-weight: 800; color: var(--muted); letter-spacing: 0.4px;
      margin: 2px 0 8px; display: flex; align-items: center; gap: 6px;
    }}
    .mode-cards {{
      display: grid; grid-template-columns: repeat(3, 1fr); gap: 10px; margin-bottom: 14px;
    }}
    @media (max-width: 780px) {{ .mode-cards {{ grid-template-columns: 1fr; }} }}
    .mode-card {{
      text-align: left; background: #ffffff; border: 1.5px solid var(--border-strong);
      border-radius: 12px; padding: 12px 14px; cursor: pointer; transition: all .15s;
      display: flex; flex-direction: column; gap: 5px;
    }}
    .mode-card:hover {{ border-color: #71717a; background: var(--surface); }}
    .mode-card.active {{
      border-color: #18181b; background: #fafaf8;
      box-shadow: 0 0 0 2px rgba(24, 24, 27, 0.12);
    }}
    .mode-card-top {{
      display: flex; align-items: center; justify-content: space-between; gap: 8px;
    }}
    .mode-num {{
      font-family: ui-monospace, Consolas, monospace; font-size: 18px; font-weight: 900;
      color: #a1a1aa; line-height: 1;
    }}
    .mode-card.active .mode-num {{ color: #18181b; }}
    .mode-title {{ font-size: 14.5px; font-weight: 800; color: var(--text); }}
    .mode-note {{ font-size: 12.5px; color: var(--muted); line-height: 1.5; }}
    .lang-row {{
      display: flex; align-items: center; justify-content: space-between; gap: 10px;
      flex-wrap: wrap; background: var(--surface); border: 1px solid var(--border);
      border-radius: 11px; padding: 10px 12px; margin-bottom: 12px;
    }}
    .lang-pills {{ display: flex; gap: 6px; flex-wrap: wrap; }}
    .lang-pill {{
      background: #ffffff; color: var(--sub); border: 1px solid var(--border-strong);
      padding: 5px 11px; border-radius: 999px; font-size: 12.5px; font-weight: 600;
      cursor: pointer; transition: all .14s;
    }}
    .lang-pill:hover {{ border-color: #18181b; color: #18181b; }}
    .lang-pill.active {{ background: #18181b; color: #ffffff; border-color: #18181b; }}
  </style>
</head>
<body>
  <div class="app-root" id="app-root">
    <!-- 收起左边栏后的左上角悬浮展开按钮 -->
    <button type="button" class="rail-open-btn" id="rail-open-btn" title="展开左侧工具栏">☰ 展开工具栏</button>

    <!-- 左侧常驻竖排工具栏（所有操作一目了然，不再被顶栏截断） -->
    <aside class="left-rail" id="left-rail">
      <div class="rail-head">
        <span class="rail-brand">🎬 爆款复刻工作台</span>
        <button type="button" class="rail-collapse-btn" id="rail-collapse-btn" title="收起左边栏以获得更大画布视野">◀ 收起</button>
      </div>

      <div class="rail-sec">
        <div class="rail-lbl">当前项目与路线</div>
        <button type="button" class="project-btn" id="project-btn" title="点击切换要制作的视频项目">
          <span>📂</span>
          <span class="project-btn-txt" id="top-title">加载中...</span>
          <span>▾</span>
        </button>
        <div class="seg-box" id="route-box" title="切换二创改编方案"></div>
      </div>

      <div class="rail-sec">
        <div class="rail-lbl">制作进度</div>
        <div class="prog-box" title="已完成的分镜数量">
          <span class="prog-label" id="prog-label">进度 0/0</span>
          <div class="prog-track"><div class="prog-fill" id="prog-fill"></div></div>
        </div>
        <button type="button" class="btn-bar" id="btn-next" title="把画面移到下一个还没做的分镜卡片">🎯 跳到待做分镜</button>
      </div>

      <div class="rail-sec">
        <div class="rail-lbl">画布排版与词条</div>
        <div class="seg-box" title="选择分镜卡片在画布上的排列方式">
          <button type="button" class="seg-item active" id="lay-grid">每排 3 镜</button>
          <button type="button" class="seg-item" id="lay-row">单排横放</button>
        </div>
        <button type="button" class="btn-bar" id="btn-expand-all">📖 展开全部中英词</button>
        <button type="button" class="btn-bar" id="btn-align" title="如果手动拖乱了卡片，点此重新整齐排列">✨ 整理间距</button>
      </div>

      <div class="rail-sec">
        <div class="rail-lbl">对比与辅助</div>
        <button type="button" class="btn-bar active" id="btn-open-studio" title="零 API 沙盒一键演示、多 Agent 盲审流水线与东南亚故事字幕烧录">⚡ 东南亚字幕 &amp; 一键复刻</button>
        <button type="button" class="btn-bar btn-compare" id="btn-open-compare" title="把原片和最终成片左右紧贴同屏播放对比">⚖️ 原片 vs 成片对比</button>
        <button type="button" class="btn-bar btn-help" id="btn-help">❓ 界面与连线说明</button>
        <button type="button" class="btn-bar" id="btn-reset">🧹 清空勾选</button>
      </div>

      <div class="rail-sec">
        <a class="btn-flow-go" href="{FLOW_URL}" target="_blank" rel="noopener">🚀 打开 Google Flow ↗</a>
      </div>
    </aside>

    <!-- 「⚖️ 原片 vs 成片并排同步对比」弹窗 -->
    <div class="compare-modal" id="compare-modal">
      <div class="compare-card">
        <div class="compare-head">
          <h2 style="margin:0;font-size:17px;color:var(--text)">⚖️ 原片 vs 成片 同屏左右同步对比</h2>
          <button type="button" class="btn-bar" id="close-compare">关闭对比 ✕</button>
        </div>
        <div class="compare-ctrl">
          <button type="button" class="btn-bar active" id="cmp-play-both">⏯️ 同步播放 / 暂停</button>
          <button type="button" class="btn-bar" id="cmp-restart">🔄 同时从 0 秒重播</button>
          <select id="cmp-audio" class="studio-select">
            <option value="right">🔊 仅听成片声音（原片静音）</option>
            <option value="left">🔊 仅听原片声音（成片静音）</option>
            <option value="both">🔊 两边同时发声</option>
            <option value="mute">🔇 全部静音看画面</option>
          </select>
          <span style="margin-left:auto;font-size:12.5px;color:var(--muted)" id="cmp-status">拖动任意一边进度条或点上方按钮即可逐帧看区别</span>
        </div>
        <div class="compare-grid">
          <div class="compare-pane">
            <div class="compare-pane-hd">
              <span>🎞️ 原片参考（爆款原视频）</span>
              <span id="cmp-left-time" style="font-size:12px;color:var(--accent-blue);font-family:monospace">0.0s</span>
            </div>
            <video class="compare-vid" id="cmp-vid-src" controls preload="metadata"></video>
          </div>
          <div class="compare-pane">
            <div class="compare-pane-hd">
              <span>🏆 复刻成片</span>
              <select id="cmp-right-select" class="studio-select" style="padding:3px 8px;font-size:12px;max-width:260px"></select>
            </div>
            <video class="compare-vid" id="cmp-vid-out" controls preload="metadata"></video>
            <div id="cmp-empty-tip" style="display:none;padding:36px 14px;text-align:center;color:var(--muted);border:1px dashed var(--border-strong);border-radius:9px;font-size:13.5px">
              当前任务还没有合成成片，请先在画布右侧点击「⚡ 一键自动剪辑拼接成片」。
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- 「⚡ 东南亚故事字幕 & 一键复刻流水线」弹窗（极简 01/02/03 数字牌版） -->
    <div class="compare-modal" id="studio-modal">
      <div class="compare-card" style="max-width:1040px">
        <div class="compare-head">
          <h2 style="margin:0;font-size:17px;color:var(--text)">⚡ 一键复刻 &amp; 🌏 东南亚故事字幕</h2>
          <button type="button" class="btn-bar" id="close-studio">关闭 ✕</button>
        </div>

        <div class="st-step-hd">第一步 · 选择运行模式（点击数字牌切换）</div>
        <div class="mode-cards" id="st-mode-cards">
          <button type="button" class="mode-card active" data-mode="sandbox" data-target="demo">
            <div class="mode-card-top">
              <span class="mode-num">01</span>
              <span class="tag t-green">免费 · 零 API</span>
            </div>
            <div class="mode-title">沙盒体验模式</div>
            <div class="mode-note">用内置《陶风与海风》公开样例，一键演示「多 Agent 审片打回 → 自动合片 → 加故事字幕 → 6 帧质检」，适合 30 秒体验或给面试官展示。</div>
          </button>
          <button type="button" class="mode-card" data-mode="semi" data-target="current">
            <div class="mode-card-top">
              <span class="mode-num">02</span>
              <span class="tag t-blue">日常最常用</span>
            </div>
            <div class="mode-title">本地成片加工</div>
            <div class="mode-note">直接读取你当前画布任务的本地视频片段（04_videos），自动裁切合片并压上东南亚双语故事字幕，不花 API 钱。</div>
          </button>
          <button type="button" class="mode-card" data-mode="api" data-target="current">
            <div class="mode-card-top">
              <span class="mode-num">03</span>
              <span class="tag t-amber">需配 Gemini Key</span>
            </div>
            <div class="mode-title">全自动 API 模式</div>
            <div class="mode-note">接入 .env 里你自己的 Gemini / Veo 密钥自动生图、生视频并多 Agent 盲审重试（没填 Key 时会安全提示，不会扣费）。</div>
          </button>
        </div>

        <div class="st-step-hd">第二步 · 选择东南亚故事字幕语种</div>
        <div class="lang-row">
          <div class="lang-pills" id="st-lang-pills">
            <button type="button" class="lang-pill active" data-lang="th">🇹🇭 泰英双语</button>
            <button type="button" class="lang-pill" data-lang="vi">🇻🇳 越英双语</button>
            <button type="button" class="lang-pill" data-lang="id">🇮🇩 印尼英双语</button>
            <button type="button" class="lang-pill" data-lang="zh">🇨🇳 中英双语</button>
            <button type="button" class="lang-pill" data-lang="">🚫 不加字幕</button>
          </div>
          <label style="display:inline-flex;align-items:center;gap:6px;font-size:12.5px;color:var(--sub);cursor:pointer">
            <input type="checkbox" id="st-use-ds" style="width:15px;height:15px">
            <span>用 DeepSeek 按剧本自动写词（没填 Key 自动用离线模板）</span>
          </label>
        </div>
        <div id="st-sub-preview" style="background:#ffffff;border:1px solid var(--border);border-radius:10px;padding:10px 12px;margin-bottom:12px;font-size:12.5px;line-height:1.55;max-height:175px;overflow-y:auto">
          <div style="color:var(--muted)">正在加载当前语种的故事字幕预览...</div>
        </div>

        <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:10px">
          <button type="button" class="btn-bar active" id="btn-run-pipeline" style="padding:9px 18px;font-size:13.5px">⚡ 开始运行（模式 01）</button>
          <button type="button" class="btn-bar" id="btn-burn-sub-only" title="不重新合片，直接给当前任务最新成片压上所选语种故事字幕">🌏 只给当前成片加字幕</button>
          <span id="st-status" style="font-size:12.5px;color:var(--accent-blue);font-weight:600">就绪：已选「01 沙盒体验模式」+「泰英双语」，点「开始运行」即可零 API 跑通全链路。</span>
        </div>

        <div class="compare-grid" style="margin-top:6px;grid-template-columns:minmax(0, 0.9fr) minmax(0, 1.1fr)">
          <div class="compare-pane">
            <div class="compare-pane-hd"><span>🤖 运行日志与多 Agent 盲审记录</span><span id="st-badge" class="tag t-green">待运行</span></div>
            <div id="st-events" style="max-height:460px;overflow:auto;font-family:Consolas,monospace;font-size:12.5px;line-height:1.55;padding:10px;background:#ffffff;border:1px solid var(--border);border-radius:8px;color:var(--sub);white-space:pre-wrap;overflow-wrap:anywhere;word-break:break-word">点击上方「⚡ 开始运行」查看每一步实时日志...</div>
          </div>
          <div class="compare-pane">
            <div class="compare-pane-hd"><span>🏆 输出成片预览（含故事字幕）</span><span id="st-meta" style="font-size:12px;color:var(--muted)"></span></div>
            <video class="compare-vid" id="st-video" controls preload="metadata" style="display:none;width:100%;max-height:480px"></video>
            <img id="st-qc-img" alt="6 帧对比质检图" style="display:none;width:100%;margin-top:8px;border-radius:8px;border:1px solid var(--border)" />
            <div id="st-empty" style="padding:48px 14px;text-align:center;color:var(--muted);border:1px dashed var(--border-strong);border-radius:9px;font-size:13px">运行完成后将在此直接播放带字幕成片并展示 6 帧质检图</div>
          </div>
        </div>
      </div>
    </div>

    <!-- 左上角弹出式项目列表 -->
    <div class="project-drawer" id="project-drawer">
      <div class="pd-head">
        <span>📂 选择要制作的爆款视频（共 {len(tasks)} 条）</span>
        <button type="button" class="btn-bar" id="close-pd">关闭 ✕</button>
      </div>
      <div class="pd-filters">
        <button type="button" class="pd-fbtn active" data-f="all">全部项目</button>
        <button type="button" class="pd-fbtn" data-f="Google Flow">Google Flow</button>
        <button type="button" class="pd-fbtn" data-f="Muse">Muse</button>
      </div>
      <div class="pd-list" id="pd-list"></div>
    </div>

    <!-- 「❓ 界面与连线大白话说明书」弹窗 -->
    <div class="help-modal" id="help-modal">
      <div class="help-card">
        <h2>
          <span>💡 30 秒看懂工作台所有区域、标签与连线</span>
          <button type="button" class="btn-bar" id="close-help">我看懂了 ✕</button>
        </h2>
        <div class="help-grid">
          <div class="help-item">
            <b>1. 画布从左到右的 4 个区域是什么？</b>
            <p>按您做片子的先后顺序排列：<br/>① <b>原片参考</b>（看原视频）➔ ② <b>人物/道具垫图</b>（先去 Flow 免费生这几张基准图）➔ ③ <b>分镜卡片 #01~#15</b>（逐镜生首尾帧图和视频）➔ ④ <b>自动剪辑合成台 & 最终成片播放器</b>。</p>
          </div>
          <div class="help-item">
            <b>2. 画布上的「连线」分别代表什么？</b>
            <p>• <b>灰色/绿色实线箭头（──▶）</b>：代表<b>分镜播放先后顺序</b>（#01 接 #02 接 #03…，做完变绿线）。<br/>• <b>紫色虚线箭头（- - ▶）</b>：当您点击某张「垫图」或某个「分镜」时才会出现，告诉您<b>这个分镜需要上传哪几张垫图做参考</b>。不喜欢看线可在左下角一键关闭。</p>
          </div>
          <div class="help-item">
            <b>3. 怎么看中英文提示词？怎么复制？</b>
            <p>• 点每行右边的 <b>「展开看词 ▾」</b>：直接在卡片内展开<b>英文原词 + 中文翻译对照</b>（英文框还能直接打字微调）。<br/>• 点 <b>「📋 复制英文」</b>：<b>默认只复制纯英文提示词</b>（不会把中文混进去），直接去 Flow 粘贴即可！</p>
          </div>
          <div class="help-item">
            <b>4. 「每排 3 镜」和「单排横放」是什么意思？</b>
            <p>只是卡片的摆放队形：<br/>• <b>每排 3 镜</b>：像看连环画一样每 3 个镜头换一行，不用一直往右拖很远。<br/>• <b>单排横放</b>：15 个镜头像火车车厢一样从左往右排成一整条直线。</p>
          </div>
          <div class="help-item">
            <b>5. 「🔒必锁双帧」和「挂：垫图 1+2」是什么意思？</b>
            <p>• <b>🔒必锁双帧</b>：这镜有手部动作或镜头拉升，强烈建议先用免费图片生出「①首帧图」和「②尾帧图」，再把两张图一起拖进 Flow 视频「帧模式」首尾槽锁死。<br/>• <b>挂：垫图 1+2</b>：生这张图时，把主角垫图 1 和道具垫图 2 上传挂进参考框，保证人物和包包不变样。</p>
          </div>
          <div class="help-item">
            <b>6. 全部视频下载后怎么合成完整成片？</b>
            <p>在画布最右边的 <b>「✂️ 自动剪辑合成台」</b> 点「📂 打开视频存放目录」，把从 Flow 下载的各段 MP4 拖进去，再点绿色的 <b>「⚡ 一键自动剪辑拼接成片」</b>，几秒钟后合成好的完整大片就会在下方播放器自动播放！</p>
          </div>
        </div>
      </div>
    </div>

    <!-- 100% 全屏大字无限画布 -->
    <div class="canvas-viewport" id="viewport">
      <div class="canvas-stage" id="stage">
        <svg class="wires-svg" id="wires-svg"></svg>
        <div class="nodes-layer" id="nodes-layer"></div>
      </div>
    </div>

    <!-- 左下角缩放 + 右下角「连线颜色中文图例说明条」 -->
    <div class="bottom-legend-bar">
      <div class="hud-pill">
        <button type="button" class="btn-bar" id="z-out" style="padding:3px 10px">缩小 －</button>
        <span id="z-txt" style="font-weight:800;min-width:48px;text-align:center">100%</span>
        <button type="button" class="btn-bar" id="z-in" style="padding:3px 10px">放大 ＋</button>
        <button type="button" class="btn-bar" id="z-100" style="padding:3px 10px">100% 原大字</button>
        <button type="button" class="btn-bar" id="z-fit" style="padding:3px 10px">看全景</button>
        <span style="color:var(--muted);font-size:12.5px">（按住空白处拖动画面 ｜ 滚轮缩放）</span>
      </div>

      <div class="hud-pill">
        <span style="font-weight:700;color:var(--text)">📌 连线图例：</span>
        <span><i class="legend-line ll-seq"></i>镜头先后顺序</span>
        <span><i class="legend-line ll-done"></i>已完成镜头流</span>
        <span><i class="legend-line ll-dep"></i>点选卡片时显示「需挂哪张垫图」</span>
        <button type="button" class="btn-bar" id="btn-toggle-wires" style="padding:3px 10px">🔗 隐藏连线</button>
      </div>
    </div>
  </div>

  <script>
    const TASKS = {tasks_json};
    const API_BASE = (window.location.protocol === 'http:' || window.location.protocol === 'https:')
      ? window.location.origin
      : 'http://127.0.0.1:{DEFAULT_PORT}';

    const K_STEP = 'muse_wf_step_v4';
    const K_SHOT = 'muse_wf_shot_v4';
    const K_POS  = 'muse_wf_pos_v5';
    const K_EDIT = 'muse_wf_edit_v4';
    const K_CUT  = 'muse_wf_cut_v4';

    let filterModel = 'all';
    let curTask = TASKS.find(t => t.is_kf_track) || TASKS[0] || null;
    let curRouteCode = 'A';
    let layoutMode = 'matrix';
    let selectedNodeId = null;
    let showWires = true;
    let expandAllFlag = false;

    // 默认 100% 原始大字号（scale = 1.0），绝不再默认缩成小字！
    const view = {{ x: 40, y: 30, scale: 1.0, panning: false, sx: 0, sy: 0 }};

    function loadMap(k) {{
      try {{ return JSON.parse(localStorage.getItem(k) || '{{}}'); }}
      catch {{ return {{}}; }}
    }}
    function saveMap(k, v) {{ localStorage.setItem(k, JSON.stringify(v)); }}

    function esc(s) {{
      const d = document.createElement('div');
      d.textContent = s || '';
      return d.innerHTML;
    }}

    function mediaUrl(fileUri, httpPath) {{
      if (!fileUri && !httpPath) return '';
      if (window.location.protocol.startsWith('http') && httpPath) return API_BASE + httpPath;
      return fileUri;
    }}

    function getPrompt(stepKey, fallback) {{
      const m = loadMap(K_EDIT);
      return m[stepKey] !== undefined ? m[stepKey] : (fallback || '');
    }}
    function setPrompt(stepKey, val) {{
      const m = loadMap(K_EDIT);
      m[stepKey] = val;
      saveMap(K_EDIT, m);
    }}

    function getCut(tid, rCode, idx) {{
      return loadMap(K_CUT)[`${{tid}}::${{rCode}}::${{idx}}`] || '';
    }}
    function setCut(tid, rCode, idx, val) {{
      const m = loadMap(K_CUT);
      const k = `${{tid}}::${{rCode}}::${{idx}}`;
      if (val && val.trim()) m[k] = val.trim();
      else delete m[k];
      saveMap(K_CUT, m);
      const inp = document.getElementById('concat-cuts-inp');
      if (inp) inp.value = buildAllCuts();
    }}
    function buildAllCuts() {{
      const r = getRoute();
      if (!curTask || !r || !r.clips) return '';
      const m = loadMap(K_CUT);
      let any = false;
      const arr = r.clips.map(c => {{
        const v = m[`${{curTask.task_id}}::${{r.code}}::${{c.index}}`] || '';
        if (v) any = true;
        return v || '-';
      }});
      return any ? arr.join(',') : '';
    }}

    function getRoute() {{
      if (!curTask) return null;
      const rs = curTask.routes || [];
      return rs.find(x => x.code === curRouteCode) || rs[0] || null;
    }}

    function renderProjectDrawer() {{
      const list = document.getElementById('pd-list');
      const items = TASKS.filter(t => filterModel === 'all' || t.model === filterModel);
      list.innerHTML = items.map(t => {{
        const act = curTask && curTask.task_id === t.task_id ? ' active' : '';
        const unit = t.is_kf_track ? `${{t.clips.length}} 个分镜（双帧精品）` : `${{t.clips.length}} 段视频`;
        const mTag = t.model === 'Google Flow' ? 't-blue' : 't-purple';
        const doneMaster = (t.merged_files && t.merged_files.length) ? '<span class="tag t-green">🏆 已合成成片</span>' : '';
        const qi = t.qc_info || {{}};
        let qcTag = '';
        if (qi.score !== null && qi.score !== undefined) {{
          qcTag = qi.score >= 8.5
            ? `<span class="tag t-green">✅ ${{qi.score}}/10 已达标</span>`
            : `<span class="tag t-amber">🔧 ${{qi.score}}/10 待返工</span>`;
        }}
        return `
          <div class="pd-item${{act}}" data-tid="${{esc(t.task_id)}}">
            <div class="pd-item-title">${{esc(t.title)}}</div>
            <div class="pd-item-meta">
              <span class="tag ${{mTag}}">${{esc(t.model)}}</span>
              <span class="tag t-muted">${{unit}}</span>
              ${{doneMaster}}
              ${{qcTag}}
            </div>
          </div>
        `;
      }}).join('');

      list.querySelectorAll('.pd-item').forEach(el => {{
        el.addEventListener('click', () => {{
          const found = TASKS.find(x => x.task_id === el.dataset.tid);
          if (found) {{
            curTask = found;
            curRouteCode = 'A';
            selectedNodeId = null;
            document.getElementById('project-drawer').classList.remove('open');
            renderTopbar();
            renderProjectDrawer();
            view.x = 40; view.y = 30; view.scale = 1.0;
            renderCanvas();
          }}
        }});
      }});
    }}

    function renderTopbar() {{
      if (!curTask) return;
      document.getElementById('top-title').textContent = curTask.title;
      const rBox = document.getElementById('route-box');
      rBox.innerHTML = (curTask.routes || []).map(r => {{
        const act = r.code === curRouteCode ? ' active' : '';
        return `<button type="button" class="seg-item${{act}}" data-rc="${{esc(r.code)}}">改编方案 ${{esc(r.code)}}</button>`;
      }}).join('');
      rBox.querySelectorAll('.seg-item').forEach(b => {{
        b.addEventListener('click', () => {{
          curRouteCode = b.dataset.rc;
          selectedNodeId = null;
          renderTopbar();
          renderCanvas();
        }});
      }});
    }}

    function renderBilingualStepRow(opts) {{
      const openCls = expandAllFlag ? ' open' : '';
      const doneCls = opts.done ? ' is-step-done' : '';
      const btnText = expandAllFlag ? '收起词 ▴' : '展开看词 ▾';
      return `
        <div class="step-card${{doneCls}}${{openCls}}" data-step-card="${{esc(opts.stepKey)}}">
          <div class="step-top">
            <div class="step-info">
              <span class="step-name ${{opts.nameCls}}">${{opts.done ? '✓ ' : ''}}${{esc(opts.title)}}</span>
              <span class="step-sub">${{esc(opts.subtitle)}}</span>
            </div>
            <div class="step-btns">
              <button type="button" class="btn-copy-en" data-copy-key="${{esc(opts.stepKey)}}" data-parent-shot="${{esc(opts.shotKey || '')}}" title="只复制纯英文提示词到剪贴板">
                📋 复制英文
              </button>
              <button type="button" class="btn-expand-words" title="在卡片内展开查看英文原词与中文翻译">
                ${{btnText}}
              </button>
            </div>
          </div>
          <div class="bilingual-drawer">
            <div>
              <div class="bi-label">
                <span>🇬🇧 英文生成提示词（可直接修改，点上方「复制英文」只会复制这里的内容）：</span>
              </div>
              <textarea class="bi-en-ta" data-en-ta="${{esc(opts.stepKey)}}">${{esc(opts.enText)}}</textarea>
            </div>
            <div class="bi-cn-box">
              <span class="bi-cn-tag">🇨🇳 中文意思对照：</span>${{esc(opts.cnText || '暂无中文对照')}}
            </div>
          </div>
        </div>
      `;
    }}

    function renderCanvas() {{
      const layer = document.getElementById('nodes-layer');
      const svg = document.getElementById('wires-svg');
      if (!curTask) return;
      const tid = curTask.task_id;
      const route = getRoute();
      if (!route) return;

      if (!route.expanded) {{
        const cmd = `请按 prompts/reverse-video.md 最新规范，将任务 ${{tid}} 的「${{route.name}}」完整展开并写入 data/${{tid}}/analysis.md 第 6 节（### 方案 ${{route.code}}），完成后刷新工作台。`;
        layer.innerHTML = `
          <div class="wf-node" style="left:80px;top:80px;width:580px">
            <div class="nh"><div class="nh-l"><span class="n-badge">备选改编方案</span><span class="n-title">${{esc(route.name)}}</span></div></div>
            <div class="nb">
              <div class="n-desc">${{esc(route.summary)}}</div>
              <textarea class="bi-en-ta" readonly style="margin-bottom:10px">${{esc(cmd)}}</textarea>
              <button type="button" class="btn-concat-big" id="exp-copy-btn">📋 复制展开指令发给 AI</button>
            </div>
          </div>
        `;
        svg.innerHTML = '';
        document.getElementById('exp-copy-btn')?.addEventListener('click', e => copyPureText(cmd, e.currentTarget));
        return;
      }}

      const stepDone = loadMap(K_STEP);
      const shotDone = loadMap(K_SHOT);
      const segVids = curTask.segment_videos || [];
      const genVids = curTask.generated_videos || [];
      const isKf = curTask.is_kf_track;

      const htmlParts = [];

      // 顶部四大清晰中文区域路牌
      htmlParts.push(`<div class="zone-banner" id="zb-1" style="left:50px;top:18px">① 原片参考 · 最终复刻成片 · 剪辑合片台 &amp; 垫图</div>`);
      htmlParts.push(`<div class="zone-banner" id="zb-2" style="left:960px;top:18px">② 逐镜制作卡片（点「展开看词」看中英对照，点「复制英文」去生成）</div>`);

      // 1. 原片参考视频卡片
      const srcUrl = mediaUrl(curTask.source_video_uri, curTask.source_video_http);
      htmlParts.push(`
        <div class="wf-node type-source" id="node-source" data-nid="node-source" data-ntype="source">
          <div class="port port-r" title="向右连接：提取人物与道具特征"></div>
          <div class="nh">
            <div class="nh-l"><span class="n-badge">🎞️ 原片参考</span><span class="n-title">原视频对照播放</span></div>
          </div>
          <div class="nb">
            ${{srcUrl
              ? `<video class="node-vid" id="vid-source" controls preload="metadata" src="${{esc(srcUrl)}}"></video>`
              : `<div style="padding:26px;text-align:center;color:var(--muted);border:1px dashed var(--border);border-radius:9px">本地未检测到原片视频</div>`
            }}
            <div style="margin-top:9px;font-size:13px;color:var(--muted);display:flex;justify-content:space-between;flex-wrap:wrap;gap:4px">
              <span>规格：${{esc(curTask.spec || '未知')}}</span>
              <span style="color:var(--accent-blue);font-weight:700">推荐平台：${{esc(curTask.model)}}</span>
            </div>
          </div>
        </div>
      `);

      // 2. 第 1 步：人物/道具基准垫图卡片
      const refImgs = curTask.ref_images || {{}};
      const shotImgs = curTask.shot_images || {{}};
      (route.refs || []).forEach(ref => {{
        const nid = `node-ref-${{ref.index}}`;
        const sKey = `${{tid}}::${{route.code}}::ref_${{ref.index}}`;
        const done = Boolean(stepDone[sKey]);
        const enTxt = getPrompt(sKey, ref.prompt);
        const rImg = refImgs[String(ref.index)] || null;
        const rImgUrl = rImg ? mediaUrl(rImg.uri, rImg.http_url) : '';
        const refPreviewHtml = rImgUrl ? `
          <div class="asset-preview-bar">
            <div class="asset-thumb-card">
              <div class="asset-thumb-head">
                <span>✅ 本地垫图：${{esc(rImg.name)}}</span>
                <button type="button" class="btn-open-subdir" data-subdir="refs">📂 打开目录</button>
              </div>
              <img class="asset-thumb-img" src="${{esc(rImgUrl)}}" data-cap="垫图 #${{ref.index}} · ${{esc(rImg.name)}}" alt="ref">
            </div>
          </div>
        ` : '';
        const rowHtml = renderBilingualStepRow({{
          stepKey: sKey,
          shotKey: '',
          done: done,
          nameCls: 'sn-1',
          title: '基准垫图提示词',
          subtitle: rImgUrl ? '✅ 已由 Antigravity 生成落盘，可直接打开目录拖进 Flow' : '去 Google Flow 选「图片（Nano Banana 2 免费）」生成保存',
          enText: enTxt,
          cnText: ref.cn || '角色/道具独立单品定妆照',
        }});

        htmlParts.push(`
          <div class="wf-node type-asset ${{done ? 'is-node-done' : ''}}" id="${{nid}}"
               data-nid="${{nid}}" data-ntype="asset" data-ridx="${{ref.index}}">
            <div class="port port-l"></div>
            <div class="port port-r" title="向右提供给需要这张垫图的分镜"></div>
            <div class="nh">
              <div class="nh-l">
                <span class="n-badge">🖼️ 垫图 #${{ref.index}}</span>
                <span class="n-title">${{esc(ref.title)}}</span>
              </div>
            </div>
            <div class="nb">
              ${{refPreviewHtml}}
              ${{rowHtml}}
            </div>
          </div>
        `);
      }});

      // 3. 第 2 步：分镜卡片 #01 .. #15
      (route.clips || []).forEach((clip, i) => {{
        const idx = clip.index;
        const nid = `node-shot-${{idx}}`;
        const shotKey = `${{tid}}::${{route.code}}::shot_${{idx}}`;
        const refsStr = (clip.ref_indices || []).join(',');
        const seg = segVids[i] || null;
        const cutVal = getCut(tid, route.code, idx);

        if (clip.kind === 'keyframe_shot') {{
          const kfK = `${{tid}}::${{route.code}}::shot_${{idx}}_kf`;
          const efK = `${{tid}}::${{route.code}}::shot_${{idx}}_ef`;
          const mvK = `${{tid}}::${{route.code}}::shot_${{idx}}_mv`;
          const hasEf = Boolean(clip.endframe_prompt);

          const kfOk = Boolean(stepDone[kfK]);
          const efOk = hasEf ? Boolean(stepDone[efK]) : true;
          const mvOk = Boolean(stepDone[mvK]);
          const allOk = Boolean(shotDone[shotKey]) || (kfOk && efOk && mvOk);

          const kfAtt = (clip.attach || '').replace(/^(?:首帧挂|附)[：:]\\s*/, '') || '免垫图';
          const efAtt = clip.endframe_attach || '①首帧图';
          let flowSec = 3;
          if (clip.duration) {{
            const m = clip.duration.match(/([0-9]+(?:\\.[0-9]+)?)/);
            if (m) flowSec = Math.max(3, Math.ceil(parseFloat(m[1]) - 1e-6));
          }}

          const lockTag = clip.lock_level === 'required'
            ? '<span class="tag t-rose" title="这镜动作幅度大，建议把首帧图和尾帧图都生出来锁死首尾">🔒 必锁首尾双帧</span>'
            : '<span class="tag t-blue" title="这镜只是微风轻吹，单用首帧图即可；若画面飘了再用尾帧图锁死">🔓 可选双帧</span>';
          const faceTag = clip.is_faceless ? '<span class="tag t-green">🌿 不露脸局部特写</span>' : '';

          const r1 = renderBilingualStepRow({{
            stepKey: kfK,
            shotKey: shotKey,
            done: kfOk,
            nameCls: 'sn-1',
            title: '① 首帧画面图词（免费生图）',
            subtitle: `上传参考图：${{kfAtt}}`,
            enText: getPrompt(kfK, clip.keyframe_prompt),
            cnText: clip.keyframe_cn || clip.cn,
          }});
          const r2 = hasEf ? renderBilingualStepRow({{
            stepKey: efK,
            shotKey: shotKey,
            done: efOk,
            nameCls: 'sn-2',
            title: `② 尾帧画面图词（${{clip.lock_level === 'required' ? '必生' : '备选'}} · 免费生图）`,
            subtitle: `上传参考图：${{efAtt}}（保证背景不跳戏）`,
            enText: getPrompt(efK, clip.endframe_prompt),
            cnText: clip.endframe_cn || clip.cn,
          }}) : '';
          const r3 = renderBilingualStepRow({{
            stepKey: mvK,
            shotKey: shotKey,
            done: mvOk,
            nameCls: 'sn-3',
            title: `③ 视频微动作词（选「视频 + 帧」跑 ${{flowSec}} 秒）`,
            subtitle: `拖入刚生的首帧${{hasEf ? '+尾帧' : ''}} ｜ 合成时自动留 ${{clip.duration}}`,
            enText: getPrompt(mvK, clip.prompt),
            cnText: clip.motion_cn || clip.cn,
          }});

          const sImgPair = shotImgs[String(idx)] || {{}};
          const sfUrl = sImgPair.sf ? mediaUrl(sImgPair.sf.uri, sImgPair.sf.http_url) : '';
          const efUrl = sImgPair.ef ? mediaUrl(sImgPair.ef.uri, sImgPair.ef.http_url) : '';
          const kfPreviewHtml = (sfUrl || efUrl) ? `
            <div class="asset-preview-bar">
              ${{sfUrl ? `
                <div class="asset-thumb-card">
                  <div class="asset-thumb-head">
                    <span>🖼️ 首帧：${{esc(sImgPair.sf.name)}}</span>
                    <button type="button" class="btn-open-subdir" data-subdir="keyframes">📂 打开目录</button>
                  </div>
                  <img class="asset-thumb-img" src="${{esc(sfUrl)}}" data-cap="Shot #${{idx}} 首帧 · ${{esc(sImgPair.sf.name)}}" alt="sf">
                </div>
              ` : ''}}
              ${{efUrl ? `
                <div class="asset-thumb-card">
                  <div class="asset-thumb-head">
                    <span>🖼️ 尾帧：${{esc(sImgPair.ef.name)}}</span>
                    <button type="button" class="btn-open-subdir" data-subdir="keyframes">📂 打开目录</button>
                  </div>
                  <img class="asset-thumb-img" src="${{esc(efUrl)}}" data-cap="Shot #${{idx}} 尾帧 · ${{esc(sImgPair.ef.name)}}" alt="ef">
                </div>
              ` : ''}}
            </div>
          ` : '';

          htmlParts.push(`
            <div class="wf-node type-shot ${{allOk ? 'is-node-done' : ''}}" id="${{nid}}"
                 data-nid="${{nid}}" data-ntype="shot" data-sidx="${{idx}}" data-skey="${{esc(shotKey)}}" data-refs="${{esc(refsStr)}}">
              <div class="port port-l"></div>
              <div class="port port-r"></div>
              <div class="nh">
                <div class="nh-l">
                  <span class="n-badge">分镜 #${{String(idx).padStart(2, '0')}}</span>
                  <span class="n-title">${{esc(clip.short_summary)}}</span>
                </div>
                <div class="nh-r">
                  <button type="button" class="btn-done-toggle" data-skey="${{esc(shotKey)}}">
                    ${{allOk ? '✓ 本镜已完成' : '○ 标记完成'}}
                  </button>
                </div>
              </div>
              <div class="nb">
                <div class="n-tags">
                  <span class="tag t-green">成片时长 ${{esc(clip.duration || '3s')}}</span>
                  ${{lockTag}}
                  ${{faceTag}}
                </div>
                <div class="n-desc">${{esc(clip.cn || clip.short_summary)}}</div>
                ${{kfPreviewHtml}}

                <div class="step-rows">
                  ${{r1}}
                  ${{r2}}
                  ${{r3}}
                </div>

                <div class="n-foot">
                  ${{seg
                    ? `<span class="seg-status">🎬 已检测到本地视频：${{esc(seg.name)}}</span>`
                    : `<span class="seg-status empty">⏳ 待将生成的第 ${{idx}} 段视频放入目录</span>`
                  }}
                  <label style="display:inline-flex;align-items:center;gap:5px;color:var(--sub)">
                    <span>保留秒数(选填)：</span>
                    <input type="text" class="cut-inp" data-cut-idx="${{idx}}" value="${{esc(cutVal)}}" placeholder="如 0.3-2.1">
                  </label>
                </div>
              </div>
            </div>
          `);
        }} else {{
          const cK = `${{tid}}::${{route.code}}::clip_${{idx}}`;
          const ok = Boolean(stepDone[cK]) || Boolean(shotDone[shotKey]);
          const rowClip = renderBilingualStepRow({{
            stepKey: cK,
            shotKey: shotKey,
            done: ok,
            nameCls: 'sn-3',
            title: `第 ${{idx}} 段视频生成提示词`,
            subtitle: `${{clip.attach || '免垫图'}} ｜ 建议时长 ${{clip.duration || ''}}`,
            enText: getPrompt(cK, clip.prompt),
            cnText: clip.cn || clip.short_summary,
          }});
          htmlParts.push(`
            <div class="wf-node type-shot ${{ok ? 'is-node-done' : ''}}" id="${{nid}}"
                 data-nid="${{nid}}" data-ntype="shot" data-sidx="${{idx}}" data-skey="${{esc(shotKey)}}" data-refs="${{esc(refsStr)}}">
              <div class="port port-l"></div>
              <div class="port port-r"></div>
              <div class="nh">
                <div class="nh-l">
                  <span class="n-badge">片段 #${{String(idx).padStart(2, '0')}}</span>
                  <span class="n-title">${{esc(clip.short_summary)}}</span>
                </div>
                <div class="nh-r">
                  <button type="button" class="btn-done-toggle" data-skey="${{esc(shotKey)}}">${{ok ? '✓ 已完成' : '○ 标记完成'}}</button>
                </div>
              </div>
              <div class="nb">
                <div class="n-desc">${{esc(clip.cn || clip.short_summary)}}</div>
                <div class="step-rows">${{rowClip}}</div>
              </div>
            </div>
          `);
        }}
      }});

      // 4. 第 3 步：自动剪辑合成台
      htmlParts.push(`
        <div class="wf-node type-concat" id="node-concat" data-nid="node-concat" data-ntype="concat">
          <div class="port port-l"></div>
          <div class="port port-r"></div>
          <div class="nh">
            <div class="nh-l"><span class="n-badge">✂️ 第 3 步：合成台</span><span class="n-title">自动掐头去尾剪辑拼接</span></div>
          </div>
          <div class="nb">
            <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;font-size:13.5px">
              <span>目录内已有分段视频：<b style="color:var(--ok)">${{segVids.length}} / ${{route.clips.length}}</b> 个</span>
              <button type="button" class="btn-bar" id="btn-open-dir" style="padding:4px 10px">📂 打开视频存放目录</button>
            </div>
            <div style="display:flex;flex-direction:column;gap:8px;background:var(--surface);padding:11px;border-radius:10px;border:1px solid var(--border);font-size:13.5px">
              <label style="display:flex;justify-content:space-between;align-items:center">
                <span>拼接先后顺序：</span>
                <select id="c-sort" class="studio-select" style="padding:4px 8px">
                  <option value="mtime" selected>按下载时间先后（推荐）</option>
                  <option value="name">按文件名 01, 02 排序</option>
                </select>
              </label>
              <label style="display:flex;align-items:center;gap:8px;cursor:pointer">
                <input type="checkbox" id="c-autotrim" ${{isKf ? 'checked' : ''}} style="width:16px;height:16px">
                <span>自动按每镜建议时长裁掉多余尾巴</span>
              </label>
              <label style="display:flex;justify-content:space-between;align-items:center">
                <span>每镜开头裁掉静止帧（秒）：</span>
                <input type="number" id="c-trimstart" value="${{isKf ? '0.3' : '0.0'}}" step="0.1" min="0" max="4"
                       class="studio-select" style="width:72px;padding:4px 8px">
              </label>
              <label style="display:flex;align-items:center;gap:8px;cursor:pointer">
                <input type="checkbox" id="c-bgm" checked style="width:16px;height:16px">
                <span>自动提取原片背景音乐铺底</span>
              </label>
              <div>
                <div style="font-size:12.5px;color:var(--muted);margin-bottom:4px">各镜自定义保留秒数汇总（在左边分镜填了会自动同步过来）：</div>
                <input type="text" id="concat-cuts-inp" value="${{esc(buildAllCuts())}}" placeholder="留空即可，默认自动裁切"
                       class="studio-select" style="width:100%;padding:6px 8px;font-family:monospace">
              </div>
            </div>
            <button type="button" class="btn-concat-big" id="btn-run-concat">⚡ 一键自动剪辑拼接成片 & 生成 6 帧对比图</button>
            <div id="concat-toast" style="display:none;margin-top:9px;padding:9px 11px;border-radius:8px;font-size:13px"></div>
          </div>
        </div>
      `);

      // 5. 第 4 步：最终成片播放器
      const firstGen = genVids[0] || null;
      const firstGenUrl = firstGen ? mediaUrl(firstGen.uri, firstGen.http_url) : '';
      const firstQc = (curTask.qc_images || [])[0] || null;
      const firstQcUrl = firstQc ? mediaUrl(firstQc.uri, firstQc.http_url) : '';
      const qcInfo = curTask.qc_info || {{}};
      const qcScoreBadge = (qcInfo.score !== null && qcInfo.score !== undefined)
        ? (qcInfo.score >= 8.5
            ? `<span class="tag t-green">✅ ${{qcInfo.score}}/10 已达标</span>`
            : `<span class="tag t-amber">🔧 ${{qcInfo.score}}/10 待返工</span>`)
        : '';

      htmlParts.push(`
        <div class="wf-node type-output" id="node-output" data-nid="node-output" data-ntype="output">
          <div class="port port-l"></div>
          <div class="nh">
            <div class="nh-l"><span class="n-badge">🏆 第 4 步：最终成片</span><span class="n-title">合成大片预览与对比</span></div>
            <button type="button" class="btn-bar btn-compare" id="btn-sync-play" style="padding:4px 10px" title="弹出原片与成片并排同屏对比播放器">⚖️ 并排对比原片</button>
          </div>
          <div class="nb">
            ${{firstGenUrl ? `
              <div style="display:flex;flex-wrap:wrap;gap:6px;margin-bottom:8px" id="out-tabs">
                ${{genVids.map((gv, k) => `
                  <button type="button" class="btn-bar out-tab" style="padding:4px 9px;font-size:12px;${{k===0?'border-color:#059669;color:#047857;background:#ecfdf5':''}}"
                          data-u="${{esc(mediaUrl(gv.uri, gv.http_url))}}">
                    ${{gv.is_merged ? '🏆 完整成片' : '单镜片段'}} · ${{esc(gv.name.slice(0, 20))}}
                  </button>
                `).join('')}}
              </div>
              <video class="node-vid" id="vid-output" controls preload="metadata" src="${{esc(firstGenUrl)}}"></video>
            ` : `
              <div id="out-empty" style="padding:30px 14px;text-align:center;color:var(--muted);border:1px dashed var(--border-strong);border-radius:9px;font-size:13.5px">
                点上方「⚡ 一键自动剪辑拼接成片」后，合成好的最终成片会立即在这里播放展示！
              </div>
              <video class="node-vid" id="vid-output" controls preload="metadata" style="display:none"></video>
            `}}
            <div id="out-qc" style="margin-top:10px;${{firstQcUrl ? '' : 'display:none'}}">
              ${{firstQcUrl ? `
                <a href="${{esc(firstQcUrl)}}" target="_blank" style="color:var(--accent-blue);font-size:13px;text-decoration:none;font-weight:700;display:block;margin-bottom:6px">🔍 点击放大查看「原片 vs 成片」6 帧对比图 ↗</a>
                <img src="${{esc(firstQcUrl)}}" style="width:100%;max-height:180px;object-fit:contain;border-radius:8px;border:1px solid var(--border);background:#eaeae6" />
              ` : ''}}
            </div>
            ${{qcInfo.has_qc ? `
              <div id="out-qc-rev" style="margin-top:10px;padding:10px 12px;border-radius:9px;background:var(--surface);border:1px solid var(--border)">
                <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:6px">
                  <div style="display:flex;align-items:center;gap:6px">
                    <span style="font-size:13px;font-weight:700;color:var(--text)">🧪 自动质检结论</span>
                    ${{qcScoreBadge}}
                  </div>
                  ${{qcInfo.revision_prompt ? `<button type="button" class="btn-copy-en" id="btn-copy-qc-rev" title="一键复制英文返工指令，直接粘贴到 Muse 原对话框出 V2">📋 复制返工词</button>` : ''}}
                </div>
                ${{qcInfo.summary ? `<div style="font-size:12.5px;color:var(--sub);line-height:1.5;margin-bottom:${{qcInfo.revision_prompt ? '8px' : '0'}}">${{esc(qcInfo.summary)}}</div>` : ''}}
                ${{qcInfo.revision_prompt ? `
                  <textarea id="qc-rev-ta" class="bi-en-ta" style="min-height:68px;font-size:12.5px" title="可直接微调后点上方「复制返工词」粘贴到 Muse">${{esc(qcInfo.revision_prompt)}}</textarea>
                ` : ''}}
              </div>
            ` : ''}}
          </div>
        </div>
      `);

      layer.innerHTML = htmlParts.join('');
      relayoutAllNodes(route);
      bindNodeEvents(route);
      refreshDoneProgress();
      applyTransform();
    }}

    // 动态计算每张卡片的真实高度，展开提示词抽屉时自动把下方卡片往下顺延推开，100% 不重叠！
    function relayoutAllNodes(route, ignoreSaved = false) {{
      if (!curTask || !route || !route.expanded) return;
      const tid = curTask.task_id;
      const savedPos = ignoreSaved ? {{}} : loadMap(K_POS);
      const getSaved = nid => savedPos[`${{tid}}::${{route.code}}::${{layoutMode}}::${{nid}}`];

      const topY = 78;
      let col1Y = topY;
      const srcEl = document.getElementById('node-source');
      if (srcEl) {{
        const sp = getSaved('node-source') || {{ x: 50, y: col1Y }};
        srcEl.style.left = `${{sp.x}}px`;
        srcEl.style.top = `${{sp.y}}px`;
        col1Y = parseFloat(srcEl.style.top) + srcEl.offsetHeight + 36;
      }}
      // 最终复刻成片与自动剪辑合成台直接放在最左侧第 1 列（原片参考正下方），开屏即见无需右翻
      const outEl = document.getElementById('node-output');
      if (outEl) {{
        const sp = getSaved('node-output') || {{ x: 50, y: col1Y }};
        outEl.style.left = `${{sp.x}}px`;
        outEl.style.top = `${{sp.y}}px`;
        col1Y = parseFloat(outEl.style.top) + outEl.offsetHeight + 36;
      }}
      const concatEl = document.getElementById('node-concat');
      if (concatEl) {{
        const sp = getSaved('node-concat') || {{ x: 50, y: col1Y }};
        concatEl.style.left = `${{sp.x}}px`;
        concatEl.style.top = `${{sp.y}}px`;
      }}

      let assetY = topY;
      const refs = route.refs || [];
      refs.forEach(r => {{
        const nid = `node-ref-${{r.index}}`;
        const el = document.getElementById(nid);
        if (!el) return;
        const sp = getSaved(nid);
        el.style.left = `${{sp ? sp.x : 495}}px`;
        el.style.top = `${{sp ? sp.y : assetY}}px`;
        assetY = parseFloat(el.style.top) + el.offsetHeight + 40;
      }});

      const shotsStartX = refs.length > 0 ? 960 : 500;
      const zb2 = document.getElementById('zb-2');
      if (zb2) zb2.style.left = `${{shotsStartX}}px`;

      const clips = route.clips || [];

      if (layoutMode === 'pipeline') {{
        let curX = shotsStartX;
        clips.forEach(c => {{
          const nid = `node-shot-${{c.index}}`;
          const el = document.getElementById(nid);
          if (!el) return;
          const sp = getSaved(nid);
          el.style.left = `${{sp ? sp.x : curX}}px`;
          el.style.top = `${{sp ? sp.y : topY}}px`;
          curX = parseFloat(el.style.left) + el.offsetWidth + 95;
        }});
      }} else {{
        const cols = 3;
        const colStep = 445 + 105; // 445px 宽卡片 + 105px 宽敞列间距
        let rowY = topY;
        for (let r = 0; r < Math.ceil(clips.length / cols); r++) {{
          let maxH = 220;
          for (let c = 0; c < cols; c++) {{
            const idx = r * cols + c;
            if (idx >= clips.length) break;
            const clip = clips[idx];
            const nid = `node-shot-${{clip.index}}`;
            const el = document.getElementById(nid);
            if (!el) continue;
            const sp = getSaved(nid);
            el.style.left = `${{sp ? sp.x : (shotsStartX + c * colStep)}}px`;
            el.style.top = `${{sp ? sp.y : rowY}}px`;
            if (el.offsetHeight > maxH) maxH = el.offsetHeight;
          }}
          rowY += maxH + 84; // 84px 宽敞横向走廊
        }}
      }}

      requestAnimationFrame(drawWires);
    }}

    // 绘制带方向箭头与中文说明标签的连线
    function drawWires() {{
      const svg = document.getElementById('wires-svg');
      const route = getRoute();
      if (!svg || !curTask || !route || !route.expanded) return;
      if (!showWires) {{
        svg.innerHTML = '';
        return;
      }}

      const defs = `
        <defs>
          <marker id="arr-seq" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
            <path d="M 0 1 L 10 5 L 0 9 z" fill="#64748b" />
          </marker>
          <marker id="arr-done" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
            <path d="M 0 1 L 10 5 L 0 9 z" fill="#10b981" />
          </marker>
          <marker id="arr-dep" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
            <path d="M 0 1 L 10 5 L 0 9 z" fill="#c084fc" />
          </marker>
        </defs>
      `;

      const portPos = (el, rightSide) => ({{
        x: parseFloat(el.style.left || '0') + (rightSide ? el.offsetWidth : 0),
        y: parseFloat(el.style.top || '0') + 30,
        bottom: parseFloat(el.style.top || '0') + el.offsetHeight,
      }});

      const paths = [defs];
      const srcEl = document.getElementById('node-source');
      const concatEl = document.getElementById('node-concat');
      const outEl = document.getElementById('node-output');
      const refMap = new Map();
      (route.refs || []).forEach(r => {{
        const el = document.getElementById(`node-ref-${{r.index}}`);
        if (el) refMap.set(r.index, {{ id: `node-ref-${{r.index}}`, index: r.index, el }});
      }});
      const shotList = (route.clips || []).map(c => ({{
        index: c.index,
        id: `node-shot-${{c.index}}`,
        refs: c.ref_indices || [],
        el: document.getElementById(`node-shot-${{c.index}}`),
      }})).filter(x => x.el);

      const linkedSet = new Set();
      if (selectedNodeId) linkedSet.add(selectedNodeId);

      // 1. 原片 -> 垫图
      if (srcEl && refMap.size > 0) {{
        const p1 = portPos(srcEl, true);
        refMap.forEach(rObj => {{
          const p2 = portPos(rObj.el, false);
          const mx = (p1.x + p2.x) / 2;
          paths.push(`<path class="wf-wire" marker-end="url(#arr-seq)" d="M ${{p1.x}} ${{p1.y}} C ${{mx}} ${{p1.y}}, ${{mx}} ${{p2.y}}, ${{p2.x}} ${{p2.y}}" />`);
        }});
      }}

      // 2. 分镜先后顺序连线（#01 -> #02 -> ... -> #15，带方向箭头，换行走空白走廊）
      for (let i = 0; i < shotList.length - 1; i++) {{
        const a = shotList[i];
        const b = shotList[i + 1];
        const p1 = portPos(a.el, true);
        const p2 = portPos(b.el, false);
        const isDone = a.el.classList.contains('is-node-done');
        const mk = isDone ? 'url(#arr-done)' : 'url(#arr-seq)';

        let d = '';
        if (p2.x > p1.x + 15 && Math.abs(p2.y - p1.y) < 100) {{
          const mx = (p1.x + p2.x) / 2;
          d = `M ${{p1.x}} ${{p1.y}} C ${{mx}} ${{p1.y}}, ${{mx}} ${{p2.y}}, ${{p2.x}} ${{p2.y}}`;
        }} else {{
          const corridorY = p1.bottom + 42;
          const outX = p1.x + 32;
          const inX = p2.x - 34;
          const r = 14;
          d = [
            `M ${{p1.x}} ${{p1.y}}`,
            `L ${{outX - r}} ${{p1.y}}`,
            `Q ${{outX}} ${{p1.y}} ${{outX}} ${{p1.y + r}}`,
            `L ${{outX}} ${{corridorY - r}}`,
            `Q ${{outX}} ${{corridorY}} ${{outX - r}} ${{corridorY}}`,
            `L ${{inX + r}} ${{corridorY}}`,
            `Q ${{inX}} ${{corridorY}} ${{inX}} ${{corridorY + r}}`,
            `L ${{inX}} ${{p2.y - r}}`,
            `Q ${{inX}} ${{p2.y}} ${{inX + r}} ${{p2.y}}`,
            `L ${{p2.x}} ${{p2.y}}`
          ].join(' ');
        }}
        paths.push(`<path class="wf-wire ${{isDone ? 'wire-done' : ''}}" marker-end="${{mk}}" d="${{d}}" />`);
      }}

      // 3. 左侧第 1 列：合成台 -> 最终成片播放器（走左侧留白走廊，不横穿分镜区）
      if (concatEl && outEl) {{
        const p1 = portPos(concatEl, false);
        const p2 = portPos(outEl, false);
        const laneX = Math.min(p1.x, p2.x) - 24;
        paths.push(`<path class="wf-wire wire-done" marker-end="url(#arr-done)" d="M ${{p1.x}} ${{p1.y}} L ${{laneX}} ${{p1.y}} L ${{laneX}} ${{p2.y}} L ${{p2.x}} ${{p2.y}}" />`);
      }}

      // 4. 点选卡片时：显示带中文说明胶囊的「需挂哪张垫图」紫色虚线箭头
      if (selectedNodeId) {{
        shotList.forEach(s => {{
          s.refs.forEach(rIdx => {{
            const rObj = refMap.get(rIdx);
            if (!rObj) return;
            if (selectedNodeId === rObj.id || selectedNodeId === s.id) {{
              linkedSet.add(rObj.id);
              linkedSet.add(s.id);
              const p1 = portPos(rObj.el, true);
              const p2 = portPos(s.el, false);
              const dx = Math.max(70, (p2.x - p1.x) * 0.45);
              paths.push(`<path class="wf-wire wire-dep" marker-end="url(#arr-dep)" d="M ${{p1.x}} ${{p1.y}} C ${{p1.x + dx}} ${{p1.y}}, ${{p2.x - dx}} ${{p2.y}}, ${{p2.x}} ${{p2.y}}" />`);
              if (selectedNodeId === s.id) {{
                const lx = Math.round((p1.x + p2.x) / 2) - 46;
                const ly = Math.round((p1.y + p2.y) / 2) - 12;
                paths.push(`<rect class="wire-label-bg" x="${{lx}}" y="${{ly}}" width="92" height="22" />`);
                paths.push(`<text class="wire-label-txt" x="${{lx + 46}}" y="${{ly + 15}}" text-anchor="middle">需挂垫图 #${{rIdx}}</text>`);
              }}
            }}
          }});
        }});
      }}

      document.querySelectorAll('.wf-node').forEach(el => {{
        const nid = el.dataset.nid;
        el.classList.toggle('is-selected', nid === selectedNodeId);
        el.classList.toggle('is-linked', Boolean(selectedNodeId && nid !== selectedNodeId && linkedSet.has(nid)));
      }});

      svg.innerHTML = paths.join('');
    }}

    function refreshDoneProgress() {{
      const route = getRoute();
      if (!curTask || !route || !route.expanded) return;
      const stepDone = loadMap(K_STEP);
      const shotDone = loadMap(K_SHOT);
      const cards = Array.from(document.querySelectorAll('.wf-node.type-shot'));
      let doneCnt = 0;
      let nextMarked = false;

      cards.forEach(card => {{
        const skey = card.dataset.skey;
        const stepCards = Array.from(card.querySelectorAll('.step-card'));
        const allSteps = stepCards.length > 0 && stepCards.every(sc => Boolean(stepDone[sc.dataset.stepCard]));
        const isDone = Boolean(shotDone[skey]) || allSteps;

        card.classList.toggle('is-node-done', isDone);
        const btn = card.querySelector('.btn-done-toggle');
        if (btn) btn.textContent = isDone ? '✓ 本镜已完成' : '○ 标记完成';

        if (isDone) doneCnt++;
        if (!isDone && !nextMarked) {{
          card.classList.add('is-next-todo');
          nextMarked = true;
        }} else {{
          card.classList.remove('is-next-todo');
        }}
      }});

      const total = cards.length;
      const pct = total > 0 ? Math.round((doneCnt / total) * 100) : 0;
      document.getElementById('prog-label').textContent = `已完成 ${{doneCnt}} / ${{total}} 镜 (${{pct}}%)`;
      document.getElementById('prog-fill').style.width = `${{pct}}%`;
      requestAnimationFrame(drawWires);
    }}

    function bindNodeEvents(route) {{
      const layer = document.getElementById('nodes-layer');
      const tid = curTask.task_id;

      // 卡片点击选中 & 按住标题栏拖动
      layer.querySelectorAll('.wf-node').forEach(node => {{
        node.addEventListener('mousedown', () => {{
          selectedNodeId = node.dataset.nid;
          requestAnimationFrame(drawWires);
        }});

        const hdr = node.querySelector('.nh');
        if (hdr) {{
          hdr.addEventListener('mousedown', e => {{
            if (e.target.closest('button, input, select, textarea')) return;
            e.stopPropagation();
            selectedNodeId = node.dataset.nid;
            requestAnimationFrame(drawWires);

            const sx = e.clientX, sy = e.clientY;
            const ox = parseFloat(node.style.left || '0');
            const oy = parseFloat(node.style.top || '0');

            const onMove = mv => {{
              node.style.left = `${{Math.round(ox + (mv.clientX - sx) / view.scale)}}px`;
              node.style.top = `${{Math.round(oy + (mv.clientY - sy) / view.scale)}}px`;
              requestAnimationFrame(drawWires);
            }};
            const onUp = () => {{
              window.removeEventListener('mousemove', onMove);
              window.removeEventListener('mouseup', onUp);
              const posMap = loadMap(K_POS);
              posMap[`${{tid}}::${{route.code}}::${{layoutMode}}::${{node.dataset.nid}}`] = {{
                x: parseFloat(node.style.left),
                y: parseFloat(node.style.top),
              }};
              saveMap(K_POS, posMap);
            }};
            window.addEventListener('mousemove', onMove);
            window.addEventListener('mouseup', onUp);
          }});
        }}
      }});

      // 卡片内直接点击「展开看词 ▾」：滑开双语对照框，并自动把下方卡片往下推开绝不遮挡！
      layer.querySelectorAll('.btn-expand-words').forEach(btn => {{
        btn.addEventListener('click', e => {{
          e.stopPropagation();
          const sc = btn.closest('.step-card');
          const open = sc.classList.toggle('open');
          btn.textContent = open ? '收起词 ▴' : '展开看词 ▾';
          relayoutAllNodes(route);
        }});
      }});

      // 英文输入框在线修改自动保存
      layer.querySelectorAll('.bi-en-ta').forEach(ta => {{
        ta.addEventListener('input', () => {{
          setPrompt(ta.dataset.enTa, ta.value);
        }});
      }});

      // 「📋 复制返工词」按钮：直接复制纯英文定向返工指令到剪贴板
      const btnCopyRev = document.getElementById('btn-copy-qc-rev');
      if (btnCopyRev) {{
        btnCopyRev.addEventListener('click', async e => {{
          e.stopPropagation();
          const revTa = document.getElementById('qc-rev-ta');
          const revText = revTa ? revTa.value.trim() : '';
          await copyPureText(revText, btnCopyRev);
        }});
      }}

      // 「📋 复制英文」按钮：100% 严格只复制纯英文框内容！
      layer.querySelectorAll('.btn-copy-en').forEach(btn => {{
        btn.addEventListener('click', async e => {{
          e.stopPropagation();
          const stepKey = btn.dataset.copyKey;
          const sc = btn.closest('.step-card');
          const ta = sc ? sc.querySelector('.bi-en-ta') : null;
          const enText = ta ? ta.value.trim() : '';

          await copyPureText(enText, btn);

          const sMap = loadMap(K_STEP);
          sMap[stepKey] = true;
          saveMap(K_STEP, sMap);
          if (sc) {{
            sc.classList.add('is-step-done');
            const nm = sc.querySelector('.step-name');
            if (nm && !nm.textContent.trim().startsWith('✓')) {{
              nm.textContent = '✓ ' + nm.textContent.trim();
            }}
          }}
          refreshDoneProgress();
        }});
      }});

      // 整镜标记完成按钮
      layer.querySelectorAll('.btn-done-toggle').forEach(btn => {{
        btn.addEventListener('click', e => {{
          e.stopPropagation();
          const skey = btn.dataset.skey;
          const node = btn.closest('.wf-node');
          const shotMap = loadMap(K_SHOT);
          const stepMap = loadMap(K_STEP);
          const nowDone = !node.classList.contains('is-node-done');

          if (nowDone) {{
            shotMap[skey] = true;
            node.querySelectorAll('.step-card').forEach(sc => {{
              stepMap[sc.dataset.stepCard] = true;
              sc.classList.add('is-step-done');
            }});
          }} else {{
            delete shotMap[skey];
            node.querySelectorAll('.step-card').forEach(sc => {{
              delete stepMap[sc.dataset.stepCard];
              sc.classList.remove('is-step-done');
            }});
          }}
          saveMap(K_SHOT, shotMap);
          saveMap(K_STEP, stepMap);
          refreshDoneProgress();
        }});
      }});

      // 单镜保留秒数输入同步
      layer.querySelectorAll('.cut-inp').forEach(inp => {{
        inp.addEventListener('input', e => {{
          e.stopPropagation();
          setCut(tid, route.code, parseInt(inp.dataset.cutIdx, 10), inp.value);
        }});
      }});

      // 打开视频存放目录
      document.getElementById('btn-open-dir')?.addEventListener('click', async e => {{
        e.stopPropagation();
        try {{
          await fetch(API_BASE + '/api/open_dir', {{
            method: 'POST', headers: {{ 'Content-Type': 'application/json' }},
            body: JSON.stringify({{ task_id: tid, subdir: 'generated' }}),
          }});
        }} catch {{ alert('请双击桌面「爆款视频工作台」图标开启本地合片服务'); }}
      }});

      // 打开本地垫图/首尾帧目录
      layer.querySelectorAll('.btn-open-subdir').forEach(btn => {{
        btn.addEventListener('click', async e => {{
          e.stopPropagation();
          const subdir = btn.dataset.subdir || 'keyframes';
          try {{
            await fetch(API_BASE + '/api/open_dir', {{
              method: 'POST', headers: {{ 'Content-Type': 'application/json' }},
              body: JSON.stringify({{ task_id: tid, subdir }}),
            }});
          }} catch {{ alert('请双击桌面「爆款视频工作台」图标开启本地合片服务'); }}
        }});
      }});

      // 点击本地垫图/首尾帧缩略图弹出高清大图
      layer.querySelectorAll('.asset-thumb-img').forEach(img => {{
        img.addEventListener('click', e => {{
          e.stopPropagation();
          const lb = document.getElementById('img-lightbox');
          const lbImg = document.getElementById('img-lightbox-pic');
          const lbCap = document.getElementById('img-lightbox-cap');
          if (lb && lbImg) {{
            lbImg.src = img.src;
            if (lbCap) lbCap.textContent = img.dataset.cap || '';
            lb.classList.add('open');
          }}
        }});
      }});

      // 一键自动剪辑拼接成片
      const runBtn = document.getElementById('btn-run-concat');
      if (runBtn) {{
        runBtn.addEventListener('click', async e => {{
          e.stopPropagation();
          const toast = document.getElementById('concat-toast');
          const old = runBtn.textContent;
          runBtn.disabled = true;
          runBtn.textContent = '⏳ 正在自动剪辑拼接与生成对比图...';
          if (toast) {{
            toast.style.display = 'block';
            toast.style.background = '#eff6ff';
            toast.style.border = '1px solid #bfdbfe';
            toast.style.color = '#1d4ed8';
            toast.style.fontWeight = '600';
            toast.textContent = '正在调用 ffmpeg 掐头去尾合成完整成片，请稍候...';
          }}
          try {{
            const res = await fetch(API_BASE + '/api/concat', {{
              method: 'POST',
              headers: {{ 'Content-Type': 'application/json' }},
              body: JSON.stringify({{
                task_id: tid,
                sort: document.getElementById('c-sort').value,
                auto_trim: document.getElementById('c-autotrim').checked,
                trim_start: parseFloat(document.getElementById('c-trimstart').value || '0'),
                use_source_bgm: document.getElementById('c-bgm').checked,
                cuts: document.getElementById('concat-cuts-inp').value.trim(),
              }}),
            }});
            const data = await res.json();
            if (!res.ok || data.status !== 'ok') throw new Error(data.error || '合成失败');

            if (data.generated_videos) curTask.generated_videos = data.generated_videos;
            if (data.qc_images) curTask.qc_images = data.qc_images;

            const vOut = document.getElementById('vid-output');
            const empty = document.getElementById('out-empty');
            if (empty) empty.style.display = 'none';
            if (vOut && data.generated_videos && data.generated_videos.length > 0) {{
              vOut.style.display = 'block';
              vOut.src = mediaUrl(data.generated_videos[0].uri, data.generated_videos[0].http_url);
              vOut.load();
              vOut.play().catch(() => {{}});
            }}
            const qcBox = document.getElementById('out-qc');
            if (qcBox && data.qc_images && data.qc_images.length > 0) {{
              const q0 = data.qc_images[0];
              const qu = mediaUrl(q0.uri, q0.http_url);
              qcBox.style.display = 'block';
              qcBox.innerHTML = `<a href="${{esc(qu)}}" target="_blank" style="color:var(--accent-blue);font-size:13px;text-decoration:none;font-weight:700;display:block;margin-bottom:6px">🔍 点击放大查看「原片 vs 成片」6 帧对比图 ↗</a><img src="${{esc(qu)}}" style="width:100%;max-height:180px;object-fit:contain;border-radius:8px;border:1px solid var(--border);background:#eaeae6" />`;
            }}
            if (toast) {{
              toast.style.background = '#ecfdf5';
              toast.style.border = '1px solid #a7f3d0';
              toast.style.color = '#065f46';
              toast.style.fontWeight = '600';
              toast.textContent = '✅ 合成成功！已在上方「🏆 第 4 步：最终成片」播放器自动播放！';
            }}
            relayoutAllNodes(route);
          }} catch (err) {{
            if (toast) {{
              toast.style.background = '#fff1f2';
              toast.style.border = '1px solid #fecdd3';
              toast.style.color = '#9f1239';
              toast.style.fontWeight = '600';
              toast.textContent = '⚠️ ' + (err.message || String(err));
            }}
          }} finally {{
            runBtn.disabled = false;
            runBtn.textContent = old;
          }}
        }});
      }}

      layer.querySelectorAll('.out-tab').forEach(tb => {{
        tb.addEventListener('click', e => {{
          e.stopPropagation();
          layer.querySelectorAll('.out-tab').forEach(x => {{ x.style.borderColor = ''; x.style.color = ''; x.style.background = ''; }});
          tb.style.borderColor = '#059669'; tb.style.color = '#047857'; tb.style.background = '#ecfdf5';
          const v = document.getElementById('vid-output');
          if (v && tb.dataset.u) {{ v.src = tb.dataset.u; v.load(); }}
        }});
      }});
      document.getElementById('btn-sync-play')?.addEventListener('click', e => {{
        e.stopPropagation();
        openCompareModal();
      }});
    }}

    function applyCompareAudio() {{
      const mode = document.getElementById('cmp-audio')?.value || 'right';
      const vL = document.getElementById('cmp-vid-src');
      const vR = document.getElementById('cmp-vid-out');
      if (!vL || !vR) return;
      vL.muted = (mode === 'right' || mode === 'mute');
      vR.muted = (mode === 'left' || mode === 'mute');
    }}

    function openCompareModal() {{
      if (!curTask) return;
      const modal = document.getElementById('compare-modal');
      const vL = document.getElementById('cmp-vid-src');
      const vR = document.getElementById('cmp-vid-out');
      const sel = document.getElementById('cmp-right-select');
      const tip = document.getElementById('cmp-empty-tip');
      if (!modal || !vL || !vR || !sel) return;

      const srcUrl = mediaUrl(curTask.source_video_uri, curTask.source_video_http);
      if (srcUrl) {{ vL.src = srcUrl; vL.load(); }}

      const genVids = curTask.generated_videos || [];
      sel.innerHTML = '';
      if (genVids.length > 0) {{
        genVids.forEach((gv, idx) => {{
          const opt = document.createElement('option');
          opt.value = mediaUrl(gv.uri, gv.http_url);
          opt.textContent = (gv.is_merged ? '🏆 完整成片 · ' : '单镜 · ') + gv.name;
          if (idx === 0) opt.selected = true;
          sel.appendChild(opt);
        }});
        vR.style.display = 'block';
        if (tip) tip.style.display = 'none';
        vR.src = sel.value;
        vR.load();
      }} else {{
        vR.style.display = 'none';
        vR.removeAttribute('src');
        if (tip) tip.style.display = 'block';
      }}

      applyCompareAudio();
      modal.classList.add('open');
    }}

    function closeCompareModal() {{
      const modal = document.getElementById('compare-modal');
      const vL = document.getElementById('cmp-vid-src');
      const vR = document.getElementById('cmp-vid-out');
      if (vL) vL.pause();
      if (vR) vR.pause();
      if (modal) modal.classList.remove('open');
    }}

    async function copyPureText(text, btn) {{
      let ok = false;
      if (navigator.clipboard && window.isSecureContext) {{
        try {{ await navigator.clipboard.writeText(text); ok = true; }} catch {{}}
      }}
      if (!ok) {{
        const ta = document.createElement('textarea');
        ta.value = text; ta.style.position = 'fixed'; ta.style.left = '-9999px';
        document.body.appendChild(ta); ta.select();
        try {{ ok = document.execCommand('copy'); }} catch {{}}
        document.body.removeChild(ta);
      }}
      if (btn) {{
        const old = btn.textContent;
        btn.textContent = ok ? '✓ 已复制英文' : '复制失败';
        btn.classList.add('copied');
        setTimeout(() => {{ btn.textContent = old; btn.classList.remove('copied'); }}, 1300);
      }}
    }}

    // 画布拖动平移与滚轮缩放
    const vp = document.getElementById('viewport');
    const stg = document.getElementById('stage');

    function applyTransform() {{
      stg.style.transform = `translate(${{view.x}}px, ${{view.y}}px) scale(${{view.scale}})`;
      document.getElementById('z-txt').textContent = `${{Math.round(view.scale * 100)}}%`;
    }}

    vp.addEventListener('mousedown', e => {{
      if (e.target.closest('.wf-node')) return;
      selectedNodeId = null;
      document.getElementById('project-drawer').classList.remove('open');
      requestAnimationFrame(drawWires);

      view.panning = true;
      view.sx = e.clientX - view.x;
      view.sy = e.clientY - view.y;
      vp.classList.add('panning');
    }});
    window.addEventListener('mousemove', e => {{
      if (!view.panning) return;
      view.x = e.clientX - view.sx;
      view.y = e.clientY - view.sy;
      applyTransform();
    }});
    window.addEventListener('mouseup', () => {{
      view.panning = false;
      vp.classList.remove('panning');
    }});
    vp.addEventListener('wheel', e => {{
      if (e.target.closest('.bi-en-ta, .help-card, .pd-list')) return;
      e.preventDefault();
      const rect = vp.getBoundingClientRect();
      const mx = e.clientX - rect.left, my = e.clientY - rect.top;
      const oldS = view.scale;
      const newS = Math.min(1.6, Math.max(0.3, oldS * (e.deltaY < 0 ? 1.09 : 0.91)));
      view.x = mx - (mx - view.x) * (newS / oldS);
      view.y = my - (my - view.y) * (newS / oldS);
      view.scale = newS;
      applyTransform();
    }}, {{ passive: false }});

    // 工具栏按钮绑定
    document.getElementById('project-btn').addEventListener('click', e => {{
      e.stopPropagation();
      document.getElementById('project-drawer').classList.toggle('open');
    }});
    document.getElementById('close-pd').addEventListener('click', () => {{
      document.getElementById('project-drawer').classList.remove('open');
    }});

    document.getElementById('btn-open-compare').addEventListener('click', () => {{
      openCompareModal();
    }});
    const studioModal = document.getElementById('studio-modal');
    document.getElementById('btn-open-studio').addEventListener('click', () => {{
      if (studioModal) studioModal.classList.add('open');
      loadSubtitlePreview();
    }});
    document.getElementById('close-studio').addEventListener('click', () => {{
      if (studioModal) studioModal.classList.remove('open');
    }});
    if (studioModal) {{
      studioModal.addEventListener('click', e => {{
        if (e.target.id === 'studio-modal') studioModal.classList.remove('open');
      }});
    }}
    let stModeVal = 'sandbox';
    let stTargetVal = 'demo';
    let stLangVal = 'th';
    const stModeNumMap = {{ sandbox: '01', semi: '02', api: '03' }};
    const stModeNameMap = {{ sandbox: '01 沙盒体验模式', semi: '02 本地成片加工', api: '03 全自动 API 模式' }};
    async function loadSubtitlePreview() {{
      const box = document.getElementById('st-sub-preview');
      if (!box) return;
      if (!stLangVal) {{
        box.innerHTML = '<div style="color:var(--muted)">🚫 当前选择不烧录字幕（仅输出纯净视频画面）。</div>';
        return;
      }}
      const useDs = document.getElementById('st-use-ds')?.checked;
      const tid = stTargetVal === 'demo' ? 'demo' : (curTask ? curTask.task_id : 'demo');
      try {{
        const res = await fetch(`${{API_BASE}}/api/subtitle_preview?target=${{encodeURIComponent(tid)}}&lang=${{encodeURIComponent(stLangVal)}}`);
        const data = await res.json();
        if (!res.ok || data.status !== 'ok') {{
          box.innerHTML = `<div style="color:var(--rose)">无法读取字幕模板：${{esc(data.error || '未知错误')}}</div>`;
          return;
        }}
        const cues = data.cues || [];
        const dsNote = useDs ? '（已勾选 DeepSeek，运行时会按当前剧本现写，若无 Key 则自动用下方离线模板）' : '（当前将按下方离线杂志模板烧录）';
        const rows = cues.map((c, idx) => `
          <div style="display:flex;gap:10px;align-items:flex-start;padding:5px 0;${{idx > 0 ? 'border-top:1px dashed var(--border);' : ''}}">
            <span class="tag ${{c.kind === 'title' ? 't-amber' : 't-muted'}}" style="flex-shrink:0;font-family:monospace">${{c.start}}s-${{c.end}}s${{c.kind === 'title' ? ' · 居中落版' : ''}}</span>
            <div style="min-width:0;flex:1">
              <div style="font-weight:700;color:var(--text)">${{esc(c.main_text)}}</div>
              <div style="font-size:11.5px;color:var(--muted);letter-spacing:0.6px">${{esc(c.en_text)}}</div>
              ${{stLangVal !== 'zh' && c.zh_text ? `<div style="font-size:11.5px;color:var(--accent-blue)">中文释义：${{esc(c.zh_text)}}</div>` : ''}}
            </div>
          </div>
        `).join('');
        box.innerHTML = `<div style="font-weight:700;color:var(--sub);margin-bottom:6px">📖 将烧录的镜头故事字幕 · ${{esc(data.title || '')}}（共 ${{cues.length}} 句）<span style="font-weight:500;color:var(--muted)">${{dsNote}}</span></div>` + rows;
      }} catch (err) {{
        box.innerHTML = `<div style="color:var(--muted)">字幕预览加载失败（请确认本地 8765 服务在线）。</div>`;
      }}
    }}
    function refreshStudioHint() {{
      const runBtn = document.getElementById('btn-run-pipeline');
      const stStatus = document.getElementById('st-status');
      if (runBtn) runBtn.textContent = `⚡ 开始运行（模式 ${{stModeNumMap[stModeVal] || '01'}}）`;
      if (stStatus) {{
        const taskLabel = stTargetVal === 'demo' ? '内置《陶风与海风》公开样例' : (curTask ? `当前任务「${{curTask.title.slice(0, 14)}}」` : '当前画布任务');
        stStatus.textContent = `就绪：已选「${{stModeNameMap[stModeVal]}}」（目标：${{taskLabel}}）+ 字幕「${{stLangVal ? stLangVal.toUpperCase() : '无'}}」`;
      }}
      loadSubtitlePreview();
    }}
    document.getElementById('st-use-ds')?.addEventListener('change', () => loadSubtitlePreview());
    document.querySelectorAll('#st-mode-cards .mode-card').forEach(card => {{
      card.addEventListener('click', () => {{
        document.querySelectorAll('#st-mode-cards .mode-card').forEach(c => c.classList.remove('active'));
        card.classList.add('active');
        stModeVal = card.dataset.mode || 'sandbox';
        stTargetVal = card.dataset.target || 'demo';
        refreshStudioHint();
      }});
    }});
    document.querySelectorAll('#st-lang-pills .lang-pill').forEach(pill => {{
      pill.addEventListener('click', () => {{
        document.querySelectorAll('#st-lang-pills .lang-pill').forEach(p => p.classList.remove('active'));
        pill.classList.add('active');
        stLangVal = pill.dataset.lang ?? 'th';
        refreshStudioHint();
      }});
    }});
    document.getElementById('btn-run-pipeline').addEventListener('click', async () => {{
      const stStatus = document.getElementById('st-status');
      const stEvents = document.getElementById('st-events');
      const stBadge = document.getElementById('st-badge');
      const stVid = document.getElementById('st-video');
      const stQc = document.getElementById('st-qc-img');
      const stEmpty = document.getElementById('st-empty');
      const stMeta = document.getElementById('st-meta');
      const subSrcVal = document.getElementById('st-use-ds')?.checked ? 'deepseek' : 'template';
      const tid = stTargetVal === 'demo' ? 'demo' : (curTask ? curTask.task_id : 'demo');
      stStatus.textContent = `⏳ 正在执行「${{stModeNameMap[stModeVal]}}」（硬校验 → 多 Agent 审片 → ffmpeg 合片 → 故事字幕 → 6 帧质检）...`;
      stBadge.textContent = '运行中';
      stEvents.textContent = '正在调度本地后端引擎，请稍候（约 5–15 秒）...';
      try {{
        const res = await fetch(API_BASE + '/api/pipeline/run', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify({{ target: tid, mode: stModeVal, lang: stLangVal, subtitle_source: subSrcVal }})
        }});
        const data = await res.json();
        const evLines = (data.events || []).map(ev => `[${{ev.stage}}] ${{ev.status}} · ${{ev.message}}`);
        stEvents.textContent = evLines.length ? evLines.join('\\n') : JSON.stringify(data, null, 2);
        if (!res.ok || data.status !== 'ok') {{
          stBadge.textContent = '失败';
          stStatus.textContent = '❌ ' + (data.error || '执行失败');
          return;
        }}
        stBadge.textContent = '✅ 已完成';
        stStatus.textContent = `✅ 运行完成（${{stModeNameMap[stModeVal]}}，字幕：${{stLangVal || '无'}}）`;
        stMeta.textContent = data.result ? (data.result.task_id || '') : '';
        if (data.video_url) {{
          stVid.src = data.video_url + '?t=' + Date.now();
          stVid.style.display = 'block';
          stEmpty.style.display = 'none';
          stVid.load();
        }}
        if (data.qc_url) {{
          stQc.src = data.qc_url + '?t=' + Date.now();
          stQc.style.display = 'block';
        }} else {{
          stQc.style.display = 'none';
        }}
      }} catch (err) {{
        stBadge.textContent = '异常';
        stStatus.textContent = '❌ 请求本地服务失败：' + err;
      }}
    }});
    document.getElementById('btn-burn-sub-only').addEventListener('click', async () => {{
      const stStatus = document.getElementById('st-status');
      const stEvents = document.getElementById('st-events');
      const stBadge = document.getElementById('st-badge');
      const stVid = document.getElementById('st-video');
      const stQc = document.getElementById('st-qc-img');
      const stEmpty = document.getElementById('st-empty');
      if (!curTask) {{
        stStatus.textContent = '❌ 请先在画布选择一个任务';
        return;
      }}
      const langVal = stLangVal || 'th';
      const subSrcVal = document.getElementById('st-use-ds')?.checked ? 'deepseek' : 'template';
      stStatus.textContent = `⏳ 正在为当前任务成片烧录 ${{langVal.toUpperCase()}} 镜头故事字幕...`;
      stBadge.textContent = '烧录中';
      try {{
        const res = await fetch(API_BASE + '/api/subtitle', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify({{ task_id: curTask.task_id, lang: langVal, source: subSrcVal }})
        }});
        const data = await res.json();
        stEvents.textContent = JSON.stringify(data, null, 2);
        if (!res.ok || data.status !== 'ok') {{
          stBadge.textContent = '失败';
          stStatus.textContent = '❌ ' + (data.error || '烧录失败');
          return;
        }}
        stBadge.textContent = '✅ 烧录完成';
        stStatus.textContent = `✅ 已输出双语故事字幕成片：${{data.output_name || ''}}`;
        if (data.video_url) {{
          stVid.src = data.video_url + '?t=' + Date.now();
          stVid.style.display = 'block';
          stEmpty.style.display = 'none';
          stQc.style.display = 'none';
          stVid.load();
        }}
      }} catch (err) {{
        stBadge.textContent = '异常';
        stStatus.textContent = '❌ 请求本地服务失败：' + err;
      }}
    }});
    document.getElementById('close-compare').addEventListener('click', () => {{
      closeCompareModal();
    }});
    document.getElementById('compare-modal').addEventListener('click', e => {{
      if (e.target.id === 'compare-modal') closeCompareModal();
    }});
    document.getElementById('cmp-audio').addEventListener('change', () => {{
      applyCompareAudio();
    }});
    document.getElementById('cmp-right-select').addEventListener('change', e => {{
      const vR = document.getElementById('cmp-vid-out');
      if (vR && e.target.value) {{ vR.src = e.target.value; vR.load(); }}
    }});
    document.getElementById('cmp-play-both').addEventListener('click', () => {{
      const vL = document.getElementById('cmp-vid-src');
      const vR = document.getElementById('cmp-vid-out');
      if (!vL || !vR) return;
      applyCompareAudio();
      if (!vL.paused || !vR.paused) {{
        vL.pause(); vR.pause();
      }} else {{
        if (vL.src) vL.play().catch(() => {{}});
        if (vR.src) vR.play().catch(() => {{}});
      }}
    }});
    document.getElementById('cmp-restart').addEventListener('click', () => {{
      const vL = document.getElementById('cmp-vid-src');
      const vR = document.getElementById('cmp-vid-out');
      if (!vL || !vR) return;
      applyCompareAudio();
      vL.currentTime = 0; vR.currentTime = 0;
      if (vL.src) vL.play().catch(() => {{}});
      if (vR.src) vR.play().catch(() => {{}});
    }});
    document.getElementById('cmp-vid-src').addEventListener('timeupdate', e => {{
      const el = document.getElementById('cmp-left-time');
      if (el) el.textContent = e.target.currentTime.toFixed(1) + 's';
    }});

    document.getElementById('btn-help').addEventListener('click', () => {{
      document.getElementById('help-modal').classList.add('open');
    }});
    document.getElementById('close-help').addEventListener('click', () => {{
      document.getElementById('help-modal').classList.remove('open');
    }});
    document.getElementById('help-modal').addEventListener('click', e => {{
      if (e.target.id === 'help-modal') document.getElementById('help-modal').classList.remove('open');
    }});

    document.querySelectorAll('.pd-fbtn').forEach(b => {{
      b.addEventListener('click', () => {{
        document.querySelectorAll('.pd-fbtn').forEach(x => x.classList.remove('active'));
        b.classList.add('active');
        filterModel = b.dataset.f;
        renderProjectDrawer();
      }});
    }});

    document.getElementById('lay-grid').addEventListener('click', e => {{
      layoutMode = 'matrix';
      e.currentTarget.classList.add('active');
      document.getElementById('lay-row').classList.remove('active');
      renderCanvas();
    }});
    document.getElementById('lay-row').addEventListener('click', e => {{
      layoutMode = 'pipeline';
      e.currentTarget.classList.add('active');
      document.getElementById('lay-grid').classList.remove('active');
      renderCanvas();
    }});

    document.getElementById('btn-expand-all').addEventListener('click', e => {{
      expandAllFlag = !expandAllFlag;
      e.currentTarget.textContent = expandAllFlag ? '📕 收起全部中英词' : '📖 展开全部中英词';
      document.querySelectorAll('.step-card').forEach(sc => {{
        sc.classList.toggle('open', expandAllFlag);
        const b = sc.querySelector('.btn-expand-words');
        if (b) b.textContent = expandAllFlag ? '收起词 ▴' : '展开看词 ▾';
      }});
      relayoutAllNodes(getRoute(), true);
    }});

    document.getElementById('btn-align').addEventListener('click', () => {{
      if (!curTask) return;
      const m = loadMap(K_POS);
      const pfx = `${{curTask.task_id}}::${{curRouteCode}}::${{layoutMode}}::`;
      Object.keys(m).forEach(k => {{ if (k.startsWith(pfx)) delete m[k]; }});
      saveMap(K_POS, m);
      relayoutAllNodes(getRoute(), true);
    }});

    document.getElementById('btn-next').addEventListener('click', () => {{
      const next = document.querySelector('.wf-node.is-next-todo') || document.querySelector('.wf-node.type-shot');
      if (!next) return;
      selectedNodeId = next.dataset.nid;
      requestAnimationFrame(drawWires);
      const rect = vp.getBoundingClientRect();
      view.scale = 1.0;
      view.x = Math.round(rect.width / 2 - (parseFloat(next.style.left) + 220));
      view.y = Math.round(80 - parseFloat(next.style.top));
      applyTransform();
    }});

    document.getElementById('z-in').addEventListener('click', () => {{ view.scale = Math.min(1.6, view.scale + 0.12); applyTransform(); }});
    document.getElementById('z-out').addEventListener('click', () => {{ view.scale = Math.max(0.3, view.scale - 0.12); applyTransform(); }});
    document.getElementById('z-100').addEventListener('click', () => {{ view.scale = 1.0; view.x = 40; view.y = 30; applyTransform(); }});
    document.getElementById('z-fit').addEventListener('click', () => {{
      const nodes = Array.from(document.querySelectorAll('.wf-node'));
      if (!nodes.length) return;
      let maxX = 0, maxY = 0;
      nodes.forEach(n => {{
        const r = parseFloat(n.style.left || '0') + n.offsetWidth;
        const b = parseFloat(n.style.top || '0') + n.offsetHeight;
        if (r > maxX) maxX = r;
        if (b > maxY) maxY = b;
      }});
      const rect = vp.getBoundingClientRect();
      view.scale = Math.max(0.32, Math.min(1.0, Math.min((rect.width - 80) / maxX, (rect.height - 100) / maxY)));
      view.x = 36; view.y = 28;
      applyTransform();
    }});

    document.getElementById('btn-toggle-wires').addEventListener('click', e => {{
      showWires = !showWires;
      e.currentTarget.textContent = showWires ? '🔗 隐藏连线' : '🔗 显示连线';
      drawWires();
    }});

    document.getElementById('btn-reset').addEventListener('click', () => {{
      localStorage.removeItem(K_STEP);
      localStorage.removeItem(K_SHOT);
      renderCanvas();
    }});

    // 左侧工具栏折叠/展开
    (function initRailToggle() {{
      const root = document.getElementById('app-root');
      const btnClose = document.getElementById('rail-collapse-btn');
      const btnOpen = document.getElementById('rail-open-btn');
      if (localStorage.getItem('fw_rail_collapsed') === '1') root.classList.add('rail-collapsed');
      if (btnClose) btnClose.onclick = () => {{ root.classList.add('rail-collapsed'); localStorage.setItem('fw_rail_collapsed', '1'); }};
      if (btnOpen) btnOpen.onclick = () => {{ root.classList.remove('rail-collapsed'); localStorage.setItem('fw_rail_collapsed', '0'); }};
    }})();

    renderTopbar();
    renderProjectDrawer();
    renderCanvas();

    function closeImgLightbox() {{
      document.getElementById('img-lightbox')?.classList.remove('open');
    }}
    window.addEventListener('keydown', e => {{
      if (e.key === 'Escape') closeImgLightbox();
    }});
  </script>
  <div class="img-lightbox" id="img-lightbox" onclick="if(event.target===this) closeImgLightbox()">
    <button type="button" class="img-lightbox-close" id="img-lightbox-close" onclick="event.stopPropagation(); closeImgLightbox()">✕ 返回工作台 (Esc)</button>
    <img id="img-lightbox-pic" src="" alt="preview">
    <div class="img-lightbox-cap" id="img-lightbox-cap"></div>
    <div class="img-lightbox-hint">点击黑色空白处、右上角按钮或按 Esc 键返回工作台</div>
  </div>
</body>
</html>
"""


def is_port_in_use(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.25)
        return s.connect_ex((host, port)) == 0


def ensure_background_server(port: int = DEFAULT_PORT) -> bool:
    if is_port_in_use(port):
        return True
    try:
        import time
        py_exe = Path(sys.executable)
        pyw_exe = py_exe.with_name("pythonw.exe")
        runner = str(pyw_exe if pyw_exe.is_file() else py_exe)
        creation_flags = (0x00000008 | 0x00000200 | 0x08000000) if sys.platform == "win32" else 0
        subprocess.Popen(
            [runner, str(Path(__file__).resolve()), "serve", "--port", str(port)],
            cwd=str(ROOT_DIR),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=creation_flags,
        )
        for _ in range(15):
            if is_port_in_use(port):
                return True
            time.sleep(0.1)
        return is_port_in_use(port)
    except Exception:
        return False


def cmd_list(args: argparse.Namespace) -> None:
    tasks = scan_tasks(only_flow=not args.all, task_id=args.task_id)
    if args.json:
        print(json.dumps(tasks, ensure_ascii=False, indent=2))
        return
    if not tasks:
        print("未找到匹配的任务。")
        return
    for t in tasks:
        ref_flag = "需垫图" if t["needs_ref"] else "免垫图"
        qc_flag = "已质检" if t["has_qc"] else "待质检"
        print(
            f"[{t['model']}] {t['task_id']} | {t['title']} | "
            f"{ref_flag} | Clips/Shots: {len(t['clips'])} | 本地成片: {len(t['clip_files']) + len(t['merged_files'])} | {qc_flag}"
        )


def cmd_build(args: argparse.Namespace) -> None:
    tasks = scan_tasks(only_flow=not args.all, task_id=args.task_id)
    out_path = Path(args.output).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(render_html(tasks), encoding="utf-8")

    server_started = False
    if args.open and not getattr(args, "no_server", False):
        server_started = ensure_background_server(DEFAULT_PORT)

    result = {
        "status": "ok",
        "command": "build",
        "output": str(out_path),
        "server_url": f"http://127.0.0.1:{DEFAULT_PORT}" if server_started else "",
        "task_count": len(tasks),
        "tasks": [
            {
                "task_id": t["task_id"],
                "title": t["title"],
                "model": t["model"],
                "is_kf_track": t.get("is_kf_track", False),
                "has_ref": bool(t["ref_prompt"]),
                "clip_count": len(t["clips"]),
            }
            for t in tasks
        ],
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.open:
        target_url = f"http://127.0.0.1:{DEFAULT_PORT}" if (server_started and is_port_in_use(DEFAULT_PORT)) else str(out_path)
        if sys.platform == "win32":
            os.startfile(target_url)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", target_url])
        else:
            subprocess.Popen(["xdg-open", target_url])


def cmd_copy(args: argparse.Namespace) -> None:
    tasks = scan_tasks(only_flow=False, task_id=args.task_id)
    if not tasks:
        raise SystemExit(f"未找到任务: {args.task_id}")
    task = tasks[0]
    refs = task.get("refs") or []
    if args.ref is not None or args.clip == 0:
        ref_num = args.ref if args.ref is not None else 1
        r_idx = ref_num - 1
        if r_idx < 0 or r_idx >= len(refs):
            raise SystemExit(f"任务 {args.task_id} 仅有 {len(refs)} 张垫图设定词，无法复制第 {ref_num} 张")
        text = refs[r_idx]["prompt"]
        label = refs[r_idx]["title"]
    else:
        idx = args.clip - 1
        if idx < 0 or idx >= len(task["clips"]):
            raise SystemExit(f"任务 {args.task_id} 仅有 {len(task['clips'])} 条 Clip/Shot，无法复制第 {args.clip} 条")
        clip_item = task["clips"][idx]
        part = getattr(args, "part", "mv") or "mv"
        if part == "kf" and clip_item.get("keyframe_prompt"):
            text = clip_item["keyframe_prompt"]
            label = f"{clip_item['title']} [①首帧图词]"
        elif part == "ef" and clip_item.get("endframe_prompt"):
            text = clip_item["endframe_prompt"]
            label = f"{clip_item['title']} [②尾帧图词]"
        else:
            text = clip_item["prompt"]
            label = clip_item["title"]

    copy_to_clipboard(text)
    print(json.dumps({
        "status": "ok",
        "command": "copy",
        "task_id": args.task_id,
        "label": label,
        "chars": len(text),
    }, ensure_ascii=False, indent=2))


def cmd_lastframe(args: argparse.Namespace) -> None:
    video = Path(args.video).resolve()
    if not video.is_file():
        raise SystemExit(f"视频文件不存在: {video}")
    dur = probe_duration(video)
    if args.at is not None:
        ts = max(0.0, min(args.at, max(0.0, dur - 0.04)))
    else:
        ts = max(0.0, dur - max(0.04, args.offset_end))

    out_png = Path(args.output).resolve() if args.output else (video.parent / f"{video.stem}_frame_{ts:.2f}s.png")
    out_png.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-ss", f"{ts:.3f}",
            "-i", str(video),
            "-frames:v", "1",
            "-q:v", "1",
            str(out_png),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0 or not out_png.is_file():
        raise RuntimeError(f"抽帧失败 ({proc.returncode}):\n{proc.stderr.strip()}")

    print(json.dumps({
        "status": "ok",
        "command": "lastframe",
        "video": str(video),
        "video_duration_sec": round(dur, 3),
        "extracted_at_sec": round(ts, 3),
        "output_png": str(out_png),
        "tip": f"可直接拖入 Google Flow「帧」作下一段首帧；拼接时本段只需保留至 {ts:.2f}s 即可无缝衔接。",
    }, ensure_ascii=False, indent=2))

    if args.open:
        if sys.platform == "win32":
            os.startfile(str(out_png.parent))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(out_png.parent)])
        else:
            subprocess.Popen(["xdg-open", str(out_png.parent)])


def probe_has_audio(video_path: Path) -> bool:
    proc = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-select_streams", "a",
            "-show_entries", "stream=index",
            "-of", "csv=p=0",
            str(video_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    return bool(proc.stdout.strip())


def probe_duration(video_path: Path) -> float:
    proc = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "csv=p=0",
            str(video_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    try:
        return max(0.1, float(proc.stdout.strip()))
    except ValueError:
        return 5.0


def probe_resolution(video_path: Path) -> tuple[int, int]:
    proc = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "stream=width,height",
            "-of", "csv=p=0:s=x",
            str(video_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    parts = proc.stdout.strip().split("x")
    if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
        return int(parts[0]), int(parts[1])
    return 1280, 720


def parse_custom_cuts(cuts_arg: str | None, task_dir: Path) -> list[tuple[float, float] | None]:
    raw_items: list[str] = []
    if cuts_arg:
        raw_items = [x.strip() for x in cuts_arg.split(",")]
    else:
        cuts_file = task_dir / "cuts.json"
        if cuts_file.is_file():
            try:
                loaded = json.loads(cuts_file.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    raw_items = [str(x).strip() for x in loaded]
            except Exception:
                raw_items = []

    parsed: list[tuple[float, float] | None] = []
    for item in raw_items:
        if not item or item in ("-", "auto", "none", "null"):
            parsed.append(None)
            continue
        m = re.match(r"^([0-9]+(?:\.[0-9]+)?)\s*[-–:]\s*([0-9]+(?:\.[0-9]+)?)$", item)
        if m:
            st, ed = float(m.group(1)), float(m.group(2))
            if ed > st + 0.05:
                parsed.append((st, ed))
                continue
        parsed.append(None)
    return parsed


def execute_concat(
    task_id: str,
    pattern: str = "*.mp4",
    sort_mode: str = "mtime",
    fps: int = 24,
    trim_start: float = 0.0,
    trim_end: float = 0.0,
    auto_trim: bool = False,
    cuts_str: str | None = None,
    audio_fade: float = 0.12,
    bgm: str | None = None,
    bgm_volume: float = 0.25,
    output: str | None = None,
    skip_qc: bool = False,
) -> dict:
    task_dir = resolve_task_dir(task_id) or (DATA_DIR / task_id)
    gen_dir = get_subdir(task_dir, "videos")
    if not gen_dir.is_dir():
        raise RuntimeError(f"目录不存在: {gen_dir}（请先将生成的分段 MP4 放入该目录）")

    clips = [
        f for f in gen_dir.glob(pattern)
        if f.is_file() and not f.name.startswith("merged_")
    ]
    if sort_mode == "mtime":
        clips.sort(key=lambda p: (p.stat().st_mtime, p.name))
    else:
        clips.sort(key=lambda p: p.name)
    if not clips:
        raise RuntimeError(f"在 {gen_dir} 下未找到任何分段 MP4 视频（请先把下载的视频拖入该目录）")

    out_video = Path(output).resolve() if output else (gen_dir / f"merged_{task_id}.mp4")
    out_video.parent.mkdir(parents=True, exist_ok=True)

    custom_cuts = parse_custom_cuts(cuts_str, task_dir)
    has_custom_cuts = any(c is not None for c in custom_cuts)

    target_durs: list[float | None] = []
    if auto_trim:
        task_info = load_task(task_dir)
        if task_info:
            for item in task_info.get("clips") or []:
                m_s = re.search(r"([0-9]+(?:\.[0-9]+)?)", item.get("duration") or "")
                target_durs.append(float(m_s.group(1)) if m_s else None)

    applied_segments: list[dict] = []
    if len(clips) == 1 and not bgm and trim_start == 0 and trim_end == 0 and not auto_trim and not has_custom_cuts:
        merged_target = clips[0]
        did_concat = False
    else:
        target_w, target_h = probe_resolution(clips[0])
        any_audio = any(probe_has_audio(c) for c in clips)
        bgm_path = Path(bgm).resolve() if bgm else None
        if bgm_path and not bgm_path.is_file():
            raise RuntimeError(f"BGM 文件不存在: {bgm_path}")
        use_bgm = bool(bgm_path and probe_has_audio(bgm_path))
        need_audio = any_audio or use_bgm

        cmd = ["ffmpeg", "-y", "-v", "error"]
        for c in clips:
            cmd.extend(["-i", str(c)])
        if use_bgm and bgm_path:
            cmd.extend(["-stream_loop", "-1", "-i", str(bgm_path)])

        filter_parts: list[str] = []
        concat_inputs: list[str] = []
        total_dur = 0.0
        for i, c in enumerate(clips):
            raw_dur = probe_duration(c)
            seg_cut = custom_cuts[i] if i < len(custom_cuts) else None
            need_trim = False
            if seg_cut is not None:
                t_start = max(0.0, min(seg_cut[0], max(0.0, raw_dur - 0.2)))
                t_end_ts = min(raw_dur, max(t_start + 0.2, seg_cut[1]))
                seg_dur = max(0.2, t_end_ts - t_start)
                need_trim = True
            else:
                t_start = max(0.0, trim_start)
                t_end = max(0.0, trim_end)
                if t_start + t_end >= raw_dur - 0.2:
                    t_start = 0.0
                    t_end = 0.0
                seg_dur = max(0.2, raw_dur - t_start - t_end)
                need_trim = (t_start > 0 or t_end > 0)
                if auto_trim and i < len(target_durs) and target_durs[i]:
                    if seg_dur > target_durs[i] + 0.05:
                        seg_dur = max(0.2, target_durs[i])
                        need_trim = True
            total_dur += seg_dur
            applied_segments.append({
                "file": c.name,
                "raw_dur": round(raw_dur, 2),
                "start": round(t_start, 2),
                "duration": round(seg_dur, 2),
            })

            v_chain = f"[{i}:v]"
            if need_trim:
                v_chain += f"trim=start={t_start:.3f}:duration={seg_dur:.3f},setpts=PTS-STARTPTS,"
            v_chain += (
                f"scale={target_w}:{target_h}:force_original_aspect_ratio=decrease,"
                f"pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={fps}[v{i}]"
            )
            filter_parts.append(v_chain)

            if need_audio:
                fade_d = min(max(0.0, audio_fade), seg_dur / 4.0)
                if probe_has_audio(c):
                    a_chain = f"[{i}:a]"
                    if need_trim:
                        a_chain += f"atrim=start={t_start:.3f}:duration={seg_dur:.3f},asetpts=PTS-STARTPTS,"
                    a_chain += "aresample=48000,aformat=channel_layouts=stereo"
                    if fade_d > 0.01:
                        fade_out_st = max(0.0, seg_dur - fade_d)
                        a_chain += f",afade=t=in:st=0:d={fade_d:.3f},afade=t=out:st={fade_out_st:.3f}:d={fade_d:.3f}"
                    a_chain += f"[a{i}]"
                    filter_parts.append(a_chain)
                else:
                    filter_parts.append(
                        f"anullsrc=channel_layout=stereo:sample_rate=48000,atrim=duration={seg_dur:.3f}[a{i}]"
                    )
                concat_inputs.append(f"[v{i}][a{i}]")
            else:
                concat_inputs.append(f"[v{i}]")

        if need_audio:
            filter_parts.append(f"{''.join(concat_inputs)}concat=n={len(clips)}:v=1:a=1[outv][cat_a]")
            if use_bgm:
                bgm_idx = len(clips)
                vol = max(0.0, min(1.5, bgm_volume))
                bgm_fade_out = max(0.0, total_dur - 0.8)
                filter_parts.append(
                    f"[{bgm_idx}:a]atrim=duration={total_dur:.3f},asetpts=PTS-STARTPTS,"
                    f"aresample=48000,aformat=channel_layouts=stereo,volume={vol:.2f},"
                    f"afade=t=out:st={bgm_fade_out:.3f}:d=0.8[bgm_a]"
                )
                filter_parts.append("[cat_a][bgm_a]amix=inputs=2:duration=first:dropout_transition=2:normalize=0[outa]")
                audio_map = "[outa]"
            else:
                audio_map = "[cat_a]"
            cmd.extend([
                "-filter_complex", ";".join(filter_parts),
                "-map", "[outv]", "-map", audio_map,
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "18",
                "-c:a", "aac", "-b:a", "192k",
                str(out_video),
            ])
        else:
            filter_parts.append(f"{''.join(concat_inputs)}concat=n={len(clips)}:v=1:a=0[outv]")
            cmd.extend([
                "-filter_complex", ";".join(filter_parts),
                "-map", "[outv]",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "18",
                str(out_video),
            ])

        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"ffmpeg 拼接失败 ({proc.returncode}):\n{proc.stderr.strip()}")
        merged_target = out_video
        did_concat = True

    result: dict = {
        "status": "ok",
        "command": "concat",
        "task_id": task_id,
        "input_clips": [str(c) for c in clips],
        "did_concat": did_concat,
        "merged_video": str(merged_target),
        "applied_segments": applied_segments,
    }

    if not skip_qc:
        src_video = find_source_video(task_dir)
        if src_video and QC_SCRIPT.is_file():
            qc_dir = get_subdir(task_dir, "qc", for_write=True)
            qc_dir.mkdir(parents=True, exist_ok=True)
            qc_out = qc_dir / f"qc_{merged_target.stem}.jpg"
            qc_proc = subprocess.run(
                [
                    sys.executable, str(QC_SCRIPT), "compare",
                    "--source", str(src_video),
                    "--generated", str(merged_target),
                    "--output", str(qc_out),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            if qc_proc.returncode == 0:
                result["qc_compare_image"] = str(qc_out)
            else:
                result["qc_warning"] = qc_proc.stderr.strip()

    refreshed = load_task(task_dir)
    if refreshed:
        result["generated_videos"] = refreshed.get("generated_videos", [])
        result["qc_images"] = refreshed.get("qc_images", [])
    return result


def cmd_concat(args: argparse.Namespace) -> None:
    try:
        res = execute_concat(
            task_id=args.task_id,
            pattern=args.pattern,
            sort_mode=args.sort,
            fps=args.fps,
            trim_start=args.trim_start,
            trim_end=args.trim_end,
            auto_trim=args.auto_trim,
            cuts_str=args.cuts,
            audio_fade=args.audio_fade,
            bgm=args.bgm,
            bgm_volume=args.bgm_volume,
            output=args.output,
            skip_qc=args.skip_qc,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
    except Exception as e:
        raise SystemExit(str(e))


class WorkbenchHTTPHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: object) -> None:
        return

    def _send_cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def _send_json(self, code: int, payload: dict) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self._send_cors_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self._send_cors_headers()
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/api/ping":
            self._send_json(200, {"status": "ok", "service": "flow_workbench_v4"})
            return

        if path == "/api/config":
            try:
                import app_config  # type: ignore[import-not-found]
                cfg = app_config.load_config(ROOT_DIR)
                fonts_dir = ROOT_DIR / "assets" / "fonts"
                font_cnt = len(list(fonts_dir.glob("*.ttf"))) + len(list(fonts_dir.glob("*.otf"))) if fonts_dir.exists() else 0
                self._send_json(200, {
                    "status": "ok",
                    "app_mode": cfg.app_mode,
                    "port": cfg.port,
                    "has_deepseek": bool(cfg.deepseek_api_key),
                    "has_gemini": bool(cfg.gemini_api_key),
                    "demo_available": (ROOT_DIR / "examples" / "taofeng_demo" / "generated").is_dir(),
                    "font_count": font_cnt,
                })
            except Exception as e:
                self._send_json(500, {"status": "error", "error": str(e)})
            return

        if path == "/api/subtitle_preview":
            qs = urllib.parse.parse_qs(parsed.query)
            target = (qs.get("target") or ["demo"])[0].strip()
            lang = (qs.get("lang") or ["th"])[0].strip().lower()
            tpl_candidates: list[Path] = []
            if target == "demo":
                tpl_candidates.append(ROOT_DIR / "examples" / "taofeng_demo" / "subtitles.json")
            else:
                tdir = resolve_task_dir(target)
                if tdir:
                    tpl_candidates.append(tdir / "subtitles.json")
            tpl_candidates.append(ROOT_DIR / "assets" / "subtitles" / "taofeng_haifeng.json")
            tpl_path = next((p for p in tpl_candidates if p.is_file()), None)
            if not tpl_path:
                self._send_json(404, {"status": "error", "error": "未找到字幕模板文件"})
                return
            try:
                tpl = json.loads(tpl_path.read_text(encoding="utf-8"))
                out_cues = []
                for c in tpl.get("cues") or []:
                    txt = c.get("text") or {}
                    out_cues.append({
                        "start": c.get("start"),
                        "end": c.get("end"),
                        "kind": c.get("kind") or "line",
                        "main_text": txt.get(lang) or txt.get("zh") or "",
                        "en_text": txt.get("en") or "",
                        "zh_text": txt.get("zh") or "",
                    })
                self._send_json(200, {
                    "status": "ok",
                    "title": tpl.get("title") or tpl_path.stem,
                    "lang": lang,
                    "template_file": tpl_path.name,
                    "cues": out_cues,
                })
            except Exception as e:
                self._send_json(400, {"status": "error", "error": str(e)})
            return

        if path in ("/", "/index.html", "/flow_workbench.html"):
            tasks = scan_tasks(only_flow=False)
            html_str = render_html(tasks)
            try:
                DEFAULT_HTML_OUT.parent.mkdir(parents=True, exist_ok=True)
                DEFAULT_HTML_OUT.write_text(html_str, encoding="utf-8")
            except Exception:
                pass
            raw = html_str.encode("utf-8")
            self.send_response(200)
            self._send_cors_headers()
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return

        if path.startswith("/media/"):
            rel = urllib.parse.unquote(path[len("/media/"):]).lstrip("/\\")
            target_file = (DATA_DIR / rel).resolve()
            if not str(target_file).startswith(str(DATA_DIR.resolve())) or not target_file.is_file():
                self.send_error(404, "File Not Found")
                return
            ctype, _ = mimetypes.guess_type(str(target_file))
            ctype = ctype or "application/octet-stream"
            file_size = target_file.stat().st_size
            range_hdr = self.headers.get("Range")

            if range_hdr and range_hdr.startswith("bytes="):
                m_rng = re.match(r"bytes=(\d*)-(\d*)", range_hdr)
                if m_rng:
                    start = int(m_rng.group(1)) if m_rng.group(1) else 0
                    end = int(m_rng.group(2)) if m_rng.group(2) else (file_size - 1)
                    end = min(end, file_size - 1)
                    if start <= end and start < file_size:
                        length = end - start + 1
                        self.send_response(206)
                        self._send_cors_headers()
                        self.send_header("Content-Type", ctype)
                        self.send_header("Accept-Ranges", "bytes")
                        self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
                        self.send_header("Content-Length", str(length))
                        self.end_headers()
                        with target_file.open("rb") as f:
                            f.seek(start)
                            self.wfile.write(f.read(length))
                        return

            self.send_response(200)
            self._send_cors_headers()
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(file_size))
            self.end_headers()
            with target_file.open("rb") as f:
                self.wfile.write(f.read())
            return

        self.send_error(404, "Not Found")

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        length = int(self.headers.get("Content-Length") or "0")
        raw_body = self.rfile.read(length).decode("utf-8", errors="replace") if length > 0 else "{}"
        try:
            body = json.loads(raw_body)
        except Exception:
            body = {}

        if parsed.path == "/api/open_dir":
            tid = str(body.get("task_id") or "").strip()
            subdir = str(body.get("subdir") or "videos").strip()
            if subdir not in SUBDIR_ALIAS:
                subdir = "videos"
            if not tid:
                self._send_json(400, {"status": "error", "error": "缺少 task_id"})
                return
            task_dir = resolve_task_dir(tid) or (DATA_DIR / tid)
            target_dir = get_subdir(task_dir, subdir, for_write=True).resolve()
            if not str(target_dir).startswith(str(DATA_DIR.resolve())):
                self._send_json(403, {"status": "error", "error": "非法路径"})
                return
            target_dir.mkdir(parents=True, exist_ok=True)
            if sys.platform == "win32":
                os.startfile(str(target_dir))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(target_dir)])
            else:
                subprocess.Popen(["xdg-open", str(target_dir)])
            self._send_json(200, {"status": "ok", "opened": str(target_dir)})
            return

        if parsed.path == "/api/concat":
            tid = str(body.get("task_id") or "").strip()
            if not tid:
                self._send_json(400, {"status": "error", "error": "缺少 task_id"})
                return
            sort_mode = "name" if body.get("sort") == "name" else "mtime"
            auto_trim = bool(body.get("auto_trim", True))
            trim_start = float(body.get("trim_start") or 0.0)
            cuts_str = str(body.get("cuts") or "").strip() or None
            use_source_bgm = bool(body.get("use_source_bgm", False))
            bgm_path: str | None = None
            if use_source_bgm:
                t_dir = resolve_task_dir(tid) or (DATA_DIR / tid)
                src_vid = find_source_video(t_dir)
                if src_vid:
                    bgm_path = str(src_vid)

            try:
                res = execute_concat(
                    task_id=tid,
                    sort_mode=sort_mode,
                    trim_start=trim_start,
                    auto_trim=auto_trim,
                    cuts_str=cuts_str,
                    bgm=bgm_path,
                    bgm_volume=0.32,
                )
                try:
                    DEFAULT_HTML_OUT.write_text(render_html(scan_tasks(only_flow=False)), encoding="utf-8")
                except Exception:
                    pass
                self._send_json(200, res)
            except Exception as e:
                self._send_json(400, {"status": "error", "error": str(e)})
            return

        if parsed.path == "/api/subtitle":
            tid = str(body.get("task_id") or "").strip()
            lang = str(body.get("lang") or "th").strip().lower()
            source_mode = str(body.get("source") or "template").strip().lower()
            if not tid:
                self._send_json(400, {"status": "error", "error": "缺少 task_id"})
                return
            task_dir = resolve_task_dir(tid) or (DATA_DIR / tid)
            gen_dir = get_subdir(task_dir, "videos").resolve()
            if not str(gen_dir).startswith(str(DATA_DIR.resolve())) or not gen_dir.is_dir():
                self._send_json(404, {"status": "error", "error": "未找到该任务的视频目录（04_videos / generated）"})
                return
            candidates = sorted(
                [p for p in gen_dir.glob("*.mp4") if not re.search(r"\.(th|vi|id|zh)\.mp4$", p.name)],
                key=lambda p: (0 if p.name.startswith("merged_") or "full" in p.name else 1, -p.stat().st_mtime),
            )
            if not candidates:
                self._send_json(400, {"status": "error", "error": "视频目录下没有可烧录的成片 MP4"})
                return
            src_video = candidates[0]
            try:
                import subtitle_artist  # type: ignore[import-not-found]
                tpl_path = ROOT_DIR / "assets" / "subtitles" / "taofeng_haifeng.json"
                tpl = subtitle_artist.load_template(tpl_path)
                cues = tpl["cues"]
                used_source = "template"
                if source_mode == "deepseek":
                    ana_file = task_dir / "analysis.md"
                    ana_txt = ana_file.read_text(encoding="utf-8", errors="ignore") if ana_file.is_file() else tpl.get("title", "")
                    cues = subtitle_artist.compose_with_deepseek(ana_txt, [lang], len(cues), 38.0) or cues
                    used_source = "deepseek_or_fallback"
                w, h = subtitle_artist.probe_size(src_video)
                ass_content = subtitle_artist.build_ass(cues, lang, w, h)
                ass_path = gen_dir / f"{src_video.stem}.{lang}.ass"
                out_mp4 = gen_dir / f"{src_video.stem}.{lang}.mp4"
                ass_path.write_text(ass_content, encoding="utf-8")
                subtitle_artist.burn(src_video, ass_path, out_mp4, ROOT_DIR / "assets" / "fonts")
                rel_url = media_http_url(task_dir, gen_dir.name, out_mp4.name)
                self._send_json(200, {
                    "status": "ok",
                    "lang": lang,
                    "source_used": used_source,
                    "input_video": src_video.name,
                    "output_name": out_mp4.name,
                    "video_url": rel_url,
                })
            except Exception as e:
                self._send_json(400, {"status": "error", "error": str(e)})
            return

        if parsed.path == "/api/pipeline/run":
            target = str(body.get("target") or "demo").strip()
            mode = str(body.get("mode") or "sandbox").strip().lower()
            lang_raw = str(body.get("lang") or "").strip().lower()
            lang_opt: str | None = lang_raw if lang_raw in ("th", "vi", "id", "zh") else None
            sub_src = str(body.get("subtitle_source") or "template").strip().lower()
            if target == "demo":
                task_dir = (ROOT_DIR / "examples" / "taofeng_demo").resolve()
                run_name = f"demo_{mode}_{lang_opt or 'nosub'}"
            else:
                resolved_target = resolve_task_dir(target)
                task_dir = (resolved_target or (DATA_DIR / target)).resolve()
                if not str(task_dir).startswith(str(DATA_DIR.resolve())) or not task_dir.is_dir():
                    self._send_json(404, {"status": "error", "error": f"任务目录不存在: {target}"})
                    return
                run_name = f"{task_dir.name}_{mode}_{lang_opt or 'nosub'}"
            out_dir = (DATA_DIR / "_pipeline_runs" / run_name).resolve()
            out_dir.mkdir(parents=True, exist_ok=True)
            try:
                import pipeline_runner  # type: ignore[import-not-found]
                from dataclasses import asdict
                res = pipeline_runner.run_pipeline(
                    task_dir=task_dir,
                    mode=mode,
                    lang=lang_opt,
                    out_dir=out_dir,
                    subtitle_source=sub_src,
                )
                events: list[dict] = []
                ev_path = Path(res.events_file)
                if ev_path.is_file():
                    for line in ev_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                        line = line.strip()
                        if line:
                            try:
                                events.append(json.loads(line))
                            except Exception:
                                pass
                vid_path_str = res.subtitled_video or res.merged_video
                video_url = None
                if vid_path_str and Path(vid_path_str).is_file():
                    rel_v = Path(vid_path_str).resolve().relative_to(DATA_DIR.resolve()).as_posix()
                    video_url = "/media/" + urllib.parse.quote(rel_v)
                qc_url = None
                if res.qc_image and Path(res.qc_image).is_file():
                    rel_q = Path(res.qc_image).resolve().relative_to(DATA_DIR.resolve()).as_posix()
                    qc_url = "/media/" + urllib.parse.quote(rel_q)
                if not res.ok:
                    self._send_json(400, {
                        "status": "error",
                        "error": (res.summary or {}).get("error") or "流水线未通过",
                        "result": asdict(res),
                        "events": events,
                    })
                    return
                self._send_json(200, {
                    "status": "ok",
                    "result": asdict(res),
                    "events": events,
                    "video_url": video_url,
                    "qc_url": qc_url,
                })
            except Exception as e:
                self._send_json(400, {"status": "error", "error": str(e)})
            return

        self._send_json(404, {"status": "error", "error": "Unknown API endpoint"})


def cmd_serve(args: argparse.Namespace) -> None:
    host = args.host
    port = args.port
    tasks = scan_tasks(only_flow=False)
    DEFAULT_HTML_OUT.parent.mkdir(parents=True, exist_ok=True)
    DEFAULT_HTML_OUT.write_text(render_html(tasks), encoding="utf-8")

    if is_port_in_use(port, host):
        url = f"http://{host}:{port}"
        try:
            print(json.dumps({"status": "ok", "command": "serve", "already_running": True, "url": url}, ensure_ascii=False))
        except Exception:
            pass
        if args.open:
            if sys.platform == "win32":
                os.startfile(url)  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", url])
            else:
                subprocess.Popen(["xdg-open", url])
        return

    server = ThreadingHTTPServer((host, port), WorkbenchHTTPHandler)
    url = f"http://{host}:{port}"
    try:
        print(json.dumps({"status": "ok", "command": "serve", "url": url}, ensure_ascii=False), flush=True)
    except Exception:
        pass
    if args.open:
        if sys.platform == "win32":
            os.startfile(url)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", url])
        else:
            subprocess.Popen(["xdg-open", url])
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.server_close()


def validate_task_analysis(task: dict) -> dict:
    """对 analysis.md 执行确定性硬校验，防止 AI 漏写关键规范项或出现旧版雷词。"""
    task_dir = resolve_task_dir(task["task_id"]) or (DATA_DIR / task["task_id"])
    analysis_path = task_dir / "analysis.md"
    raw = analysis_path.read_text(encoding="utf-8") if analysis_path.exists() else ""
    errors: list[str] = []
    warnings: list[str] = []

    if not raw.strip():
        errors.append("缺少 analysis.md 或文件内容为空")
        return {"task_id": task["task_id"], "title": task["title"], "passed": False, "errors": errors, "warnings": warnings}

    # 1. 严禁拼图三视图雷词
    sheet_hits = re.findall(r"\b(?:character\s+sheet|turnaround|three-view|reference\s+sheet)\b", raw, flags=re.IGNORECASE)
    if sheet_hits:
        errors.append(f"垫图/正文包含禁用三视图拼图词: {sorted(set(sheet_hits))}")

    # 2. 禁用 AI 味虚词（仅扫英文代码块）
    en_blocks = re.findall(r"```(?:text|prompt)?\s*\n(.*?)```", raw, flags=re.DOTALL | re.IGNORECASE)
    en_joined = "\n".join(en_blocks)
    fluff_hits = re.findall(r"\b(?:cinematic|photorealistic|hyperrealistic|masterpiece|epic|8k|perfect)\b", en_joined, flags=re.IGNORECASE)
    if fluff_hits:
        warnings.append(f"英文代码块包含 AI 味虚词: {sorted(set(w.lower() for w in fluff_hits))}")

    # 3. Google Flow 不支持 3:4 / 4:3 画幅投喂检查
    if task.get("model") == "Google Flow":
        for clip in task.get("clips") or []:
            ratio = str(clip.get("ratio") or "")
            if ratio in ("3:4", "4:3"):
                errors.append(f"镜头 #{clip.get('index')} 画幅写为 {ratio}，Flow 仅支持 9:16 或 16:9")

    # 3.5 Muse 路线防翻车轻量护栏（10s 基准 + 手部归属防穿帮）
    if task.get("model") == "Muse":
        vague_hand = re.findall(r"\b(?:a\s+hand\s+reaches\s+in|hand\s+enters\s+from\s+the)\b", en_joined, flags=re.IGNORECASE)
        if vague_hand:
            warnings.append(f"Muse 提示词包含易触发左右手错乱/画外第三只手的笼统手部词: {sorted(set(vague_hand))}，建议写明左右手及归属身体侧")
        if re.search(r"建议时长\s*(?:12|13|14|15)s", raw) and "Muse 续拍" not in raw:
            warnings.append("Muse 单次原生上限为 10s，建议 11–15s 拆分为「主段 0–10s + [Muse 续拍] 10–15s」，长片按 10s 整数倍拆分")

    # 4. 商业大片精品轨专属硬校验
    if task.get("is_kf_track"):
        if "全片素材与道具演进清单" not in raw:
            errors.append("商业大片精品轨缺少必填模块「全片素材与道具演进清单」")
        if not re.search(r"光学基因[：:]", raw):
            errors.append("商业大片精品轨缺少必填项「光学基因」（须在开篇写明：光质｜反差暗部｜材质与空气感，防过度锐化数码味）")

        clips = task.get("clips") or []
        if not clips:
            errors.append("未解析出任何 Shot 分镜")
        else:
            # 校验每镜导演卡
            director_cards = re.findall(r"导演卡[：:]", raw)
            if len(director_cards) < len(clips):
                errors.append(f"商业大片精品轨共 {len(clips)} 镜，但仅找到 {len(director_cards)} 条「导演卡」（需每镜必填：动作动机｜情绪与视线｜机位与动线）")

            # 防画外长第三只手雷词
            bad_hand = re.findall(r"\bhand\s+enters\s+from\s+the\b", en_joined, flags=re.IGNORECASE)
            if bad_hand:
                errors.append("微动作/首尾帧词包含易触发画外第三只手的短语「hand enters from the」")

            # 防英文抽象不可拍目的词黑名单（只写摄像机可见的物理位移与表情变化）
            abstract_pat = re.compile(
                r"\b(?:to\s+test\s+the\s+knot|test\s+the\s+knot|admire\s+the\s+craftsmanship|"
                r"feel\s+the\s+(?:vibe|atmosphere|morning\s+breeze|breeze)|"
                r"sense\s+the\s+(?:vibe|atmosphere)|check\s+if\s+it\s+matches|"
                r"appreciate\s+the\s+(?:quality|craftsmanship)|enjoy\s+the\s+moment)\b",
                flags=re.IGNORECASE,
            )
            bad_abstract: list[str] = []
            for c in clips:
                mv_txt = (c.get("prompt") or "").strip()
                hits = abstract_pat.findall(mv_txt)
                if hits:
                    bad_abstract.append(f"Shot #{c.get('index')}: {sorted(set(hits))}")
            if bad_abstract:
                errors.append(
                    "英文微动作词包含视频模型无法理解的抽象目的词（请改写为镜头直接可见的物理位移或表情变化）："
                    + "；".join(bad_abstract)
                )

            # 统计站桩死锁比例与微动作词长度
            static_cnt = 0
            short_shots: list[int] = []
            for c in clips:
                mv = (c.get("prompt") or "").strip()
                words = re.findall(r"[A-Za-z0-9'-]+", mv)
                if len(words) < 25:
                    short_shots.append(int(c.get("index") or 0))
                if re.search(r"\b(?:locked-off|nearly\s+still|calm\s+stillness|unsmiling)\b", mv, flags=re.IGNORECASE):
                    static_cnt += 1

            if clips and (static_cnt / len(clips)) > 0.65:
                warnings.append(f"站桩/死锁机位词占比过高（{static_cnt}/{len(clips)} 镜含 locked-off/nearly still/unsmiling），建议增加动作幅度与运镜呼吸感")
            if short_shots:
                warnings.append(f"以下镜头微动作词偏短（<25 词，易动作不足）：Shot {short_shots}")

    # 5. 若本地已生成首尾帧，校验同一镜首尾帧分辨率是否严格一致
    shot_imgs = task.get("shot_images") or {}
    frames_dir = get_subdir(task_dir, "frames")
    for skey, pair in sorted(shot_imgs.items(), key=lambda kv: int(kv[0]) if kv[0].isdigit() else 999):
        sf_meta = pair.get("sf")
        ef_meta = pair.get("ef")
        if sf_meta and ef_meta:
            sf_p = frames_dir / sf_meta["name"]
            ef_p = frames_dir / ef_meta["name"]
            if sf_p.is_file() and ef_p.is_file():
                sf_res = probe_resolution(sf_p)
                ef_res = probe_resolution(ef_p)
                if sf_res != ef_res:
                    errors.append(f"Shot #{skey} 首尾帧分辨率不一致：首帧 {sf_res[0]}x{sf_res[1]} vs 尾帧 {ef_res[0]}x{ef_res[1]}（送入 Flow 前必须裁切对齐）")

    return {
        "task_id": task["task_id"],
        "title": task["title"],
        "model": task.get("model"),
        "is_kf_track": bool(task.get("is_kf_track")),
        "passed": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
    }


def cmd_check(args: argparse.Namespace) -> None:
    tasks = scan_tasks(only_flow=False, task_id=args.task_id)
    if not tasks:
        print(json.dumps({"status": "error", "message": "未找到可校验的任务"}, ensure_ascii=False))
        sys.exit(1)
    results = [validate_task_analysis(t) for t in tasks]
    failed = [r for r in results if not r["passed"]]
    print(json.dumps({
        "status": "ok" if not failed else "failed",
        "command": "check",
        "checked": len(results),
        "failed_count": len(failed),
        "results": results,
    }, ensure_ascii=False, indent=2))
    if failed:
        sys.exit(1)


def cmd_crop_zoom(args: argparse.Namespace) -> None:
    """裁切法：将首帧按 zoom 倍率中心裁切并 lanczos 放大回严格同分辨率，零漂移生成推近尾帧。"""
    src = Path(args.input).resolve()
    if not src.is_file():
        print(json.dumps({"status": "error", "message": f"未找到输入图片: {src}"}, ensure_ascii=False))
        sys.exit(1)
    zoom = float(args.zoom)
    if zoom <= 1.0 or zoom > 3.0:
        print(json.dumps({"status": "error", "message": "zoom 必须在 (1.0, 3.0] 范围内，建议 1.12–1.35"}, ensure_ascii=False))
        sys.exit(1)
    w, h = probe_resolution(src)
    crop_w = max(16, int(round(w / zoom)) // 2 * 2)
    crop_h = max(16, int(round(h / zoom)) // 2 * 2)
    cx = min(1.0, max(0.0, float(args.cx)))
    cy = min(1.0, max(0.0, float(args.cy)))
    x = max(0, min(w - crop_w, int(round(w * cx - crop_w / 2))))
    y = max(0, min(h - crop_h, int(round(h * cy - crop_h / 2))))
    out = Path(args.output).resolve() if args.output else src.with_name(src.stem.replace("_sf", "_ef") + src.suffix)
    out.parent.mkdir(parents=True, exist_ok=True)
    vf = f"crop={crop_w}:{crop_h}:{x}:{y},scale={w}:{h}:flags=lanczos"
    cmd = ["ffmpeg", "-y", "-i", str(src), "-vf", vf, "-frames:v", "1", str(out)]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0 or not out.is_file():
        print(json.dumps({"status": "error", "message": proc.stderr[-500:]}, ensure_ascii=False))
        sys.exit(1)
    out_w, out_h = probe_resolution(out)
    print(json.dumps({
        "status": "ok",
        "command": "crop-zoom",
        "input": str(src),
        "output": str(out),
        "resolution": f"{out_w}x{out_h}",
        "zoom": zoom,
        "crop_box": {"x": x, "y": y, "w": crop_w, "h": crop_h},
    }, ensure_ascii=False, indent=2))


def cmd_bible(args: argparse.Namespace) -> None:
    """从 analysis.md 自动提炼精简 character.md（角色外观 + 道具英文锚点 + 全片光线色表），防并行生图与盲审指令稀释。"""
    tasks = scan_tasks(only_flow=False, task_id=args.task_id)
    if not tasks:
        print(json.dumps({"status": "error", "message": "未找到目标任务"}, ensure_ascii=False))
        sys.exit(1)
    generated_files: list[str] = []
    for t in tasks:
        task_dir = resolve_task_dir(t["task_id"]) or (DATA_DIR / t["task_id"])
        analysis_path = task_dir / "analysis.md"
        raw = analysis_path.read_text(encoding="utf-8", errors="replace")
        sec2 = extract_section(raw, 2, 3)
        sec4 = extract_section(raw, 4, 5)
        m_light = re.search(r"全片锁死光线词[：:]\s*`([^`]+)`", sec4)
        light_anchor = m_light.group(1).strip() if m_light else ""
        lines = [
            f"# Character & Asset Bible -- {t['title']} ({t['task_id']})",
            "",
            "> 本文件由 `flow_workbench.py bible` 自动提炼，专供并行生图 Agent 与盲审 Subagent 读取（最小上下文，防指令稀释）。",
            "",
        ]
        if light_anchor:
            lines.extend(["## 全片统一光线与色表锚点", f"`{light_anchor}`", ""])
        lines.append("## 固定角色与道具锚点（垫图基准）")
        for r in t.get("refs") or []:
            lines.append(f"- **垫图 {r['index']}（{r['title']}）**：{r.get('cn') or ''}")
            lines.append(f"  - EN: `{r['prompt']}`")
        # 若第 2 节包含「精细特征拆解」则摘出核心行
        m_feat = re.search(r"-\s*精细特征拆解[：:]\s*\n((?:\s+-\s+.*\n)+)", sec2)
        if m_feat:
            lines.extend(["", "## 人物精细特征锚点", m_feat.group(1).rstrip()])
        out_path = task_dir / "character.md"
        out_path.write_text("\n".join(lines).strip() + "\n", encoding="utf-8")
        generated_files.append(str(out_path))
    print(json.dumps({"status": "ok", "command": "bible", "files": generated_files}, ensure_ascii=False, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description="Google Flow / Muse 清晰大字双语画布工作台")
    sub = parser.add_subparsers(dest="cmd")

    p_build = sub.add_parser("build", help="生成本地交互式 HTML 画布工作台")
    p_build.add_argument("--task-id", help="仅导出指定任务 ID")
    p_build.add_argument("--all", action="store_true", help="包含 Muse 与其他模型任务（默认仅 Google Flow）")
    p_build.add_argument("--output", default=str(DEFAULT_HTML_OUT), help="输出 HTML 路径")
    p_build.add_argument("--open", action="store_true", help="生成后自动启动本地合片服务并用默认浏览器打开")
    p_build.add_argument("--no-server", action="store_true", help="仅生成静态 HTML，不启动后台合片服务")

    p_serve = sub.add_parser("serve", help="启动本地轻量合片微服务端")
    p_serve.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    p_serve.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"监听端口（默认 {DEFAULT_PORT}）")
    p_serve.add_argument("--open", action="store_true", help="启动后自动在浏览器打开")

    p_list = sub.add_parser("list", help="列出所有已反推任务")
    p_list.add_argument("--task-id", help="仅查看指定任务 ID")
    p_list.add_argument("--all", action="store_true", help="包含 Muse 与其他模型任务")
    p_list.add_argument("--json", action="store_true", help="以 JSON 格式输出")

    p_check = sub.add_parser("check", help="对 analysis.md 及本地首尾帧执行确定性硬校验")
    p_check.add_argument("--task-id", help="仅校验指定任务 ID（省略则校验全部任务）")

    p_cz = sub.add_parser("crop-zoom", help="裁切法：将首帧按倍率裁切并无损放大回同分辨率生成推近尾帧")
    p_cz.add_argument("--input", required=True, help="源首帧图片路径")
    p_cz.add_argument("--output", help="输出尾帧路径（默认把 _sf 替换为 _ef）")
    p_cz.add_argument("--zoom", type=float, default=1.18, help="推近倍率（默认 1.18，范围 1.0–3.0）")
    p_cz.add_argument("--cx", type=float, default=0.5, help="裁切中心 X 比例（0–1，默认 0.5）")
    p_cz.add_argument("--cy", type=float, default=0.5, help="裁切中心 Y 比例（0–1，默认 0.5）")

    p_bible = sub.add_parser("bible", help="从 analysis.md 提炼极简 character.md 供并行生图与盲审使用")
    p_bible.add_argument("--task-id", help="指定任务 ID（省略则处理全部任务）")

    p_copy = sub.add_parser("copy", help="将指定任务的垫图词或 Clip/Shot 写入剪贴板")
    p_copy.add_argument("--task-id", required=True, help="Notion 页面任务 ID")
    p_copy.add_argument("--clip", type=int, default=1, help="0=第1张垫图词，1..N=第 N 条 Clip/Shot 提示词")
    p_copy.add_argument("--ref", type=int, help="直接复制第 N 张垫图词（1..6）")
    p_copy.add_argument("--part", choices=["mv", "kf", "ef"], default="mv", help="精品轨 Shot 复制部分：kf=①首帧图词，ef=②尾帧图词，mv=③微动作词")

    p_lf = sub.add_parser("lastframe", help="抽取视频结尾干净帧 PNG，直接拖进 Flow「帧」续写下一段")
    p_lf.add_argument("--video", required=True, help="源 MP4 视频路径")
    p_lf.add_argument("--at", type=float, help="指定精确抽取秒数（如 5.5）")
    p_lf.add_argument("--offset-end", type=float, default=0.3, help="默认距结尾倒数秒数（默认 0.3s 避开最末畸变帧）")
    p_lf.add_argument("--output", help="自定义输出 PNG 路径")
    p_lf.add_argument("--open", action="store_true", help="抽取后打开输出所在文件夹")

    p_concat = sub.add_parser("concat", help="拼接多段 Flow Clip 并自动出 6 帧质检图")
    p_concat.add_argument("--task-id", required=True, help="Notion 页面任务 ID")
    p_concat.add_argument("--pattern", default="*.mp4", help="匹配分段视频的通配符（默认 *.mp4）")
    p_concat.add_argument("--sort", choices=["name", "mtime"], default="name", help="多段排序方式：name=按文件名，mtime=按下载修改时间")
    p_concat.add_argument("--fps", type=int, default=24, help="拼接统一帧率（默认 24）")
    p_concat.add_argument("--trim-start", type=float, default=0.0, help="每段开头裁切秒数（默认 0）")
    p_concat.add_argument("--trim-end", type=float, default=0.0, help="每段结尾裁切秒数（默认 0）")
    p_concat.add_argument("--auto-trim", action="store_true", help="按 analysis.md 中各 Shot/Clip 标注的精确原片时长自动裁切多余尾巴再拼接")
    p_concat.add_argument("--cuts", help="逐镜掐头去尾黄金区间，逗号分隔如 '0.4-2.0,0.3-1.7,-'")
    p_concat.add_argument("--audio-fade", type=float, default=0.12, help="每段首尾短音频淡入淡出秒数（默认 0.12s）")
    p_concat.add_argument("--bgm", help="可选：铺底背景音乐或原片视频路径")
    p_concat.add_argument("--bgm-volume", type=float, default=0.25, help="BGM 混音音量（默认 0.25）")
    p_concat.add_argument("--output", help="自定义拼接输出路径")
    p_concat.add_argument("--skip-qc", action="store_true", help="仅拼接，不自动跑 6 帧对比质检")

    args = parser.parse_args()
    if args.cmd == "list":
        cmd_list(args)
    elif args.cmd == "check":
        cmd_check(args)
    elif args.cmd == "crop-zoom":
        cmd_crop_zoom(args)
    elif args.cmd == "bible":
        cmd_bible(args)
    elif args.cmd == "copy":
        cmd_copy(args)
    elif args.cmd == "lastframe":
        cmd_lastframe(args)
    elif args.cmd == "concat":
        cmd_concat(args)
    elif args.cmd == "serve":
        cmd_serve(args)
    else:
        if args.cmd is None:
            args = p_build.parse_args([])
        cmd_build(args)


if __name__ == "__main__":
    main()
