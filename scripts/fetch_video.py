#!/usr/bin/env python3
"""
多平台爆款视频链接清洗与采集脚本（Phase 1：X + YouTube 完整支持，抖音/小红书预留 ego-browser 路由）。

用法示例：
  python scripts/fetch_video.py --url "https://x.com/leaf_sanren/status/2118661246434353299" --task-id "demo-x"
  python scripts/fetch_video.py --url "复制打开抖音 https://v.douyin.com/xxxxx/ 看看" --task-id "demo-dy"
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"

MD_LINK_PATTERN = re.compile(r"\[[^\]]*\]\((https?://[^)\s]+)\)", re.IGNORECASE)
URL_PATTERN = re.compile(r"https?://[^\s<>\"'\]\）\），。！？]+", re.IGNORECASE)
X_STATUS_PATTERN = re.compile(
    r"https?://(?:www\.)?(?:x\.com|twitter\.com|fxtwitter\.com|vxtwitter\.com)/([^/]+)/status/(\d+)",
    re.IGNORECASE,
)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def extract_url(raw_text: str) -> str:
    """从可能包含手机分享口令或 Notion Markdown 链接的文本中提取首个合法 URL。"""
    text = raw_text.strip()
    md_match = MD_LINK_PATTERN.search(text)
    if md_match:
        return md_match.group(1).rstrip(".,;:!?)】」》")
    match = URL_PATTERN.search(text)
    if not match:
        raise ValueError(f"未能从输入文本中提取到有效 URL: {raw_text!r}")
    return match.group(0).rstrip(".,;:!?)】」》")


def detect_platform(url: str) -> str:
    host = urllib.parse.urlparse(url).netloc.lower()
    if any(d in host for d in ("x.com", "twitter.com", "fxtwitter.com", "vxtwitter.com", "t.co")):
        return "x"
    if any(d in host for d in ("youtube.com", "youtu.be")):
        return "youtube"
    if any(d in host for d in ("douyin.com", "iesdouyin.com")):
        return "douyin"
    if any(d in host for d in ("xiaohongshu.com", "xhslink.com")):
        return "xiaohongshu"
    return "unknown"


def http_get_json(url: str, timeout: int = 20) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def download_file(url: str, dest: Path, timeout: int = 60) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp, dest.open("wb") as f:
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            f.write(chunk)
    return dest


def fetch_x(url: str, task_dir: Path) -> dict:
    match = X_STATUS_PATTERN.search(url)
    if not match:
        raise ValueError(f"无法解析 X 帖子 ID，请提供标准 status 链接: {url}")

    screen_name, status_id = match.group(1), match.group(2)
    api_url = f"https://api.fxtwitter.com/{screen_name}/status/{status_id}"
    payload = http_get_json(api_url)
    tweet = payload.get("tweet") or {}

    source_dir = task_dir / "01_source"
    source_dir.mkdir(parents=True, exist_ok=True)

    downloaded_videos: list[str] = []
    downloaded_images: list[str] = []

    media = tweet.get("media") or {}
    for idx, vid in enumerate(media.get("videos") or [], start=1):
        vid_url = vid.get("url")
        if vid_url:
            out_path = source_dir / f"video_{idx}.mp4"
            download_file(vid_url, out_path)
            downloaded_videos.append(str(out_path))

    for idx, photo in enumerate(media.get("photos") or [], start=1):
        img_url = photo.get("url")
        if img_url:
            ext = Path(urllib.parse.urlparse(img_url).path).suffix or ".jpg"
            out_path = source_dir / f"image_{idx}{ext}"
            download_file(img_url, out_path)
            downloaded_images.append(str(out_path))

    article = tweet.get("article") or {}
    article_text = ""
    if article:
        blocks = (article.get("content") or {}).get("blocks") or []
        article_text = "\n".join(
            b.get("text", "").strip() for b in blocks if b.get("text", "").strip()
        )

    title = article.get("title") or (tweet.get("text") or "").splitlines()[0][:80] or f"X_{status_id}"

    return {
        "status": "ok",
        "platform": "x",
        "clean_url": f"https://x.com/{screen_name}/status/{status_id}",
        "title": title,
        "author": (tweet.get("author") or {}).get("name") or screen_name,
        "author_handle": screen_name,
        "original_text": tweet.get("text") or "",
        "article_title": article.get("title") or "",
        "article_text": article_text,
        "videos": downloaded_videos,
        "images": downloaded_images,
        "has_video": len(downloaded_videos) > 0,
    }


def fetch_youtube(url: str, task_dir: Path, max_duration: int) -> dict:
    yt_dlp_exe = ROOT_DIR / ".venv" / "Scripts" / "yt-dlp.exe"
    cmd_base = [str(yt_dlp_exe)] if yt_dlp_exe.exists() else [sys.executable, "-m", "yt_dlp"]

    # 先读取元数据，检查时长，避免误下几十分钟长视频
    probe_cmd = cmd_base + ["--dump-single-json", "--no-playlist", url]
    probe = subprocess.run(probe_cmd, capture_output=True, text=True, check=False)
    if probe.returncode != 0:
        raise RuntimeError(f"yt-dlp 读取 YouTube 元数据失败: {probe.stderr.strip()}")

    info = json.loads(probe.stdout)
    duration = info.get("duration") or 0
    if max_duration > 0 and duration > max_duration:
        return {
            "status": "skipped_too_long",
            "platform": "youtube",
            "clean_url": info.get("webpage_url") or url,
            "title": info.get("title") or "YouTube Video",
            "author": info.get("uploader") or "",
            "duration_seconds": duration,
            "reason": f"视频时长 {duration}s 超过上限 {max_duration}s，已拦截（可传 --max-duration 0 强制下载）",
            "videos": [],
            "has_video": False,
        }

    source_dir = task_dir / "01_source"
    source_dir.mkdir(parents=True, exist_ok=True)
    out_template = str(source_dir / "video.%(ext)s")

    dl_cmd = cmd_base + [
        "--no-playlist",
        "-f",
        "bv*[height<=720][ext=mp4]+ba[ext=m4a]/b[height<=720][ext=mp4]/b[height<=720]/b",
        "--merge-output-format",
        "mp4",
        "-o",
        out_template,
        url,
    ]
    dl = subprocess.run(dl_cmd, capture_output=True, text=True, check=False)
    if dl.returncode != 0:
        raise RuntimeError(f"yt-dlp 下载 YouTube 视频失败: {dl.stderr.strip()}")

    videos = [str(p) for p in sorted(source_dir.glob("video.*"))]
    return {
        "status": "ok",
        "platform": "youtube",
        "clean_url": info.get("webpage_url") or url,
        "title": info.get("title") or "YouTube Video",
        "author": info.get("uploader") or "",
        "duration_seconds": duration,
        "original_text": info.get("description") or "",
        "videos": videos,
        "has_video": len(videos) > 0,
    }


def make_task_id(raw_id: str | None) -> str:
    if raw_id:
        safe = re.sub(r"[^a-zA-Z0-9_\-\u4e00-\u9fff]+", "_", raw_id).strip("_")
        if safe:
            return safe
    return datetime.now(timezone.utc).strftime("task_%Y%m%d_%H%M%S")


def make_readable_dirname(title: str, raw_id: str) -> str:
    """将冗长 32 位 ID 与标题组合为可读短目录名：<中文/英文简称>_<尾6位ID>。"""
    cleaned = re.sub(r"#\S+", "", title or "").strip()
    cleaned = re.sub(r"^AIGC创意短片[｜|—\-\s]*", "", cleaned)
    cleaned = re.sub(r"^创意AI短片[\s—\-｜|]*", "", cleaned)
    cleaned = re.sub(r'[\\/:*?"<>|！!？?，,。.\[\]【】()（）…\s]+', "", cleaned)
    short_title = cleaned[:12] or "未命名"
    short_id = re.sub(r"[^a-zA-Z0-9]", "", raw_id)[-6:] or "000000"
    return f"{short_title}_{short_id}"


def find_existing_task_dir(raw_id: str) -> Path | None:
    if not raw_id or not DATA_DIR.is_dir():
        return None
    direct = DATA_DIR / raw_id
    if direct.is_dir():
        return direct
    suffix = f"_{raw_id[-6:]}" if len(raw_id) >= 6 else ""
    for entry in sorted(DATA_DIR.iterdir()):
        if not entry.is_dir() or entry.name.startswith(".") or entry.name in ("icons", "qc_inbox", "_pipeline_runs"):
            continue
        meta_path = entry / "meta.json"
        if meta_path.is_file():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                if meta.get("notion_page_id") == raw_id or meta.get("task_id") == raw_id:
                    return entry
            except Exception:
                pass
        if suffix and entry.name.endswith(suffix):
            return entry
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description="多平台爆款视频链接清洗与采集工具")
    parser.add_argument("--url", required=True, help="原始链接或手机复制的完整分享文本")
    parser.add_argument("--task-id", default=None, help="任务 ID（建议传 Notion page id，自动复用或转为 <片名>_<尾6位ID> 目录）")
    parser.add_argument("--title", default=None, help="可选中文片名简称（用于生成可读目录名）")
    parser.add_argument("--max-duration", type=int, default=180, help="YouTube 最大允许时长（秒），0 表示不限制")
    parser.add_argument("--parse-only", action="store_true", help="仅清洗链接并识别平台，不执行下载")
    args = parser.parse_args()

    clean_url = extract_url(args.url)
    platform = detect_platform(clean_url)

    if args.parse_only:
        print(json.dumps({"clean_url": clean_url, "platform": platform}, ensure_ascii=False, indent=2))
        return 0

    raw_task_id = make_task_id(args.task_id)
    is_notion_id = bool(re.fullmatch(r"[0-9a-fA-F]{32}", raw_task_id))
    existing = find_existing_task_dir(raw_task_id)
    if existing:
        task_dir = existing
    elif args.title:
        task_dir = DATA_DIR / make_readable_dirname(args.title, raw_task_id)
    else:
        task_dir = DATA_DIR / raw_task_id
    task_dir.mkdir(parents=True, exist_ok=True)

    if platform == "x":
        result = fetch_x(clean_url, task_dir)
    elif platform == "youtube":
        result = fetch_youtube(clean_url, task_dir, args.max_duration)
    elif platform in ("douyin", "xiaohongshu"):
        result = {
            "status": "requires_ego_browser",
            "platform": platform,
            "clean_url": clean_url,
            "reason": "抖音与小红书将在 Phase 2 通过 ego-browser 独立 Space 复用登录态提取视频与原文",
            "videos": [],
            "has_video": False,
        }
    else:
        result = {
            "status": "unsupported_platform",
            "platform": platform,
            "clean_url": clean_url,
            "reason": f"暂不支持的平台链接: {clean_url}",
            "videos": [],
            "has_video": False,
        }

    # 若新建时仅给了 32 位 Notion ID 且抓到了标题，自动重命名为 <片名简称>_<尾6位ID>
    if not existing and is_notion_id and not args.title and result.get("title"):
        readable = DATA_DIR / make_readable_dirname(str(result["title"]), raw_task_id)
        if readable != task_dir and not readable.exists():
            old_prefix = str(task_dir)
            task_dir.rename(readable)
            task_dir = readable
            new_prefix = str(task_dir)
            result["videos"] = [v.replace(old_prefix, new_prefix) for v in result.get("videos") or []]
            if result.get("images"):
                result["images"] = [v.replace(old_prefix, new_prefix) for v in result["images"]]

    result["task_id"] = task_dir.name
    if is_notion_id:
        result["notion_page_id"] = raw_task_id
    result["task_dir"] = str(task_dir)
    result["fetched_at_utc"] = datetime.now(timezone.utc).isoformat()

    meta_path = task_dir / "meta.json"
    meta_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(1)
