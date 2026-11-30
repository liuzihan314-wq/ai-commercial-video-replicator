"""Offline regression tests; no browser, quota or third-party Python imports."""

from __future__ import annotations

import contextlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import flow_ego_runner as runner


def fixture(directory: Path, legacy: bool = False) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    frames = directory / ("keyframes" if legacy else "03_frames")
    frames.mkdir()
    paragraphs = []
    for number in (1, 2):
        for suffix in ("sf", "ef"):
            (frames / f"shot{number if legacy else str(number).zfill(2)}_{suffix}.jpg").write_bytes(b"frame")
        paragraphs.append(f'''**Shot {number}（成片取 2s）**
首帧图词：
```text
IMAGE ONLY
```
尾帧图词：
```text
END IMAGE ONLY
```
微动作词（视频 · 帧模式）：

```text
Motion {number}: steady camera, a woman lifts a ceramic bell.
```
- 中文翻译：少女举起陶铃。
''')
    (directory / "analysis.md").write_text("\n".join(paragraphs), encoding="utf-8")


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="flow-ego-test-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.task = self.base / "task"
        fixture(self.task)

    @unittest.skip("Private integration fixture is not distributed")
    def test_real_task(self):
        pass

    def test_filter_and_legacy_frames(self):
        fixture(self.base / "old", legacy=True)
        shots = runner.load_task_shots(self.base / "old", [2])
        self.assertEqual(len(shots), 1)
        self.assertEqual(shots[0]["shot"], 2)
        self.assertIn("keyframes", shots[0]["start_frame"])
        self.assertEqual(shots[0]["prompt"], "Motion 2: steady camera, a woman lifts a ceramic bell.")

    def test_invalid_selection(self):
        for values in ([], [0], [-1], [3], ["1"]):
            with self.subTest(values=values), self.assertRaises(ValueError):
                runner.load_task_shots(self.task, values)

    def test_missing_frame(self):
        (self.task / "03_frames" / "shot02_ef.jpg").unlink()
        with self.assertRaisesRegex(ValueError, "missing ef"):
            runner.load_task_shots(self.task)

    def test_missing_workbench_duration_fails_closed(self):
        path = self.task / "analysis.md"
        path.write_text(path.read_text(encoding="utf-8").replace("成片取 2s", "时长待定"), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "workbench duration"):
            runner.load_task_shots(self.task)

    def test_no_image_prompt_fallback(self):
        path = self.task / "analysis.md"
        path.write_text(path.read_text(encoding="utf-8").replace("微动作词", "未标注词"), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "English motion"):
            runner.load_task_shots(self.task)

    def test_duplicate_shot(self):
        path = self.task / "analysis.md"
        path.write_text(path.read_text(encoding="utf-8").replace("Shot 2", "Shot 1"), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            runner.load_task_shots(self.task)

    def test_cli_plan_and_dry_run_are_read_only(self):
        for command, extra in (("plan", []), ("run", ["--dry-run"])):
            with self.subTest(command=command), patch.object(runner, "execute_mjs", side_effect=AssertionError("Browser invoked")):
                before = set(self.task.rglob("*"))
                stream = io.StringIO()
                with contextlib.redirect_stdout(stream):
                    code = runner.main([command, "--task-dir", str(self.task), "--shots", "1", *extra])
                self.assertEqual(code, 0)
                result = json.loads(stream.getvalue())
                self.assertEqual(result["status"], "PLANNED")
                self.assertEqual(len(result["shots"]), 1)
                self.assertEqual(before, set(self.task.rglob("*")))

    def test_cli_error_json(self):
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            code = runner.main(["plan", "--task-dir", str(self.task), "--shots", "9"])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(stream.getvalue())["status"], "ERROR")

    def test_windows_utf8_module_entry(self):
        folder = self.base / "中文 round"
        source = runner.render_ego_probe_mjs(runner.FLOW_URL, "中文工作台", folder / "result.json")

        def fake_run(command, **kwargs):
            self.assertEqual(command[1:3], ["nodejs", "-e"])
            self.assertEqual(command[3], f"await import('{(folder / 'task.mjs').as_uri()}')")
            self.assertTrue(command[3].isascii())
            self.assertEqual((folder / "task.mjs").read_text(encoding="utf-8"), source)
            (folder / "result.json").write_text('{"status":"READY"}', encoding="utf-8")
            return subprocess.CompletedProcess(command, 0, "", "")

        with patch.object(runner.shutil, "which", return_value="ego-browser.cmd"), patch.object(runner.subprocess, "run", side_effect=fake_run):
            self.assertEqual(runner.execute_mjs(source, folder)["status"], "READY")

    def test_process_timeout_never_retries(self):
        with patch.object(runner.shutil, "which", return_value="ego-browser"), patch.object(runner.subprocess, "run", side_effect=subprocess.TimeoutExpired("ego", 3)) as mock:
            result = runner.execute_mjs("// source", self.base / "round", 3)
        self.assertEqual(result["status"], "TIMEOUT")
        self.assertEqual(mock.call_count, 1)

    def test_missing_cli(self):
        with patch.object(runner.shutil, "which", return_value=None):
            self.assertEqual(runner.execute_mjs("", self.base / "round")["status"], "ERROR")

    def test_bad_cli_output(self):
        for text in ("[]", "broken", '{"status":"UNKNOWN"}'):
            folder = self.base / str(len(list(self.base.iterdir())))

            def fake_run(*args, **kwargs):
                (folder / "result.json").write_text(text, encoding="utf-8")
                return subprocess.CompletedProcess([], 0, "", "")

            with patch.object(runner.shutil, "which", return_value="ego-browser"), patch.object(runner.subprocess, "run", side_effect=fake_run):
                self.assertEqual(runner.execute_mjs("", folder)["status"], "ERROR")

    def test_batch_success_idempotency_and_original_protection(self):
        shots = runner.load_task_shots(self.task)
        out = self.task / "04_videos" / "ego_verify"
        original = self.task / "04_videos" / "01_shot1.mp4"
        original.parent.mkdir()
        original.write_bytes(b"original")

        def fake_execute(source, folder, timeout):
            cfg = json.loads(source.split("const cfg = ", 1)[1].split(";\n", 1)[0])
            Path(cfg["video"]).write_bytes(b"video")
            return {"status": "SUCCESS", "video": cfg["video"]}

        with (patch.object(runner, "execute_mjs", side_effect=fake_execute) as mock,
              patch.object(runner, "verify_download", return_value=3.01) as verify):
            self.assertEqual(runner.run_shots(shots, out)["status"], "SUCCESS")
            self.assertEqual(verify.call_count, 2)
            again = runner.run_shots(shots, out)
            self.assertTrue(all(r["skipped"] for r in again["results"]))
            self.assertEqual(mock.call_count, 2)
        self.assertEqual(original.read_bytes(), b"original")

    def test_batch_stops_and_blocks_resubmit_on_gate_timeout_or_error(self):
        shots = runner.load_task_shots(self.task)
        for status in ("NEEDS_HUMAN_VERIFY", "TIMEOUT", "UI_UNSUPPORTED", "ERROR"):
            out = self.base / status
            with self.subTest(status=status), patch.object(runner, "execute_mjs", return_value={"status": status}) as mock:
                self.assertEqual(runner.run_shots(shots, out)["status"], status)
                self.assertEqual(mock.call_count, 1)
                self.assertEqual(runner.run_shots(shots, out)["status"], "NEEDS_HUMAN_VERIFY")
                self.assertEqual(mock.call_count, 1)

    def test_pending_receipt_prevents_paid_retry(self):
        shots = runner.load_task_shots(self.task, [1])
        out = self.base / "out"
        with patch.object(runner, "execute_mjs", side_effect=RuntimeError("Interrupted")):
            with self.assertRaises(RuntimeError):
                runner.run_shots(shots, out)
        with patch.object(runner, "execute_mjs", side_effect=AssertionError("Retry")):
            self.assertEqual(runner.run_shots(shots, out)["status"], "NEEDS_HUMAN_VERIFY")

    def test_success_without_video_rejected(self):
        with patch.object(runner, "execute_mjs", return_value={"status": "SUCCESS", "video": "unexpected.mp4"}):
            result = runner.run_shots(runner.load_task_shots(self.task, [1]), self.base / "out")
        self.assertEqual(result["status"], "DOWNLOAD_FAILED")

    def test_download_metadata_must_match_requested_duration_and_aspect(self):
        for width, height, duration, error in ((720, 1280, "4.04", None),
                                               (720, 1280, "8.04", "expected 4s"),
                                               (1280, 720, "4.04", "not 9:16")):
            metadata = {"streams": [{"width": width, "height": height}], "format": {"duration": duration}}
            process = subprocess.CompletedProcess([], 0, json.dumps(metadata))
            with self.subTest(duration=duration, width=width), patch.object(runner.subprocess, "run", return_value=process):
                if error:
                    with self.assertRaisesRegex(ValueError, error):
                        runner.verify_download(self.base / "download.mp4", 4)
                else:
                    self.assertEqual(runner.verify_download(self.base / "download.mp4", 4), 4.04)

    def test_timeout_validation(self):
        for value in (0, -1, float("inf"), float("nan")):
            with self.assertRaises(ValueError):
                runner.render_ego_generate_mjs({}, "space", self.base / "r.json", self.base / "v.mp4", timeout=value)

    def test_cli_finishes_success_in_separate_round_only(self):
        for status in ("READY", "NEEDS_HUMAN_VERIFY", "TIMEOUT"):
            stream = io.StringIO()
            with self.subTest(status=status), patch.object(runner, "execute_mjs", return_value={"status": status, "space_id": 7}), patch.object(runner, "finish_ego_space", return_value={"status": "FINISHED"}) as finish:
                with contextlib.redirect_stdout(stream):
                    code = runner.main(["probe"])
                if status == "READY":
                    finish.assert_called_once_with(7)
                    self.assertEqual(code, 0)
                else:
                    finish.assert_not_called()
                    self.assertEqual(code, 2)


# Execute the emitted module against a small mock of the documented ego API.
# Node's real parser checks top-level await, escapes and complete module syntax.
NODE = shutil.which("node")


@unittest.skipUnless(NODE, "Node is required to execute generated MJS regression tests")
class JavascriptTests(unittest.TestCase):
    def test_exact_emitted_modules_parse(self):
        out = Path(tempfile.gettempdir()) / "flow-parser-result.json"
        for source in (runner.render_ego_probe_mjs(runner.FLOW_URL, "中文任务", out),
                       runner.render_ego_generate_mjs({"shot": 1, "prompt": "'\"\\\n中文"}, "space", out, out.with_suffix(".mp4"))):
            completed = subprocess.run([NODE, "--input-type=module", "--check"], input=source,
                                       text=True, encoding="utf-8", capture_output=True, timeout=10)
            self.assertEqual(completed.returncode, 0, completed.stderr)

    def execute(self, *, gate="", url="https://labs.google/fx/tools/flow", generate=False,
                timeout=False, after_click=False, popup=False, unsupported=False,
                thumbnails=None, settings=None):
        out = Path(tempfile.gettempdir()) / "flow-mock-result.json"
        shot = {"shot": 1, "duration_seconds": 4, "start_frame": '\x43:/\u4e2d\u6587/first.jpg', "end_frame": '\x43:/\u4e2d\u6587/end.jpg', "prompt": "A woman lifts a bell. 'quoted'\nMotion."}
        source = (runner.render_ego_generate_mjs(shot, "space", out, out.with_suffix(".mp4"), timeout=0.1)
                  if generate else runner.render_ego_probe_mjs(url, "space", out))
        options = json.dumps(dict(gate=gate, url=url, timeout=timeout, after_click=after_click, popup=popup, unsupported=unsupported,
                                  thumbnails=thumbnails, settings=settings))
        harness = r'''
const options = OPTIONS;
const writes = {}, calls = [];
let generated = false, clicked = false, duration = 8, prompt = '';
let clock = 0;
Date.now = () => clock += 40;
globalThis.setTimeout = callback => { callback(); };
const fs = {writeFile: async (p,v) => {writes[p] = v;}, stat: async () => ({size: 100})};
const state = () => ({text: options.gate && (!options.after_click || clicked) ? options.gate : 'Flow', title: 'Flow',
  buttons: options.unsupported ? [] : [{selector:'settings',text:'设置触发器'}],
  inputs: [{selector:'sf',text:'Start frame'}, {selector:'ef',text:'End frame'}], editors: [], videos: []});
const currentSettings = () => '视频 · 720p · ' + duration + ' 秒\ncrop_9_16\nx1';
const mockPage = {
  url: async () => options.url,
  snapshot: async () => 'snapshot',
  screenshot: async () => 'mock.png',
  goto: async () => {calls.push('goto');},
  evaluate: async (fn,spec) => {
    const body = String(fn);
    if (spec?.editor) return {frames: options.thumbnails ?? [['first'],['last']],
      settings: options.settings ?? currentSettings(), prompt};
    if (spec?.text || spec?.aria) return {x:100,y:100};
    if (typeof spec === 'string' && spec.includes('range')) return {steps: 12};
    if (typeof spec === 'string' && spec.includes('设置触发器')) return currentSettings();
    if (typeof spec === 'string' && spec.endsWith('.jpg')) return body.includes('.some(el =>') ? false : {x:100,y:100};
    if (body.includes('flow-video-tile')) return generated && !options.timeout ? [{id:'new',x:100,y:100}] : [];
    if (body.includes('下载媒体内容')) return true;
    if (body.includes('failed:')) return {failed:false};
    return state();
  },
  press: async (selector,key) => { duration = key === 'Home' ? 3 : duration + 1; },
  click: async (selector, opts) => {
    if (opts?.label === 'submit verified Flow shot') { calls.push('generate'); generated = true; }
  },
  mouse: {click: async (_x, _y, opts) => {
    if (opts?.label === 'select frames mode') {calls.push('mode'); clicked = true;}
    if (opts?.label === 'download 720p original') calls.push('download');
  }},
  keyboard: {press: async () => {}, paste: async text => {prompt = text; calls.push('fill');}},
  waitForFunction: async () => true,
  waitForSelector: async () => {},
  waitForFileChooser: async () => ({setFiles: async path => {calls.push(path.endsWith('first.jpg') ? 'sf' : 'ef');}}),
  waitForEvent: async () => ({suggestedFilename: () => 'new.mp4', saveAs: async () => {calls.push('saveAs');}})
};
const mockTask = {spaceId:7,page:() => mockPage,tabs:async () => options.popup ? [{url:'https://accounts.google.com/ServiceLogin'}] : [],handOff:async () => {calls.push('handoff');}};
globalThis.listTaskSpaces = async () => [];
globalThis.taskSpace = async () => mockTask;
'''.replace("OPTIONS", options)
        source = source.replace("const fs = await import('node:fs/promises');", "")
        program = harness + source + "\nconsole.log(JSON.stringify({writes,calls}));"
        completed = subprocess.run([NODE, "--input-type=module"], input=program, text=True,
                                   encoding="utf-8", capture_output=True, timeout=15)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        observed = json.loads(completed.stdout)
        return json.loads(observed["writes"][str(out.resolve()).replace("\\", "/")]), observed["calls"]

    def test_probe_ready(self):
        result, _ = self.execute()
        self.assertEqual(result["status"], "READY")
        self.assertEqual(len(result["file_inputs"]), 2)

    def test_all_gate_signals_stop_before_navigation_or_actions(self):
        for signal in ("recaptcha", "Verify you are human", "Sign in", "unusual traffic", "We detected unusual activity", "我们发现了一些异常活动", "quota exceeded", "Too many requests", "Not enough credits", "请登录", "滑块验证", "风控"):
            with self.subTest(signal=signal):
                result, calls = self.execute(gate=signal, generate=True)
                self.assertEqual(result["status"], "NEEDS_HUMAN_VERIFY")
                self.assertEqual(calls, ["handoff"])
                self.assertIn("dom", result["diagnostics"])
                self.assertIn("screenshot", result["diagnostics"])

    def test_login_redirect_and_popup_stop(self):
        for args in ({"url": "https://accounts.google.com/ServiceLogin"}, {"popup": True}):
            result, calls = self.execute(**args)
            self.assertEqual(result["status"], "NEEDS_HUMAN_VERIFY")
            self.assertEqual(calls, ["handoff"])

    def test_gate_after_action_stops_immediately(self):
        result, calls = self.execute(gate="Sign in", generate=True, after_click=True)
        self.assertEqual(result["status"], "NEEDS_HUMAN_VERIFY")
        self.assertEqual(calls, ["goto", "mode", "sf", "ef", "fill", "handoff"])

    def test_generation_success_upload_prompt_and_download_order(self):
        result, calls = self.execute(generate=True)
        self.assertEqual(result["status"], "SUCCESS", result)
        self.assertEqual(calls, ["goto", "mode", "sf", "ef", "fill", "generate", "download", "saveAs"])

    def test_frame_gate_rejects_missing_extra_or_duplicate_thumbnails(self):
        for thumbs in ([], [["first"], []], [["first", "extra"], ["last"]], [["same"], ["same"]]):
            with self.subTest(thumbs=thumbs):
                result, calls = self.execute(generate=True, thumbnails=thumbs)
                self.assertIn("Frame gate", result["error"])
                self.assertNotIn("generate", calls)

    def test_settings_gate_rejects_each_wrong_value(self):
        for settings in ("视频 · 720p · 8 秒 crop_9_16 x1", "视频 · 720p · 4 秒 crop_16_9 x1",
                         "视频 · 720p · 4 秒 crop_9_16 x10", "视频 · 720p · 14 秒 crop_9_16 x1",
                         "视频 · 720p · 4 秒 crop_9_16 x1 x2", ""):
            with self.subTest(settings=settings):
                result, calls = self.execute(generate=True, settings=settings)
                self.assertIn("Settings gate", result["error"])
                self.assertNotIn("generate", calls)

    def test_generation_deadline(self):
        result, calls = self.execute(generate=True, timeout=True)
        self.assertEqual(result["status"], "TIMEOUT", result)
        self.assertEqual(calls.count("generate"), 1)
        self.assertNotIn("download", calls)

    def test_unsupported_ui_is_not_clicked(self):
        result, calls = self.execute(generate=True, unsupported=True)
        self.assertEqual(result["status"], "UI_UNSUPPORTED")
        self.assertEqual(calls, ["goto"])


if __name__ == "__main__":
    unittest.main()
