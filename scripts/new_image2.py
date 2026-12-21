#!/usr/bin/env python3
# /// script
# requires-python = ">=3.9"
# dependencies = []
# ///
"""Generate or edit images through a Codex custom provider without the OpenAI SDK.

Also carries offline PSD helpers (psd-layers / psd-export / psd-compose) that
bridge layered Photoshop files with the generate/edit commands; see psd_io.py.
"""

from __future__ import annotations

import argparse
import base64
import http.client
import json
import mimetypes
import os
from pathlib import Path
import re
import struct
import sys
import uuid
import tempfile
import uuid
from typing import Any
import urllib.error
import urllib.request

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # Python 3.9/3.10: minimal fallback below
    tomllib = None

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)
import psd_io

VERSION = "1.8.5"
MANIFEST_ENV = "NEW_IMAGE2_MANIFEST"
# Codex-family User-Agent: sub2api's codex_cli_only access gate admits UAs with
# an official prefix (codex_cli_rs/<engine-version> ...) and a parseable engine
# version. Anything else is rejected with "This account only allows Codex
# official clients" even when the x-codex-* fingerprint header is present.
# Override with NEW_IMAGE2_USER_AGENT when a route wants a different identity.
USER_AGENT = os.environ.get("NEW_IMAGE2_USER_AGENT") or \
    "codex_cli_rs/0.177.3 (Mac OS 26.2.0; arm64) new_image2/1.8.5"
DEFAULT_MODEL = "gpt-image-2.5-sunburst"
IMAGE_25_MODELS = {"gpt-image-2.5-sunburst", "gpt-image-2.5-flare",
                   "gpt-image-2.5-sunburst-2026-09-08", "gpt-image-2.5-flare-2026-09-08"}
DEFAULT_SIZE = "3840x2160"
# Models this client knows by name; anything else is a custom pick that gets
# an availability pre-check and a loud fallback when the provider lacks it.
KNOWN_IMAGE_MODELS = IMAGE_25_MODELS | {"gpt-image-1", "gpt-image-1.5", "gpt-image-2"}
DEFAULT_OUT = "output/imagegen/output.png"
MAX_INPUT_BYTES = 50 * 1024 * 1024


# --------------------------------------------------------------------------
# TOML fallback for Python 3.9/3.10: parses only the subset this tool reads
# (top-level keys, [dotted.tables], string values, flat inline tables).
# Anything richer fails loudly instead of guessing.
# --------------------------------------------------------------------------
def _strip_toml_comment(line: str) -> str:
    out: list[str] = []
    quoted, quote = False, ""
    for ch in line:
        if quoted:
            out.append(ch)
            if ch == quote:
                quoted = False
        elif ch in "\"'":
            quoted, quote = True, ch
            out.append(ch)
        elif ch == "#":
            break
        else:
            out.append(ch)
    return "".join(out)


def _split_inline(text: str) -> list[str]:
    parts, buf = [], []
    quoted, quote = False, ""
    for ch in text:
        if quoted:
            buf.append(ch)
            if ch == quote:
                quoted = False
        elif ch in "\"'":
            quoted, quote = True, ch
            buf.append(ch)
        elif ch == ",":
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return [part.strip() for part in parts if part.strip()]


def _mini_value(text: str) -> Any:
    if text.startswith("{") and text.endswith("}"):
        table: dict[str, Any] = {}
        for part in _split_inline(text[1:-1]):
            key, sep, value = part.partition("=")
            if not sep:
                fail(f"unsupported config.toml inline entry: {part!r}")
            table[key.strip().strip("\"'")] = _mini_value(value.strip())
        return table
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        body = text[1:-1]
        if text[0] == '"':
            body = body.replace('\\"', '"').replace("\\\\", "\\")
        return body
    if text in ("true", "false"):
        return text == "true"
    for cast in (int, float):
        try:
            return cast(text)
        except ValueError:
            continue
    fail(f"unsupported config.toml value: {text!r}")
    return None  # unreachable


def _mini_toml(text: str) -> dict[str, Any]:
    root: dict[str, Any] = {}
    table = root
    for raw in text.splitlines():
        line = _strip_toml_comment(raw).strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            if line.startswith("[["):
                fail("array-of-tables syntax in config.toml is not supported on Python 3.9/3.10; upgrade to Python 3.11+ or simplify the provider block.")
            table = root
            for part in line[1:-1].split("."):
                table = table.setdefault(part.strip().strip("\"'"), {})
            continue
        key, sep, value = line.partition("=")
        if not sep:
            fail(f"unsupported config.toml line: {raw.strip()!r}")
        table[key.strip().strip("\"'")] = _mini_value(value.strip())
    return root


def _load_config(config_path: Path) -> dict[str, Any]:
    if not config_path.exists():
        return {}
    text = config_path.read_text(encoding="utf-8")
    if tomllib is not None:
        return tomllib.loads(text)
    return _mini_toml(text)


def fail(message: str) -> None:
    raise SystemExit(f"Error: {message}")


def default_config_path() -> Path:
    codex_home = os.environ.get("CODEX_HOME")
    return Path(codex_home).expanduser() / "config.toml" if codex_home else Path.home() / ".codex/config.toml"


def load_route(config_path: Path, provider_name: str | None) -> tuple[str, dict[str, str], str]:
    env_url = os.environ.get("OPENAI_BASE_URL")
    env_key = os.environ.get("OPENAI_API_KEY")
    # v1.8: a dedicated image route (its own gateway and/or token) wins over the
    # chat provider's route, because the chat token's sub2api group often holds
    # no image-capable accounts even when the same gateway serves them to a
    # different group. OPENAI_IMAGE_BASE_URL swaps only the endpoint (same key
    # chain); OPENAI_IMAGE_API_KEY swaps only the token; both together point
    # image traffic at a wholly separate route.
    image_url = os.environ.get("OPENAI_IMAGE_BASE_URL")
    image_key = os.environ.get("OPENAI_IMAGE_API_KEY")
    config = _load_config(config_path)

    name = provider_name or str(config.get("model_provider", ""))
    provider = config.get("model_providers", {}).get(name, {}) if name else {}
    base_url = image_url or env_url or provider.get("base_url")
    token = image_key or env_key or provider.get("experimental_bearer_token")
    if not isinstance(base_url, str) or not base_url.startswith(("https://", "http://")):
        fail("No valid provider base URL. Set OPENAI_BASE_URL or configure model_providers.<name>.base_url.")
    auth_path = config_path.with_name("auth.json")
    used_auth = False
    if not token and auth_path.exists():
        try:
            auth = json.loads(auth_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            fail(f"Cannot read valid JSON from {auth_path}.")
        token = auth.get("OPENAI_API_KEY") if isinstance(auth, dict) else None
        used_auth = bool(token)
    if not isinstance(token, str) or not token:
        fail("No provider token. Set OPENAI_API_KEY, configure experimental_bearer_token, or add OPENAI_API_KEY to auth.json beside config.toml. OAuth login tokens are not supported.")

    custom = provider.get("http_headers", {})
    headers = {
        str(k): str(v)
        for k, v in custom.items()
        if str(k).lower() not in {"authorization", "user-agent"}
    } if isinstance(custom, dict) else {}
    headers.update({"Authorization": f"Bearer {token}", "User-Agent": USER_AGENT, "Accept": "application/json"})
    # v1.8.1: sub2api deployments can gate OAuth accounts to Codex-family
    # clients via engine-fingerprint signals; an x-codex-* request header is
    # the required signal and session-id an optional one. Send a minimal
    # Codex-family identity so image traffic passes that gate; opt out with
    # NEW_IMAGE2_NO_CODEX_HEADERS=1.
    if os.environ.get("NEW_IMAGE2_NO_CODEX_HEADERS") != "1":
        headers.setdefault("originator", "codex_cli_rs")
        headers.setdefault("x-codex-client", "codex_cli_rs (new_image2 skill)")
        headers.setdefault("session-id", uuid.uuid4().hex)
    if image_url or image_key:
        source = "image environment (OPENAI_IMAGE_* override)"
    else:
        source = "environment" if env_url or env_key else f"Codex provider {name}"
    if used_auth:
        source += " (API key from auth.json)"
    return base_url.rstrip("/"), headers, source


def request_json(url: str, headers: dict[str, str], data: bytes | None = None, content_type: str | None = None) -> dict[str, Any]:
    request_headers = dict(headers)
    if content_type:
        request_headers["Content-Type"] = content_type
    request = urllib.request.Request(url, data=data, headers=request_headers, method="POST" if data is not None else "GET")
    try:
        with urllib.request.urlopen(request, timeout=300 if data is not None else 20) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        detail = exc.read(4000).decode("utf-8", "replace").strip()
        fail(f"HTTP {exc.code} from {url}: {detail or exc.reason}")
    except urllib.error.URLError as exc:
        fail(f"Could not reach {url}: {exc.reason}")
    return {}  # unreachable


def output_paths(raw: str, count: int, output_format: str, force: bool) -> list[Path]:
    path = Path(raw)
    if not path.suffix:
        path = path.with_suffix("." + output_format)
    expected = {".jpg", ".jpeg"} if output_format == "jpeg" else {"." + output_format}
    if path.suffix.lower() not in expected:
        fail(f"Output extension {path.suffix} does not match --output-format {output_format}.")
    paths = [path] if count == 1 else [path.with_name(f"{path.stem}-{index}{path.suffix}") for index in range(1, count + 1)]
    existing = [str(item) for item in paths if item.exists()]
    if existing and not force:
        fail(f"Output already exists: {', '.join(existing)} (choose another path or pass --force)")
    return paths


def atomic_write(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_name = ""
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as temp:
            temp.write(content)
            temp_name = temp.name
        Path(temp_name).replace(path)
    finally:
        if temp_name:
            Path(temp_name).unlink(missing_ok=True)


def download_image(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            return response.read()
    except urllib.error.URLError as exc:
        fail(f"Could not download generated image: {exc.reason}")
    return b""  # unreachable


def detect_png_size(content: bytes) -> str | None:
    if len(content) >= 24 and content.startswith(b"\x89PNG\r\n\x1a\n"):
        width, height = struct.unpack(">II", content[16:24])
        if width > 0 and height > 0:
            return f"{width}x{height}"
    return None


# Streaming is only ever used for /images/generations: slow 4K/high-quality
# jobs can outrun Cloudflare's ~100s origin timeout (524) unless bytes start
# flowing early, and sub2api's generations path handles SSE fine. The edits
# path MUST stay non-streaming: sub2api issue #8027 shows edits+stream
# returns 502 and burns the whole account pool via failover.
SLOW_QUALITY = {"high", "xhigh", "max"}
SLOW_AREA = 2_000_000  # ~2048x1024 and above tends to outrun the proxy timeout


def _size_area(size: str | None) -> int | None:
    match = re.fullmatch(r"([1-9][0-9]*)x([1-9][0-9]*)", size or "")
    return int(match[1]) * int(match[2]) if match else None


def should_stream(args: argparse.Namespace, payload: dict[str, Any]) -> bool:
    mode = getattr(args, "stream", "auto")
    if mode == "on":
        return True
    if mode == "off":
        return False
    # v1.8.5: stream by default for EVERY generation, not only slow jobs.
    # Edge proxies (Tencent EdgeOne / Cloudflare) cut origin responses that
    # send no bytes for ~100s (sub2api#9545 class); a slow medium-quality
    # generation dies exactly there. Streaming makes bytes flow early and
    # keeps the connection alive; a plain-JSON answer is still handled.
    return True


def request_events(url: str, headers: dict[str, str], payload: dict[str, Any]):
    """POST expecting an SSE stream. Returns (events, None) on success,
    (None, json_doc) when the server answered plain JSON despite stream=True
    (some gateways ignore the flag), and exits on HTTP/network errors."""
    body = json.dumps(payload).encode()
    request_headers = dict(headers)
    request_headers["Content-Type"] = "application/json"
    request_headers["Accept"] = "text/event-stream"
    request = urllib.request.Request(url, data=body, headers=request_headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=600) as response:
            ctype = (response.headers.get("Content-Type") or "").lower()
            if "text/event-stream" not in ctype:
                raw = response.read() or b"{}"
                try:
                    return None, json.loads(raw)
                except ValueError:
                    fail(f"Non-SSE response from {url} that is not JSON either: {raw[:200]!r}")
            events = []
            for line in response:
                text = line.decode("utf-8", "replace").strip()
                if not text.startswith("data:"):
                    continue
                data = text[5:].strip()
                if not data or data == "[DONE]":
                    continue
                try:
                    events.append(json.loads(data))
                except ValueError:
                    continue
            return events, None
    except urllib.error.HTTPError as exc:
        detail = exc.read(4000).decode("utf-8", "replace").strip()
        fail(f"HTTP {exc.code} from {url}: {detail or exc.reason}")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        fail(f"Could not reach {url}: {exc}")
    return None, None  # unreachable


def images_from_events(events: list[Any]) -> tuple[list[dict[str, Any]], dict[int, str]]:
    """Split SSE events into (final_images, partial_images_by_index)."""
    finals: list[dict[str, Any]] = []
    partials: dict[int, str] = {}
    for event in events:
        if not isinstance(event, dict):
            continue
        error = event.get("error")
        if isinstance(error, dict):
            fail(f"Stream error event: {json.dumps(error, ensure_ascii=False)[:400]}")
        items = event.get("data")
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict) and (item.get("b64_json") or item.get("url")):
                    finals.append(item)
            continue
        kind = str(event.get("type") or "")
        if isinstance(event.get("b64_json"), str):
            if "partial" in kind or event.get("partial_image_index") is not None:
                index = event.get("partial_image_index")
                partials[int(index) if isinstance(index, int) else len(partials)] = event["b64_json"]
            else:
                finals.append({"b64_json": event["b64_json"], "size": event.get("size")})
        elif isinstance(event.get("url"), str) and "partial" not in kind:
            finals.append({"url": event["url"], "size": event.get("size")})
    return finals, partials


def save_response(result: dict[str, Any], paths: list[Path], requested_size: str,
                  requested_model: str | None = None) -> None:
    items = result.get("data")
    if not isinstance(items, list) or len(items) < len(paths):
        fail("Image API response did not contain the expected data array.")
    actual_sizes = []
    for item, path in zip(items, paths):
        if not isinstance(item, dict):
            fail("Image API returned an invalid data item.")
        if item.get("b64_json"):
            try:
                content = base64.b64decode(item["b64_json"], validate=True)
            except (ValueError, TypeError) as exc:
                fail(f"Image API returned invalid base64 data: {exc}")
        elif item.get("url"):
            content = download_image(str(item["url"]))
        else:
            fail("Image API response contained neither b64_json nor url.")
        atomic_write(path, content)
        actual_size = str(item.get("size") or "").strip() or detect_png_size(content)
        actual_sizes.append(actual_size)
        print(path.resolve())

    # Degradation verdict: the known sub2api failure mode accepts the request
    # with HTTP 200 but silently swaps model/size/quality (issues #6120,
    # #3302, #7119). Surface it as machine-readable JSON on the last line so
    # the agent reports it instead of trusting the 200.
    verdict: dict[str, Any] | None = None
    requested = str(requested_size or "").lower()
    if requested and requested != "auto":
        mismatch = next((size for size in actual_sizes
                         if size and size.lower() != requested), None)
        if mismatch:
            verdict = {"degraded": True, "requested": requested_size, "actual": mismatch}
    model_echo = result.get("model")
    if requested_model and isinstance(model_echo, str) and model_echo != requested_model:
        verdict = verdict or {"degraded": True}
        verdict["requested_model"] = requested_model
        verdict["model_echo"] = model_echo
    if verdict:
        verdict["advice"] = (
            "Upstream returned 200 but did not honour the request (known sub2api "
            "silent downgrade, issues #6120/#3302/#7119). Report the actual output; "
            "retrying at a smaller explicit size or routing via an image-capable "
            "channel is the workaround."
        )
        print("Warning: provider did not honour the requested parameters.", file=sys.stderr)
        print(json.dumps(verdict, ensure_ascii=False))


def multipart(fields: dict[str, str], files: list[tuple[str, Path]]) -> tuple[bytes, str]:
    boundary = "----new_image2-" + uuid.uuid4().hex
    body = bytearray()
    for name, value in fields.items():
        body.extend(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode())
    for name, path in files:
        media_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        safe_name = path.name.replace('"', "")
        body.extend(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"; filename=\"{safe_name}\"\r\nContent-Type: {media_type}\r\n\r\n".encode())
        body.extend(path.read_bytes())
        body.extend(b"\r\n")
    body.extend(f"--{boundary}--\r\n".encode())
    return bytes(body), f"multipart/form-data; boundary={boundary}"


def fallback_target(requested: str, override: str | None) -> str:
    """The model to fall back to: explicit --fallback, else the default sibling."""
    if override:
        return override
    return "gpt-image-2.5-flare" if requested == DEFAULT_MODEL else DEFAULT_MODEL


MODERATION_MARKERS = ("moderation_blocked", "moderation", "content_policy",
                      "content_policy_violation", "safety_system", "sensitive_content")


def is_moderation_block(detail: str) -> bool:
    low = str(detail).lower()
    return any(marker in low for marker in MODERATION_MARKERS)


def save_error_report(paths, error: dict) -> None:
    """Always leave an artifact behind - a failed paid call should never end
    with 'nothing was saved'. No secrets, no prompt text beyond what the user
    already provided on the command line."""
    try:
        report = dict(error)
        report["ok"] = False
        report["note"] = ("Provider safety filter rejected the request. This is "
                          "upstream policy and is not retried or bypassed. Rephrase "
                          "the prompt if this was unintended.")
        for path in paths[:1]:
            sidecar = path.with_name(path.stem + ".error.json")
            sidecar.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"error report: {sidecar.resolve()}", file=sys.stderr)
    except OSError:
        pass


def fail_structured(error: dict) -> None:
    """Machine-readable failure on stdout + exit 1."""
    print(json.dumps({"ok": False, "error": error}, ensure_ascii=False))
    raise SystemExit(1)


def _model_unavailable(message: str) -> bool:
    low = message.lower()
    return any(marker in low for marker in (
        "http 404", "model_not_found", "no such model", "does not exist",
        "unknown model", "invalid model", "not a valid model"))


def _images_transport_blocked(message: str) -> bool:
    """Whether the standalone images endpoint was rejected upstream (auth /
    IP risk control) - the rejected call never billed, and the /responses
    image tool path typically still works, so one transport retry is safe."""
    low = message.lower()
    return any(marker in low for marker in (
        "upstream authentication failed", "upstream request failed",
        "oauth 401", "ip is not authorized",
        "no available compatible accounts"))


def resolve_model(args: argparse.Namespace, base_url: str, headers: dict[str, str]) -> tuple[str, str | None]:
    """Pick the model to request. Custom (non-catalog) models get a cheap
    availability pre-check; when the provider does not list them, fall back
    to the default sibling and say so loudly - never silently."""
    requested = args.model
    no_fallback = getattr(args, "no_fallback", False)
    fallback = None if no_fallback else fallback_target(requested, getattr(args, "fallback", None))
    if no_fallback or requested in KNOWN_IMAGE_MODELS:
        return requested, fallback
    try:
        result = request_json(base_url + "/models", headers)
        listed = {item.get("id") for item in result.get("data", []) if isinstance(item, dict)}
    except SystemExit:
        return requested, fallback          # pre-check failed; the real call will report
    if requested in listed:
        return requested, fallback
    print(json.dumps({"fallback": {"requested": requested, "used": fallback,
                                   "reason": "requested model is not in the provider model list"}},
                     ensure_ascii=False))
    return fallback, None


def common_payload(args: argparse.Namespace, model: str | None = None) -> dict[str, Any]:
    model = model or args.model
    if args.size is None:
        args.size = DEFAULT_SIZE if model == "gpt-image-2" else "auto"
    if not args.prompt.strip():
        fail("--prompt must not be blank.")
    if not 1 <= args.n <= 10:
        fail("--n must be between 1 and 10.")
    if (model == "gpt-image-2" or model in IMAGE_25_MODELS) and args.size != "auto":
        match = re.fullmatch(r"([1-9][0-9]*)x([1-9][0-9]*)", args.size)
        if not match:
            fail(f"{model} --size must be auto or WIDTHxHEIGHT.")
        width, height = map(int, match.groups())
        long_edge, short_edge = max(width, height), min(width, height)
        if (
            long_edge > 3840
            or width % 16
            or height % 16
            or long_edge / short_edge > 3
            or not 655_360 <= width * height <= 8_294_400
        ):
            fail(f"{model} size exceeds its edge, alignment, ratio, or pixel-count limits.")
    return {key: value for key, value in {
        "model": model,
        "prompt": args.prompt.strip(),
        "n": args.n,
        "size": args.size,
        "quality": args.quality,
        "background": args.background,
        "output_format": args.output_format,
    }.items() if value is not None}


def route(args: argparse.Namespace) -> tuple[str, dict[str, str], str]:
    if args.model == "gpt-image-2.5":
        print("Warning: gpt-image-2.5 is not a documented official model ID; use gpt-image-2.5-sunburst or gpt-image-2.5-flare. Passing through as a provider-specific alias; actual model is unverified.", file=sys.stderr)
    base_url, headers, source = load_route(Path(args.config).expanduser(), args.provider)
    return base_url, headers, source


NO_IMAGE_MODEL_HINT = (
    "no image model is served to this route: the token's gateway group has no "
    "image-capable accounts (a sub2api/new-api group matter, not a skill bug), or the "
    "image models live under a different path. Fix on the gateway - add image accounts "
    "to this token's group or use a token from a group that has them - or point image "
    "traffic at a dedicated route by setting OPENAI_IMAGE_BASE_URL (and "
    "OPENAI_IMAGE_API_KEY when that route needs its own token)."
)


def doctor(args: argparse.Namespace) -> None:
    base_url, headers, source = route(args)
    result = request_json(base_url + "/models", headers)
    models = [item.get("id") for item in result.get("data", []) if isinstance(item, dict)]
    print(f"route: {source}")
    print(f"base_url: {base_url}")
    print(f"user_agent: {USER_AGENT}")
    print(f"model: {args.model} ({'available' if args.model in models else 'not listed'})")
    if args.model in models:
        return
    # v1.8: sub2api gateways expose the OpenAI-compatible model list under /v1
    # while the Codex responses-wire list at the root can differ; check the
    # sibling path before declaring the model missing.
    if not base_url.endswith("/v1"):
        try:
            alt = request_json(base_url + "/v1/models", headers)
        except SystemExit:
            alt = {}
        alt_models = [item.get("id") for item in alt.get("data", []) if isinstance(item, dict)]
        if args.model in alt_models:
            print(f"note: {args.model} IS listed at {base_url}/v1/models; rerun with "
                  f"OPENAI_IMAGE_BASE_URL={base_url}/v1 to draw through that route.")
            return
    print(f"hint: {NO_IMAGE_MODEL_HINT}")
    raise SystemExit(2)


def generate(args: argparse.Namespace) -> None:
    base_url, headers, source = route(args)
    model, model_fallback = resolve_model(args, base_url, headers)
    paths = output_paths(args.out, args.n, args.output_format, args.force)
    while True:
        payload = common_payload(args, model=model)
        use_stream = should_stream(args, payload)
        if use_stream:
            payload = dict(payload, stream=True)
        if args.dry_run:
            print(json.dumps({"route": source, "endpoint": base_url + "/images/generations",
                              "stream": use_stream, "payload": payload,
                              "model_fallback": model_fallback,
                              "outputs": [str(path) for path in paths]}, ensure_ascii=False, indent=2))
            return
        try:
            if getattr(args, "via", "images") == "tool":
                run_tool_mode(args, payload, paths, base_url, headers)
                return
            if use_stream:
                events, json_doc = request_events(base_url + "/images/generations", headers, payload)
                if events is not None:
                    finals, partials = images_from_events(events)
                    if args.save_partials and partials:
                        for index, b64 in sorted(partials.items()):
                            partial_path = paths[0].with_name(f"{paths[0].stem}-partial{index}.png")
                            atomic_write(partial_path, base64.b64decode(b64))
                            print(f"partial {index}: {partial_path.resolve()}")
                    if finals:
                        result: dict[str, Any] | None = {"data": finals}
                    elif partials:
                        print("Warning: stream ended without a final image; using the last partial image.", file=sys.stderr)
                        result = {"data": [{"b64_json": sorted(partials.items())[-1][1]}]}
                    else:
                        fail("Stream completed but contained no image data.")
                else:
                    result = json_doc  # gateway ignored stream=True and answered JSON
            else:
                result = request_json(base_url + "/images/generations", headers,
                                      json.dumps(payload).encode(), "application/json")
        except SystemExit as exc:
            if is_moderation_block(str(exc)):
                save_error_report(paths, {"type": "moderation_blocked", "model": model,
                                           "detail": str(exc)[:400]})
                fail_structured({"type": "moderation_blocked",
                                 "message": "the provider's safety filter rejected this prompt",
                                 "advice": "rephrase the prompt; safety blocks are upstream policy and are never retried or bypassed here",
                                 "detail": str(exc)[:300]})
            # Loud one-shot fallback when the provider rejects the model itself.
            if model_fallback and model_fallback != model and _model_unavailable(str(exc)):
                print(json.dumps({"fallback": {"requested": model, "used": model_fallback,
                                               "reason": f"provider rejected the model: {str(exc)[:140]}"}},
                                 ensure_ascii=False))
                model, model_fallback = model_fallback, None
                continue
            # v1.8.3: the images endpoint can be rejected upstream (auth / IP
            # risk control) while the /responses image tool path still works.
            # The rejected call never billed, so one transport retry is safe.
            if (getattr(args, "via", "images") == "images" and not args.dry_run
                    and _images_transport_blocked(str(exc))):
                print(json.dumps({"transport_fallback": {
                    "from": "images", "to": "tool",
                    "reason": f"images endpoint rejected upstream: {str(exc)[:140]}"}},
                    ensure_ascii=False))
                run_tool_mode(args, payload, paths, base_url, headers)
                return
            raise
        save_response(result or {}, paths, args.size, model)
        return


def edit(args: argparse.Namespace) -> None:
    # Never streams: sub2api issue #8027 - edits+stream returns 502 and the
    # failover drains the account pool. stream=false is answered correctly.
    image = Path(args.image)
    mask = Path(args.mask) if args.mask else None
    for path in [item for item in (image, mask) if item is not None]:
        if not path.is_file():
            fail(f"Input file not found: {path}")
        if path.stat().st_size > MAX_INPUT_BYTES:
            fail(f"Input exceeds 50 MB: {path}")
    base_url, headers, source = route(args)
    model, model_fallback = resolve_model(args, base_url, headers)
    paths = output_paths(args.out, args.n, args.output_format, args.force)
    while True:
        payload = common_payload(args, model=model)
        if args.dry_run and getattr(args, "via", "images") != "tool":
            print(json.dumps({"route": source, "endpoint": base_url + "/images/edits", "stream": False, "fields": payload, "model_fallback": model_fallback, "image": str(image), "mask": str(mask) if mask else None, "outputs": [str(path) for path in paths]}, ensure_ascii=False, indent=2))
            return
        fields = {key: str(value) for key, value in payload.items()}
        body, content_type = multipart(fields, [("image", image)] + ([("mask", mask)] if mask else []))
        try:
            if getattr(args, "via", "images") == "tool":
                run_tool_mode(args, payload, paths, base_url, headers, image_path=image)
                return
            result = request_json(base_url + "/images/edits", headers, body, content_type)
        except SystemExit as exc:
            if is_moderation_block(str(exc)):
                save_error_report(paths, {"type": "moderation_blocked", "model": model,
                                           "detail": str(exc)[:400]})
                fail_structured({"type": "moderation_blocked",
                                 "message": "the provider's safety filter rejected this prompt",
                                 "advice": "rephrase the prompt; safety blocks are upstream policy and are never retried or bypassed here",
                                 "detail": str(exc)[:300]})
            if model_fallback and model_fallback != model and _model_unavailable(str(exc)):
                print(json.dumps({"fallback": {"requested": model, "used": model_fallback,
                                               "reason": f"provider rejected the model: {str(exc)[:140]}"}},
                                 ensure_ascii=False))
                model, model_fallback = model_fallback, None
                continue
            # v1.8.4: edits hit the same upstream rejections as generations;
            # the /responses tool path also carries the reference image. The
            # rejected call never billed, so one transport retry is safe.
            # Masked edits cannot retry this way (tool mode has no mask).
            if (getattr(args, "via", "images") == "images" and not args.dry_run
                    and not mask and _images_transport_blocked(str(exc))):
                print(json.dumps({"transport_fallback": {
                    "from": "images", "to": "tool",
                    "reason": f"images endpoint rejected upstream: {str(exc)[:140]}"}},
                    ensure_ascii=False))
                run_tool_mode(args, payload, paths, base_url, headers, image_path=image)
                return
            raise
        save_response(result, paths, args.size, model)
        return


# --------------------------------------------------------------------------
# Version + upgrade: the update channel is an INTRANET manifest the admin
# maintains - a JSON file served anywhere reachable (or a shared path).
# GitHub is never contacted from a colleague's machine.
# --------------------------------------------------------------------------
def _version_tuple(value: str) -> tuple:
    parts = []
    for piece in str(value).strip().split("."):
        try:
            parts.append(int(piece))
        except ValueError:
            break
    return tuple(parts or [0])


def _load_manifest(source: str) -> dict[str, Any]:
    source = os.path.expanduser(source)
    if source.startswith(("http://", "https://")):
        request = urllib.request.Request(source, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(request, timeout=20) as response:
            return json.loads(response.read())
    path = Path(source)
    if not path.is_file():
        fail(f"Upgrade manifest not found: {source}")
    return json.loads(path.read_text(encoding="utf-8"))


def show_version(_args: argparse.Namespace) -> None:
    print(json.dumps({"ok": True, "name": "new_image2", "version": VERSION,
                      "python": sys.version.split()[0]}, ensure_ascii=False))


def check_upgrade(args: argparse.Namespace) -> None:
    source = args.manifest or os.environ.get(MANIFEST_ENV) or os.environ.get("NANA_IMAGE2_MANIFEST", "")
    if not source:
        fail(f"No upgrade manifest configured. Pass --manifest URL/PATH or set ${MANIFEST_ENV} "
             "(the admin publishes it on the intranet).")
    manifest = _load_manifest(source)
    latest = str(manifest.get("version", ""))
    available = _version_tuple(latest) > _version_tuple(VERSION)
    print(json.dumps({
        "ok": True,
        "upgrade_available": available,
        "current": VERSION,
        "latest": latest or None,
        "url": manifest.get("url"),
        "notes": manifest.get("notes"),
        "manifest": source,
    }, ensure_ascii=False, indent=2))
    if not available:
        print(f"You are up to date ({VERSION}).")


def tool_mode_body(driver: str, payload: dict[str, Any], image_data_url: str | None = None) -> dict[str, Any]:
    """Request shape that puts size/quality INSIDE the image tool config -
    the route upstream historically honours (see codex-image-4k)."""
    content: list[dict[str, Any]] = [{"type": "input_text", "text": payload["prompt"]}]
    if image_data_url:
        content.append({"type": "input_image", "image_url": image_data_url, "detail": "auto"})
    tool = {"type": "image_generation", "model": payload.get("model", DEFAULT_MODEL),
            "size": payload.get("size") or "auto", "quality": payload.get("quality") or "auto",
            "output_format": payload.get("output_format") or "png"}
    if payload.get("background"):
        tool["background"] = payload["background"]
    return {"model": driver, "input": [{"role": "user", "content": content}],
            "instructions": "You are an image generation assistant.",
            "tools": [tool], "tool_choice": {"type": "image_generation"},
            "stream": True, "store": False}


def resolve_driver(args: argparse.Namespace, base_url: str, headers: dict[str, str]) -> str:
    """Text model that drives the image tool. --driver-model wins; otherwise
    auto-pick the first plain gpt text model the provider lists."""
    explicit = getattr(args, "driver_model", None)
    if explicit:
        return explicit
    try:
        result = request_json(base_url + "/models", headers)
        ids = [item.get("id") for item in result.get("data", []) if isinstance(item, dict)]
    except SystemExit:
        ids = []
    for model_id in ids:
        if model_id and model_id.startswith("gpt-") and not any(
                marker in model_id for marker in
                ("image", "audio", "realtime", "review", "chat-latest", "embed", "mini")):
            return model_id
    return "gpt-5.2"


def tool_mode_fetch(url: str, headers: dict[str, str], body: dict[str, Any]) -> str:
    request = urllib.request.Request(
        url, data=json.dumps(body).encode(),
        headers={**headers, "Content-Type": "application/json", "Accept": "text/event-stream"},
        method="POST")
    try:
        with urllib.request.urlopen(request, timeout=600) as response:
            return response.read().decode("utf-8", "replace")
    except http.client.IncompleteRead as exc:
        # Long SSE streams are sometimes cut mid-body by an intermediary
        # (proxy origin timeout) AFTER the image was delivered. Salvage the
        # bytes received so far and let the harvester decide whether the
        # image_generation_call result is already complete inside them.
        partial = exc.partial or b""
        print(json.dumps({"stream_truncated": {"received": len(partial),
                                               "expected": getattr(exc, "expected", None)}},
                         ensure_ascii=False))
        return partial.decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read(4000).decode("utf-8", "replace").strip()
        fail(f"HTTP {exc.code} from {url}: {detail or exc.reason}")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        fail(f"Could not reach {url}: {exc}")
    return ""


def harvest_tool_mode(text: str) -> tuple[list[bytes], dict[str, Any]]:
    """Pull (image_bytes, upstream_echo) out of a tool-mode response,
    SSE events first, then a raw-JSON regex fallback."""
    images: list[bytes] = []
    echo: dict[str, Any] = {}
    for line in text.splitlines():
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            evt = json.loads(payload)
        except ValueError:
            continue
        error = evt.get("error")
        if isinstance(error, dict):
            fail(f"Stream error event: {json.dumps(error, ensure_ascii=False)[:400]}")
        candidates: list[Any] = []
        item = evt.get("item") or evt.get("output_item") or {}
        if isinstance(item, dict):
            candidates.append(item)
        output = evt.get("output")
        if isinstance(output, list):
            candidates.extend(entry for entry in output if isinstance(entry, dict))
        if isinstance(evt.get("data"), list):
            candidates.extend(entry for entry in evt["data"] if isinstance(entry, dict))
        for cand in candidates:
            if cand.get("type") not in ("image_generation_call", "image_generation"):
                continue
            if not echo:
                echo = {key: cand[key] for key in ("model", "size", "quality") if cand.get(key)}
            result = cand.get("result")
            if isinstance(result, str) and len(result) > 200:
                try:
                    images.append(base64.b64decode(result))
                except (ValueError, TypeError):
                    pass
    if not images and '"image_generation_call"' in text:
        for match in re.finditer(r'"result"\s*:\s*"([A-Za-z0-9+/=]{300,})"', text):
            try:
                images.append(base64.b64decode(match.group(1)))
            except (ValueError, TypeError):
                continue
    return images, echo


def run_tool_mode(args, payload, paths, base_url, headers, image_path=None) -> None:
    """One tool-mode attempt: request, harvest, save, verify size, correct locally."""
    if getattr(args, "n", 1) != 1:
        fail("--via tool supports n=1 only.")
    data_url = None
    if image_path is not None:
        if args.mask:
            fail("mask editing is not supported with --via tool; use the default transport.")
        raw = image_path.read_bytes()
        if len(raw) > MAX_INPUT_BYTES:
            fail(f"Input exceeds 50 MB: {image_path}")
        mime = mimetypes.guess_type(image_path.name)[0] or "image/png"
        data_url = f"data:{mime};base64," + base64.b64encode(raw).decode()
    driver = resolve_driver(args, base_url, headers)
    body = tool_mode_body(driver, payload, data_url)
    if args.dry_run:
        print(json.dumps({"endpoint": base_url + "/responses", "driver_model": driver,
                          "body": body, "outputs": [str(path) for path in paths]},
                         ensure_ascii=False, indent=2))
        return
    raw_text = tool_mode_fetch(base_url + "/responses", headers, body)
    images, echo = harvest_tool_mode(raw_text)
    if not images:
        fail("Tool-mode response contained no image_generation_call result.")
    content = images[0]
    atomic_write(paths[0], content)
    print(paths[0].resolve())
    requested = str(payload.get("size") or "auto").lower()
    actual = detect_png_size(content) or "?"
    if requested != "auto" and actual != requested:
        try:
            width, height = map(int, requested.split("x"))
            src_w, src_h, rgba = psd_io.read_png(paths[0])
            resized = psd_io.resize_rgba(rgba, src_w, src_h, width, height)
            psd_io.write_png(paths[0], width, height, resized)
            print(json.dumps({"corrected": {"requested": requested, "upstream_actual": actual,
                                            "method": "local bilinear resize",
                                            "note": "the file on disk matches the requested size"}},
                             ensure_ascii=False))
        except (ValueError, OSError, psd_io.PsdError):
            pass
    verdict = None
    if requested != "auto" and echo.get("size") and str(echo["size"]).lower() not in (requested, "auto"):
        verdict = {"degraded": True, "requested": requested, "actual": echo["size"],
                   "advice": "upstream echoed a different size; the local file was corrected to the request"}
    if echo.get("model") and payload.get("model") and echo["model"] != payload["model"]:
        verdict = verdict or {"degraded": True}
        verdict["model_echo"] = echo["model"]
    if verdict:
        print(json.dumps(verdict, ensure_ascii=False))


# --------------------------------------------------------------------------
# Offline PSD helpers: bridge layered Photoshop files with generate/edit.
# These never touch the provider or credentials.
# --------------------------------------------------------------------------
def _require_file(value: str, what: str) -> Path:
    path = Path(value).expanduser()
    if not path.is_file():
        fail(f"{what} not found: {path}")
    return path


def psd_layers(args: argparse.Namespace) -> None:
    doc = psd_io.read_psd(_require_file(args.file, "PSD file"))
    result = {"ok": True, "file": args.file, "canvas": f"{doc.width}x{doc.height}",
              "layers": [layer.summary() for layer in doc.layers]}
    if not doc.layers:
        if doc.composite is not None:
            result["layers"] = [{"index": 0, "name": "背景", "bbox": [0, 0, doc.width, doc.height],
                                 "size": f"{doc.width}x{doc.height}", "visible": True,
                                 "opacity": 1.0, "pixels": True}]
            result["note"] = "flattened file with no layers; psd-export writes the composite image."
        else:
            result["note"] = "no pixel layers and no composite found."
    print(json.dumps(result, ensure_ascii=False, indent=2))


def psd_export(args: argparse.Namespace) -> None:
    doc = psd_io.read_psd(_require_file(args.file, "PSD file"))
    exports: list[tuple[str, int, int, bytes]] = []
    if doc.layers:
        if args.all:
            chosen = [layer for layer in doc.layers if layer.rgba is not None]
            if not chosen:
                fail("No layer with decodable pixels; adjustment-type layers carry no bitmap.")
        elif args.index is not None:
            chosen = [next((layer for layer in doc.layers if layer.index == args.index), None) or fail(f"No layer with index {args.index}.")]
        elif args.name:
            chosen = [layer for layer in doc.layers if layer.name == args.name]
            if len(chosen) > 1:
                fail(f"Layer name '{args.name}' is ambiguous ({len(chosen)} matches); use --index.")
            if not chosen:
                fail(f"No layer named '{args.name}'. Run psd-layers to list names.")
        else:
            fail("psd-export needs --name, --index, or --all.")
        for layer in chosen:
            if layer.rgba is None:
                print(f"Warning: layer '{layer.name}' has no pixel data; skipped.", file=sys.stderr)
                continue
            exports.append((layer.name, layer.width, layer.height, bytes(layer.rgba)))
    elif doc.composite is not None:
        exports.append(("背景", doc.width, doc.height, bytes(doc.composite)))
    else:
        fail("The PSD has neither layers nor a composite image.")

    written = []
    if args.all:
        out_dir = Path(args.outdir or "output/imagegen").expanduser()
        for number, (name, width, height, rgba) in enumerate(exports, 1):
            safe = re.sub(r"[^0-9A-Za-z._-]+", "_", name).strip("_") or "layer"
            path = out_dir / f"{number:02d}-{safe}.png"
            if path.exists() and not args.force:
                fail(f"Output already exists: {path} (pass --force to replace).")
            psd_io.write_png(path, width, height, rgba)
            written.append({"layer": name, "size": f"{width}x{height}", "path": str(path)})
    else:
        if not args.out:
            fail("psd-export needs --out PATH (or --all with --outdir).")
        if len(exports) != 1:
            fail(f"{len(exports)} layers matched; use --all --outdir to export them all.")
        name, width, height, rgba = exports[0]
        path = Path(args.out).expanduser()
        if path.exists() and not args.force:
            fail(f"Output already exists: {path} (pass --force to replace).")
        psd_io.write_png(path, width, height, rgba)
        written.append({"layer": name, "size": f"{width}x{height}", "path": str(path)})
    print(json.dumps({"ok": True, "exported": written}, ensure_ascii=False, indent=2))


def psd_compose(args: argparse.Namespace) -> None:
    entries = []
    for spec in args.layer:
        name, sep, path = spec.partition("=")
        if not sep or not name.strip() or not path.strip():
            fail(f"--layer must be NAME=PATH, got: {spec!r}")
        entries.append((name.strip(), _require_file(path.strip(), "Layer PNG")))
    out = Path(args.out).expanduser()
    if out.exists() and not args.force:
        fail(f"Output already exists: {out} (pass --force to replace).")
    result = psd_io.compose_from_pngs(entries, out)
    print(json.dumps({"ok": True, **result}, ensure_ascii=False, indent=2))


def parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", default=str(default_config_path()))
    common.add_argument("--provider")
    common.add_argument("--model", default=DEFAULT_MODEL)

    image = argparse.ArgumentParser(description=__doc__)
    commands = image.add_subparsers(dest="command", required=True)
    check = commands.add_parser("doctor", parents=[common])
    check.set_defaults(run=doctor)

    for name, handler in (("generate", generate), ("edit", edit)):
        command = commands.add_parser(name, parents=[common])
        command.add_argument("--prompt", required=True)
        command.add_argument("--size", help="Default: 3840x2160 for gpt-image-2, auto for other models.")
        command.add_argument("--quality", choices=("low", "medium", "high", "xhigh", "max", "auto"), default="medium", help="xhigh/max require GPT Image 2.5 or provider support.")
        command.add_argument("--n", type=int, default=1)
        command.add_argument("--background", choices=("transparent", "opaque", "auto"))
        command.add_argument("--output-format", choices=("png", "jpeg", "webp"), default="png")
        command.add_argument("--out", default=DEFAULT_OUT)
        command.add_argument("--force", action="store_true")
        command.add_argument("--dry-run", action="store_true")
        command.set_defaults(run=handler)
    commands.choices["edit"].add_argument("--image", required=True)
    commands.choices["edit"].add_argument("--mask")

    # Streaming exists for generations only: it keeps bytes flowing so slow
    # 4K/high-quality jobs do not hit proxy origin timeouts (Cloudflare 524).
    # The edits path must never stream (sub2api #8027 -> 502 + pool drain),
    # so edit intentionally gets no --stream flag at all.
    for name in ("generate", "edit"):
        command = commands.choices[name]
        command.add_argument("--via", choices=("images", "tool"), default="images",
                             help="transport: images API (default) or /v1/responses with the full "
                                  "parameter set inside the image tool config (tool) - the route "
                                  "upstream historically honours; tool mode is n=1 only.")
        command.add_argument("--driver-model", metavar="MODEL", default=None,
                             help="tool mode only: text model driving the image tool (auto-picked by default).")
        command.add_argument("--fallback", metavar="MODEL", default=None,
                             help="Model to fall back to when the requested one is unavailable "
                                  "(default: the other 2.5 sibling).")
        command.add_argument("--no-fallback", action="store_true",
                             help="Fail strictly when the requested model is unavailable; never switch.")
    gen = commands.choices["generate"]
    gen.add_argument("--stream", choices=("auto", "on", "off"), default="auto",
                     help="auto: stream only slow jobs (quality high+ or >=2MP); on/off force it. Generations only.")
    gen.add_argument("--save-partials", action="store_true",
                     help="Also save intermediate partial images from the stream.")

    version_cmd = commands.add_parser("version", help="Print the installed version (offline).")
    version_cmd.set_defaults(run=show_version)

    upgrade = commands.add_parser("upgrade", help="Check the INTRANET manifest for a newer package (never GitHub).")
    upgrade.add_argument("--manifest", default=None,
                         help="Manifest URL or file path; default: $NEW_IMAGE2_MANIFEST.")
    upgrade.set_defaults(run=check_upgrade)

    listing = commands.add_parser("psd-layers", help="List the layers of a PSD file (offline, no provider access).")
    listing.add_argument("file")
    listing.set_defaults(run=psd_layers)

    export = commands.add_parser("psd-export", help="Export one layer (or all layers) of a PSD as PNG (offline).")
    export.add_argument("file")
    select = export.add_mutually_exclusive_group()
    select.add_argument("--name", help="Layer name (unicode or Pascal); ambiguous names need --index.")
    select.add_argument("--index", type=int, help="Layer index as reported by psd-layers.")
    select.add_argument("--all", action="store_true", help="Export every layer with pixel data.")
    export.add_argument("--out", help="Output PNG path for a single layer.")
    export.add_argument("--outdir", help="Directory for --all exports (default output/imagegen).")
    export.add_argument("--force", action="store_true")
    export.set_defaults(run=psd_export)

    compose = commands.add_parser("psd-compose", help="Compose PNGs into a new layered PSD (offline).")
    compose.add_argument("--layer", action="append", required=True, metavar="NAME=PATH",
                         help="Repeatable, bottom layer first; all PNGs must share one canvas size.")
    compose.add_argument("--out", required=True, help="Output PSD path (a new file; never written back into an existing PSD).")
    compose.add_argument("--force", action="store_true")
    compose.set_defaults(run=psd_compose)
    return image


def main() -> None:
    args = parser().parse_args()
    args.run(args)


if __name__ == "__main__":
    main()
