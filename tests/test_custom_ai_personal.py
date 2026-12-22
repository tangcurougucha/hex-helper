"""Personal-edition custom AI: URL/JSON/routing/degradation/no-login-gate tests."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import types

import httpx
import pytest

from hex_helper.custom_ai_client import (
    CustomAiCoachWorker,
    CustomAiConfig,
    chat_completions_url,
    chat_json,
    load_custom_ai_config,
    normalize_base_url,
    parse_json_content,
    redact_secret,
    save_custom_ai_config,
    test_connection as check_connection,
)
from hex_helper import custom_ai_client
from hex_helper.edition import commercial_gates_enabled, is_personal_custom_ai_edition

SECRET = "test-key-not-real-1234"


def _cfg(**over) -> CustomAiConfig:
    base = dict(
        enabled=True,
        base_url="https://api.example.com/v1/",
        api_key=SECRET,
        fast_model="fast-x",
        smart_model="smart-y",
        timeout_pick=5.0,
        timeout_review=25.0,
    )
    base.update(over)
    return CustomAiConfig(**base)


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("https://api.example.com", "https://api.example.com/v1/chat/completions"),
        ("https://api.example.com/", "https://api.example.com/v1/chat/completions"),
        ("https://api.example.com/v1", "https://api.example.com/v1/chat/completions"),
        ("https://api.example.com/v1/", "https://api.example.com/v1/chat/completions"),
        (
            "https://api.example.com/v1/chat/completions",
            "https://api.example.com/v1/chat/completions",
        ),
        ("https://gw.example.com/openai", "https://gw.example.com/openai/chat/completions"),
    ],
)
def test_url_normalization(raw, expected):
    assert chat_completions_url(raw) == expected
    assert normalize_base_url(raw).endswith(("/v1", "/openai"))


def test_json_fence_stripping():
    assert parse_json_content('```json\n{"a": 1}\n```') == {"a": 1}
    assert parse_json_content('前言 {"b": 2} 后记') == {"b": 2}
    with pytest.raises(Exception):
        parse_json_content("not json at all")


def _transport(handler):
    return httpx.MockTransport(handler)


def test_scene_routing_fast_vs_smart():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        seen.append((str(request.url), payload["model"], request.headers.get("authorization")))
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": '{"pick_slot": 1}'}}]},
        )

    pick = chat_json(_cfg(), "pick", [{"role": "user", "content": "x"}], transport=_transport(handler))
    review = chat_json(_cfg(), "review", [{"role": "user", "content": "x"}], transport=_transport(handler))
    opening = chat_json(_cfg(), "game_start", [{"role": "user", "content": "x"}], transport=_transport(handler))

    assert pick.ok and pick.data == {"pick_slot": 1} and pick.model == "fast-x"
    assert review.ok and review.model == "smart-y"
    assert opening.ok and opening.model == "smart-y"
    assert seen[0][0] == "https://api.example.com/v1/chat/completions"
    assert seen[0][2] == f"Bearer {SECRET}"
    assert _cfg().timeout_for_scene("pick") == 5.0
    assert _cfg().timeout_for_scene("review") == 25.0


@pytest.mark.parametrize("status", [401, 429, 500, 503])
def test_http_errors_degrade_with_real_status_and_redacted_key(status):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"error": {"message": f"boom {SECRET}"}})

    result = chat_json(_cfg(), "pick", [{"role": "user", "content": "x"}], transport=_transport(handler))
    assert not result.ok and result.degraded
    assert result.status_code == status
    assert f"HTTP {status}" in result.error
    assert SECRET not in result.error


def test_timeout_degrades_to_local_fallback():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timed out", request=request)

    result = chat_json(_cfg(), "pick", [{"role": "user", "content": "x"}], transport=_transport(handler))
    assert not result.ok and result.degraded
    assert "超时" in result.error and "ConnectTimeout" in result.error


def test_parse_failure_degrades():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": "纯文本无JSON"}}]})

    result = chat_json(_cfg(), "smart", [{"role": "user", "content": "x"}], transport=_transport(handler))
    assert not result.ok and "JSON 解析失败" in result.error


def test_unconfigured_and_disabled_degrade_without_network():
    assert not chat_json(_cfg(enabled=False), "pick", []).ok
    result = chat_json(_cfg(base_url="", fast_model="", smart_model=""), "pick", [])
    assert not result.ok and "未配置" in result.error


def test_connection_sends_max_tokens_64_and_reports_latency():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

    result = check_connection(_cfg(), transport=_transport(handler))
    assert result.ok and result.status_code == 200 and result.latency_ms >= 0
    assert seen["max_tokens"] == 64 and seen["model"] == "fast-x"

    bad = check_connection(
        _cfg(),
        transport=_transport(lambda r: httpx.Response(429, json={"error": {"message": "rate limited"}})),
    )
    assert not bad.ok and bad.status_code == 429 and "HTTP 429" in bad.error


def test_redact_secret():
    assert SECRET not in redact_secret(f"Authorization: Bearer {SECRET} key={SECRET}", SECRET)


def test_config_roundtrip_and_gitignore(tmp_path: Path):
    target = tmp_path / "custom_ai_config.json"
    save_custom_ai_config(_cfg(), target)
    loaded = load_custom_ai_config(target)
    assert loaded == _cfg()
    repo_root = Path(__file__).resolve().parents[1]
    assert "custom_ai_config.json" in (repo_root / ".gitignore").read_text(encoding="utf-8")


def test_no_login_gate_in_personal_edition(monkeypatch):
    monkeypatch.setenv("HEX_EDITION", "commercial")
    monkeypatch.delenv("HEX_PERSONAL_CUSTOM_AI", raising=False)
    assert is_personal_custom_ai_edition() is True
    # Even a commercial-flavoured env cannot resurrect login/credit gates.
    assert commercial_gates_enabled() is False
    assert _cfg().is_configured() is True  # AI entry opens with no account at all


def test_worker_runs_off_thread_and_grounds_advice(monkeypatch):
    fake_coach = types.ModuleType("hex_helper.coach.gemini_coach")

    class _Advice:
        source = ""

    def fake_ground(data, req, store, model="", thinking_level=""):
        advice = _Advice()
        advice.data = data
        return advice

    fake_coach.ground_coach_advice = fake_ground
    monkeypatch.setitem(sys.modules, "hex_helper.coach.gemini_coach", fake_coach)
    monkeypatch.setattr(
        custom_ai_client,
        "build_custom_ai_messages",
        lambda req, store: ("pick", [{"role": "user", "content": "ctx"}]),
    )
    monkeypatch.setattr(
        custom_ai_client,
        "chat_json",
        lambda cfg, scene, messages: custom_ai_client.CustomAiResult(
            ok=True, data={"pick_slot": 0}, status_code=200, latency_ms=12, model="fast-x", scene=scene
        ),
    )
    got = {}
    worker = CustomAiCoachWorker(
        on_advice=lambda adv, stats: got.update(advice=adv, stats=stats),
        on_error=lambda rid, err: got.update(error=err),
    )
    req = types.SimpleNamespace(request_id="r1", trigger_reason="augment_picking")
    worker.submit(req, None, _cfg())
    worker._executor.shutdown(wait=True)
    assert got["advice"].data == {"pick_slot": 0}
    assert got["advice"].source == "自定义AI · fast-x"
    assert got["stats"].latency_ms == 12


def test_frozen_config_path_prefers_app_data_never_meipass(tmp_path, monkeypatch):
    """PyInstaller build: config must land in writable app-data, not _MEIPASS/cwd."""
    meipass = tmp_path / "_MEI12345"
    meipass.mkdir()
    exe_dir = tmp_path / "install"
    exe_dir.mkdir()
    app_data = tmp_path / "appdata"
    monkeypatch.setenv("HEX_HELPER_DATA_DIR", str(app_data))
    monkeypatch.delenv("HEX_CUSTOM_AI_CONFIG", raising=False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(meipass), raising=False)
    monkeypatch.setattr(sys, "executable", str(exe_dir / "HexHelper.exe"))

    candidates = custom_ai_client._candidate_config_paths()
    assert candidates[0] == app_data / "custom_ai_config.json"
    assert exe_dir / "custom_ai_config.json" in candidates
    assert all(not str(c).startswith(str(meipass)) for c in candidates)
    # No existing file -> save target is the writable app-data path.
    assert custom_ai_client.resolve_custom_ai_config_path() == app_data / "custom_ai_config.json"
    saved = save_custom_ai_config(_cfg())
    assert saved == app_data / "custom_ai_config.json" and saved.is_file()


def test_frozen_config_path_reads_existing_exe_dir_config(tmp_path, monkeypatch):
    exe_dir = tmp_path / "portable"
    exe_dir.mkdir()
    (exe_dir / "custom_ai_config.json").write_text(
        json.dumps(_cfg(base_url="https://portable.example.com/v1").to_dict()), encoding="utf-8"
    )
    monkeypatch.setenv("HEX_HELPER_DATA_DIR", str(tmp_path / "appdata"))
    monkeypatch.delenv("HEX_CUSTOM_AI_CONFIG", raising=False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe_dir / "HexHelper.exe"))
    assert custom_ai_client.resolve_custom_ai_config_path() == exe_dir / "custom_ai_config.json"
    assert load_custom_ai_config().base_url == "https://portable.example.com/v1"


def test_system_proxy_from_getproxies(monkeypatch):
    monkeypatch.setattr(
        custom_ai_client.urllib.request,
        "getproxies",
        lambda: {"https": "127.0.0.1:7890", "http": "127.0.0.1:7890"},
    )
    assert custom_ai_client._system_proxy_url() == "http://127.0.0.1:7890"
    monkeypatch.setattr(custom_ai_client.urllib.request, "getproxies", lambda: {})
    assert custom_ai_client._system_proxy_url() == ""


def test_connection_timeout_not_capped_by_pick_timeout(monkeypatch):
    seen = {}
    real_post = custom_ai_client._post_chat

    def fake_post(cfg, **kwargs):
        seen.update(kwargs)
        return real_post(
            cfg,
            transport=_transport(
                lambda r: httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})
            ),
            **{k: v for k, v in kwargs.items() if k != "transport"},
        )

    monkeypatch.setattr(custom_ai_client, "_post_chat", fake_post)
    result = check_connection(_cfg(timeout_pick=5.0))
    assert result.ok
    assert seen["timeout"] >= 30.0


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("127.0.0.1:7890", "http://127.0.0.1:7890"),
        ("http://127.0.0.1:7890", "http://127.0.0.1:7890"),
        ("http=127.0.0.1:7890;https=127.0.0.1:7891", "http://127.0.0.1:7891"),
        ("socks=127.0.0.1:7890", ""),
        ("http://127.0.0.1:notaport", ""),
        ("", ""),
    ],
)
def test_normalize_proxy_value(raw, expected):
    assert custom_ai_client._normalize_proxy_value(raw) == expected


def test_no_zstd_accept_encoding():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["accept_encoding"] = request.headers.get("accept-encoding", "")
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

    result = check_connection(_cfg(), transport=_transport(handler))
    assert result.ok
    assert "zstd" not in seen["accept_encoding"]
    assert "gzip" in seen["accept_encoding"]
