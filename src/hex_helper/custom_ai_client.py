"""Personal-edition custom AI client for any OpenAI-compatible chat API.

Design constraints (personal use):
- Reuses the project's existing HTTP library (httpx); no openai SDK.
- Respects the system proxy by default (httpx ``trust_env=True``); an explicit
  ``proxy_url`` argument overrides it, an empty string means "system proxy".
- Never raises for network/HTTP/parse failures: callers get a structured
  degraded result carrying the real HTTP status code / exception text so the
  UI can show the true reason and fall back to the local engine.
- The API key is redacted from every error string this module returns/logs.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
import logging
import os
from pathlib import Path
import re
import sys
import time
import urllib.parse
import urllib.request
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

logger = logging.getLogger(__name__)

CONFIG_FILENAME = "custom_ai_config.json"
ENV_CONFIG_PATH = "HEX_CUSTOM_AI_CONFIG"

# Scenes that must answer fast (augment pick) vs. scenes that can think longer.
FAST_SCENES = frozenset({"pick", "picker", "augment_picking", "fast", "connection_test"})
SMART_SCENES = frozenset(
    {
        "smart",
        "opening",
        "game_start",
        "midgame",
        "augment_selected",
        "manual_f6",
        "death",
        "pre_death_warmup",
        "review",
        "recap",
        "post_match",
    }
)


@dataclass
class CustomAiConfig:
    """User-owned OpenAI-compatible API settings (stored in custom_ai_config.json)."""

    enabled: bool = False
    base_url: str = ""
    api_key: str = ""
    fast_model: str = ""
    smart_model: str = ""
    timeout_pick: float = 5.0
    timeout_review: float = 25.0

    @classmethod
    def from_dict(cls, raw: Any) -> "CustomAiConfig":
        cfg = cls()
        if not isinstance(raw, dict):
            return cfg
        cfg.enabled = bool(raw.get("enabled", False))
        cfg.base_url = str(raw.get("base_url") or "").strip()
        cfg.api_key = str(raw.get("api_key") or "").strip()
        cfg.fast_model = str(raw.get("fast_model") or "").strip()
        cfg.smart_model = str(raw.get("smart_model") or "").strip()
        cfg.timeout_pick = _positive_float(raw.get("timeout_pick"), 5.0)
        cfg.timeout_review = _positive_float(raw.get("timeout_review"), 25.0)
        return cfg

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def is_configured(self) -> bool:
        return bool(self.enabled and self.base_url.strip() and (self.fast_model or self.smart_model))

    def model_for_scene(self, scene: str) -> str:
        if _is_fast_scene(scene):
            return self.fast_model or self.smart_model
        return self.smart_model or self.fast_model

    def timeout_for_scene(self, scene: str) -> float:
        return self.timeout_pick if _is_fast_scene(scene) else self.timeout_review


def _positive_float(value: Any, default: float) -> float:
    try:
        val = float(value)
    except (TypeError, ValueError):
        return default
    return val if val > 0 else default


def _is_fast_scene(scene: str) -> bool:
    return str(scene or "").strip().lower() in FAST_SCENES


def _is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def _under_meipass(path: Path) -> bool:
    meipass = getattr(sys, "_MEIPASS", None)
    if not meipass:
        return False
    try:
        path.resolve().relative_to(Path(meipass).resolve())
        return True
    except (ValueError, OSError):
        return False


def _app_data_config_path() -> Path | None:
    try:
        from hex_helper.config import get_app_data_dir

        return get_app_data_dir() / CONFIG_FILENAME
    except Exception as exc:  # config import must never break AI config loading
        logger.debug("custom_ai app-data dir unavailable: %s", exc)
        return None


def _candidate_config_paths() -> list[Path]:
    """Config search order; the save target is resolve_custom_ai_config_path().

    Frozen (PyInstaller) builds must never read/write under ``sys._MEIPASS``
    (temp extraction dir, wiped on exit) or rely on cwd: prefer the writable
    per-user app-data dir, then the exe's own directory (portable installs).
    Source checkouts keep cwd / repo-root convenience, then app-data.
    """
    paths: list[Path] = []
    env = os.environ.get(ENV_CONFIG_PATH, "").strip()
    if env:
        paths.append(Path(env).expanduser())
    app_data = _app_data_config_path()
    if _is_frozen():
        if app_data is not None:
            paths.append(app_data)
        exe_dir = Path(sys.executable).resolve().parent
        paths.append(exe_dir / CONFIG_FILENAME)
    else:
        paths.append(Path.cwd() / CONFIG_FILENAME)
        # Repo root when running from a source checkout: src/hex_helper/ -> ../../
        paths.append(Path(__file__).resolve().parents[2] / CONFIG_FILENAME)
        if app_data is not None:
            paths.append(app_data)
    seen: set[str] = set()
    unique: list[Path] = []
    for p in paths:
        if _under_meipass(p):
            continue
        key = str(p)
        if key not in seen:
            seen.add(key)
            unique.append(p)
    return unique


def resolve_custom_ai_config_path() -> Path:
    """First existing config wins; otherwise the first (writable) candidate.

    In frozen builds that is get_app_data_dir()/custom_ai_config.json, so
    settings saved from the UI survive restarts and installer upgrades.
    """
    candidates = _candidate_config_paths()
    for p in candidates:
        if p.is_file():
            return p
    app_data = _app_data_config_path()
    if app_data is not None and app_data in candidates:
        return app_data
    return candidates[0]


def load_custom_ai_config(path: Path | None = None) -> CustomAiConfig:
    target = path or resolve_custom_ai_config_path()
    if not target.is_file():
        return CustomAiConfig()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("custom_ai_config.json parse failed (%s): %s", target, exc)
        return CustomAiConfig()
    return CustomAiConfig.from_dict(raw)


def save_custom_ai_config(cfg: CustomAiConfig, path: Path | None = None) -> Path:
    target = path or resolve_custom_ai_config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, target)
    return target


def normalize_base_url(base_url: str) -> str:
    """Normalize an OpenAI-compatible base URL.

    Accepts a trailing slash, a trailing ``/v1``, or a full
    ``.../chat/completions`` endpoint. A bare host (no path) gets ``/v1``
    appended (the OpenAI convention); any other explicit path is kept as-is
    so gateways mounted under a custom prefix keep working.
    """
    raw = str(base_url or "").strip().rstrip("/")
    if not raw:
        return ""
    if raw.lower().endswith("/chat/completions"):
        raw = raw[: -len("/chat/completions")].rstrip("/")
    parts = urlsplit(raw)
    if parts.scheme and parts.netloc:
        path = parts.path.rstrip("/")
        if not path:
            path = "/v1"
        return urlunsplit((parts.scheme, parts.netloc, path, "", ""))
    return raw


def chat_completions_url(base_url: str) -> str:
    base = normalize_base_url(base_url)
    return f"{base}/chat/completions" if base else ""


def redact_secret(text: Any, api_key: str = "") -> str:
    """Strip the API key (and Bearer tokens generally) from an error string."""
    out = str(text or "")
    key = str(api_key or "").strip()
    if key:
        out = out.replace(key, "***")
    out = re.sub(r"(?i)(authorization\s*[:=]\s*bearer\s+)\S+", r"\1***", out)
    out = re.sub(r"\bsk-[A-Za-z0-9_\-]{8,}\b", "sk-***", out)
    return out


def parse_json_content(text: Any) -> dict[str, Any]:
    """Parse a model reply into a JSON object, stripping ```json fences.

    Raises ValueError with the real parse error when no JSON object is found;
    callers convert that into a degraded result (never a crash).
    """
    if isinstance(text, dict):
        return text
    raw = str(text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.IGNORECASE)
        raw = re.sub(r"\s*```$", "", raw).strip()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        start, end = raw.find("{"), raw.rfind("}")
        if start < 0 or end <= start:
            raise
        data = json.loads(raw[start : end + 1])
    if not isinstance(data, dict):
        raise ValueError(f"model JSON is {type(data).__name__}, expected object")
    return data


@dataclass
class CustomAiResult:
    ok: bool
    data: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    status_code: int | None = None
    latency_ms: int = 0
    model: str = ""
    scene: str = ""

    @property
    def degraded(self) -> bool:
        return not self.ok

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _normalize_proxy_value(value: str) -> str:
    """Normalize one proxy value to a valid http(s) URL, or "" if unusable.

    Windows registry ProxyServer values seen in the wild include
    "127.0.0.1:7890", "http=127.0.0.1:7890;https=127.0.0.1:7890" and
    "socks=127.0.0.1:7890". Passing the raw string to httpx raises
    InvalidURL (e.g. "Invalid port ':1'"), so parse and validate here.
    """
    raw = str(value or "").strip().strip(";")
    if not raw:
        return ""
    if ";" in raw or ("=" in raw and "://" not in raw):
        entries: dict[str, str] = {}
        for part in raw.split(";"):
            if "=" in part:
                k, _, v = part.partition("=")
                entries[k.strip().lower()] = v.strip()
            elif part.strip():
                entries.setdefault("https", part.strip())
        raw = entries.get("https") or entries.get("http") or ""
        if not raw:
            return ""
    if "://" not in raw:
        raw = f"http://{raw}"
    try:
        parsed = urllib.parse.urlparse(raw)
        port = parsed.port  # raises ValueError on a malformed port
    except ValueError:
        return ""
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return ""
    if port is not None and not (1 <= port <= 65535):
        return ""
    return raw


def _system_proxy_url() -> str:
    """Windows system proxy (registry) / env proxy, via urllib.getproxies().

    httpx trust_env only reads HTTP(S)_PROXY env vars; it does NOT read the
    Windows Internet Settings proxy that Clash/v2rayN "system proxy" sets,
    so requests silently went direct and timed out for proxied users.
    """
    try:
        proxies = urllib.request.getproxies()
    except Exception as exc:
        logger.debug("getproxies failed: %s", exc)
        return ""
    for scheme in ("https", "http", "all"):
        normalized = _normalize_proxy_value(str(proxies.get(scheme) or ""))
        if normalized:
            return normalized
    return ""


def _make_client(timeout: float, proxy_url: str | None, transport: Any | None) -> httpx.Client:
    kwargs: dict[str, Any] = {"timeout": timeout, "trust_env": True, "follow_redirects": True}
    effective_proxy = proxy_url or ("" if transport is not None else _system_proxy_url())
    if effective_proxy:
        kwargs["proxy"] = effective_proxy
    if transport is not None:
        kwargs["transport"] = transport
    return httpx.Client(**kwargs)


def _post_chat(
    cfg: CustomAiConfig,
    *,
    model: str,
    messages: list[dict[str, Any]],
    timeout: float,
    max_tokens: int,
    proxy_url: str | None,
    transport: Any | None,
) -> tuple[httpx.Response, int]:
    url = chat_completions_url(cfg.base_url)
    # Only advertise gzip/deflate: some relays answer with zstd when offered,
    # and the frozen build's bundled zstandard module is broken
    # (AttributeError: module 'zstandard' has no attribute 'ZstdDecompressor').
    headers = {"Content-Type": "application/json", "Accept-Encoding": "gzip, deflate"}
    if cfg.api_key.strip():
        headers["Authorization"] = f"Bearer {cfg.api_key.strip()}"
    payload = {"model": model, "messages": messages, "max_tokens": int(max_tokens), "stream": False}
    t0 = time.monotonic()
    try:
        with _make_client(timeout, proxy_url, transport) as client:
            resp = client.post(url, json=payload, headers=headers)
    except (httpx.InvalidURL, httpx.ProxyError) as exc:
        if transport is not None or proxy_url:
            raise
        # System proxy value was unusable/refused: retry once direct rather
        # than reporting a misleading connection failure.
        logger.warning("custom AI proxy failed (%s: %s); retrying direct", type(exc).__name__, exc)
        with httpx.Client(timeout=timeout, trust_env=False, follow_redirects=True) as client:
            resp = client.post(url, json=payload, headers=headers)
    return resp, int((time.monotonic() - t0) * 1000)


def _error_from_response(resp: httpx.Response, cfg: CustomAiConfig) -> str:
    body = ""
    try:
        data = resp.json()
        if isinstance(data, dict):
            err = data.get("error")
            if isinstance(err, dict):
                body = str(err.get("message") or err.get("code") or "")
            body = body or str(data.get("message") or data.get("detail") or "")
    except Exception:
        body = ""
    if not body:
        body = (resp.text or "").strip()[:300]
    detail = f"HTTP {resp.status_code}"
    if body:
        detail = f"{detail}: {body}"
    return redact_secret(detail, cfg.api_key)


def test_connection(
    cfg: CustomAiConfig,
    *,
    proxy_url: str | None = None,
    transport: Any | None = None,
) -> CustomAiResult:
    """Send a max_tokens=64 ping; return real latency ms and real error text."""
    model = cfg.fast_model or cfg.smart_model
    if not cfg.base_url.strip() or not model:
        return CustomAiResult(
            ok=False,
            error="自定义 AI 未配置：请填写 Base URL 与快/强模型",
            model=model,
            scene="connection_test",
        )
    try:
        resp, latency_ms = _post_chat(
            cfg,
            model=model,
            messages=[{"role": "user", "content": "ping, reply with {}"}],
            timeout=max(cfg.timeout_pick, 30.0),
            max_tokens=64,
            proxy_url=proxy_url,
            transport=transport,
        )
    except Exception as exc:
        return CustomAiResult(
            ok=False,
            error=redact_secret(f"{type(exc).__name__}: {exc}", cfg.api_key),
            model=model,
            scene="connection_test",
        )
    if resp.status_code != 200:
        return CustomAiResult(
            ok=False,
            error=_error_from_response(resp, cfg),
            status_code=resp.status_code,
            latency_ms=latency_ms,
            model=model,
            scene="connection_test",
        )
    return CustomAiResult(
        ok=True,
        data={"model": model, "latency_ms": latency_ms},
        status_code=resp.status_code,
        latency_ms=latency_ms,
        model=model,
        scene="connection_test",
    )


def chat_json(
    cfg: CustomAiConfig,
    scene: str,
    messages: list[dict[str, Any]],
    *,
    max_tokens: int = 900,
    proxy_url: str | None = None,
    transport: Any | None = None,
) -> CustomAiResult:
    """Call {base_url}/chat/completions and parse the reply as a JSON object.

    Scene routing: pick scenes use fast_model + timeout_pick; every other
    scene (opening/midgame/review/recap...) uses smart_model + timeout_review.
    Any failure returns ``ok=False`` with the real status/exception text so
    the caller can silently fall back to local scoring with a truthful hint.
    """
    scene_key = str(scene or "").strip().lower()
    model = cfg.model_for_scene(scene_key)
    if not cfg.enabled:
        return CustomAiResult(ok=False, error="自定义 AI 未启用", model=model, scene=scene_key)
    if not cfg.base_url.strip() or not model:
        return CustomAiResult(
            ok=False,
            error="自定义 AI 未配置：请填写 Base URL 与快/强模型",
            model=model,
            scene=scene_key,
        )
    try:
        resp, latency_ms = _post_chat(
            cfg,
            model=model,
            messages=messages,
            timeout=cfg.timeout_for_scene(scene_key),
            max_tokens=max_tokens,
            proxy_url=proxy_url,
            transport=transport,
        )
    except httpx.TimeoutException as exc:
        return CustomAiResult(
            ok=False,
            error=redact_secret(f"AI 超时（{cfg.timeout_for_scene(scene_key):g}s）: {type(exc).__name__}: {exc}", cfg.api_key),
            model=model,
            scene=scene_key,
        )
    except Exception as exc:
        return CustomAiResult(
            ok=False,
            error=redact_secret(f"{type(exc).__name__}: {exc}", cfg.api_key),
            model=model,
            scene=scene_key,
        )
    if resp.status_code != 200:
        return CustomAiResult(
            ok=False,
            error=_error_from_response(resp, cfg),
            status_code=resp.status_code,
            latency_ms=latency_ms,
            model=model,
            scene=scene_key,
        )
    try:
        body = resp.json()
        content = body["choices"][0]["message"]["content"]
    except Exception as exc:
        return CustomAiResult(
            ok=False,
            error=redact_secret(
                f"HTTP {resp.status_code} 响应结构异常: {type(exc).__name__}: {exc}; body={(resp.text or '')[:200]}",
                cfg.api_key,
            ),
            status_code=resp.status_code,
            latency_ms=latency_ms,
            model=model,
            scene=scene_key,
        )
    try:
        data = parse_json_content(content)
    except Exception as exc:
        return CustomAiResult(
            ok=False,
            error=redact_secret(f"AI 返回 JSON 解析失败: {type(exc).__name__}: {exc}", cfg.api_key),
            status_code=resp.status_code,
            latency_ms=latency_ms,
            model=model,
            scene=scene_key,
        )
    return CustomAiResult(
        ok=True,
        data=data,
        status_code=resp.status_code,
        latency_ms=latency_ms,
        model=model,
        scene=scene_key,
    )


@dataclass(frozen=True)
class CustomAiCallStats:
    model: str
    thinking_level: str
    latency_ms: int
    total_tokens: int = 0
    thought_tokens: int = 0
    output_tokens: int = 0
    input_tokens: int = 0


def build_custom_ai_messages(req: Any, store: Any) -> tuple[str, list[dict[str, Any]]]:
    """Reuse the original local context payload + scene system prompt verbatim.

    ``build_high_snr_prompt_payload`` already carries hero, selected augments,
    offered cards with local scores/tags, ally/enemy comps and enemy core
    items, so the custom model cannot drift away from local data.
    """
    from hex_helper.coach.gemini_coach import build_high_snr_prompt_payload, select_prompt_and_schema

    reason = str(getattr(req, "trigger_reason", "") or "").strip().lower()
    system_instruction, schema = select_prompt_and_schema(reason)
    prompt_obj = build_high_snr_prompt_payload(req, store)
    scene = "pick" if reason == "augment_picking" else ("review" if reason in ("game_start",) else "smart")
    # game_start = loading-screen comp analysis -> smart model / review timeout
    if reason == "game_start":
        scene = "review"
    messages = [
        {
            "role": "system",
            "content": system_instruction
            + "\n仅输出一个合法 JSON 对象，禁止 Markdown 代码块。JSON 结构须符合以下 schema："
            + json.dumps(schema, ensure_ascii=False),
        },
        {"role": "user", "content": json.dumps(prompt_obj, ensure_ascii=False)},
    ]
    return scene, messages


class CustomAiCoachWorker:
    """Background-thread (ThreadPoolExecutor) latest-wins-per-lane executor.

    HTTP never runs on the Qt main thread; results return through the
    callbacks the app wires into its Qt signal invoker.
    """

    def __init__(self, on_advice=None, on_error=None, *, max_workers: int = 2) -> None:
        from concurrent.futures import ThreadPoolExecutor
        import threading

        self._on_advice = on_advice
        self._on_error = on_error
        self._executor = ThreadPoolExecutor(max_workers=max(1, max_workers), thread_name_prefix="HexCustomAi")
        self._lock = threading.Lock()
        self._gen_by_lane: dict[str, int] = {}
        self._inflight = 0
        self._stopped = False
        self.last_stats: CustomAiCallStats | None = None
        self.last_error: str = ""

    @property
    def is_busy(self) -> bool:
        with self._lock:
            return self._inflight > 0

    def has_inflight_trigger(self, trigger_reason: str) -> bool:
        return False

    def submit(self, req: Any, store: Any, cfg: CustomAiConfig) -> None:
        from hex_helper.bridge.protocol import coach_request_lane

        lane = coach_request_lane(str(getattr(req, "trigger_reason", "") or ""))
        with self._lock:
            if self._stopped:
                return
            gen = self._gen_by_lane.get(lane, 0) + 1
            self._gen_by_lane[lane] = gen
            self._inflight += 1
        self._executor.submit(self._run, req, store, cfg, lane, gen)

    def _run(self, req: Any, store: Any, cfg: CustomAiConfig, lane: str, gen: int) -> None:
        try:
            scene, messages = build_custom_ai_messages(req, store)
            result = chat_json(cfg, scene, messages)
            with self._lock:
                superseded = self._stopped or self._gen_by_lane.get(lane, 0) != gen
            if superseded:
                return
            if not result.ok:
                self.last_error = result.error
                if self._on_error:
                    self._on_error(str(getattr(req, "request_id", "")), result.error)
                return
            from hex_helper.coach.gemini_coach import ground_coach_advice

            advice = ground_coach_advice(
                result.data, req, store, model=result.model, thinking_level=scene
            )
            advice.source = f"自定义AI · {result.model}"
            stats = CustomAiCallStats(
                model=result.model, thinking_level=scene, latency_ms=result.latency_ms
            )
            self.last_stats = stats
            self.last_error = ""
            if self._on_advice:
                self._on_advice(advice, stats)
        except Exception as exc:  # surface the real error, never crash the app
            err = redact_secret(f"{type(exc).__name__}: {exc}", cfg.api_key)
            self.last_error = err
            logger.warning("custom AI coach failed: %s", err)
            if self._on_error:
                self._on_error(str(getattr(req, "request_id", "")), err)
        finally:
            with self._lock:
                self._inflight = max(0, self._inflight - 1)

    def cancel_pending(self, trigger_reasons=None) -> int:
        with self._lock:
            for lane in list(self._gen_by_lane):
                self._gen_by_lane[lane] += 1
        return 0

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
        self._executor.shutdown(wait=False, cancel_futures=True)
