"""Frozen non-default Codex provider configuration for isolated model calls.

Provider credentials stay in a private Docker env-file. Only a hash-bound
model catalog and generated config enter the disposable Codex HOME.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
from urllib.parse import urlparse


_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_NAME = re.compile(r"[a-z][a-z0-9_-]*")
_FIELDS = {
    "name", "base_url", "wire_api", "env_key", "env_file",
    "allowed_hosts", "model_catalog", "model_catalog_sha256",
    "auto_compact_token_limit",
}


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost"})


def _is_local_origin(parsed) -> bool:
    return (
        parsed.scheme in ("http", "https")
        and parsed.hostname in _LOCAL_HOSTS
        and not parsed.username
        and not parsed.password
        and (parsed.port is None or 1 <= parsed.port <= 65535)
        and parsed.path in ("", "/")
        and not parsed.query
        and not parsed.fragment
    )


def provider_runtime(settings: dict) -> dict | None:
    """Validate and normalize an optional frozen provider description."""
    raw = settings.get("provider_runtime")
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) != _FIELDS:
        raise ValueError("provider_runtime fields differ from the frozen schema")
    name = raw["name"]
    env_key = raw["env_key"]
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise ValueError("invalid provider runtime name")
    if not isinstance(env_key, str) or not _KEY.fullmatch(env_key):
        raise ValueError("invalid provider credential environment key")
    if raw["wire_api"] != "responses":
        raise ValueError("unsupported provider wire API")
    parsed = urlparse(raw["base_url"])
    is_standard_https = (
        parsed.scheme == "https"
        and bool(parsed.hostname)
        and not parsed.username
        and not parsed.password
        and parsed.port in (None, 443)
        and parsed.path in ("", "/")
        and not parsed.query
        and not parsed.fragment
    )
    if not is_standard_https and not _is_local_origin(parsed):
        raise ValueError("provider base URL must be one HTTPS origin or local loopback relay")
    hosts = raw["allowed_hosts"]
    if (not isinstance(hosts, list) or hosts != [parsed.hostname]
            or any(not isinstance(value, str) for value in hosts)):
        raise ValueError("provider egress hosts must equal the configured origin")
    limit = raw["auto_compact_token_limit"]
    if type(limit) is not int or limit <= 0:
        raise ValueError("invalid provider auto-compact token limit")

    env_file = Path(raw["env_file"])
    catalog = Path(raw["model_catalog"])
    for path, label in ((env_file, "credential env-file"), (catalog, "model catalog")):
        if not path.is_absolute() or path.is_symlink() or not path.is_file():
            raise ValueError(f"provider {label} must be an absolute regular file")
    info = env_file.stat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
        raise ValueError("provider credential env-file must be owned and mode 0600")
    found = False
    for line in env_file.read_text().splitlines():
        if not line or line.lstrip().startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key == env_key and value:
            found = True
    if not found:
        raise ValueError("provider credential env-file lacks the configured key")
    expected = raw["model_catalog_sha256"]
    if (not isinstance(expected, str) or len(expected) != 64
            or any(c not in "0123456789abcdef" for c in expected)
            or _sha256(catalog) != expected):
        raise ValueError("provider model catalog hash mismatch")
    return {**raw, "env_file": str(env_file), "model_catalog": str(catalog)}


def provider_requires_auth(settings: dict) -> bool:
    return provider_runtime(settings) is None


def prepare_provider_home(home: Path, settings: dict, *, reasoning_effort: str,
                          container_home: Path | None = Path("/codex-home")) -> dict | None:
    """Materialize public provider metadata in one disposable Codex HOME."""
    runtime = provider_runtime(settings)
    if runtime is None:
        return None
    home = Path(home)
    catalog = home / "provider-models.json"
    shutil.copyfile(runtime["model_catalog"], catalog)
    catalog.chmod(0o600)
    visible_catalog = (Path(container_home) / "provider-models.json") if container_home is not None else catalog
    quoted = json.dumps
    config = (
        f"approval_policy = \"never\"\n"
        f"model_provider = {quoted(runtime['name'])}\n"
        f"model_reasoning_effort = {quoted(reasoning_effort)}\n"
        f"model_auto_compact_token_limit = {runtime['auto_compact_token_limit']}\n"
        f"model_catalog_json = {quoted(str(visible_catalog))}\n\n"
        f"[model_providers.{runtime['name']}]\n"
        f"name = {quoted(runtime['name'])}\n"
        f"base_url = {quoted(runtime['base_url'])}\n"
        f"wire_api = {quoted(runtime['wire_api'])}\n"
        f"env_key = {quoted(runtime['env_key'])}\n"
    )
    target = home / "config.toml"
    target.write_text(config)
    target.chmod(0o600)
    return runtime


def provider_isolation_options(settings: dict) -> dict:
    runtime = provider_runtime(settings)
    if runtime is None:
        return {}
    options: dict = {
        "provider_hosts": runtime["allowed_hosts"],
        "environment_file": runtime["env_file"],
    }
    parsed = urlparse(runtime["base_url"])
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if port != 443:
        options["provider_ports"] = [port]
    return options


def clean_runtime_arguments(settings: dict, reasoning_effort: str) -> list[str]:
    """Keep clean-runtime hardening without hiding a generated provider config."""
    arguments = [] if provider_runtime(settings) is not None else ["--ignore-user-config"]
    return [*arguments, "--ignore-rules", "--ephemeral",
            "-c", 'approval_policy="never"',
            "-c", f'model_reasoning_effort="{reasoning_effort}"',
            "--disable", "apps", "--disable", "plugins",
            "--disable", "remote_plugin", "--disable", "hooks"]
