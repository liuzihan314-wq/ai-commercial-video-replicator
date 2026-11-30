#!/usr/bin/env python3
r"""
零 Google API 的垫图与首尾帧自动批量生图引擎（仅 Python 标准库）：

  1. 解析 analysis.md 中「垫图 1..N」与「Shot N 首帧图词 / 尾帧图词」英文提示词；
  2. 按「先缺失垫图 -> 倒推法先尾帧后首帧 / 正向先首帧后尾帧」生成依赖有序的执行计划；
  3. dry-run 只输出完整 JSON 计划与将要调用的 codex_imggen.py 命令参数，不启动外部进程；
  4. 真实执行时通过 subprocess（或注入的 runner）逐张调用 scripts/codex_imggen.py，
     自动挂载已有垫图（codex_imggen 的 --ref，即 -i 原生参考图）与同镜配对帧
     （--align-to 对齐分辨率），单张失败不中断整批并记录错误摘要；
  5. PowerShell / Bash 下均可：
       .\.venv\Scripts\python.exe scripts\auto_keyframe_gen.py plan --task-dir data\山下有松_e40c87
       .\.venv\Scripts\python.exe scripts\auto_keyframe_gen.py run --task-dir data\山下有松_e40c87 --dry-run
       .\.venv\Scripts\python.exe scripts\auto_keyframe_gen.py run --task-dir data\山下有松_e40c87 --shots 1,2,9,13

目录兼容：新规范 02_refs / 03_frames，旧规范 refs / keyframes。
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_CODEX_SCRIPT = SCRIPT_DIR / "codex_imggen.py"
DEFAULT_TIMEOUT_SEC = 600

NEW_REFS_DIR = "02_refs"
OLD_REFS_DIR = "refs"
NEW_FRAMES_DIR = "03_frames"
OLD_FRAMES_DIR = "keyframes"

TEXT_BLOCK_RE = re.compile(r"```text[ \t]*\r?\n(.*?)\r?\n```", re.DOTALL)
REF_HEADING_RE = re.compile(r"^\*\*垫图\s*(\d+)（([^\n]*)）\*\*\s*$", re.MULTILINE)
SHOT_HEADING_RE = re.compile(r"^\*\*Shot\s+(\d+)（", re.MULTILINE)
SECTION5_RE = re.compile(r"^##\s*5[.．、\s]", re.MULTILINE)
SF_HINT_RE = r"首帧挂[：:]\s*([^：\n）]+)"
EF_HINT_RE = r"尾帧挂[：:]\s*([^：\n）]+)"
TOKEN_RE = re.compile(r"垫图\s*(\d+)|首帧图|尾帧图")


# ---------------------------------------------------------------------------
# 目录与解析
# ---------------------------------------------------------------------------

def _detect_layout(task_dir: Path) -> tuple[str, str]:
    """兼容新规范（02_refs / 03_frames）与旧规范（refs / keyframes）。"""
    if (task_dir / NEW_REFS_DIR).is_dir() or not (task_dir / OLD_REFS_DIR).is_dir():
        refs_dir = NEW_REFS_DIR
    else:
        refs_dir = OLD_REFS_DIR

    if (task_dir / NEW_FRAMES_DIR).is_dir() or not (task_dir / OLD_FRAMES_DIR).is_dir():
        frames_dir = NEW_FRAMES_DIR
    else:
        frames_dir = OLD_FRAMES_DIR
    return refs_dir, frames_dir


def _line_containing(text: str, index: int) -> str:
    start = text.rfind("\n", 0, index) + 1
    end = text.find("\n", index)
    if end < 0:
        end = len(text)
    return text[start:end]


def _search_hint(text: str, pattern: str) -> str | None:
    match = re.search(pattern, text)
    return match.group(1).strip() if match else None


def _parse_hint_tokens(hint_text: str | None) -> list[str]:
    """把「②尾帧图 + 垫图 3 + 垫图 4」转成 ["ef", "ref03", "ref04"]。"""
    if not hint_text:
        return []
    tokens: list[str] = []
    for match in TOKEN_RE.finditer(hint_text):
        if match.group(1):
            token = f"ref{int(match.group(1)):02d}"
        elif match.group(0) == "首帧图":
            token = "sf"
        else:
            token = "ef"
        if token not in tokens:
            tokens.append(token)
    return tokens


def _parse_refs(text: str, refs_dir: str) -> tuple[list[dict], list[str]]:
    refs: list[dict] = []
    warnings: list[str] = []
    for match in REF_HEADING_RE.finditer(text):
        number = int(match.group(1))
        title = match.group(2).strip()
        block = TEXT_BLOCK_RE.search(text, match.end())
        if not block:
            warnings.append(f"垫图 {number} 缺少 ```text 提示词块，已跳过")
            continue
        refs.append(
            {
                "id": f"ref{number:02d}",
                "title": title,
                "prompt": block.group(1).strip(),
                "output": f"{refs_dir}/ref{number:02d}.jpg",
            }
        )
    refs.sort(key=lambda item: int(item["id"][3:]))
    return refs, warnings


def _parse_keyframes(text: str, frames_dir: str) -> tuple[list[dict], list[str]]:
    keyframes: list[dict] = []
    warnings: list[str] = []
    matches = list(SHOT_HEADING_RE.finditer(text))
    for index, match in enumerate(matches):
        shot = int(match.group(1))
        chunk_start = match.start()
        if index + 1 < len(matches):
            chunk_end = matches[index + 1].start()
        else:
            section5 = SECTION5_RE.search(text, chunk_start)
            chunk_end = section5.start() if section5 else len(text)
        chunk = text[chunk_start:chunk_end]
        heading = _line_containing(chunk, 0)

        sf_index = chunk.find("首帧图词")
        ef_index = chunk.find("尾帧图词")
        sf_line = _line_containing(chunk, sf_index) if sf_index >= 0 else ""
        ef_line = _line_containing(chunk, ef_index) if ef_index >= 0 else ""

        sf_prompt = None
        if sf_index >= 0:
            block = TEXT_BLOCK_RE.search(chunk, sf_index)
            if block:
                sf_prompt = block.group(1).strip()
        ef_prompt = None
        if ef_index >= 0:
            block = TEXT_BLOCK_RE.search(chunk, ef_index)
            if block:
                ef_prompt = block.group(1).strip()

        reverse = (
            "倒推法" in heading
            or "倒推法后出" in sf_line
            or "倒推法先出本帧" in ef_line
        )

        sf_hint_text = _search_hint(sf_line, SF_HINT_RE) or _search_hint(heading, SF_HINT_RE)
        ef_hint_text = _search_hint(ef_line, EF_HINT_RE) or _search_hint(heading, EF_HINT_RE)
        sf_hints = _parse_hint_tokens(sf_hint_text)
        ef_hints = _parse_hint_tokens(ef_hint_text)

        # 少数镜头（如真实样本 Shot 14）首帧行未写挂载提示，用尾帧提示反推共用垫图。
        if not sf_hints and ef_hints:
            base = [token for token in ef_hints if token not in ("sf", "ef")]
            sf_hints = (["ef"] + base) if reverse else base
            warnings.append(f"Shot {shot} 首帧缺少挂载提示，已按尾帧提示回填")
        if not ef_hints and sf_hints:
            base = [token for token in sf_hints if token not in ("sf", "ef")]
            ef_hints = base if reverse else (["sf"] + base)
            warnings.append(f"Shot {shot} 尾帧缺少挂载提示，已按首帧提示回填")

        for kind, prompt, hints in (("sf", sf_prompt, sf_hints), ("ef", ef_prompt, ef_hints)):
            if not prompt:
                warnings.append(f"Shot {shot} {kind} 缺少 ```text 提示词块，已跳过")
                continue
            keyframes.append(
                {
                    "shot": shot,
                    "kind": kind,
                    "id": f"shot{shot:02d}_{kind}",
                    "prompt": prompt,
                    "reverse_order": reverse,
                    "ref_hints": hints,
                    "output": f"{frames_dir}/shot{shot:02d}_{kind}.jpg",
                }
            )
    return keyframes, warnings


def parse_analysis_prompts(analysis_path: Path | str) -> dict[str, Any]:
    """解析 analysis.md，返回 refs / keyframes / reverse_shots / warnings。"""
    path = Path(analysis_path)
    if path.is_dir():
        path = path / "analysis.md"
    if not path.is_file():
        raise FileNotFoundError(f"未找到 analysis.md: {path}")

    refs_dir, frames_dir = _detect_layout(path.parent)
    text = path.read_text(encoding="utf-8")

    refs, ref_warnings = _parse_refs(text, refs_dir)
    keyframes, kf_warnings = _parse_keyframes(text, frames_dir)
    reverse_shots = sorted({kf["shot"] for kf in keyframes if kf["reverse_order"]})

    return {
        "analysis_path": str(path),
        "refs": refs,
        "keyframes": keyframes,
        "reverse_shots": reverse_shots,
        "warnings": ref_warnings + kf_warnings,
    }


# ---------------------------------------------------------------------------
# 执行计划
# ---------------------------------------------------------------------------

def _ordered_keyframes(keyframes: list[dict]) -> list[dict]:
    """同镜内：倒推法先 ef 后 sf，正向先 sf 后 ef；镜头间按镜号升序。"""
    grouped: dict[int, dict[str, dict]] = {}
    shot_order: list[int] = []
    for keyframe in keyframes:
        shot = keyframe["shot"]
        if shot not in grouped:
            grouped[shot] = {}
            shot_order.append(shot)
        grouped[shot][keyframe["kind"]] = keyframe

    ordered: list[dict] = []
    for shot in sorted(shot_order):
        kinds = grouped[shot]
        reverse = any(kf["reverse_order"] for kf in kinds.values())
        for kind in (("ef", "sf") if reverse else ("sf", "ef")):
            if kind in kinds:
                ordered.append(kinds[kind])
    return ordered


def _hinted_inputs(keyframe: dict, refs_dir: str, frames_dir: str) -> list[str]:
    inputs: list[str] = []
    for hint in keyframe["ref_hints"]:
        if hint in ("sf", "ef"):
            inputs.append(f"{frames_dir}/shot{keyframe['shot']:02d}_{hint}.jpg")
        else:
            inputs.append(f"{refs_dir}/{hint}.jpg")
    return inputs


def _hinted_align(keyframe: dict, frames_dir: str) -> str | None:
    pair = "ef" if keyframe["kind"] == "sf" else "sf"
    if pair in keyframe["ref_hints"]:
        return f"{frames_dir}/shot{keyframe['shot']:02d}_{pair}.jpg"
    return None


def _build_command(
    prompt: str,
    output: Path | str,
    inputs: list[Path | str],
    align_to: Path | str | None,
    codex_script: Path | None = None,
) -> list[str]:
    cmd = [
        sys.executable,
        str(codex_script or DEFAULT_CODEX_SCRIPT),
        "--prompt",
        prompt,
        "--out",
        str(output),
    ]
    for item in inputs:
        cmd.extend(["--ref", str(item)])
    if align_to is not None:
        cmd.extend(["--align-to", str(align_to)])
    return cmd


def build_generation_plan(task_dir: Path | str, overwrite: bool = False) -> list[dict]:
    """生成依赖有序的执行计划（垫图 -> 逐镜首尾帧），已存在且未 overwrite 的标记 skipped。"""
    task_dir = Path(task_dir).expanduser().resolve()
    analysis = task_dir / "analysis.md"
    if not analysis.is_file():
        raise FileNotFoundError(f"未找到 analysis.md: {analysis}")

    parsed = parse_analysis_prompts(analysis)
    refs_dir, frames_dir = _detect_layout(task_dir)

    plan: list[dict] = []
    will_exist: set[str] = set()

    def resolve_status(relative_output: str) -> tuple[str, str]:
        output = task_dir / relative_output
        if output.is_file():
            return ("skipped", "output_exists") if not overwrite else ("pending", "overwrite_requested")
        return "pending", "missing_output"

    for ref in parsed["refs"]:
        status, reason = resolve_status(ref["output"])
        entry = {
            "id": ref["id"],
            "type": "ref",
            "kind": "ref",
            "shot": None,
            "title": ref["title"],
            "prompt": ref["prompt"],
            "output": ref["output"],
            "refs": [],
            "inputs": [],
            "align_to": None,
            "status": status,
            "reason": reason,
        }
        entry["command"] = _build_command(entry["prompt"], task_dir / entry["output"], [], None)
        plan.append(entry)
        will_exist.add(entry["output"])

    for keyframe in _ordered_keyframes(parsed["keyframes"]):
        status, reason = resolve_status(keyframe["output"])
        hinted = _hinted_inputs(keyframe, refs_dir, frames_dir)
        inputs = [item for item in hinted if (task_dir / item).is_file() or item in will_exist]
        align_rel = _hinted_align(keyframe, frames_dir)
        align_to = align_rel if align_rel in inputs else None

        entry = {
            "id": keyframe["id"],
            "type": "keyframe",
            "kind": keyframe["kind"],
            "shot": keyframe["shot"],
            "title": None,
            "prompt": keyframe["prompt"],
            "output": keyframe["output"],
            "refs": hinted,
            "inputs": inputs,
            "align_to": align_to,
            "status": status,
            "reason": reason,
        }
        entry["command"] = _build_command(
            entry["prompt"],
            task_dir / entry["output"],
            [task_dir / item for item in inputs],
            (task_dir / align_to) if align_to else None,
        )
        plan.append(entry)
        will_exist.add(entry["output"])

    return plan


# ---------------------------------------------------------------------------
# 执行
# ---------------------------------------------------------------------------

def _default_runner(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=DEFAULT_TIMEOUT_SEC,
        check=False,
    )


def _resolve_runtime_inputs(entry: dict, task_dir: Path) -> tuple[list[Path], list[str], Path | None]:
    live: list[Path] = []
    missing: list[str] = []
    for relative in entry["refs"]:
        candidate = task_dir / relative
        if candidate.is_file():
            live.append(candidate)
        elif relative not in missing:
            missing.append(relative)

    align_to: Path | None = None
    if entry["align_to"]:
        candidate = task_dir / entry["align_to"]
        if candidate.is_file():
            align_to = candidate
        elif entry["align_to"] not in missing:
            missing.append(entry["align_to"])
    return live, missing, align_to


def _summarize(plan: list[dict], results: list[dict] | None = None) -> dict:
    summary = {
        "total": len(plan),
        "pending": sum(1 for entry in plan if entry["status"] == "pending"),
        "skipped": sum(1 for entry in plan if entry["status"] == "skipped"),
    }
    if results is not None:
        summary["attempted"] = len(results)
        summary["ok"] = sum(1 for item in results if item["status"] == "ok")
        summary["failed"] = sum(1 for item in results if item["status"] == "failed")
    return summary


def run_generation_plan(
    task_dir: Path | str,
    *,
    dry_run: bool = True,
    overwrite: bool = False,
    shots: list[int] | None = None,
    runner: Callable[[list[str]], Any] | None = None,
) -> dict:
    """按计划生成。dry_run=True 不调用任何外部进程；runner 可注入 mock（需返回带 returncode/stdout/stderr 的对象）。"""
    task_dir = Path(task_dir).expanduser().resolve()
    plan = build_generation_plan(task_dir, overwrite=overwrite)

    wanted: set[int] | None = None
    if shots is not None:
        wanted = {int(shot) for shot in shots}
        plan = [entry for entry in plan if entry["type"] == "ref" or entry["shot"] in wanted]

    payload: dict[str, Any] = {
        "task_dir": str(task_dir),
        "dry_run": dry_run,
        "overwrite": overwrite,
        "shots": sorted(wanted) if wanted is not None else None,
        "plan": plan,
        "results": [],
    }

    if dry_run:
        payload["summary"] = _summarize(plan)
        payload["status"] = "dry_run"
        return payload

    results: list[dict] = []
    call = runner or _default_runner

    for entry in plan:
        if entry["status"] != "pending":
            continue

        live_inputs, missing, align_to = _resolve_runtime_inputs(entry, task_dir)
        cmd = _build_command(entry["prompt"], task_dir / entry["output"], live_inputs, align_to)
        record: dict[str, Any] = {
            "id": entry["id"],
            "type": entry["type"],
            "kind": entry["kind"],
            "shot": entry["shot"],
            "output": entry["output"],
            "command": cmd,
            "missing_inputs": missing,
            "warnings": [f"缺少挂载输入，已跳过: {item}" for item in missing],
        }

        try:
            proc = call(cmd)
        except Exception as exc:  # noqa: BLE001 - 单张失败不中断整批
            record.update(
                {
                    "status": "failed",
                    "returncode": None,
                    "output_exists": False,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
            results.append(record)
            continue

        stdout = getattr(proc, "stdout", "") or ""
        stderr = getattr(proc, "stderr", "") or ""
        try:
            returncode = int(getattr(proc, "returncode", 1))
        except (TypeError, ValueError):
            returncode = 1

        parsed_stdout: dict | None = None
        try:
            if stdout.strip().startswith("{"):
                parsed_stdout = json.loads(stdout)
        except json.JSONDecodeError:
            parsed_stdout = None

        output_exists = (task_dir / entry["output"]).is_file()
        failed_by_json = isinstance(parsed_stdout, dict) and parsed_stdout.get("status") == "error"
        ok = returncode == 0 and not failed_by_json

        record.update(
            {
                "status": "ok" if ok else "failed",
                "returncode": returncode,
                "output_exists": output_exists,
                "stdout_tail": stdout[-800:],
                "stderr_tail": stderr[-800:],
            }
        )
        if not ok:
            error = None
            if isinstance(parsed_stdout, dict):
                error = parsed_stdout.get("error")
            record["error"] = error or (stderr.strip() or stdout.strip())[-800:] or f"returncode={returncode}"
        results.append(record)

    payload["results"] = results
    payload["summary"] = _summarize(plan, results)
    payload["status"] = "ok" if all(item["status"] == "ok" for item in results) else "partial"
    return payload


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _configure_stdout() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError, OSError):
        pass


def _print_json(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2))
    sys.stdout.write("\n")


def _parse_shots(value: str) -> list[int] | None:
    value = (value or "").strip()
    if not value:
        return None
    shots: list[int] = []
    for part in value.split(","):
        part = part.strip()
        if not part:
            continue
        if not part.isdigit() or int(part) <= 0:
            raise ValueError(f"非法镜号: {part}")
        shots.append(int(part))
    return sorted(set(shots))


def main(argv: list[str] | None = None) -> int:
    _configure_stdout()
    parser = argparse.ArgumentParser(description="零 API 垫图 / 首尾帧自动批量生图引擎")
    subparsers = parser.add_subparsers(dest="command", required=True)

    plan_parser = subparsers.add_parser("plan", help="输出完整执行计划（JSON，不调用外部进程）")
    plan_parser.add_argument("--task-dir", required=True, help="任务目录（含 analysis.md）")
    plan_parser.add_argument("--overwrite", action="store_true", help="已存在图片也标记为待生成")

    run_parser = subparsers.add_parser("run", help="执行生成计划")
    run_parser.add_argument("--task-dir", required=True, help="任务目录（含 analysis.md）")
    run_parser.add_argument("--dry-run", action="store_true", help="只输出计划与命令，不真正生图")
    run_parser.add_argument("--overwrite", action="store_true", help="已存在图片也重新生成")
    run_parser.add_argument("--shots", default="", help="仅处理指定镜号，如 1,2,9,13")

    args = parser.parse_args(argv)

    try:
        if args.command == "plan":
            payload = run_generation_plan(
                Path(args.task_dir),
                dry_run=True,
                overwrite=args.overwrite,
            )
            payload["mode"] = "plan"
            _print_json(payload)
            return 0

        payload = run_generation_plan(
            Path(args.task_dir),
            dry_run=args.dry_run,
            overwrite=args.overwrite,
            shots=_parse_shots(args.shots),
        )
        _print_json(payload)
        return 0 if payload["status"] in ("ok", "dry_run") else 1
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        _print_json({"status": "error", "error": str(exc)})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
