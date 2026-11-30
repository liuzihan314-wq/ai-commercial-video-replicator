"""auto_keyframe_gen 单测：真实样本解析、拓扑排序、跳过/覆盖、shots 过滤、dry-run、Mock runner 执行与失败降级。"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import auto_keyframe_gen as akg  # noqa: E402

REAL_TASK = ROOT / "data" / "山下有松_e40c87"
HAS_REAL_TASK = (REAL_TASK / "analysis.md").is_file()

SYNTHETIC_ANALYSIS = """\
# 合成样本

## 2. 人物 / 角色设定提示词

**垫图 1（主角定妆）**

```text
REF ONE: single portrait of the heroine in a sunlit pine clearing.
```

**垫图 2（道具）**

```text
REF TWO: two ceramic bells resting on raw cream linen.
```

## 4. 主提示词

**Shot 1（成片取 2.0s｜9:16｜首帧挂：②尾帧图 + 垫图 1：单铃特写 · 必锁双帧 · 倒推法先出尾帧）**

- 导演卡：动作动机=拾铃

首帧图词（图片 · Nano Banana 2 免费 · 倒推法后出 · 首帧挂：②尾帧图 + 垫图 1）：

```text
SHOT ONE START: the single bell rests at dead center of the linen.
```
- 中文翻译：略

尾帧图词（图片 · Nano Banana 2 免费 · 必锁双帧 · 倒推法先出本帧 · 尾帧挂：垫图 1）：

```text
SHOT ONE END: her own hand lifts the bell off the linen.
```
- 中文翻译：略

微动作词（视频 · 帧模式 · Flow 选 4s 生成）：

```text
VIDEO ONE: steady camera, ambient sound only.
```

**Shot 2（成片取 1.4s｜9:16｜首帧挂：垫图 1 + 垫图 2：放置陶铃 · 必锁双帧）**

- 导演卡：动作动机=放铃

首帧图词（图片 · Nano Banana 2 免费）：

```text
SHOT TWO START: her hand holds the bell above the linen row.
```
- 中文翻译：略

尾帧图词（图片 · Nano Banana 2 免费 · 必锁双帧 · 尾帧挂：①首帧图 + 垫图 1）：

```text
SHOT TWO END: the bell sits neatly on the linen.
```
- 中文翻译：略

微动作词（视频 · 帧模式 · Flow 选 4s 生成）：

```text
VIDEO TWO: place the bell and withdraw the hand.
```

## 5. 中文对照提示词

- 略
"""


def make_task(
    tmp_path: Path,
    *,
    layout: tuple[str, str] = ("02_refs", "03_frames"),
    refs: tuple[str, ...] = ("ref01.jpg", "ref02.jpg"),
) -> Path:
    task = tmp_path / "task"
    (task / layout[0]).mkdir(parents=True, exist_ok=True)
    (task / layout[1]).mkdir(parents=True, exist_ok=True)
    for name in refs:
        (task / layout[0] / name).write_bytes(b"fake-image")
    (task / "analysis.md").write_text(SYNTHETIC_ANALYSIS, encoding="utf-8")
    return task


def fake_runner_factory(fail_names: tuple[str, ...] = ()):
    attempted: list[str] = []

    def runner(cmd: list[str]) -> SimpleNamespace:
        output = Path(cmd[cmd.index("--out") + 1])
        attempted.append(output.name)
        if output.name in fail_names:
            return SimpleNamespace(
                returncode=1,
                stdout=json.dumps({"status": "error", "error": "quota exhausted"}),
                stderr="boom",
            )
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"generated")
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"status": "ok", "output": str(output)}),
            stderr="",
        )

    return runner, attempted


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------

def test_parse_synthetic(tmp_path: Path) -> None:
    task = make_task(tmp_path)
    parsed = akg.parse_analysis_prompts(task / "analysis.md")

    assert [ref["id"] for ref in parsed["refs"]] == ["ref01", "ref02"]
    assert parsed["refs"][0]["title"] == "主角定妆"
    assert "REF ONE" in parsed["refs"][0]["prompt"]
    assert parsed["refs"][1]["output"] == "02_refs/ref02.jpg"
    assert len(parsed["keyframes"]) == 4
    assert parsed["reverse_shots"] == [1]

    by_id = {kf["id"]: kf for kf in parsed["keyframes"]}
    assert by_id["shot01_sf"]["ref_hints"] == ["ef", "ref01"]
    assert by_id["shot01_ef"]["ref_hints"] == ["ref01"]
    assert by_id["shot02_sf"]["ref_hints"] == ["ref01", "ref02"]
    assert by_id["shot02_ef"]["ref_hints"] == ["sf", "ref01"]
    assert by_id["shot01_sf"]["reverse_order"] is True
    assert by_id["shot01_ef"]["reverse_order"] is True
    assert by_id["shot02_sf"]["reverse_order"] is False
    assert by_id["shot01_sf"]["prompt"].startswith("SHOT ONE START")
    assert by_id["shot01_ef"]["prompt"].startswith("SHOT ONE END")
    assert by_id["shot01_sf"]["output"] == "03_frames/shot01_sf.jpg"


def test_parse_hint_fallback_from_ef_line(tmp_path: Path) -> None:
    analysis = SYNTHETIC_ANALYSIS.replace("｜首帧挂：垫图 1 + 垫图 2：放置陶铃", "：放置陶铃")
    analysis_path = tmp_path / "analysis.md"
    analysis_path.write_text(analysis, encoding="utf-8")

    parsed = akg.parse_analysis_prompts(analysis_path)
    by_id = {kf["id"]: kf for kf in parsed["keyframes"]}

    assert by_id["shot02_sf"]["ref_hints"] == ["ref01"]
    assert any("Shot 2" in warning and "首帧" in warning for warning in parsed["warnings"])


@pytest.mark.skipif(not HAS_REAL_TASK, reason="真实样本缺失")
def test_parse_real_analysis() -> None:
    parsed = akg.parse_analysis_prompts(REAL_TASK / "analysis.md")

    assert [ref["id"] for ref in parsed["refs"]] == [f"ref{i:02d}" for i in range(1, 7)]
    assert len(parsed["keyframes"]) == 30
    assert parsed["reverse_shots"] == [1, 2, 9, 13]
    assert all(ref["prompt"].startswith("Vertical 9:16") for ref in parsed["refs"])
    assert all(ref["output"].startswith("02_refs/") for ref in parsed["refs"])
    assert all(kf["output"].startswith("03_frames/") for kf in parsed["keyframes"])

    by_id = {kf["id"]: kf for kf in parsed["keyframes"]}
    assert by_id["shot01_ef"]["ref_hints"] == ["ref01", "ref02"]
    assert by_id["shot01_sf"]["ref_hints"] == ["ef", "ref01", "ref02"]
    assert by_id["shot03_ef"]["ref_hints"] == ["sf", "ref01", "ref02"]
    # Shot 14 首帧行未写挂载提示，解析器从尾帧提示回填共用垫图。
    assert by_id["shot14_sf"]["ref_hints"] == ["ref01", "ref05"]
    assert by_id["shot15_ef"]["ref_hints"] == ["sf", "ref01", "ref05", "ref06"]
    assert by_id["shot14_sf"]["ref_hints"] == ["ref01", "ref05"]
    assert parsed["warnings"] == []


# ---------------------------------------------------------------------------
# 执行计划
# ---------------------------------------------------------------------------

def test_plan_order_skips_and_inputs(tmp_path: Path) -> None:
    task = make_task(tmp_path)
    plan = akg.build_generation_plan(task)

    assert [entry["id"] for entry in plan] == [
        "ref01",
        "ref02",
        "shot01_ef",
        "shot01_sf",
        "shot02_sf",
        "shot02_ef",
    ]
    assert [entry["status"] for entry in plan] == ["skipped", "skipped", "pending", "pending", "pending", "pending"]
    assert plan[0]["reason"] == "output_exists"

    by_id = {entry["id"]: entry for entry in plan}
    assert by_id["shot01_ef"]["inputs"] == ["02_refs/ref01.jpg"]
    assert by_id["shot01_ef"]["align_to"] is None
    assert by_id["shot01_sf"]["inputs"] == ["03_frames/shot01_ef.jpg", "02_refs/ref01.jpg"]
    assert by_id["shot01_sf"]["align_to"] == "03_frames/shot01_ef.jpg"
    assert by_id["shot02_ef"]["inputs"] == ["03_frames/shot02_sf.jpg", "02_refs/ref01.jpg"]
    assert by_id["shot02_ef"]["align_to"] == "03_frames/shot02_sf.jpg"

    sf_cmd = by_id["shot01_sf"]["command"]
    assert sf_cmd[0] == sys.executable
    assert "--align-to" in sf_cmd
    assert sf_cmd[sf_cmd.index("--align-to") + 1].endswith("shot01_ef.jpg")
    assert sf_cmd[sf_cmd.index("--ref") + 1].endswith("shot01_ef.jpg")


def test_plan_overwrite_marks_all_pending(tmp_path: Path) -> None:
    task = make_task(tmp_path)
    plan = akg.build_generation_plan(task, overwrite=True)
    assert len(plan) == 6
    assert all(entry["status"] == "pending" for entry in plan)
    assert all(entry["reason"] == "overwrite_requested" for entry in plan if entry["type"] == "ref")
    assert all(entry["reason"] == "missing_output" for entry in plan if entry["type"] == "keyframe")


@pytest.mark.skipif(not HAS_REAL_TASK, reason="真实样本缺失")
def test_real_plan_all_skipped_and_reverse_order() -> None:
    plan = akg.build_generation_plan(REAL_TASK)

    assert len(plan) == 36
    assert all(entry["status"] == "skipped" for entry in plan)
    ids = [entry["id"] for entry in plan]
    assert ids[:6] == [f"ref{i:02d}" for i in range(1, 7)]
    assert sum(1 for entry in plan if entry["type"] == "keyframe") == 30

    for reverse_shot in (1, 2, 9, 13):
        assert ids.index(f"shot{reverse_shot:02d}_ef") < ids.index(f"shot{reverse_shot:02d}_sf")
    for normal_shot in (3, 5, 14, 15):
        assert ids.index(f"shot{normal_shot:02d}_sf") < ids.index(f"shot{normal_shot:02d}_ef")

    by_id = {entry["id"]: entry for entry in plan}
    assert by_id["shot01_sf"]["align_to"] == "03_frames/shot01_ef.jpg"
    assert by_id["shot03_ef"]["align_to"] == "03_frames/shot03_sf.jpg"
    assert by_id["shot03_sf"]["align_to"] is None
    assert by_id["shot01_sf"]["inputs"] == [
        "03_frames/shot01_ef.jpg",
        "02_refs/ref01.jpg",
        "02_refs/ref02.jpg",
    ]


def test_legacy_layout(tmp_path: Path) -> None:
    task = make_task(tmp_path, layout=("refs", "keyframes"))
    plan = akg.build_generation_plan(task)

    assert plan[0]["output"] == "refs/ref01.jpg"
    assert all(
        entry["output"].startswith("keyframes/")
        for entry in plan
        if entry["type"] == "keyframe"
    )


# ---------------------------------------------------------------------------
# 执行
# ---------------------------------------------------------------------------

def test_dry_run_returns_commands_without_calling_runner(tmp_path: Path) -> None:
    task = make_task(tmp_path)

    def boom(_cmd: list[str]) -> None:
        raise AssertionError("dry_run 不应调用 runner")

    result = akg.run_generation_plan(task, dry_run=True, runner=boom)

    assert result["status"] == "dry_run"
    assert result["results"] == []
    assert result["summary"] == {"total": 6, "pending": 4, "skipped": 2}
    assert [entry["id"] for entry in result["plan"]] == [
        "ref01",
        "ref02",
        "shot01_ef",
        "shot01_sf",
        "shot02_sf",
        "shot02_ef",
    ]
    assert all("--out" in entry["command"] for entry in result["plan"])


def test_shots_filter_keeps_dependencies(tmp_path: Path) -> None:
    task = make_task(tmp_path)
    result = akg.run_generation_plan(task, dry_run=True, shots=[2])

    assert [entry["id"] for entry in result["plan"]] == [
        "ref01",
        "ref02",
        "shot02_sf",
        "shot02_ef",
    ]
    assert result["shots"] == [2]
    assert result["summary"]["pending"] == 2
    assert result["summary"]["skipped"] == 2


def test_mock_runner_success(tmp_path: Path) -> None:
    task = make_task(tmp_path)
    runner, attempted = fake_runner_factory()

    result = akg.run_generation_plan(task, dry_run=False, runner=runner)

    assert attempted == ["shot01_ef.jpg", "shot01_sf.jpg", "shot02_sf.jpg", "shot02_ef.jpg"]
    assert result["status"] == "ok"
    assert [item["id"] for item in result["results"]] == [
        "shot01_ef",
        "shot01_sf",
        "shot02_sf",
        "shot02_ef",
    ]
    assert all(item["status"] == "ok" and item["output_exists"] for item in result["results"])
    assert result["summary"] == {
        "total": 6,
        "pending": 4,
        "skipped": 2,
        "attempted": 4,
        "ok": 4,
        "failed": 0,
    }

    sf_record = result["results"][1]
    sf_args = [Path(arg).name for arg in sf_record["command"]]
    assert "shot01_ef.jpg" in sf_args
    assert "ref01.jpg" in sf_args
    assert sf_record["missing_inputs"] == []


def test_mock_runner_failure_does_not_stop_batch(tmp_path: Path) -> None:
    task = make_task(tmp_path)
    runner, attempted = fake_runner_factory(fail_names=("shot01_ef.jpg",))

    result = akg.run_generation_plan(task, dry_run=False, runner=runner)

    assert attempted == ["shot01_ef.jpg", "shot01_sf.jpg", "shot02_sf.jpg", "shot02_ef.jpg"]
    assert result["status"] == "partial"
    assert result["summary"]["failed"] == 1
    assert result["summary"]["ok"] == 3

    failed_record = result["results"][0]
    assert failed_record["id"] == "shot01_ef"
    assert failed_record["status"] == "failed"
    assert "quota exhausted" in failed_record["error"]

    follow_up = result["results"][1]
    assert follow_up["id"] == "shot01_sf"
    assert follow_up["status"] == "ok"
    assert "03_frames/shot01_ef.jpg" in follow_up["missing_inputs"]
    assert follow_up["warnings"]
    assert "--align-to" not in follow_up["command"]
    assert "shot01_ef.jpg" not in [Path(arg).name for arg in follow_up["command"]]


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def test_cli_plan_outputs_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    task = make_task(tmp_path)

    code = akg.main(["plan", "--task-dir", str(task)])

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "dry_run"
    assert payload["mode"] == "plan"
    assert payload["summary"] == {"total": 6, "pending": 4, "skipped": 2}
    assert payload["plan"][0]["id"] == "ref01"
    assert payload["plan"][2]["id"] == "shot01_ef"


@pytest.mark.skipif(not HAS_REAL_TASK, reason="真实样本缺失")
def test_cli_plan_real_task(capsys: pytest.CaptureFixture[str]) -> None:
    code = akg.main(["plan", "--task-dir", str(REAL_TASK)])

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["summary"]["total"] == 36
    assert payload["summary"]["skipped"] == 36
    assert payload["summary"]["pending"] == 0
    assert payload["shots"] is None
