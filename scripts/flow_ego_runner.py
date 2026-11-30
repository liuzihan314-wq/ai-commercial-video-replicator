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
        duration = re.search(r"(?:建议时长|成片取|建议生成)\s*([0-9]+(?:\.[0-9]+)?)\s*s", header[0], re.I)
        if not duration or not 0 < float(duration[1]) < math.inf:
            raise ValueError(f"Shot {number}: missing or invalid workbench duration")
        # Match the workbench card: round up the edit duration, with a 3s floor.
        seconds = max(3, math.ceil(float(duration[1]) - 1e-6))
        result.append({"shot": number, "duration_seconds": seconds, "start_frame": frames[0], "end_frame": frames[1],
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
    /recaptcha|captcha|verify you are human|sign\s*in|log\s*in|unusual traffic|unusual activity|too many requests|quota|rate limit|insufficient credits|not enough credits|resource exhausted|验证|驗證|登录|登入|配额|额度|风控|異常流量|异常流量|異常活動|异常活动/i.test(text);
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
  const enteredNew = await clickNamed(/^(?:(?:\+|add)\s*)?(?:New project|Create project|新建项目|创建项目)$/i, 'new project', true);
  if (enteredNew) await new Promise(resolve => setTimeout(resolve, 3500));
  try {
    await page.waitForSelector('button[aria-label="设置触发器"],button[aria-label="Settings"]',
      {state: 'visible', timeout: 12000});
  } catch (_) {
    await observe();
    throw new Stop('UI_UNSUPPORTED', 'Flow settings trigger did not appear');
  }
  // 1b. Modern 2026 Google Flow Studio UI (flow.google.com/project/* with settings trigger)
  let state = await observe();
  const isModernFlow = state.buttons.some(b => /设置触发器|视频\s*·|Nano Banana/i.test(b.text || ''));
  if (isModernFlow) {
    const clickTextBtn = async (spec, label, optional = false) => {
      const pt = await page.evaluate((s) => {
        const tRe = s.text ? new RegExp(s.text, 'i') : null;
        const tNot = s.notText ? new RegExp(s.notText, 'i') : null;
        const aRe = s.aria ? new RegExp(s.aria, 'i') : null;
        const list = [...document.querySelectorAll('button, [role="radio"], [role="menuitem"], [role="option"]')].filter(el => {
          const r = el.getBoundingClientRect();
          if (r.width <= 0 || r.height <= 0) return false;
          const t = (el.innerText || '').trim();
          const a = el.getAttribute('aria-label') || '';
          if (tRe && !tRe.test(t)) return false;
          if (tNot && tNot.test(t)) return false;
          if (aRe && !aRe.test(a)) return false;
          return true;
        });
        const target = list[list.length - 1];
        if (!target) return null;
        const r = target.getBoundingClientRect();
        return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
      }, spec);
      if (!pt) {
        if (optional) return false;
        throw new Stop('UI_UNSUPPORTED', 'Missing modern Flow control: ' + label);
      }
      await page.mouse.click(pt.x, pt.y, { label });
      await new Promise(resolve => setTimeout(resolve, 600));
      return true;
    };

    const settings = 'button[aria-label="设置触发器"],button[aria-label="Settings"]';
    const durationSlider = 'input[type="range"][aria-label="时长"],input[type="range"][aria-label="Duration"]';
    const editor = '.base-prompt-box [role="textbox"][contenteditable="true"]';
    await page.click(settings, {label: 'open Flow settings'});
    await clickTextBtn({ text: '(?:^|\\n)(?:视频|Video)$' }, 'select video mode');
    await clickTextBtn({ text: '(?:^|\\n)(?:帧|Frames)$' }, 'select frames mode');
    await clickTextBtn({ text: '(?:^|\\n)9:16$' }, 'select 9:16 aspect');
    await clickTextBtn({ text: '^720p$' }, 'select 720p resolution');
    await clickTextBtn({ text: '^x1$' }, 'select x1 count');

    const durationIn = text => [...text.matchAll(/(?:^|[^\d.])(\d+(?:\.\d+)?)\s*(?:秒|s(?:ec(?:ond)?s?)?\b)/gi)]
      .map(match => Number(match[1]));
    const readSettings = () => page.evaluate(selector => {
      const triggers = [...document.querySelectorAll(selector)].filter(el => el.getClientRects().length);
      return triggers.length === 1 ? triggers[0].innerText.trim() : '';
    }, settings);
    const slider = await page.evaluate(selector => {
      const inputs = [...document.querySelectorAll(selector)].filter(el => el.getClientRects().length);
      if (inputs.length !== 1) return null;
      const {min, max, step} = inputs[0];
      return {steps: (Number(max) - Number(min)) / Number(step)};
    }, durationSlider);
    if (!slider || !Number.isInteger(slider.steps) || slider.steps < 0 || slider.steps > 60) {
      throw new Stop('UI_UNSUPPORTED', 'Unrecognized Flow duration slider');
    }
    await page.press(durationSlider, 'Home');
    let durations = durationIn(await readSettings());
    for (let i = 0; durations.length === 1 && durations[0] < cfg.shot.duration_seconds && i < slider.steps; i++) {
      await page.press(durationSlider, 'ArrowRight');
      durations = durationIn(await readSettings());
    }
    if (durations.length !== 1 || durations[0] !== cfg.shot.duration_seconds) {
      throw new Stop('UI_UNSUPPORTED', 'Flow cannot select requested duration: ' + cfg.shot.duration_seconds + 's');
    }
    await page.click(settings, {label: 'close Flow settings'});

    // Attach Start & End frames via picker ("开始"/"结束" -> upload or select -> "添加到提示")
    const attachModernFrame = async (slotRegex, filePath, slotLabel) => {
      const baseName = filePath.split(/[\\/]/).pop();
      await page.keyboard.press('Escape');
      await new Promise(resolve => setTimeout(resolve, 350));
      await clickTextBtn({ text: slotRegex }, 'open ' + slotLabel);
      await new Promise(resolve => setTimeout(resolve, 800));
      const alreadyListed = await page.evaluate(name =>
        [...document.querySelectorAll('[role="listbox"] [role="option"]')].some(el =>
          el.getClientRects().length && el.innerText.split('\n').some(line => line.trim() === name)), baseName);
      if (!alreadyListed) {
        const chooserPromise = page.waitForFileChooser({timeout: 15000});
        chooserPromise.catch(() => {});
        await clickTextBtn({text: '上传媒体|Upload media'}, 'upload ' + slotLabel);
        const chooser = await chooserPromise;
        await chooser.setFiles(filePath);
      }
      await page.waitForFunction(name => {
        const matches = [...document.querySelectorAll('[role="listbox"] [role="option"]')]
          .filter(el => el.getClientRects().length && el.innerText.split('\n').some(line => line.trim() === name));
        return matches.length === 1 && !matches[0].querySelector('[role="progressbar"],mat-spinner') &&
          !/正在上传|uploading/i.test(matches[0].innerText);
      }, baseName, {timeout: 45000});
      const item = await page.evaluate(name => {
        const matches = [...document.querySelectorAll('[role="listbox"] [role="option"]')]
          .filter(el => el.getClientRects().length && el.innerText.split('\n').some(line => line.trim() === name));
        if (matches.length !== 1) return null;
        const r = matches[0].getBoundingClientRect();
        return {x: r.left + r.width / 2, y: r.top + r.height / 2};
      }, baseName);
      if (!item) throw new Stop('UI_UNSUPPORTED', 'Cannot identify uploaded frame: ' + baseName);
      await page.mouse.click(item.x, item.y, {label: 'select ' + slotLabel});
      await page.waitForFunction(() => {
        const picker = document.querySelector('[role="listbox"]');
        if (!picker?.getClientRects().length) return true;
        return [...document.querySelectorAll('button')].some(el =>
          el.getClientRects().length && !el.disabled && el.getAttribute('aria-disabled') !== 'true' &&
          /^(?:添加到提示|Add to prompt)$/i.test(el.innerText.trim()));
      }, undefined, {timeout: 15000});
      await clickTextBtn({text: '^(?:添加到提示|Add to prompt)$'}, 'add ' + slotLabel + ' to prompt', true);
      await page.waitForFunction(() => ![...document.querySelectorAll('[role="listbox"]')]
        .some(el => el.getClientRects().length), undefined, {timeout: 15000});
    };

    await attachModernFrame('^(?:开始|Start)$', cfg.shot.start_frame, 'start frame');
    await attachModernFrame('^(?:结束|End)$', cfg.shot.end_frame, 'end frame');
    try {
      await page.waitForFunction(() => {
        const images = [...document.querySelectorAll('.base-prompt-box flow-ingredient-bar .frame-trigger button img')];
        return images.length === 2 && images.every(img => img.complete && img.naturalWidth > 0);
      }, undefined, {timeout: 12000});
    } catch (_) {
      throw new Stop('UI_UNSUPPORTED', 'Frame gate: prompt thumbnails did not finish loading');
    }

    const readComposer = () => page.evaluate(({editor, settings}) => {
      const visible = el => {
        const rect = el.getBoundingClientRect();
        const style = getComputedStyle(el);
        return rect.width > 0 && rect.height > 0 && style.visibility === 'visible' && style.opacity !== '0';
      };
      const editors = [...document.querySelectorAll(editor)].filter(visible);
      if (editors.length !== 1) return {frames: [], settings: '', prompt: ''};
      const input = editors[0], bounds = input.getBoundingClientRect();
      const box = input.closest('.base-prompt-box');
      const bars = [...box.querySelectorAll('flow-ingredient-bar .ingredient-bar-container')].filter(visible);
      const triggers = [...box.querySelectorAll(settings)].filter(visible);
      const slots = bars.length === 1 ? [...bars[0].children] : [];
      const swap = slots[1]?.getAttribute('aria-label') || '';
      const frames = slots.length === 3 && /交换第一帧和最后一帧|swap.*(?:first|start).*?(?:last|end)/i.test(swap)
        ? [slots[0], slots[2]].map(slot => [...slot.querySelectorAll('button img')].filter(img => {
            // The image can extend underneath the editor but is clipped by its slot.
            const r = slot.getBoundingClientRect();
            return slot.matches('.frame-trigger') && visible(img) &&
              (r.bottom <= bounds.top + 2 || r.right <= bounds.left + 2) &&
              img.complete && img.naturalWidth > 0 && img.naturalHeight > 0 && img.currentSrc;
          }).map(img => img.currentSrc))
        : [];
      return {frames, settings: triggers.length === 1 ? triggers[0].innerText.trim() : '',
        prompt: input.innerText.trim()};
    }, {editor, settings});
    const verifyThumbnails = state => {
      if (state.frames.length !== 2 || state.frames.some(slot => slot.length !== 1) ||
          state.frames[0][0] === state.frames[1][0]) {
        throw new Stop('UI_UNSUPPORTED', 'Frame gate: expected one loaded thumbnail in each prompt frame slot');
      }
    };
    verifyThumbnails(await readComposer());

    const findVideoTiles = () => page.evaluate(() => [...document.querySelectorAll('flow-video-tile')].flatMap(tile => {
      const image = tile.querySelector('img');
      const icon = [...tile.querySelectorAll('mat-icon')].find(el => el.textContent.trim() === 'play_circle');
      const r = tile.getBoundingClientRect();
      return icon && image?.currentSrc && r.width > 0 && r.height > 0
        ? [{id: image.currentSrc, x: r.left + r.width / 2, y: r.top + r.height / 2}] : [];
    }));
    const baselineTiles = new Set((await findVideoTiles()).map(tile => tile.id));

    await page.click(editor, {label: 'focus Flow prompt input'});
    await page.keyboard.press('ControlOrMeta+a');
    await page.keyboard.paste(cfg.shot.prompt);
    await observe();
    const composer = await readComposer();
    verifyThumbnails(composer);
    const normalized = text => text.replace(/\s+/g, ' ').trim();
    if (normalized(composer.prompt) !== normalized(cfg.shot.prompt)) {
      throw new Stop('UI_UNSUPPORTED', 'Prompt text did not match the shot');
    }
    const actualDurations = durationIn(composer.settings);
    const aspects = [...composer.settings.matchAll(/(?:^|\s|·)(crop_\d+_\d+|\d+\s*:\s*\d+)(?=$|\s|·)/gi)];
    const counts = [...composer.settings.matchAll(/(?:^|\s|·)(?:x|×)\s*(\d+)(?=$|\s|·)/gi)];
    if (actualDurations.length !== 1 || actualDurations[0] !== cfg.shot.duration_seconds ||
        aspects.length !== 1 || !/^(?:9\s*:\s*16|crop_9_16)$/i.test(aspects[0][1]) ||
        counts.length !== 1 || counts[0][1] !== '1' ||
        !/^(?:视频|Video)\s*·/i.test(composer.settings)) {
      throw new Stop('UI_UNSUPPORTED', 'Settings gate: expected ' + cfg.shot.duration_seconds +
        's, 9:16, x1 video; read ' + JSON.stringify(composer.settings));
    }
    await page.click('.base-prompt-box button[aria-label="开始生成"], .base-prompt-box button[aria-label="Generate"], .base-prompt-box button[aria-label="Create"]',
      {label: 'submit verified Flow shot'});

    // Poll until a new generated VIDEO card (with play_circle badge) finishes rendering
    const deadline = Date.now() + cfg.timeout;
    let ready = false;
    while (Date.now() < deadline) {
      await new Promise(resolve => setTimeout(resolve, 4000));
      await observe();
      const textState = await page.evaluate(() => {
        const text = document.body.innerText || '';
        return {
          failed: /generation failed|couldn.t generate|生成失败|无法生成/i.test(text)
        };
      });
      if (textState.failed) throw new Stop('GENERATION_FAILED', 'Flow generation failed');
      const fresh = (await findVideoTiles()).filter(tile => !baselineTiles.has(tile.id));
      if (fresh.length > 1) throw new Stop('UI_UNSUPPORTED', 'Multiple new Flow video tiles');
      if (fresh.length === 1) {
        await page.mouse.click(fresh[0].x, fresh[0].y, { label: 'open generated video' });
        await new Promise(resolve => setTimeout(resolve, 2500));
        ready = true;
        break;
      }
    }
    if (!ready) throw new Stop('TIMEOUT', 'Generation deadline exceeded');

    // Wait for download button to become enabled (rendering finished), then download 720p MP4
    const downloadDeadline = Date.now() + 45000;
    while (Date.now() < downloadDeadline) {
      const enabled = await page.evaluate(() => {
        const b = document.querySelector('button[aria-label="下载媒体内容"], button[aria-label*="Download" i]');
        return Boolean(b && !b.disabled && b.getBoundingClientRect().width > 0);
      });
      if (enabled) break;
      await new Promise(resolve => setTimeout(resolve, 3000));
    }
    await clickTextBtn({ aria: '下载媒体内容|Download' }, 'open download menu');
    const downloadPromise = page.waitForEvent('download', { timeout: 45000 });
    downloadPromise.catch(() => {});
    await clickTextBtn({ text: '720p|原始尺寸|Original' }, 'download 720p original');
    const download = await downloadPromise;
    if (!/\.mp4$/i.test(download.suggestedFilename())) throw new Stop('DOWNLOAD_FAILED', 'Expected MP4 download, got ' + download.suggestedFilename());
    await download.saveAs(cfg.video);
    const stat = await fs.stat(cfg.video);
    if (!stat.size) throw new Stop('DOWNLOAD_FAILED', 'Empty video download');
    await writeResult({status: 'SUCCESS', shot: cfg.shot.shot, video: cfg.video, bytes: stat.size,
      duration_seconds: cfg.shot.duration_seconds, settings: composer.settings, frame_thumbnails: 2});
  } else {
    throw new Stop('UI_UNSUPPORTED', 'Flow composer does not expose verifiable frame slots and settings');
  }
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
    digest = hashlib.sha256(f'{shot["duration_seconds"]}s|9:16|x1|{shot["prompt"]}'.encode("utf-8"))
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


def verify_download(video: Path, duration_seconds: int) -> float:
    """Reject playable downloads with the wrong duration or aspect ratio."""
    try:
        completed = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height:format=duration", "-of", "json", str(video)],
            capture_output=True, check=True, timeout=30,
        )
        metadata = json.loads(completed.stdout)
        stream = metadata["streams"][0]
        duration = float(metadata["format"]["duration"])
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError, TypeError) as exc:
        raise ValueError("Cannot verify downloaded video with ffprobe") from exc
    if not math.isfinite(duration) or abs(duration - duration_seconds) > 0.15:
        raise ValueError(f"Downloaded video is {duration:g}s; expected {duration_seconds}s")
    if stream["width"] <= 0 or stream["height"] <= 0 or stream["width"] * 16 != stream["height"] * 9:
        raise ValueError("Downloaded video is not 9:16")
    return duration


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
            try:
                if result.get("video") != video.as_posix() or not video.is_file() or not video.stat().st_size:
                    raise ValueError("Missing or unexpected downloaded video")
                result["verified_duration_seconds"] = verify_download(video, shot["duration_seconds"])
            except ValueError as exc:
                result.update(status="DOWNLOAD_FAILED", error=str(exc))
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
