#!/usr/bin/env python3
"""
东南亚镜头语言故事字幕引擎（零第三方依赖，依赖本机 ffmpeg / ffprobe / libass）。

功能：
  1. 读取双语/多语故事字幕模板并做硬校验（4–6 条、时间递增不重叠、语种齐全、title 收尾）。
  2. 生成「奶白正文 + 双层柔影 + 英文小字距副行」的 ASS 字幕（editorial_soft 预设）。
  3. 用 ffmpeg subtitles + fontsdir 真实烧录到视频（音频直通）。
  4. 从 google/fonts 官方仓库下载 OFL 字体（Noto Serif SC 体积大，默认不下载）。
  5. 可选调用 DeepSeek 生成分镜字幕；无 Key / 网络失败 / 校验失败一律回退内置模板。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_TEMPLATE = PROJECT_ROOT / "assets" / "subtitles" / "taofeng_haifeng.json"
DEFAULT_FONTS_DIR = PROJECT_ROOT / "assets" / "fonts"

# 主行字体映射：语种 -> (首选字体, 回退提示)。ASS 只能声明一个字体名，
# 选不到时由 libass/fontconfig 走系统回退；保留回退名用于打印诊断。
FONT_MAP: dict[str, tuple[str, ...]] = {
    "zh": ("Noto Serif SC", "SimSun", "Songti SC"),
    "th": ("Noto Serif Thai",),
    "vi": ("Be Vietnam Pro",),
    "id": ("Cormorant Garamond",),
}
EN_FONT = "Cormorant Garamond"

GOOGLE_FONTS_RAW = "https://raw.githubusercontent.com/google/fonts/main/ofl"
# 每个字体给出候选文件名，逐个探测，命中第一个可用的（仓库可能用可变字体或静态字体命名）。
FONT_CANDIDATES: dict[str, list[str]] = {
    "Cormorant Garamond": [
        "cormorantgaramond/CormorantGaramond%5Bwght%5D.ttf",
        "cormorantgaramond/CormorantGaramond-Regular.ttf",
    ],
    "Be Vietnam Pro": [
        "bevietnampro/BeVietnamPro-Regular.ttf",
        "bevietnampro/BeVietnamPro%5Bwght%5D.ttf",
    ],
    "Noto Serif Thai": [
        "notoserifthai/NotoSerifThai%5Bwdth,wght%5D.ttf",
        "notoserifthai/NotoSerifThai%5Bwght%5D.ttf",
        "notoserifthai/NotoSerifThai-Regular.ttf",
    ],
    "Noto Serif SC": [
        "notoserifsc/NotoSerifSC%5Bwght%5D.ttf",
        "notoserifsc/NotoSerifSC-Regular.ttf",
    ],
}
CJK_FONTS = {"Noto Serif SC"}


# ---------------------------------------------------------------------------
# 模板与校验
# ---------------------------------------------------------------------------

def load_template(path: Path | str) -> dict:
    """读取 UTF-8 JSON 模板，返回原始字典。"""
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def validate_cues(cues: list[dict], langs: list[str]) -> list[str]:
    """校验分镜字幕，返回错误列表；空列表表示通过。"""
    errors: list[str] = []
    if not isinstance(cues, list):
        return ["cues 必须是列表"]
    n = len(cues)
    if n < 4 or n > 6:
        errors.append(f"镜头数量需为 4–6 条，当前 {n} 条")

    required = list(dict.fromkeys([*langs, "en"]))
    prev_end = None
    title_indexes: list[int] = []
    for i, cue in enumerate(cues):
        tag = f"第 {i + 1} 条"
        if not isinstance(cue, dict):
            errors.append(f"{tag}不是对象")
            continue
        start, end = cue.get("start"), cue.get("end")
        if not isinstance(start, (int, float)) or not isinstance(end, (int, float)):
            errors.append(f"{tag} start/end 必须是数字")
            continue
        if start < 0 or end <= start:
            errors.append(f"{tag}时间无效：{start}–{end}")
        if prev_end is not None and start < prev_end:
            errors.append(f"{tag}与前一条重叠：{start} < {prev_end}")
        prev_end = max(prev_end, end) if prev_end is not None else end

        kind = cue.get("kind", "line")
        if kind not in ("line", "title"):
            errors.append(f"{tag}kind 非法：{kind}")
        if kind == "title":
            title_indexes.append(i)

        text = cue.get("text")
        if not isinstance(text, dict):
            errors.append(f"{tag}缺少 text 对象")
            continue
        for lang in required:
            value = text.get(lang)
            if not isinstance(value, str) or not value.strip():
                errors.append(f"{tag}缺少语种 {lang}")

    if len(title_indexes) > 1:
        errors.append(f"title 至多 1 条，当前 {len(title_indexes)} 条")
    if title_indexes and title_indexes[-1] != n - 1:
        errors.append("title 必须是最后一条")
    return errors


# ---------------------------------------------------------------------------
# ASS 生成
# ---------------------------------------------------------------------------

def _ass_color(hex_rgb: str, alpha: int = 0) -> str:
    """#RRGGBB -> ASS &HAABBGGRR。"""
    value = hex_rgb.lstrip("#")
    r, g, b = value[0:2], value[2:4], value[4:6]
    return f"&H{alpha:02X}{b}{g}{r}".upper()


def _ass_time(seconds: float) -> str:
    cs = int(round(float(seconds) * 100))
    h, rem = divmod(cs, 360000)
    m, rem = divmod(rem, 6000)
    s, cs = divmod(rem, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _escape_text(text: str) -> str:
    """转义 ASS 正文中的花括号与换行，防止注入样式标签。"""
    return (
        str(text)
        .replace("{", "\\{")
        .replace("}", "\\}")
        .replace("\r\n", "\\N")
        .replace("\n", "\\N")
    )


def _font_for(lang: str) -> str:
    return FONT_MAP.get(lang, FONT_MAP["zh"])[0]


def build_ass(
    cues: list[dict],
    lang: str,
    width: int,
    height: int,
    preset: str = "editorial_soft",
) -> str:
    """按 editorial_soft 预设生成 ASS：双层柔影、奶白正文、英文宽字距副行。"""
    if preset != "editorial_soft":
        raise ValueError(f"未知预设：{preset}")
    width, height = int(width), int(height)
    if width <= 0 or height <= 0:
        raise ValueError("视频分辨率必须为正数")

    portrait = height >= width
    main_size = int(round((0.040 if portrait else 0.055) * height))
    en_size = max(1, int(round(main_size * 0.55)))
    en_spacing = max(1, int(round(en_size * 0.18)))
    title_size = int(round(main_size * 2))
    margin_v = int(round(0.12 * height))
    shadow_offset = max(1, int(round(0.004 * height)))
    main_font = _font_for(lang)
    title_font = main_font

    main_color = _ass_color("#F7F4EB", 0x00)
    shadow_color = _ass_color("#000000", 0x99)
    outline_color = _ass_color("#000000", 0xFF)
    back_color = _ass_color("#000000", 0xFF)

    style_fmt = (
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
        "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding"
    )

    def style(name: str, font: str, size: int, colour: str, align: int, margin: int) -> str:
        # Outline=0，柔影由双层 Layer + \blur 实现。
        return (
            f"Style: {name},{font},{size},{colour},{colour},{outline_color},"
            f"{back_color},0,0,0,0,100,100,0,0,1,0,0,{align},60,60,{margin},1"
        )

    styles = [
        style("Main", main_font, main_size, main_color, 2, margin_v),
        style("Shadow", main_font, main_size, shadow_color, 2, margin_v),
        style("TitleMain", title_font, title_size, main_color, 5, 0),
        style("TitleShadow", title_font, title_size, shadow_color, 5, 0),
    ]

    header = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {width}",
        f"PlayResY: {height}",
        "WrapStyle: 0",
        "ScaledBorderAndShadow: yes",
        "YCbCr Matrix: TV.709",
        "",
        "[V4+ Styles]",
        style_fmt,
        *styles,
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]

    def body(cue: dict, *, title: bool, shadow: bool) -> str:
        zh_text = cue["text"][lang]
        en_text = cue["text"]["en"].upper()
        en_override = (
            f"{{\\fn{EN_FONT}\\fs{en_size}\\fsp{en_spacing}\\alpha&H40&}}"
        )
        payload = f"{_escape_text(zh_text)}\\N{en_override}{_escape_text(en_text)}"
        if title:
            if shadow:
                return (
                    f"{{\\an5\\pos({width // 2},{height // 2 + shadow_offset})"
                    f"\\blur6\\fad(900,1400)}}{payload}"
                )
            return f"{{\\an5\\fad(900,1400)}}{payload}"
        if shadow:
            return (
                f"{{\\an2\\pos({width // 2},{height - margin_v + shadow_offset})"
                f"\\blur6\\fad(600,600)}}{payload}"
            )
        return f"{{\\an2\\pos({width // 2},{height - margin_v})\\fad(600,600)}}{payload}"

    events: list[str] = []
    for cue in cues:
        title = cue.get("kind") == "title"
        start, end = _ass_time(cue["start"]), _ass_time(cue["end"])
        events.append(
            f"Dialogue: 0,{start},{end},"
            f"{'TitleShadow' if title else 'Shadow'},,0,0,0,,{body(cue, title=title, shadow=True)}"
        )
        events.append(
            f"Dialogue: 1,{start},{end},"
            f"{'TitleMain' if title else 'Main'},,0,0,0,,{body(cue, title=title, shadow=False)}"
        )

    return "\n".join([*header, *events]) + "\n"


def escape_filter_path(path: Path | str) -> str:
    """转成 ffmpeg 滤镜参数安全路径。

    ffmpeg 会对滤镜参数做两级解析（filtergraph 层 + 滤镜自身选项层），
    实测（ffmpeg 8.1.1 / Windows）需要：``:`` -> ``\\\\:``、``'`` -> ``\\\\\\'``。
    路径统一用正斜杠；含中文与空格的路径可不加外层引号直接使用。
    """
    text = str(path).replace("\\", "/")
    text = text.replace(":", r"\\:")
    text = text.replace("'", r"\\\'")
    return text


# ---------------------------------------------------------------------------
# ffprobe / ffmpeg
# ---------------------------------------------------------------------------

def _run(cmd: list[str], *, binary_hint: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(f"找不到 {binary_hint}，请先安装并加入 PATH") from exc


def probe_size(video: Path | str) -> tuple[int, int]:
    """用 ffprobe 读取视频首条视频流的 (width, height)。"""
    ffprobe = os.environ.get("FFPROBE_BIN", "ffprobe")
    proc = _run(
        [
            ffprobe,
            "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "stream=width,height",
            "-of", "csv=p=0:s=x",
            str(video),
        ],
        binary_hint="ffprobe",
    )
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe 读取分辨率失败：{proc.stderr.strip()}")
    token = proc.stdout.strip().splitlines()[0] if proc.stdout.strip() else ""
    try:
        w_str, h_str = token.split("x")[:2]
        width, height = int(w_str), int(h_str)
    except (ValueError, IndexError) as exc:
        raise RuntimeError(f"无法解析 ffprobe 输出：{token!r}") from exc
    if width <= 0 or height <= 0:
        raise RuntimeError(f"视频分辨率无效：{width}x{height}")
    return width, height


def burn(
    video: Path | str,
    ass_path: Path | str,
    output: Path | str,
    fonts_dir: Path | str | None = None,
) -> Path:
    """把 ASS 真实烧录进视频（音频直通，libx264 crf 18），返回输出路径。"""
    video, ass_path, output = Path(video), Path(ass_path), Path(output)
    if not video.is_file():
        raise FileNotFoundError(f"视频不存在：{video}")
    if not ass_path.is_file():
        raise FileNotFoundError(f"字幕不存在：{ass_path}")
    output.parent.mkdir(parents=True, exist_ok=True)

    subtitles = f"subtitles={escape_filter_path(ass_path)}"
    if fonts_dir:
        subtitles += f":fontsdir={escape_filter_path(fonts_dir)}"

    ffmpeg = os.environ.get("FFMPEG_BIN", "ffmpeg")
    proc = _run(
        [
            ffmpeg, "-y", "-v", "error",
            "-i", str(video),
            "-vf", subtitles,
            "-c:a", "copy",
            "-c:v", "libx264", "-crf", "18", "-preset", "medium",
            "-pix_fmt", "yuv420p",
            str(output),
        ],
        binary_hint="ffmpeg",
    )
    if proc.returncode != 0:
        tail = (proc.stderr or "").strip()[-2000:]
        raise RuntimeError(f"ffmpeg 烧录失败（退出码 {proc.returncode}）：\n{tail}")
    return output


# ---------------------------------------------------------------------------
# 字体下载
# ---------------------------------------------------------------------------

def _head_ok(url: str) -> bool:
    req = urllib.request.Request(url, method="HEAD")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return getattr(resp, "status", 200) == 200
    except (urllib.error.URLError, urllib.error.HTTPError, OSError):
        return False


def fetch_fonts(dest: Path | str, with_cjk: bool = False) -> list[Path]:
    """从 google/fonts 的 ofl/ 目录下载 OFL 字体；已存在则跳过。"""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    wanted = [name for name in FONT_CANDIDATES if with_cjk or name not in CJK_FONTS]
    saved: list[Path] = []

    for family in wanted:
        existing = [
            dest / urllib.parse.unquote(rel.rsplit("/", 1)[-1])
            for rel in FONT_CANDIDATES[family]
        ]
        hit = next((p for p in existing if p.is_file() and p.stat().st_size > 0), None)
        if hit:
            print(f"[字体] 已存在，跳过：{hit.name}")
            saved.append(hit)
            continue

        for rel in FONT_CANDIDATES[family]:
            url = f"{GOOGLE_FONTS_RAW}/{rel}"
            if not _head_ok(url):
                continue
            target = dest / urllib.parse.unquote(rel.rsplit("/", 1)[-1])
            try:
                with urllib.request.urlopen(url, timeout=120) as resp:
                    data = resp.read()
                if not data:
                    continue
                target.write_bytes(data)
                print(f"[字体] 下载完成：{target.name}（{len(data) / 1024:.0f} KB）")
                saved.append(target)
                break
            except (urllib.error.URLError, OSError) as exc:
                print(f"[字体] 下载失败 {family}：{exc}", file=sys.stderr)
        else:
            print(f"[字体] 未找到可下载文件：{family}（请检查网络或仓库路径）", file=sys.stderr)

    if not with_cjk:
        print("[字体] 未下载 Noto Serif SC（体积大），中文回退系统宋体；需要时加 --with-cjk。")
    return saved


# ---------------------------------------------------------------------------
# DeepSeek 可选生成
# ---------------------------------------------------------------------------

def _fallback_cues() -> list[dict]:
    try:
        template = load_template(DEFAULT_TEMPLATE)
        return list(template.get("cues") or [])
    except (OSError, json.JSONDecodeError) as exc:
        print(f"[字幕] 内置模板读取失败：{exc}", file=sys.stderr)
        return []


def compose_with_deepseek(
    analysis_text: str,
    langs: list[str],
    n_cues: int,
    duration: float,
) -> list[dict]:
    """调用 DeepSeek 生成分镜字幕；任何失败都回退内置模板。"""
    api_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not api_key:
        print("[字幕] 未配置 DEEPSEEK_API_KEY，回退内置模板。", file=sys.stderr)
        return _fallback_cues()

    base_url = os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com").rstrip("/")
    model = os.environ.get("DEEPSEEK_MODEL", "deepseek-chat")
    n_cues = max(4, min(6, int(n_cues)))
    lang_list = ", ".join(dict.fromkeys([*langs, "en"]))

    prompt = (
        "你是视频故事字幕导演。根据下面的分镜分析，输出 4–6 条富有诗意、短促的镜头字幕，"
        f"语种为 {lang_list}，总时长约 {duration:.1f} 秒，最后一条 kind 必须为 title。\n"
        "严格输出 JSON 对象，格式："
        '{"cues": [{"start": 2.0, "end": 6.0, "kind": "line", '
        '"text": {"zh": "...", "th": "...", "vi": "...", "id": "...", "en": "..."}}]}\n'
        "时间必须递增且不重叠；每条都必须包含全部语种；不要输出解释或 Markdown。\n"
        f"分镜分析：\n{analysis_text[:6000]}"
    )
    body = json.dumps(
        {
            "model": model,
            "messages": [
                {"role": "system", "content": "只输出严格 JSON，不要 Markdown。"},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.7,
            "response_format": {"type": "json_object"},
        },
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )

    try:
        resp = urllib.request.urlopen(req, timeout=60)
        raw = resp.read()
        content = json.loads(raw.decode("utf-8"))["choices"][0]["message"]["content"]
    except (urllib.error.URLError, OSError, KeyError, IndexError, ValueError, TypeError) as exc:
        print(f"[字幕] DeepSeek 请求失败，回退内置模板：{exc}", file=sys.stderr)
        return _fallback_cues()

    content = content.strip()
    if content.startswith("```"):
        content = content.strip("`")
        content = content.split("\n", 1)[-1] if "\n" in content else content
        if content.lower().startswith("json"):
            content = content[4:].lstrip()
    try:
        cues = json.loads(content)["cues"]
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        print(f"[字幕] DeepSeek 返回非法 JSON，回退内置模板：{exc}", file=sys.stderr)
        return _fallback_cues()

    errors = validate_cues(cues, langs)
    if errors:
        print(f"[字幕] DeepSeek 返回未通过校验，回退内置模板：{'；'.join(errors[:5])}", file=sys.stderr)
        return _fallback_cues()
    return cues


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _make_ass(template: dict, video: Path, lang: str) -> str:
    width, height = probe_size(video)
    return build_ass(template["cues"], lang, width, height)


def cmd_make(args: argparse.Namespace) -> int:
    template = load_template(args.template)
    errors = validate_cues(template.get("cues", []), template.get("langs", []))
    if errors:
        print("模板校验失败：", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 2
    if args.lang not in template.get("langs", []):
        print(f"语种 {args.lang} 不在模板 langs 中", file=sys.stderr)
        return 2
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(_make_ass(template, Path(args.video), args.lang), encoding="utf-8")
    print(f"已生成：{out}")
    return 0


def cmd_burn(args: argparse.Namespace) -> int:
    output = burn(args.video, args.ass, args.out, args.fonts_dir)
    print(f"已烧录：{output}")
    return 0


def cmd_render(args: argparse.Namespace) -> int:
    template = load_template(args.template)
    langs = [x.strip() for x in args.langs.split(",") if x.strip()]
    if not langs:
        print("--langs 不能为空", file=sys.stderr)
        return 2
    if args.source not in ("template", "deepseek"):
        print("--source 只能是 template 或 deepseek", file=sys.stderr)
        return 2

    video = Path(args.video)
    cues = template["cues"]
    if args.source == "deepseek":
        analysis = template.get("analysis_text") or "\n".join(
            cue["text"].get("zh", "") for cue in cues
        )
        duration = float(cues[-1]["end"]) if cues else 0.0
        cues = compose_with_deepseek(analysis, langs, len(cues) or 5, duration)

    errors = validate_cues(cues, langs)
    if errors:
        print("字幕校验失败：", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 2

    width, height = probe_size(video)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    fonts_dir = Path(args.fonts_dir) if args.fonts_dir else None
    for lang in langs:
        ass_path = out_dir / f"{Path(video).stem}.{lang}.ass"
        ass_path.write_text(build_ass(cues, lang, width, height), encoding="utf-8")
        print(f"已生成字幕：{ass_path}")
        if not args.ass_only:
            mp4_path = out_dir / f"{Path(video).stem}.{lang}.mp4"
            burn(video, ass_path, mp4_path, fonts_dir)
            print(f"已烧录成片：{mp4_path}")
    return 0


def cmd_fetch_fonts(args: argparse.Namespace) -> int:
    saved = fetch_fonts(args.dest, with_cjk=args.with_cjk)
    print(f"共 {len(saved)} 个字体就绪：{args.dest}")
    return 0 if saved else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="东南亚故事字幕引擎（ASS 生成 + ffmpeg 烧录）")
    sub = parser.add_subparsers(dest="command", required=True)

    p_fetch = sub.add_parser("fetch-fonts", help="下载 OFL 字体")
    p_fetch.add_argument("--dest", default=str(DEFAULT_FONTS_DIR), help="字体目录")
    p_fetch.add_argument("--with-cjk", action="store_true", help="同时下载体积较大的 Noto Serif SC")
    p_fetch.set_defaults(func=cmd_fetch_fonts)

    p_make = sub.add_parser("make", help="生成单个语种 ASS")
    p_make.add_argument("--template", required=True)
    p_make.add_argument("--video", required=True)
    p_make.add_argument("--lang", required=True)
    p_make.add_argument("--out", required=True)
    p_make.set_defaults(func=cmd_make)

    p_burn = sub.add_parser("burn", help="烧录 ASS 到视频")
    p_burn.add_argument("--video", required=True)
    p_burn.add_argument("--ass", required=True)
    p_burn.add_argument("--out", required=True)
    p_burn.add_argument("--fonts-dir", default=None)
    p_burn.set_defaults(func=cmd_burn)

    p_render = sub.add_parser("render", help="一条命令生成多语种 ASS 与成片")
    p_render.add_argument("--video", required=True)
    p_render.add_argument("--template", required=True)
    p_render.add_argument("--langs", default="th,vi,id,zh")
    p_render.add_argument("--out-dir", required=True)
    p_render.add_argument("--fonts-dir", default=str(DEFAULT_FONTS_DIR))
    p_render.add_argument("--source", choices=["template", "deepseek"], default="template")
    p_render.add_argument("--ass-only", action="store_true", help="只出 ASS，不烧录")
    p_render.set_defaults(func=cmd_render)

    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(errors="replace")
            except (ValueError, OSError):
                pass
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
