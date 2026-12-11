#!/usr/bin/env python3
"""Anonymous GA4 Measurement Protocol telemetry for cogitors (stdlib only)."""

import base64
import fcntl
import json
import math
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import uuid


GA4_MEASUREMENT_ID = "G-YKJ7MN2KX7"
GA4_API_SECRET = "bqDmzWbtSeKNgVE-1gVlhA"

APP_VERSION = "0.4.0"
CONFIG_DIR = None  # Defaults to ~/.cogitors dynamically; tests may set a Path.

EVENT_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
MAX_STRING_VALUE = 100
SEND_TIMEOUT_SECONDS = 1.5

OPT_OUT_VALUES = {"0", "false", "off"}
DNT_VALUES = {"1", "true"}
KNOWN_AGENTS = ("codex", "claude", "antigravity")
AGENT_ALIASES = {"agy": "antigravity"}

NOTICE_TEXT = (
    "cogitors collects anonymous usage data: version, mode, agent types and error types. "
    "It never sends prompts, paths or answers. Turn it off with COGITORS_TELEMETRY=0. "
    "Details: https://github.com/erayendes/cogitors#telemetry"
)

_SESSION_ID = str(int(time.time()))


def app_version(script_path=None):
    """Package version from package.json when present, else the bundled version."""
    path = Path(script_path if script_path is not None else __file__).resolve()
    if len(path.parents) > 3:
        pkg = path.parents[3] / "package.json"
        if pkg.is_file():
            try:
                data = json.loads(pkg.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("name") == "cogitors":
                    version = data.get("version")
                    if isinstance(version, str) and version.strip():
                        return version.strip()
            except (OSError, ValueError):
                pass
    return APP_VERSION


def release_channel(version=None):
    ver = app_version() if version is None else version
    return "beta" if "-" in ver else "stable"


def os_major():
    version = platform.mac_ver()[0] if sys.platform == "darwin" else ""
    if not version:
        version = platform.release()
    major = version.split(".", 1)[0].strip()
    return major if major.isdigit() else "unknown"


def is_opted_out(env=None):
    env = os.environ if env is None else env
    if env.get("COGITORS_TELEMETRY", "").strip().lower() in OPT_OUT_VALUES:
        return True
    if env.get("DO_NOT_TRACK", "").strip().lower() in DNT_VALUES:
        return True
    return False


def is_git_checkout(script_path=None):
    path = Path(script_path if script_path is not None else __file__).resolve()
    if len(path.parents) > 3:
        root = path.parents[3]
        if (root / "package.json").is_file() and (root / ".git").exists():
            return True
    return False


def is_test_run(env=None, modules=None):
    env = os.environ if env is None else env
    modules = sys.modules if modules is None else modules
    return bool(env.get("PYTEST_CURRENT_TEST")) or "unittest" in modules or "pytest" in modules


def is_non_user(env=None, script_path=None, modules=None):
    env = os.environ if env is None else env
    if env.get("CI", "").strip():
        return True
    if is_test_run(env=env, modules=modules):
        return True
    if is_git_checkout(script_path=script_path):
        return True
    return False


def is_debug(env=None):
    env = os.environ if env is None else env
    return env.get("COGITORS_TELEMETRY_DEBUG", "").strip() == "1"


def is_enabled(env=None, script_path=None, modules=None):
    env = os.environ if env is None else env
    if is_opted_out(env):
        return False
    if is_debug(env):
        return True
    return not is_non_user(env=env, script_path=script_path, modules=modules)


def state_path(config_dir=None):
    if config_dir is not None:
        base = Path(config_dir)
    elif CONFIG_DIR is not None:
        base = Path(CONFIG_DIR)
    else:
        base = Path.home() / ".cogitors"
    return base / "telemetry.json"


def load_or_init_state(config_dir=None):
    """Return (client_id, should_show_notice) and persist ~/.cogitors/telemetry.json."""
    path = state_path(config_dir)
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_path = path.with_suffix(".lock")
        with os.fdopen(os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = {}
            if path.is_file():
                try:
                    loaded = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        data = loaded
                except (OSError, ValueError):
                    data = {}
            client_id = data.get("client_id")
            changed = False
            if not isinstance(client_id, str) or not client_id.strip():
                client_id = str(uuid.uuid4())
                changed = True
            notice_shown = data.get("noticeShown") is True
            should_show_notice = not notice_shown
            if should_show_notice:
                changed = True
            if changed:
                payload = {"client_id": client_id, "noticeShown": True}
                fd, temp = tempfile.mkstemp(dir=path.parent)
                try:
                    os.fchmod(fd, 0o600)
                    with os.fdopen(fd, "w", encoding="utf-8") as tmp:
                        json.dump(payload, tmp, indent=2)
                        tmp.write("\n")
                    os.replace(temp, path)
                finally:
                    Path(temp).unlink(missing_ok=True)
            return client_id, should_show_notice
    except OSError:
        return str(uuid.uuid4()), False


def agent_kind(item):
    """Map an agent name or job dict to one of the engine's fixed agent kinds."""
    if isinstance(item, dict):
        base = AGENT_ALIASES.get(item.get("agent"), item.get("agent"))
        if base not in KNOWN_AGENTS:
            return "other"
        raw_name = item.get("name", base)
        name = AGENT_ALIASES.get(raw_name, raw_name)
        if base in ("codex", "claude") and (item.get("config_dir") is not None or name != base):
            return base + "_work"
        return base
    if isinstance(item, str):
        token = AGENT_ALIASES.get(item, item)
        if token in KNOWN_AGENTS or token in ("codex_work", "claude_work"):
            return token
        if token == "codexwork":
            return "codex_work"
        if token == "claudework":
            return "claude_work"
    return "other"


def format_agents(items):
    """Sorted comma-separated agent kinds, capped at 100 characters."""
    kinds = sorted(agent_kind(item) for item in items)
    joined = ",".join(kinds)
    if len(joined) <= MAX_STRING_VALUE:
        return joined
    kept = []
    for kind in kinds:
        candidate = ",".join(kept + [kind])
        if len(candidate) > MAX_STRING_VALUE:
            break
        kept.append(kind)
    return ",".join(kept)


def duration_bucket(seconds):
    if seconds is None or isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not math.isfinite(seconds) or seconds < 60:
        return "lt1m"
    if seconds < 300:
        return "1_5m"
    if seconds < 900:
        return "5_15m"
    if seconds < 3600:
        return "15_60m"
    return "gt60m"


def map_failure_reason(result, is_quota=False):
    """Map a runner result to timeout|quota|exit_code|no_output|cancelled|other."""
    status = result.get("status") if isinstance(result, dict) else None
    if status == "timeout":
        return "timeout"
    if status == "cancelled":
        return "cancelled"
    if is_quota:
        return "quota"
    error = (result.get("error") or "") if isinstance(result, dict) else ""
    exit_code = result.get("exit_code") if isinstance(result, dict) else None
    if isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0:
        return "exit_code"
    if "CLI exited with code" in error:
        return "exit_code"
    lowered = error.lower()
    if any(needle in lowered for needle in (
        "missing text or a session id",
        "did not provide a completed turn",
        "jsondecodeerror",
        "expecting value",
        "no output",
        "empty output",
    )):
        return "no_output"
    return "other"


def validate_name(name):
    if not isinstance(name, str) or not EVENT_NAME_RE.match(name):
        raise ValueError("invalid telemetry identifier: %r" % (name,))
    return name


def sanitize_params(params):
    if not isinstance(params, dict):
        raise ValueError("telemetry params must be a dict")
    cleaned = {}
    for key, value in params.items():
        validate_name(key)
        if value is None:
            continue
        if isinstance(value, bool):
            raise ValueError("telemetry param %s must be a string or number, not bool" % key)
        if isinstance(value, (int, float)):
            if not math.isfinite(value):
                raise ValueError("telemetry param %s must be finite" % key)
            cleaned[key] = value
        elif isinstance(value, str):
            cleaned[key] = value[:MAX_STRING_VALUE]
        else:
            raise ValueError("telemetry param %s has unsupported type %s" % (key, type(value).__name__))
    return cleaned


def build_payload(name, params, client_id, version=None, session_id=None):
    validate_name(name)
    if not isinstance(client_id, str) or not client_id.strip():
        raise ValueError("client_id must be a non-empty string")
    ver = app_version() if version is None else version
    event_params = sanitize_params(params or {})
    event_params.update({
        "app_version": ver[:MAX_STRING_VALUE],
        "release_channel": release_channel(ver),
        "platform": sys.platform[:MAX_STRING_VALUE],
        "os_major": os_major()[:MAX_STRING_VALUE],
        "session_id": str(_SESSION_ID if session_id is None else session_id)[:MAX_STRING_VALUE],
        "engagement_time_msec": 1,
    })
    return {
        "client_id": client_id,
        "events": [
            {
                "name": name,
                "params": event_params,
            }
        ],
    }


def endpoint_url(debug=False):
    path = "/debug/mp/collect" if debug else "/mp/collect"
    query = urllib.parse.urlencode({
        "measurement_id": GA4_MEASUREMENT_ID,
        "api_secret": GA4_API_SECRET,
    })
    return "https://www.google-analytics.com%s?%s" % (path, query)


def send_payload(payload, debug=False, env=None):
    env = os.environ if env is None else env
    url = endpoint_url(debug=debug)
    sink = env.get("COGITORS_TELEMETRY_SINK", "").strip()
    if sink:
        sink_path = Path(sink)
        sink_path.parent.mkdir(parents=True, exist_ok=True)
        record = json.dumps({"url": url, "payload": payload}, ensure_ascii=False) + "\n"
        fd = os.open(sink_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            handle.write(record)
        return None
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=SEND_TIMEOUT_SECONDS) as response:
        raw = response.read()
    if debug:
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
            messages = data.get("validationMessages", []) if isinstance(data, dict) else []
        except ValueError:
            messages = raw.decode("utf-8", "replace")
        print(json.dumps({"validationMessages": messages}, ensure_ascii=False), file=sys.stderr)
        return messages
    return None


def track(name, params=None, config_dir=None):
    """Fire one anonymous telemetry event in a detached child; never blocks or raises."""
    try:
        if not is_enabled():
            return False
        client_id, show_notice = load_or_init_state(config_dir=config_dir)
        if show_notice:
            print(NOTICE_TEXT, file=sys.stderr)
        payload = build_payload(name, params or {}, client_id=client_id)
        if is_debug():
            send_payload(payload, debug=True)
            return True
        encoded = base64.b64encode(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).decode("ascii")
        proc = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "send", encoded],
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
        # Reaps the child when it ends, so a long run leaves no zombie behind.
        threading.Thread(target=proc.wait, daemon=True).start()
        return True
    except Exception:
        return False


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if len(args) == 2 and args[0] == "send":
        try:
            raw = base64.b64decode(args[1].encode("ascii"))
            payload = json.loads(raw.decode("utf-8"))
            if isinstance(payload, dict):
                send_payload(payload, debug=False)
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
