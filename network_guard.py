"""仅检查已配置的模型地址，输出受控的网络状态。"""
from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import ssl
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request

from network_routing import build_request_opener, configure_direct_hosts, direct_host_uses_virtual_dns
from project_config import load_config, load_credentials


def request_status(url: str, key: str | None = None, model: str | None = None) -> str:
    headers = {"Authorization": "Bearer " + key} if key else {}
    try:
        with build_request_opener(url).open(Request(url, headers=headers), timeout=6) as response:
            if model is None:
                return "reachable"
            data = json.load(response)
            if not isinstance(data, dict) or not isinstance(data.get("data"), list):
                return "response_invalid"
            return "ready" if any(isinstance(item, dict) and item.get("id") == model for item in data["data"]) else "model_unavailable"
    except HTTPError as exc:
        if exc.code in (301, 302, 303, 307, 308):
            return "redirect_requires_check"
        if exc.code in (401, 403):
            return "authorization_failed"
        if exc.code == 429:
            return "quota_or_rate_limit"
        return "service_unavailable" if exc.code >= 500 else "request_rejected"
    except (URLError, OSError) as exc:
        reason = exc.reason if isinstance(exc, URLError) else exc
        if isinstance(reason, ssl.SSLCertVerificationError):
            return "tls_error"
        if isinstance(reason, ssl.SSLEOFError):
            return "tls_eof"
        if isinstance(reason, ssl.SSLError):
            return "tls_error"
        return "fake_ip_unreachable" if direct_host_uses_virtual_dns(url) else "network_unavailable"
    except (ValueError, TypeError):
        return "response_invalid"


def ensure_ready(config_file: str | Path | None = None) -> dict[str, str]:
    config = load_config(config_file)
    ai = config.get("ai", {})
    result = {"checked_at": datetime.now().astimezone().isoformat(), "status": "degraded", "api": "not_configured"}
    if not ai.get("enabled") or not ai.get("base_url") or not ai.get("model"):
        return result
    base_url = ai["base_url"].rstrip("/")
    parsed = urlsplit(base_url)
    if parsed.scheme not in ("https", "http") or not parsed.hostname or parsed.username or parsed.password:
        result["api"] = "url_invalid"
        return result
    configure_direct_hosts(config.get("network", {}).get("direct_hosts", []))
    load_credentials(config_file)
    result["api"] = request_status(base_url + "/models", os.environ.get(ai.get("api_key_env", "AI_API_KEY")), ai["model"])
    if result["api"] == "ready":
        result["status"] = "ready"
    return result


def check_and_log(config_file: str | Path | None = None) -> dict[str, str]:
    try:
        result = ensure_ready(config_file)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        result = {"status": "local_error", "error_type": type(exc).__name__}
    print("模型网络检查 " + json.dumps(result, ensure_ascii=False), flush=True)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", nargs="?", type=Path)
    raise SystemExit(0 if check_and_log(parser.parse_args().config)["status"] == "ready" else 2)
