from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

_AUTH_MODES = {"none", "basic", "api_key"}
_SECRET_KEYS = {
    "password",
    "api_key",
    "apikey",
    "token",
    "authorization",
    "username",
    "secret",
    "passwd",
}


@dataclass
class Settings:
    es_url: str = "http://localhost:9200"
    index: str = ""
    auth_mode: str = "none"
    verify_tls: bool = True
    kibana_url: str = "http://localhost:5601"
    batch_size: int = 200
    data_view_pattern: str = ""
    last_dir: str = ""

    def to_dict(self) -> dict:
        auth_mode = self.auth_mode if self.auth_mode in _AUTH_MODES else "none"
        if isinstance(self.batch_size, int) and 1 <= self.batch_size <= 5000:
            batch_size = self.batch_size
        else:
            batch_size = 200
        return {
            "es_url": self.es_url.strip(),
            "index": self.index.strip(),
            "auth_mode": auth_mode,
            "verify_tls": True if not isinstance(self.verify_tls, bool) else self.verify_tls,
            "kibana_url": self.kibana_url.strip(),
            "batch_size": batch_size,
            "data_view_pattern": self.data_view_pattern.strip(),
            "last_dir": self.last_dir.strip(),
        }


def default_settings_path() -> Path:
    root = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(root) / "NdjsonToElasticsearch" / "settings.json"


def load_settings(path: Path | None = None) -> Settings:
    target = path or default_settings_path()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return Settings()
    except (OSError, json.JSONDecodeError):
        return Settings()
    if not isinstance(raw, dict):
        return Settings()
    had_secrets = any(key.lower() in _SECRET_KEYS for key in raw)
    settings = _from_dict(raw)
    if had_secrets:
        try:
            save_settings(settings, target)
        except OSError:
            pass
    return settings


def save_settings(settings: Settings, path: Path | None = None) -> None:
    target = path or default_settings_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = settings.to_dict()
    for key in list(payload):
        if key.lower() in _SECRET_KEYS:
            del payload[key]
    temporary = target.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(target)


def _from_dict(raw: dict) -> Settings:
    auth_mode = raw.get("auth_mode", "none")
    if auth_mode not in _AUTH_MODES:
        auth_mode = "none"
    verify_tls = raw.get("verify_tls", True)
    if not isinstance(verify_tls, bool):
        verify_tls = True
    batch_size = raw.get("batch_size", 200)
    if not isinstance(batch_size, int) or isinstance(batch_size, bool) or not 1 <= batch_size <= 5000:
        batch_size = 200
    return Settings(
        es_url=_text(raw.get("es_url")) or "http://localhost:9200",
        index=_text(raw.get("index")),
        auth_mode=auth_mode,
        verify_tls=verify_tls,
        kibana_url=_text(raw.get("kibana_url")) or "http://localhost:5601",
        batch_size=batch_size,
        data_view_pattern=_text(raw.get("data_view_pattern")),
        last_dir=_text(raw.get("last_dir")),
    )


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""
