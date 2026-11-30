"""app_config 配置解析与 launch_app 轻量探测的单元测试（零 Key）。"""

from __future__ import annotations

import socket
from pathlib import Path

import app_config
import launch_app
import pytest
from app_config import AppConfig, load_config, load_env_file, mask_secret, run_doctor


def _write_env(root: Path, content: str) -> Path:
    env_path = root / ".env"
    env_path.write_text(content, encoding="utf-8")
    return env_path


def _unused_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_load_env_file_parses_comments_quotes_and_export(tmp_path: Path) -> None:
    env_path = _write_env(
        tmp_path,
        "\n".join(
            [
                "# 这是注释",
                "",
                "PLAIN=abc",
                "export EXPORTED=1",
                "SINGLE='hello # 不是注释'",
                'DOUBLE="line\\nbreak"',
                "INLINE=value # 行尾注释",
                "EMPTY=",
                'WITH_HASH="a#b"',
                "不是合法行",
            ]
        )
        + "\n",
    )

    values = load_env_file(env_path)

    assert values["PLAIN"] == "abc"
    assert values["EXPORTED"] == "1"
    assert values["SINGLE"] == "hello # 不是注释"
    assert values["DOUBLE"] == "line\nbreak"
    assert values["INLINE"] == "value"
    assert values["EMPTY"] == ""
    assert values["WITH_HASH"] == "a#b"
    assert "不是合法行" not in values


def test_load_env_file_missing_returns_empty(tmp_path: Path) -> None:
    assert load_env_file(tmp_path / "missing.env") == {}


def test_load_config_defaults_without_env_file(tmp_path: Path) -> None:
    cfg = load_config(tmp_path)
    root = tmp_path.resolve()

    assert isinstance(cfg, AppConfig)
    assert cfg.project_root == root
    assert cfg.data_dir == root / "data"
    assert cfg.port == 8765
    assert cfg.app_mode == "semi"
    assert cfg.ffmpeg_bin == "ffmpeg"
    assert cfg.ffprobe_bin == "ffprobe"
    assert cfg.codex_cli_bin == ""
    assert cfg.notion_data_source_id == ""
    assert cfg.deepseek_api_key == ""
    assert cfg.deepseek_base_url == "https://api.deepseek.com"
    assert cfg.deepseek_model == "deepseek-chat"
    assert cfg.gemini_api_key == ""
    assert cfg.browser_bin is None


def test_load_config_reads_env_file(tmp_path: Path) -> None:
    _write_env(
        tmp_path,
        "\n".join(
            [
                "WORKBENCH_PORT=9001",
                "APP_MODE=api",
                "DATA_DIR=custom_data",
                'FFMPEG_BIN=\x2fopt/ffmpeg',
                'BROWSER_BIN=\x2fopt/browser',
                "DEEPSEEK_API_KEY=file-key",
            ]
        ),
    )

    cfg = load_config(tmp_path)

    assert cfg.port == 9001
    assert cfg.app_mode == "api"
    assert cfg.data_dir == (tmp_path / "custom_data").resolve()
    assert cfg.ffmpeg_bin == '\x2fopt/ffmpeg'
    assert cfg.browser_bin == '\x2fopt/browser'
    assert cfg.deepseek_api_key == "file-key"


def test_environment_variables_take_priority(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_env(tmp_path, "WORKBENCH_PORT=9001\nAPP_MODE=api\nDEEPSEEK_API_KEY=file-key\n")
    monkeypatch.setenv("WORKBENCH_PORT", "9100")
    monkeypatch.setenv("APP_MODE", "sandbox")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "env-key")

    cfg = load_config(tmp_path)

    assert cfg.port == 9100
    assert cfg.app_mode == "sandbox"
    assert cfg.deepseek_api_key == "env-key"


@pytest.mark.parametrize("raw_port", ["abc", "0", "70000", "-1"])
def test_invalid_port_falls_back_with_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], raw_port: str
) -> None:
    _write_env(tmp_path, f"WORKBENCH_PORT={raw_port}\n")

    cfg = load_config(tmp_path)

    assert cfg.port == 8765
    assert "8765" in capsys.readouterr().err


def test_invalid_app_mode_falls_back_with_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_env(tmp_path, "APP_MODE=wild\n")

    cfg = load_config(tmp_path)

    assert cfg.app_mode == "semi"
    assert "semi" in capsys.readouterr().err


def test_mask_secret() -> None:
    assert mask_secret("") == ""
    assert mask_secret("short") == "****"
    assert mask_secret('\x73k-1234567890abcd') == "sk-****abcd"
    assert "****" in mask_secret("a" * 32)
    assert "a" * 32 not in mask_secret("a" * 32)


def test_ping_returns_false_for_closed_port() -> None:
    assert launch_app.ping(_unused_local_port()) is False


def test_find_browser_uses_explicit_bin(tmp_path: Path) -> None:
    browser = tmp_path / "fake_browser.exe"
    browser.write_bytes(b"")
    cfg = load_config(tmp_path)
    cfg.browser_bin = str(browser)

    assert launch_app.find_browser(cfg) == str(browser)


def test_ensure_server_reuses_running_instance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = load_config(tmp_path)

    def forbidden_popen(*_args, **_kwargs):
        raise AssertionError("服务已运行时不应再次启动进程")

    monkeypatch.setattr(launch_app, "ping", lambda _port: True)
    monkeypatch.setattr(launch_app.subprocess, "Popen", forbidden_popen)

    assert launch_app.ensure_server(cfg) is True


def test_ensure_server_starts_background_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = load_config(tmp_path)
    cfg.port = 8799
    captured: dict[str, object] = {}

    class FakeProcess:
        pass

    def fake_popen(command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs
        return FakeProcess()

    ping_states = iter([False, False, True])
    monkeypatch.setattr(launch_app, "ping", lambda _port: next(ping_states))
    monkeypatch.setattr(launch_app.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(launch_app.subprocess, "Popen", fake_popen)

    assert launch_app.ensure_server(cfg) is True
    command = captured["command"]
    assert command[-3:-1] == ["serve", "--port"]
    assert command[-1] == "8799"
    assert (tmp_path / ".tmp" / "app" / "server.log").is_file()


def test_doctor_masks_secrets_and_exits_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", '\x73k-1234567890abcd')
    monkeypatch.setenv("GEMINI_API_KEY", '\x41Iza-9876543210wxyz')

    code = run_doctor(strict=False, root=tmp_path)

    captured = capsys.readouterr()
    assert code == 0
    assert "sk-****abcd" in captured.out
    assert '\x73k-1234567890abcd' not in captured.out
    assert '\x73k-1234567890abcd' not in captured.err
    assert '\x41Iza-9876543210wxyz' not in captured.out
    assert '\x41Iza-9876543210wxyz' not in captured.err


def test_doctor_strict_fails_when_ffmpeg_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app_config, "_resolve_bin", lambda _name: None)

    assert run_doctor(strict=True, root=tmp_path) == 1
