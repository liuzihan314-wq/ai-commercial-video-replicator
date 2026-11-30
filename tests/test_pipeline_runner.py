"""pipeline_runner 单测：沙盒重抽事件流、半自动提示、BYOK 解析与降级、端到端真跑。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import app_config  # noqa: E402
import pipeline_runner as pr  # noqa: E402

DEMO = ROOT / "examples" / "taofeng_demo"
TMP_ROOT = ROOT / ".tmp" / "goal1" / "pipeline_tests"


def _fake_config(gemini_key: str = "") -> app_config.AppConfig:
    return app_config.AppConfig(
        project_root=ROOT,
        data_dir=ROOT / "data",
        port=8765,
        app_mode="api",
        ffmpeg_bin="ffmpeg",
        ffprobe_bin="ffprobe",
        codex_cli_bin="",
        notion_data_source_id="",
        deepseek_api_key="",
        deepseek_base_url="https://api.deepseek.com",
        deepseek_model="deepseek-chat",
        gemini_api_key=gemini_key,
        browser_bin=None,
    )


def _read_events(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# ---------------------------------------------------------------------------
# ReplaySandboxProvider：确定性打回重抽
# ---------------------------------------------------------------------------

def test_sandbox_shot2_rework_then_pass() -> None:
    provider = pr.ReplaySandboxProvider()
    shot2 = provider.list_shots(DEMO)[1].stem
    clip = DEMO / "generated" / f"{shot2}.mp4"

    first = provider.critique_keyframes(
        DEMO, shot2, 1, provider.generate_keyframes(DEMO, shot2, 1, "")
    )
    assert first.score == 7.6 and first.passed is False
    assert first.issues and "手指" in first.issues[0]
    assert first.revision_prompt and first.revision_prompt.isascii()

    second = provider.critique_keyframes(
        DEMO, shot2, 2, provider.generate_keyframes(DEMO, shot2, 2, first.revision_prompt)
    )
    assert second.score == 9.1 and second.passed is True
    assert second.revision_prompt == ""

    clip_result = provider.critique_clip(DEMO, shot2, 1, clip)
    assert clip_result.passed is True
    assert clip_result.cut_range and clip_result.cut_range.startswith("0.25-")


def test_sandbox_retry_events_and_retry_cap() -> None:
    out_dir = TMP_ROOT / "retry_events"
    result = pr.run_pipeline(
        DEMO,
        mode="sandbox",
        lang=None,
        out_dir=out_dir,
        threshold=10.0,  # 全部无法达标，强制跑满重试次数
        max_retries=2,
        skip_qc=True,
    )
    assert result.ok is True
    events = _read_events(Path(result.events_file))
    assert events and all({"ts", "stage", "status", "message", "payload"} <= set(e) for e in events)

    shot2_key = [
        e for e in events
        if e["stage"] == "critic_loop"
        and e["payload"].get("stage_label") == "Keyframe Critic"
        and e["payload"].get("target_id") == "02_shot2"
    ]
    assert [e["payload"]["score"] for e in shot2_key] == [7.6, 9.1]
    assert [e["status"] for e in shot2_key] == ["retry", "degraded"]
    assert "REWORK" in shot2_key[0]["message"]

    summary = {item["shot_id"]: item for item in result.summary["shots"]}
    assert summary["02_shot2"]["keyframe_attempts"] == 2
    assert summary["02_shot2"]["degraded"] is True
    assert all(item["keyframe_attempts"] == 2 for item in result.summary["shots"])
    assert set(result.summary["degraded_shots"]) == set(summary)


# ---------------------------------------------------------------------------
# SemiAutoProvider：缺片段中文指引
# ---------------------------------------------------------------------------

def test_semi_auto_missing_clips_gives_guidance(tmp_path: Path) -> None:
    task_dir = tmp_path / "empty_task"
    (task_dir / "generated").mkdir(parents=True)
    result = pr.run_pipeline(
        task_dir, mode="semi", lang=None, out_dir=tmp_path / "out", skip_qc=True
    )
    assert result.ok is False
    assert "generated" in result.summary["error"]
    assert "投喂" in result.summary["error"] or "Flow" in result.summary["error"]
    pipeline_events = [e for e in _read_events(Path(result.events_file)) if e["stage"] == "pipeline"]
    assert pipeline_events[-1]["status"] == "failed"


# ---------------------------------------------------------------------------
# ByokGeminiProvider：无 Key、Mock 解析
# ---------------------------------------------------------------------------

def test_byok_without_key_raises() -> None:
    with pytest.raises(RuntimeError) as excinfo:
        pr.ByokGeminiProvider(config=_fake_config(""))
    message = str(excinfo.value)
    assert "GEMINI_API_KEY" in message
    assert "sandbox" in message and "semi" in message


def test_parse_critic_json_success_and_fence() -> None:
    raw = (
        "```json\n"
        '{"score": 9.2, "issues": [], "revision_prompt": "", "cut_range": "0.25-2.80"}'
        "\n```"
    )
    result = pr.parse_critic_json(raw, "clip", "02_shot2", 2)
    assert result.stage == "clip" and result.target_id == "02_shot2" and result.attempt == 2
    assert result.score == 9.2 and result.passed is True
    assert result.cut_range == "0.25-2.80"

    rework = pr.parse_critic_json(
        '{"score": 7.6, "issues": ["手部穿帮"], "revision_prompt": "Fix the hands."}',
        "keyframe", "02_shot2", 1,
    )
    assert rework.passed is False and rework.revision_prompt == "Fix the hands."


@pytest.mark.parametrize(
    "raw",
    [
        "这不是 JSON",
        '{"issues": []}',
        '{"score": 11, "issues": []}',
        '{"score": 9, "issues": "bad"}',
        '{"score": 9, "issues": [], "cut_range": "2.8-0.2"}',
    ],
)
def test_parse_critic_json_invalid(raw: str) -> None:
    with pytest.raises(ValueError):
        pr.parse_critic_json(raw, "clip", "s1", 1)


def test_byok_mocked_gemini_keyframe_critic(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = pr.ByokGeminiProvider(config=_fake_config("sk-test-0000"))
    captured: dict = {}

    def fake_call(system_prompt: str, user_parts: list[dict]) -> str:
        captured["system"] = system_prompt
        captured["parts"] = user_parts
        return json.dumps(
            {"score": 9.3, "issues": [], "revision_prompt": ""}, ensure_ascii=False
        )

    monkeypatch.setattr(provider, "_extract_frames", lambda *a, **k: [])
    monkeypatch.setattr(provider, "_call_gemini", fake_call)

    shot = provider.list_shots(DEMO)[0].stem
    result = provider.critique_keyframes(
        DEMO, shot, 1, {"clip": str(DEMO / "generated" / f"{shot}.mp4")}
    )
    assert result.score == 9.3 and result.passed is True
    assert result.stage == "keyframe" and result.target_id == shot
    assert "Keyframe Critic" in captured["system"]
    assert any("text" in part for part in captured["parts"])
    # 任何转发内容都不得明文出现 API Key
    assert "sk-test-0000" not in json.dumps(captured, ensure_ascii=False)


# ---------------------------------------------------------------------------
# 自定义 Provider：超过 max_retries 降级保留最佳版本
# ---------------------------------------------------------------------------

class _DegradingProvider(pr.GenerationProvider):
    mode_name = "fake"

    def __init__(self, keyframe_scores: list[float]) -> None:
        self.keyframe_scores = keyframe_scores
        self.calls = 0

    def list_shots(self, task_dir: Path) -> list[Path]:
        return [Path(task_dir) / "generated" / "01_shot1.mp4"]

    def generate_keyframes(self, task_dir, shot_id, attempt, revision_prompt):
        return {"shot_id": shot_id, "attempt": attempt}

    def critique_keyframes(self, task_dir, shot_id, attempt, asset_info):
        self.calls += 1
        score = self.keyframe_scores[min(attempt - 1, len(self.keyframe_scores) - 1)]
        return pr.CriticResult("keyframe", shot_id, attempt, score, score >= 8.5, ["未达标"], "Try again.")

    def generate_clip(self, task_dir, shot_id, attempt, revision_prompt):
        return Path(task_dir) / "generated" / "01_shot1.mp4"

    def critique_clip(self, task_dir, shot_id, attempt, clip_path):
        return pr.CriticResult("clip", shot_id, attempt, 9.0, True, [], "", "0.20-2.60")


def test_custom_provider_degrades_and_keeps_best() -> None:
    provider = _DegradingProvider([6.0, 7.0, 8.0])
    result = pr.run_pipeline(
        DEMO,
        mode="sandbox",
        provider=provider,
        lang=None,
        out_dir=TMP_ROOT / "degrade",
        threshold=8.5,
        max_retries=3,
        skip_qc=True,
    )
    assert result.ok is True
    assert provider.calls == 3  # 上限截断，不再继续重试
    shot = result.summary["shots"][0]
    assert shot["keyframe_attempts"] == 3
    assert shot["keyframe_score"] == 8.0  # 保留最高分版本
    assert shot["keyframe_passed"] is False
    assert shot["degraded"] is True
    assert result.summary["degraded_shots"] == ["01_shot1"]


# ---------------------------------------------------------------------------
# 端到端：examples/taofeng_demo 零 Key 真跑
# ---------------------------------------------------------------------------

def test_sandbox_end_to_end_real_outputs() -> None:
    out_dir = TMP_ROOT / "sandbox_e2e"
    result = pr.run_pipeline(
        DEMO, mode="sandbox", lang="th", out_dir=out_dir, threshold=8.5, max_retries=3
    )
    assert result.ok is True
    merged = Path(result.merged_video or "")
    final = Path(result.subtitled_video or "")
    qc = Path(result.qc_image or "")
    assert merged.is_file() and merged.stat().st_size > 0
    assert final.is_file() and final.stat().st_size > 0
    assert qc.is_file() and qc.stat().st_size > 0

    merged_info = pr._probe_video(merged)
    final_info = pr._probe_video(final)
    assert merged_info["duration"] > 8.0
    assert final_info["width"] == merged_info["width"]
    assert final_info["height"] == merged_info["height"]

    events = _read_events(Path(result.events_file))
    assert events[-1]["stage"] == "pipeline" and events[-1]["status"] == "ok"
    stage_status = {item["stage"]: item["status"] for item in events}
    assert stage_status["preflight"] == "ok"
    assert stage_status["hard_qc"] in ("ok", "warning")
    assert stage_status["critic_loop"] in ("ok", "warning")
    assert stage_status["concat"] == "ok"
    assert stage_status["subtitle"] == "ok"
    assert stage_status["qc"] == "ok"
    assert result.summary.get("cut_boundary_audit")
    assert Path(result.summary["cut_boundary_audit"]).is_file()


def test_parse_shot_guidance_extracts_director_card_and_motion(tmp_path: Path) -> None:
    (tmp_path / "analysis.md").write_text(
        """## 3. 分镜拆解
**Shot 2（建议时长 3s｜9:16｜摆铃）**
- 导演卡：动作动机=把第5只陶铃放上石桌｜情绪与视线=低头专注｜机位与动线=承接Shot 1俯拍

微动作词（视频 · 帧模式 · 3s）：
```text
The woman gently sets the fifth pale stoneware bell onto the linen cloth with her right hand.
```
""",
        encoding="utf-8",
    )
    guidance = pr._parse_shot_guidance(tmp_path)
    assert 2 in guidance
    assert "把第5只陶铃放上石桌" in guidance[2]["director_card"]
    assert "sets the fifth pale stoneware bell" in guidance[2]["motion_prompt"]


def test_byok_critique_includes_prev_tail_and_guidance(tmp_path: Path, monkeypatch) -> None:
    # 准备含 2 镜视频与 analysis.md 的临时任务目录
    gen = tmp_path / "04_videos"
    gen.mkdir(parents=True)
    for name in ("01_shot1.mp4", "02_shot2.mp4"):
        (gen / name).write_bytes((DEMO / "generated" / name).read_bytes())
    (tmp_path / "analysis.md").write_text(
        "**Shot 2（3s）**\n- 导演卡：动作动机=放铃｜情绪与视线=专注｜机位与动线=承接上镜\n\n"
        "微动作词（视频）：\n```text\nSets the ceramic bell gently.\n```\n",
        encoding="utf-8",
    )

    from dataclasses import replace

    cfg = replace(app_config.load_config(), gemini_api_key="test-key")
    provider = pr.ByokGeminiProvider(config=cfg, threshold=8.5)
    captured: list[tuple[str, list[dict]]] = []

    def fake_call(system_prompt: str, user_parts: list[dict]) -> str:
        captured.append((system_prompt, user_parts))
        return json.dumps(
            {"score": 9.1, "issues": [], "revision_prompt": "", "cut_range": "0.25-2.60"}
        )

    monkeypatch.setattr(provider, "_call_gemini", fake_call)

    kf_res = provider.critique_keyframes(tmp_path, "02_shot2", 1, {"clip": str(gen / "02_shot2.mp4")})
    assert kf_res.passed is True
    _, kf_parts = captured[0]
    kf_texts = "\n".join(p["text"] for p in kf_parts if "text" in p)
    kf_imgs = [p for p in kf_parts if "inline_data" in p]
    assert "上一镜尾帧" in kf_texts
    assert "动作动机=放铃" in kf_texts
    assert len(kf_imgs) == 3  # 上一镜尾帧 + 本镜首帧 + 本镜尾帧

    clip_res = provider.critique_clip(tmp_path, "02_shot2", 1, gen / "02_shot2.mp4")
    assert clip_res.passed is True
    _, clip_parts = captured[1]
    clip_texts = "\n".join(p["text"] for p in clip_parts if "text" in p)
    clip_imgs = [p for p in clip_parts if "inline_data" in p]
    assert "Sets the ceramic bell gently." in clip_texts
    assert "上一镜尾帧" in clip_texts
    assert len(clip_imgs) == 6  # 上一镜尾帧 + 本镜 5 帧


def test_hard_qc_and_cut_boundary_audit_on_demo() -> None:
    clips = pr._discover_clips(DEMO)[:2]
    report = pr.run_hard_qc(DEMO, clips, logger=None)
    assert len(report["clips"]) == 2
    assert report["clips"][0]["metrics"]["duration"] > 1.0
    assert report["clips"][0]["metrics"]["max_volume_db"] is not None

    assets = [{"shot_id": c.stem, "clip": c, "cut_range": "0.25-2.50"} for c in clips]
    audit = pr.build_cut_boundary_audit(assets, TMP_ROOT / "cut_audit_test", "demo2", logger=None)
    assert audit is not None and audit.is_file() and audit.stat().st_size > 0
