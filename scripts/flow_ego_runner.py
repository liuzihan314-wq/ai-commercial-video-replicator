"""Google Flow runner using ego-browser 2.2.1, without Python dependencies.

plan and run --dry-run are read-only. Browser scripts and diagnostics are
created in .tmp/flow-ego/<unique round>; successful clips and receipts live in
04_videos/ego_verify. Existing clips are never replaced. UI discovery is
deliberately conservative: unsupported or ambiguous controls stop the run.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FLOW_URL = "https://labs.google/fx/tools/flow"
NEEDS_HUMAN_VERIFY = "NEEDS_HUMAN_VERIFY"


def load_task_shots(task_dir: Path, shots: list[int] | None = None) -> list[dict]:
    """Read explicitly labelled motion fences; never substitute image prompts."""
    task_dir = Path(task_dir).resolve()
    text = (task_dir / "analysis.md").read_text(encoding="utf-8-sig")
    headers = list(re.finditer(r"^\s*(?:\*\*|#{1,6}\s+)Shot\s+(\d+)[^\n]*", text, re.M | re.I))
    if not headers:
        raise ValueError("No Shot sections found in analysis.md")
    requested = set(shots) if shots is not None else None
    if requested is not None and (not requested or any(type(n) is not int or n < 1 for n in requested)):
        raise ValueError("shots must contain positive integers")
    result, seen = [], set()
    for i, header in enumerate(headers):
        number = int(header.group(1))
        if number in seen:
            raise ValueError(f"Duplicate Shot {number}")
        seen.add(number)
        if requested is not None and number not in requested:
            continue
        body = text[header.end():headers[i + 1].start() if i + 1 < len(headers) else len(text)]
        # Bound each label to its immediately following fence.
        prompts = re.findall(
            r"(?:微动作词|动作词|Motion\s+prompt)[^\n]*\n\s*```(?:text|prompt|markdown)?[^\S\n]*\n(.*?)```",
            body, re.S | re.I,
        )
        if len(prompts) != 1 or not prompts[0].strip() or not re.search(r"[A-Za-z]", prompts[0]):
            raise ValueError(f"Shot {number}: expected one English motion prompt")
        frames = []
        for suffix in ("sf", "ef"):
            candidates = [task_dir / folder / f"shot{n}_{suffix}.jpg"
                          for folder in ("03_frames", "keyframes")
                          for n in (f"{number:02d}", str(number))]
            frame = next((p for p in candidates if p.is_file()), None)
            if frame is None:
                raise ValueError(f"Shot {number}: missing {suffix} frame")
            frames.append(str(frame))
        result.append({"shot": number, "start_frame": frames[0], "end_frame": frames[1],
                       "prompt": prompts[0].strip()})
    if requested is not None and requested - seen:
        raise ValueError(f"Unknown shots: {sorted(requested - seen)}")
    return result


def _js_config(url: str, space_name: str, out_json: Path, **extra) -> str:
    return "const cfg = " + json.dumps({"url": url, "space": space_name,
        "out": str(Path(out_json).resolve()).replace("\\", "/"), **extra}, ensure_ascii=False) + ";\n"


# All actions use the documented ego Page API. DOM reads discover actual
# controls; no internal Flow APIs, network interception or CAPTCHA interaction.
COMMON_MJS = r'''
const fs = await import('node:fs/promises');
let task, page;
class Stop extends Error {
  constructor(status, message) { super(message); this.status = status; }
}
function risk(url, text) {
  return /accounts\.google\.com|\/sorry(?:\/|\?)/i.test(url) ||
    /recaptcha|captcha|verify you are human|sign\s*in|log\s*in|unusual traffic|too many requests|quota|rate limit|insufficient credits|not enough credits|resource exhausted|验证|驗證|登录|登入|配额|额度|风控|異常流量|异常流量/i.test(text);
}
async function observe() {
  const url = await page.url();
  if (risk(url, '')) throw new Stop('NEEDS_HUMAN_VERIFY', 'Login or traffic gate redirect detected');
  const snapshot = await page.snapshot({scope: 'full_page'});
  // Inspect all tabs for a sign-in popup without adopting or touching it.
  const tabs = await task.tabs();
  const state = await page.evaluate(() => {
    const visible = e => !!(e.getClientRects().length) && getComputedStyle(e).visibility !== 'hidden';
    const buttons = [...document.querySelectorAll('button,[role="button"],a')];
    const inputs = [...document.querySelectorAll('input[type="file"]')];
    const editors = [...document.querySelectorAll('textarea,[contenteditable="true"],[role="textbox"]')].filter(visible);
    const selector = e => {
      const parts = [];
      while (e && e.nodeType === 1) {
        const tag = e.tagName.toLowerCase();
        const siblings = e.parentElement ? [...e.parentElement.children].filter(x => x.tagName === e.tagName) : [e];
        parts.unshift(tag + ':nth-of-type(' + (siblings.indexOf(e) + 1) + ')');
        e = e.parentElement;
      }
      return parts.join(' > ');
    };
    const describe = e => ({selector: selector(e), text: (e.getAttribute('aria-label') || e.innerText || e.title || '').trim(), disabled: !!e.disabled || e.getAttribute('aria-disabled') === 'true'});
    return {text: document.body?.innerText || '', title: document.title,
      buttons: buttons.filter(visible).map(describe),
      inputs: inputs.map(e => ({...describe(e), accept: e.accept})),
      editors: editors.map(describe),
      videos: [...document.querySelectorAll('video')].map(e => ({src: e.currentSrc || e.src, ready: e.readyState,
        buttons: [...(e.closest('article,[data-testid],section') || e.parentElement).querySelectorAll('button,a,[role="button"]')].filter(visible).map(describe)}))};
  });
  if (risk(url, state.text + '\n' + String(snapshot)) || tabs.some(t => risk(t.url || '', t.title || ''))) {
    throw new Stop('NEEDS_HUMAN_VERIFY', 'Login, CAPTCHA, quota or anti-automation gate detected');
  }
  return {...state, url, snapshot};
}
async function action(fn) {
  await observe();
  await fn();
  return await observe();
}
function unique(items, expression, what, optional = false) {
  const matches = items.filter(e => !e.disabled && expression.test(e.text));
  if (!matches.length && optional) return null;
  if (matches.length !== 1) throw new Stop('UI_UNSUPPORTED', 'Expected unique ' + what + ', found ' + matches.length);
  return matches[0].selector;
}
async function clickNamed(expression, what, optional = false) {
  const state = await observe();
  const selector = unique(state.buttons, expression, what, optional);
  if (selector) await action(() => page.click(selector, {label: 'select Flow ' + what}));
  return !!selector;
}
async function start() {
  const spaces = await listTaskSpaces();
  const existing = spaces.find(s => s.name === cfg.space);
  if (existing && existing.ownership !== 'agent') {
    throw new Stop('NEEDS_HUMAN_VERIFY', 'TaskSpace is under user control; explicit resume required');
  }
  task = await taskSpace(existing ? existing.id : cfg.space);
  page = task.page('p1');
  // Check an existing page before navigation, so a gate is never navigated away.
  await observe();
  await page.goto(cfg.url);
  return await observe();
}
async function writeResult(result) {
  await fs.writeFile(cfg.out, JSON.stringify({...result, space_id: task?.spaceId}, null, 2), 'utf8');
}
async function failure(error) {
  let status = error.status || 'ERROR';
  // Navigation/actions may throw while already redirected to a login page.
  if (page && status !== 'NEEDS_HUMAN_VERIFY') {
    try { await observe(); } catch (gate) { if (gate.status === 'NEEDS_HUMAN_VERIFY') status = gate.status; }
  }
  const diagnostics = {};
  if (page) {
    try {
      diagnostics.dom = cfg.out + '.dom.json';
      await fs.writeFile(diagnostics.dom, JSON.stringify(await page.snapshot({scope: 'full_page'})), 'utf8');
    } catch (_) {}
    try { diagnostics.screenshot = await page.screenshot({path: cfg.out + '.png'}); } catch (_) {}
  }
  await writeResult({status, error: String(error.message || error), diagnostics});
  if (status === 'NEEDS_HUMAN_VERIFY' && task) { try { await task.handOff(); } catch (_) {} }
}
'''


def render_ego_probe_mjs(url: str, space_name: str, out_json: Path) -> str:
    return _js_config(url, space_name, out_json) + COMMON_MJS + r'''
try {
  const state = await start();
  await writeResult({status: 'READY', url: state.url, title: state.title,
    buttons: state.buttons, file_inputs: state.inputs, editors: state.editors});
} catch (error) { await failure(error); }
'''


def render_ego_generate_mjs(shot: dict, space_name: str, out_json: Path,
                            output_video: Path, url: str = FLOW_URL,
                            timeout: float = 240) -> str:
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be positive and finite")
    return _js_config(url, space_name, out_json, shot=shot,
        video=str(Path(output_video).resolve()).replace("\\", "/"), timeout=timeout * 1000) + COMMON_MJS + r'''
try {
  await start();
  // 1. Enter a fresh project if the landing page exposes its unique control.
  await clickNamed(/^(?:\+\s*)?(?:New project|Create project|新建项目|创建项目)$/i, 'new project', true);
  // 2. Select Frames to Video. Never guess coordinates or ambiguous controls.
  let state = await observe();
  if (!state.inputs.length) {
    await clickNamed(/^(?:Text to Video|文生视频)$/i, 'mode menu', true);
  }
  await clickNamed(/^(?:Frames to Video|帧转视频|帧生成视频)$/i, 'frames mode');
  // 3. Attach start/end files. Explicitly named slots or exactly two inputs.
  state = await observe();
  if (state.inputs.length === 2) {
    const start = state.inputs.find(e => /start|first|首帧/i.test(e.text)) || state.inputs[0];
    const end = state.inputs.find(e => /end|last|尾帧/i.test(e.text)) || state.inputs[1];
    if (start.selector === end.selector) throw new Stop('UI_UNSUPPORTED', 'Ambiguous frame slots');
    await action(() => page.setInputFiles(start.selector, [cfg.shot.start_frame]));
    state = await observe();
    // Re-discover after upload to avoid stale selectors.
    const nextEnd = state.inputs.find(e => /end|last|尾帧/i.test(e.text)) || (state.inputs.length === 2 ? state.inputs[1] : null);
    if (!nextEnd) throw new Stop('UI_UNSUPPORTED', 'End frame input missing');
    await action(() => page.setInputFiles(nextEnd.selector, [cfg.shot.end_frame]));
  } else {
    for (const [pattern, file] of [[/^(?:Start frame|First frame|首帧)$/i, cfg.shot.start_frame], [/^(?:End frame|Last frame|尾帧)$/i, cfg.shot.end_frame]]) {
      const current = await observe();
      const slot = unique(current.buttons, pattern, 'frame upload slot');
      await observe();
      const chooserPromise = page.waitForFileChooser({timeout: 10000});
      // Attach a handler immediately, even if the triggering click fails.
      chooserPromise.catch(() => {});
      await page.click(slot, {label: 'open frame upload slot'});
      await observe();
      const chooser = await chooserPromise;
      await action(() => chooser.setFiles(file));
    }
  }
  // 4. Fill the English motion prompt and submit exactly once.
  state = await observe();
  if (state.editors.length !== 1) throw new Stop('UI_UNSUPPORTED', 'Expected one prompt editor');
  await action(() => page.fill(state.editors[0].selector, cfg.shot.prompt));
  const baseline = new Set((await observe()).videos.map(v => v.src));
  await clickNamed(/^(?:Generate|Create|生成|创建|arrow_forward)$/i, 'generate video');
  // 5. Poll only for a newly generated playable video, with a bounded deadline.
  const deadline = Date.now() + cfg.timeout;
  let video;
  while (Date.now() < deadline) {
    state = await observe();
    if (/generation failed|couldn.t generate|生成失败/i.test(state.text)) throw new Stop('GENERATION_FAILED', 'Flow generation failed');
    const fresh = state.videos.filter(v => v.src && !baseline.has(v.src) && v.ready >= 2);
    if (fresh.length > 1) throw new Stop('UI_UNSUPPORTED', 'Multiple new results; cannot choose clip safely');
    if (fresh.length === 1) { video = fresh[0]; break; }
    await new Promise(resolve => setTimeout(resolve, 500));
  }
  if (!video) throw new Stop('TIMEOUT', 'Generation deadline exceeded');
  // 6. Download through the documented event API; do not fetch private URLs.
  const downloadSelector = unique(video.buttons, /^(?:Download|下载|download)$/i, 'result download');
  await observe();
  const downloadPromise = page.waitForEvent('download', {timeout: 30000});
  downloadPromise.catch(() => {});
  await page.click(downloadSelector, {label: 'download generated Flow video'});
  await observe();
  const download = await downloadPromise;
  if (!/\.mp4$/i.test(download.suggestedFilename())) throw new Stop('DOWNLOAD_FAILED', 'Expected an MP4 download');
  // Python reserves a unique round directory; this never replaces user clips.
  await download.saveAs(cfg.video);
  await observe();
  const stat = await fs.stat(cfg.video);
  if (!stat.size) throw new Stop('DOWNLOAD_FAILED', 'Empty video download');
  await writeResult({status: 'SUCCESS', shot: cfg.shot.shot, video: cfg.video, bytes: stat.size});
} catch (error) { await failure(error); }
'''


def execute_mjs(source: str, round_dir: Path, timeout: float = 330) -> dict:
    """One UTF-8 module per invocation; the -e entry contains only an ASCII URI."""
    round_dir.mkdir(parents=True, exist_ok=False)
    script = round_dir / "task.mjs"
    result_file = round_dir / "result.json"
    script.write_text(source, encoding="utf-8")
    executable = shutil.which("ego-browser")
    if not executable:
        return {"status": "ERROR", "error": "ego-browser CLI not found"}
    command = [executable, "nodejs", "-e", f"await import('{script.resolve().as_uri()}')"]
    try:
        completed = subprocess.run(command, capture_output=True, text=True, encoding="utf-8",
                                   errors="replace", timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        # Never retry: generation may already have been submitted.
        return {"status": "TIMEOUT", "error": "ego-browser process deadline exceeded; inspect the retained TaskSpace before resuming"}
    except OSError as exc:
        return {"status": "ERROR", "error": str(exc)}
    if result_file.is_file():
        try:
            result = json.loads(result_file.read_text(encoding="utf-8"))
            if not isinstance(result, dict) or result.get("status") not in {
                "READY", "SUCCESS", NEEDS_HUMAN_VERIFY, "ERROR", "TIMEOUT",
                "UI_UNSUPPORTED", "GENERATION_FAILED", "DOWNLOAD_FAILED", "FINISHED",
            }:
                raise ValueError("Invalid ego-browser result")
            if completed.returncode and result["status"] in {"SUCCESS", "READY"}:
                return {"status": "ERROR", "error": "ego-browser exited unsuccessfully"}
            return result
        except (ValueError, OSError) as exc:
            return {"status": "ERROR", "error": str(exc)}
    return {"status": "ERROR", "error": "ego-browser produced no result", "returncode": completed.returncode,
            "detail": completed.stderr[-2000:]}


def _fingerprint(shot: dict) -> str:
    digest = hashlib.sha256(shot["prompt"].encode("utf-8"))
    for key in ("start_frame", "end_frame"):
        digest.update(Path(shot[key]).read_bytes())
    return digest.hexdigest()


def finish_ego_space(space_id: int) -> dict:
    """Separate final round, only after a successful result has been observed.

    Never finish on errors or human-verification stops: retain that space for
    inspection. Do not claim or take over a space controlled by the user.
    """
    folder = ROOT / ".tmp" / "flow-ego" / uuid.uuid4().hex
    source = _js_config(FLOW_URL, "flow-replicator", folder / "result.json", space_id=space_id) + r'''
const fs = await import('node:fs/promises');
try {
  const entry = (await listTaskSpaces()).find(s => s.id === cfg.space_id);
  if (!entry || entry.ownership !== 'agent') throw new Error('TaskSpace ownership changed; no cleanup attempted');
  const task = await taskSpace(cfg.space_id);
  await task.finish({keep: []});
  await fs.writeFile(cfg.out, JSON.stringify({status: 'FINISHED'}), 'utf8');
} catch (error) {
  await fs.writeFile(cfg.out, JSON.stringify({status: 'ERROR', error: String(error.message || error)}), 'utf8');
}
'''
    return execute_mjs(source, folder, 45)


def run_shots(shots: list[dict], out_dir: Path, space_name: str = "flow-replicator",
              url: str = FLOW_URL, timeout: float = 240, runtime_dir: Path | None = None) -> dict:
    """Commit one receipt at a time; stop the entire batch on any failure.

    A pending receipt is written BEFORE invoking the browser. After an interrupted
    submission it blocks automatic retries, preventing duplicate paid generation.
    """
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    runtime_dir = runtime_dir or ROOT / ".tmp" / "flow-ego"
    results = []
    for shot in shots:
        fingerprint = _fingerprint(shot)
        receipt = out_dir / f"shot{shot['shot']:02d}_{fingerprint}.json"
        if receipt.exists():
            previous = json.loads(receipt.read_text(encoding="utf-8"))
            if previous.get("status") == "SUCCESS" and Path(previous.get("video", "")).is_file() and Path(previous["video"]).stat().st_size:
                results.append({**previous, "skipped": True})
                continue
            return {"status": "NEEDS_HUMAN_VERIFY", "error": "Previous attempt requires review; no automatic resubmission", "receipt": str(receipt), "results": results}
        attempt = uuid.uuid4().hex
        video_dir = out_dir / f"shot{shot['shot']:02d}_{attempt}"
        video_dir.mkdir(exist_ok=False)
        video = video_dir / f"shot{shot['shot']:02d}.mp4"
        # Exclusive receipt creation also prevents concurrent duplicate submits.
        with receipt.open("x", encoding="utf-8") as handle:
            json.dump({"status": "PENDING", "shot": shot["shot"], "video": str(video)}, handle)
        round_dir = Path(runtime_dir).resolve() / attempt
        source = render_ego_generate_mjs(shot, space_name, round_dir / "result.json", video, url, timeout)
        result = execute_mjs(source, round_dir, timeout + 120)
        if result["status"] == "SUCCESS":
            if result.get("video") != video.as_posix() or not video.is_file() or not video.stat().st_size:
                result = {"status": "DOWNLOAD_FAILED", "error": "Missing or unexpected downloaded video"}
        result = {**result, "shot": shot["shot"], "fingerprint": fingerprint}
        temporary = video_dir / "receipt.json"
        temporary.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(receipt)
        results.append(result)
        if result["status"] != "SUCCESS":
            return {"status": result["status"], "results": results}
    return {"status": "SUCCESS", "results": results}


def _shots_arg(value: str) -> list[int]:
    try:
        values = [int(part.strip()) for part in value.split(",")]
        if not values or any(n <= 0 for n in values):
            raise ValueError
        return sorted(set(values))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Use positive shot numbers, e.g. 1,2") from exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    probe = sub.add_parser("probe")
    plan = sub.add_parser("plan")
    run = sub.add_parser("run")
    for command in (plan, run):
        command.add_argument("--task-dir", type=Path, required=True)
        command.add_argument("--shots", type=_shots_arg)
    for command in (probe, run):
        command.add_argument("--space", default="flow-replicator")
        command.add_argument("--url", default=FLOW_URL)
    run.add_argument("--out-dir", type=Path)
    run.add_argument("--dry-run", action="store_true")
    run.add_argument("--timeout", type=float, default=240)
    args = parser.parse_args(argv)
    try:
        if args.command == "probe":
            round_dir = ROOT / ".tmp" / "flow-ego" / uuid.uuid4().hex
            result = execute_mjs(render_ego_probe_mjs(args.url, args.space, round_dir / "result.json"), round_dir, 90)
        else:
            shots = load_task_shots(args.task_dir, args.shots)
            if args.command == "plan" or args.dry_run:
                result = {"status": "PLANNED", "shots": shots}
            else:
                if not math.isfinite(args.timeout) or args.timeout <= 0:
                    raise ValueError("timeout must be positive and finite")
                result = run_shots(shots, args.out_dir or args.task_dir / "04_videos" / "ego_verify",
                                   args.space, args.url, args.timeout)
        # Separate final browser invocation, after observing success. A fully
        # skipped batch has no active browser round to finish.
        active = ([result] if result["status"] == "READY" else
                  [r for r in result.get("results", []) if not r.get("skipped")])
        if result["status"] in {"READY", "SUCCESS"} and active and active[-1].get("space_id") is not None:
            cleanup = finish_ego_space(active[-1]["space_id"])
            if cleanup["status"] != "FINISHED":
                result["cleanup"] = cleanup
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["status"] in {"PLANNED", "SUCCESS", "READY"} else 2
    except (ValueError, OSError) as exc:
        print(json.dumps({"status": "ERROR", "error": str(exc)}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
