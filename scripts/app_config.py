#!/usr/bin/env python
"""配置加载、密钥脱敏与本机环境自检。

用法：
    python scripts/app_config.py doctor [--strict]
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PORT = 8765
DEFAULT_APP_MODE = "semi"
VALID_APP_MODES = ("sandbox", "semi", "api")
DEFAULT_DEEPSEEK_BASE_URL = "https://api.deepseek.com"
DEFAULT_DEEPSEEK_MODEL = "deepseek-chat"
ENV_FILE_NAME = ".env"

_KEY_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_DOUBLE_QUOTE_ESCAPES = {
    "n": "\n",
    "t": "\t",
    "r": "\r",
    '"': '"',
    "\\": "\\",
}


@dataclass
class AppConfig:
    """工作台运行配置（已合并环境变量、.env 与默认值）。"""

    project_root: Path
    data_dir: Path
    port: int
    app_mode: str
    ffmpeg_bin: str
    ffprobe_bin: str
    codex_cli_bin: str
    notion_data_source_id: str
    deepseek_api_key: str
    deepseek_base_url: str
    deepseek_model: str
    gemini_api_key: str
    browser_bin: str | None


def _strip_inline_comment(raw: str) -> str:
    """去掉引号外的行尾注释（# 前必须是行首或空白）。"""
    quote: str | None = None
    index = 0
    while index < len(raw):
        char = raw[index]
        if quote is not None:
            if char == "\\" and quote == '"':
                index += 2
                continue
            if char == quote:
                quote = None
        elif char in ("'", '"'):
            quote = char
        elif char == "#" and (index == 0 or raw[index - 1].isspace()):
            return raw[:index]
        index += 1
    return raw


def _unescape_double_quoted(text: str) -> str:
    """仅展开常见的双引号转义，避免误伤中文路径。"""
    result: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char == "\\" and index + 1 < len(text) and text[index + 1] in _DOUBLE_QUOTE_ESCAPES:
            result.append(_DOUBLE_QUOTE_ESCAPES[text[index + 1]])
            index += 2
        else:
            result.append(char)
            index += 1
    return "".join(result)


def _parse_value(raw: str) -> str:
    value = _strip_inline_comment(raw).strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        inner = value[1:-1]
        return _unescape_double_quoted(inner) if value[0] == '"' else inner
    return value


def load_env_file(path: Path) -> dict[str, str]:
    """解析 KEY=VALUE 格式的 .env 文件；文件不存在时返回空字典。"""
    env_path = Path(path)
    if not env_path.is_file():
        return {}

    values: dict[str, str] = {}
    try:
        content = env_path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError as exc:
        print(f"警告：读取配置文件失败（{env_path}）：{exc}", file=sys.stderr)
        return {}

    for line in content.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        if "=" not in line:
            continue
        key, raw_value = line.split("=", 1)
        key = key.strip()
        if not _KEY_PATTERN.match(key):
            continue
        values[key] = _parse_value(raw_value)
    return values


def _warn(message: str) -> None:
    print(f"警告：{message}", file=sys.stderr)


def load_config(root: Path | None = None) -> AppConfig:
    """读取项目配置；已存在的环境变量优先于 .env 文件。"""
    root_path = (Path(root).expanduser() if root is not None else PROJECT_ROOT).resolve()
    file_values = load_env_file(root_path / ENV_FILE_NAME)

    def get(key: str, default: str = "") -> str:
        env_value = os.environ.get(key, "")
        if env_value.strip():
            return env_value.strip()
        file_value = file_values.get(key, "")
        if file_value.strip():
            return file_value.strip()
        return default

    raw_port = get("WORKBENCH_PORT", str(DEFAULT_PORT))
    try:
        port = int(raw_port)
        if not 1 <= port <= 65535:
            raise ValueError("端口超出 1-65535")
    except (TypeError, ValueError):
        _warn(f"WORKBENCH_PORT={raw_port!r} 非法，回退 {DEFAULT_PORT}")
        port = DEFAULT_PORT

    raw_mode = get("APP_MODE", DEFAULT_APP_MODE).lower()
    if raw_mode not in VALID_APP_MODES:
        _warn(f"APP_MODE={raw_mode!r} 非法，回退 {DEFAULT_APP_MODE}")
        app_mode = DEFAULT_APP_MODE
    else:
        app_mode = raw_mode

    raw_data_dir = get("DATA_DIR")
    if raw_data_dir:
        data_dir = Path(raw_data_dir).expanduser()
        if not data_dir.is_absolute():
            data_dir = root_path / data_dir
        data_dir = data_dir.resolve()
    else:
        data_dir = root_path / "data"

    browser_bin = get("BROWSER_BIN")

    return AppConfig(
        project_root=root_path,
        data_dir=data_dir,
        port=port,
        app_mode=app_mode,
        ffmpeg_bin=get("FFMPEG_BIN", "ffmpeg"),
        ffprobe_bin=get("FFPROBE_BIN", "ffprobe"),
        codex_cli_bin=get("CODEX_CLI_BIN"),
        notion_data_source_id=get("NOTION_DATA_SOURCE_ID"),
        deepseek_api_key=get("DEEPSEEK_API_KEY"),
        deepseek_base_url=get("DEEPSEEK_BASE_URL", DEFAULT_DEEPSEEK_BASE_URL)
        or DEFAULT_DEEPSEEK_BASE_URL,
        deepseek_model=get("DEEPSEEK_MODEL", DEFAULT_DEEPSEEK_MODEL) or DEFAULT_DEEPSEEK_MODEL,
        gemini_api_key=get("GEMINI_API_KEY"),
        browser_bin=browser_bin or None,
    )


def mask_secret(value: str) -> str:
    """密钥脱敏：保留前 3 位与后 4 位，其余以 **** 代替。"""
    if not value:
        return ""
    if len(value) <= 8:
        return "****"
    return f"{value[:3]}****{value[-4:]}"


def _resolve_bin(bin_name: str) -> str | None:
    """把命令名或路径解析为可执行文件；找不到返回 None。"""
    if not bin_name:
        return None
    candidate = Path(bin_name).expanduser()
    if candidate.is_file():
        return str(candidate)
    return shutil.which(bin_name)


def _probe_filters(ffmpeg_path: str, timeout: float = 20.0) -> tuple[bool, bool]:
    """返回 (ffmpeg 可执行, 是否包含 subtitles/libass 滤镜)。"""
    try:
        completed = subprocess.run(
            [ffmpeg_path, "-hide_banner", "-filters"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return False, False
    output = f"{completed.stdout or ''}\n{completed.stderr or ''}"
    return completed.returncode == 0, "subtitles" in output


def _count_fonts(fonts_dir: Path) -> int:
    if not fonts_dir.is_dir():
        return 0
    return sum(1 for item in fonts_dir.iterdir() if item.is_file() and item.suffix.lower() in (".ttf", ".otf", ".ttc"))


def _detect_browser(cfg: AppConfig) -> str | None:
    try:
        from launch_app import find_browser

        return find_browser(cfg)
    except Exception:
        return None


def run_doctor(strict: bool = False, root: Path | None = None) -> int:
    """打印本机环境自检报告，返回进程退出码。"""
    cfg = load_config(root)
    env_path = cfg.project_root / ENV_FILE_NAME

    print("== 爆款复刻工作台 · 环境自检 ==")
    print(f"项目根：{cfg.project_root}")
    print(f"配置文件：{env_path}（{'存在' if env_path.is_file() else '未找到，使用环境变量与默认值'}）")
    print(f"运行模式：{cfg.app_mode}    端口：{cfg.port}")

    python_ok = sys.version_info >= (3, 10)
    version_text = ".".join(str(part) for part in sys.version_info[:3])
    print(f"Python：{version_text}（{'满足 >=3.10' if python_ok else '需要 >=3.10'}）")

    ffmpeg_path = _resolve_bin(cfg.ffmpeg_bin)
    ffprobe_path = _resolve_bin(cfg.ffprobe_bin)
    ffmpeg_ok = ffmpeg_path is not None
    ffprobe_ok = ffprobe_path is not None
    subtitles_ok = False
    if ffmpeg_ok:
        ffmpeg_ok, subtitles_ok = _probe_filters(ffmpeg_path)  # type: ignore[arg-type]
    print(f"ffmpeg：{ffmpeg_path or '未找到'}{'  [通过]' if ffmpeg_ok else '  [缺失]'}")
    print(f"ffprobe：{ffprobe_path or '未找到'}{'  [通过]' if ffprobe_ok else '  [缺失]'}")
    print(f"libass 字幕滤镜：{'可用' if subtitles_ok else '不可用'}{'  [通过]' if subtitles_ok else '  [缺失]'}")

    fonts_dir = cfg.project_root / "assets" / "fonts"
    font_count = _count_fonts(fonts_dir)
    fonts_hint = "（可运行 subtitle_artist.py fetch-fonts 下载）" if font_count == 0 else ""
    print(f"字体目录：{fonts_dir}（{font_count} 个字体文件）{fonts_hint}")

    browser = _detect_browser(cfg)
    print(f"浏览器：{browser or '未找到（将回退系统默认浏览器）'}")

    key_items = (
        ("DeepSeek Key", cfg.deepseek_api_key),
        ("Gemini Key", cfg.gemini_api_key),
        ("Notion 数据源", cfg.notion_data_source_id),
    )
    for label, value in key_items:
        print(f"{label}：{mask_secret(value) if value else '（未配置）'}")

    required_ok = ffmpeg_ok and ffprobe_ok and subtitles_ok
    if strict and not required_ok:
        print("严格模式：ffmpeg / ffprobe / libass 存在缺失，退出码 1。", file=sys.stderr)
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="工作台配置与运行环境自检工具")
    subparsers = parser.add_subparsers(dest="command", required=True)
    doctor_parser = subparsers.add_parser("doctor", help="检查 Python、ffmpeg、字体、浏览器与密钥配置")
    doctor_parser.add_argument(
        "--strict",
        action="store_true",
        help="必需项（ffmpeg / ffprobe / libass）缺失时返回退出码 1",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "doctor":
        return run_doctor(strict=args.strict)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
