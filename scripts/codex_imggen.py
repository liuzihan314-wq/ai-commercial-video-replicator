#!/usr/bin/env python3
r"""
Codex CLI 极速省额生图封装脚本（零第三方依赖，复用本机 codex 与 ffmpeg）：
  1. 强制启用提速省额参数：--ignore-user-config --ephemeral --enable image_generation
     -s read-only -c model_reasoning_effort="low"
  2. 通过 -i 原生挂载参考图，并禁止 Codex 内部执行任何 shell 杂活（只生图并返回路径）；
  3. 由本脚本自动搬运/转存为目标路径，并在提供 --align-to 时自动对齐配对帧分辨率。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

DEFAULT_CODEX_BIN = os.environ.get("CODEX_CLI_BIN", r"codex")
CODEX_GEN_DIR = Path.home() / ".codex" / "generated_images"


def probe_resolution(img_path: Path) -> tuple[int, int]:
    proc = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height",
            "-of",
            "csv=p=0:s=x",
            str(img_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    m = re.match(r"^\s*(\d+)x(\d+)\s*$", proc.stdout or "")
    if not m:
        raise RuntimeError(f"无法读取图片分辨率: {img_path} ({proc.stderr.strip()})")
    return int(m.group(1)), int(m.group(2))


def find_generated_image(stdout: str, since_ts: float) -> Path | None:
    # 1. 优先从 Codex 输出文本中提取真实存在的图片绝对路径
    for m in re.finditer(r'([A-Za-z]:\\[^\s"\'<>|]+\.(?:png|jpg|jpeg|webp))', stdout, re.IGNORECASE):
        cand = Path(m.group(1))
        if cand.is_file() and cand.stat().st_mtime >= since_ts - 5:
            return cand
    # 2. 兜底：递归扫描 ~/.codex/generated_images/<session>/ 中本次调用后最新生成的图片
    if CODEX_GEN_DIR.is_dir():
        cands = [
            p
            for p in CODEX_GEN_DIR.rglob("*")
            if p.is_file()
            and p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp")
            and p.stat().st_mtime >= since_ts - 2
        ]
        if cands:
            return max(cands, key=lambda p: p.stat().st_mtime)
    return None


def save_and_align(src: Path, dst: Path, align_to: Path | None) -> tuple[int, int]:
    dst.parent.mkdir(parents=True, exist_ok=True)
    need_ffmpeg = (src.suffix.lower() != dst.suffix.lower()) or (align_to is not None)
    if not need_ffmpeg:
        shutil.copy2(src, dst)
        return probe_resolution(dst)

    vf_args: list[str] = []
    if align_to is not None:
        tw, th = probe_resolution(align_to)
        sw, sh = probe_resolution(src)
        if (sw, sh) != (tw, th):
            vf_args = [
                "-vf",
                f"scale={tw}:{th}:force_original_aspect_ratio=increase:flags=lanczos,crop={tw}:{th}",
            ]

    cmd = ["ffmpeg", "-y", "-i", str(src), *vf_args, "-frames:v", "1"]
    if dst.suffix.lower() in (".jpg", ".jpeg"):
        cmd.extend(["-q:v", "2"])
    cmd.append(str(dst))
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0 or not dst.is_file():
        raise RuntimeError(f"ffmpeg 转存/对齐失败: {proc.stderr[-400:]}")
    return probe_resolution(dst)


def main() -> None:
    parser = argparse.ArgumentParser(description="Codex CLI 极速省额生图封装")
    parser.add_argument("--prompt", required=True, help="英文生图提示词")
    parser.add_argument("--out", required=True, help="目标落盘图片路径（支持 .jpg/.png）")
    parser.add_argument("--ref", action="append", default=[], help="参考图路径（可重复传多张）")
    parser.add_argument("--align-to", help="可选：对齐分辨率的配对帧图片路径（如首帧/尾帧）")
    parser.add_argument("--model", help="可选：覆盖外层推理模型（默认使用精简配置）")
    parser.add_argument("--effort", default="low", choices=["low", "medium", "high"], help="外层推理深度（默认 low）")
    parser.add_argument("--codex-bin", default=DEFAULT_CODEX_BIN, help="codex.cmd 路径")
    parser.add_argument("--timeout", type=int, default=180, help="单张生图超时秒数（默认 180）")
    args = parser.parse_args()

    codex_bin = Path(args.codex_bin)
    if not codex_bin.is_file():
        print(json.dumps({"status": "error", "error": f"未找到 Codex CLI: {codex_bin}"}, ensure_ascii=False))
        sys.exit(1)

    refs: list[Path] = []
    for r in args.ref:
        rp = Path(r).resolve()
        if not rp.is_file():
            print(json.dumps({"status": "error", "error": f"参考图不存在: {rp}"}, ensure_ascii=False))
            sys.exit(1)
        refs.append(rp)

    align_path = Path(args.align_to).resolve() if args.align_to else None
    if align_path and not align_path.is_file():
        print(json.dumps({"status": "error", "error": f"对齐参考帧不存在: {align_path}"}, ensure_ascii=False))
        sys.exit(1)

    cmd = [
        str(codex_bin),
        "exec",
        "--skip-git-repo-check",
        "--ignore-user-config",
        "--ephemeral",
        "--enable",
        "image_generation",
        "-s",
        "read-only",
        "-c",
        f'model_reasoning_effort="{args.effort}"',
    ]
    if args.model:
        cmd.extend(["-m", args.model])
    for rp in refs:
        cmd.extend(["-i", str(rp)])

    wrapped_prompt = (
        "Use your built-in image_generation tool ONCE to generate the exact image described below. "
        "Do NOT run any shell commands, do NOT copy or inspect files via shell, and reply ONLY with the generated image file path.\n\n"
        f"{args.prompt.strip()}"
    )
    # 通过 "-" + stdin 传入完整提示词，避免 Windows .cmd 截断换行符并防止 codex exec 阻塞等待 stdin EOF
    cmd.append("-")

    start_ts = time.time()
    proc = subprocess.run(
        cmd,
        input=wrapped_prompt,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=args.timeout,
        check=False,
    )
    elapsed = round(time.time() - start_ts, 2)
    combined_out = (proc.stdout or "") + "\n" + (proc.stderr or "")

    src_img = find_generated_image(combined_out, start_ts)
    if not src_img:
        print(
            json.dumps(
                {
                    "status": "error",
                    "returncode": proc.returncode,
                    "elapsed_sec": elapsed,
                    "error": "未在 Codex 输出或 generated_images 中找到新生成图片",
                    "tail": combined_out[-800:],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        sys.exit(1)

    dst_img = Path(args.out).resolve()
    w, h = save_and_align(src_img, dst_img, align_path)
    print(
        json.dumps(
            {
                "status": "ok",
                "source": str(src_img),
                "output": str(dst_img),
                "resolution": f"{w}x{h}",
                "elapsed_sec": elapsed,
                "effort": args.effort,
                "model": args.model or "default",
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
