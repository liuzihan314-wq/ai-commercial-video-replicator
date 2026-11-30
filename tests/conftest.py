"""pytest 公共配置：把 scripts/ 加入导入路径并隔离宿主环境变量。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

CONFIG_ENV_KEYS = (
    "APP_MODE",
    "WORKBENCH_PORT",
    "DATA_DIR",
    "FFMPEG_BIN",
    "FFPROBE_BIN",
    "CODEX_CLI_BIN",
    "BROWSER_BIN",
    "DEEPSEEK_API_KEY",
    "DEEPSEEK_BASE_URL",
    "DEEPSEEK_MODEL",
    "GEMINI_API_KEY",
    "NOTION_DATA_SOURCE_ID",
)


@pytest.fixture(autouse=True)
def isolate_config_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """清空本机配置相关环境变量，保证测试结果可复现。"""
    for key in CONFIG_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
