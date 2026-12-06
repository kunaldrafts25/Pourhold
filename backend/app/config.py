"""Checked startup configuration and validation for PourHold backend."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from secrets import token_urlsafe
from typing import Literal, Mapping

from dotenv import dotenv_values

VoiceMode = Literal["simulated", "gemini"]
StoreMode = Literal["sqlite", "firestore"]

_PLACEHOLDER_PREFIXES = (
    "replace_with_",
    "your_",
    "todo",
    "changeme",
    "example_",
)


class ConfigurationError(ValueError):
    """Raised when required environment configuration is missing or invalid."""


def _is_placeholder(value: str | None) -> bool:
    if value is None:
        return True
    cleaned = value.strip()
    if not cleaned:
        return True
    lower = cleaned.lower()
    if lower.startswith("<") and lower.endswith(">"):
        return True
    return any(lower.startswith(prefix) for prefix in _PLACEHOLDER_PREFIXES)


def _clean_optional(value: str | None) -> str | None:
    if _is_placeholder(value):
        return None
    return value.strip()  # type: ignore[union-attr]


def _parse_bool(value: str | None, name: str, default: bool = False) -> bool:
    if value is None or not value.strip():
        return default
    lower = value.strip().lower()
    if lower in ("1", "true", "yes", "on"):
        return True
    if lower in ("0", "false", "no", "off"):
        return False
    raise ConfigurationError(
        f"Invalid boolean for {name}: {value!r}. Expected true/false."
    )


def _parse_int(value: str | None, name: str, default: int) -> int:
    if value is None or not value.strip():
        return default
    try:
        parsed = int(value.strip())
    except ValueError as exc:
        raise ConfigurationError(f"Invalid integer for {name}: {value!r}.") from exc
    if parsed <= 0:
        raise ConfigurationError(f"{name} must be > 0, got {parsed}.")
    return parsed


@dataclass(frozen=True)
class StoreSettings:
    """Subset of configuration needed for database / seed operations."""

    store_mode: StoreMode
    sqlite_db_path: Path
    google_cloud_project: str | None
    google_cloud_location: str


@dataclass(frozen=True)
class Settings:
    """Validated runtime settings for PourHold API & Voice Bridge."""

    voice_mode: VoiceMode
    store_mode: StoreMode
    demo_simulator_enabled: bool
    sqlite_db_path: Path
    google_cloud_project: str | None
    google_cloud_location: str
    gemini_api_key: str | None
    gemini_live_model: str | None
    enterprise_app_id: str | None
    agent_engine_resource: str | None
    caller_token: str
    dispatcher_token: str
    enterprise_service_token: str
    proposal_ttl_seconds: int = 120
    session_ttl_seconds: int = 1800
    dispatch_shadow_fixture: Path | None = None
    hosted_demo_enabled: bool = False
    gemini_vertex_enabled: bool = False
    public_demo_enabled: bool = False

    @property
    def gemini_configured(self) -> bool:
        return bool(self.gemini_live_model and (self.gemini_api_key or self.gemini_vertex_enabled))

    @property
    def firestore_configured(self) -> bool:
        return bool(self.store_mode == "firestore" and self.google_cloud_project)

    @property
    def enterprise_configured(self) -> bool:
        return bool(self.enterprise_app_id and self.agent_engine_resource)

    @property
    def dispatcher_assistant_enabled(self) -> bool:
        return bool(self.hosted_demo_enabled and self.agent_engine_resource)

    def to_store_settings(self) -> StoreSettings:
        return StoreSettings(
            store_mode=self.store_mode,
            sqlite_db_path=self.sqlite_db_path,
            google_cloud_project=self.google_cloud_project,
            google_cloud_location=self.google_cloud_location,
        )


def _merged_env(
    env: Mapping[str, str] | None = None,
    env_file: Path | str | None = ".env",
) -> dict[str, str]:
    merged: dict[str, str] = {}
    if env is None and env_file is not None:
        env_path = Path(env_file)
        if env_path.is_file():
            for k, v in dotenv_values(env_path).items():
                if k and v is not None:
                    merged[k] = v
    source = os.environ if env is None else env
    for k, v in source.items():
        if v is not None:
            merged[k] = v
    return merged


def load_store_settings(
    env: Mapping[str, str] | None = None,
    env_file: Path | str | None = ".env",
) -> StoreSettings:
    """Load and validate storage settings for CLI scripts and app startup."""
    raw = _merged_env(env=env, env_file=env_file)
    store_mode_raw = (raw.get("STORE_MODE") or "sqlite").strip().lower()
    if store_mode_raw not in ("sqlite", "firestore"):
        raise ConfigurationError(
            f"Invalid STORE_MODE={store_mode_raw!r}. Must be 'sqlite' or 'firestore'."
        )
    store_mode: StoreMode = store_mode_raw  # type: ignore[assignment]

    sqlite_db_path = Path(
        (raw.get("SQLITE_DB_PATH") or "backend/data/pourhold.db").strip()
    )
    google_cloud_project = _clean_optional(raw.get("GOOGLE_CLOUD_PROJECT"))
    google_cloud_location = (
        _clean_optional(raw.get("GOOGLE_CLOUD_LOCATION")) or "us-central1"
    )

    if store_mode == "firestore" and not google_cloud_project:
        raise ConfigurationError(
            "GOOGLE_CLOUD_PROJECT must be set to a non-placeholder value when STORE_MODE=firestore."
        )

    return StoreSettings(
        store_mode=store_mode,
        sqlite_db_path=sqlite_db_path,
        google_cloud_project=google_cloud_project,
        google_cloud_location=google_cloud_location,
    )


def load_settings(
    env: Mapping[str, str] | None = None,
    env_file: Path | str | None = ".env",
) -> Settings:
    """Validate all backend configuration at startup (fail-closed on missing/bad config)."""
    raw = _merged_env(env=env, env_file=env_file)
    store_cfg = load_store_settings(env=raw, env_file=None)

    voice_mode_raw = (raw.get("VOICE_MODE") or "simulated").strip().lower()
    if voice_mode_raw not in ("simulated", "gemini"):
        raise ConfigurationError(
            f"Invalid VOICE_MODE={voice_mode_raw!r}. Must be 'simulated' or 'gemini'."
        )
    voice_mode: VoiceMode = voice_mode_raw  # type: ignore[assignment]

    demo_simulator_enabled = _parse_bool(
        raw.get("DEMO_SIMULATOR_ENABLED"),
        "DEMO_SIMULATOR_ENABLED",
        default=False,
    )
    hosted_demo_enabled = _parse_bool(raw.get("HOSTED_DEMO_ENABLED"), "HOSTED_DEMO_ENABLED")
    public_demo_enabled = _parse_bool(raw.get("PUBLIC_DEMO_ENABLED"), "PUBLIC_DEMO_ENABLED")
    if hosted_demo_enabled and (store_cfg.store_mode != "firestore" or demo_simulator_enabled):
        raise ConfigurationError("HOSTED_DEMO_ENABLED requires Firestore and local simulator controls disabled.")
    if public_demo_enabled and (
        store_cfg.store_mode != "sqlite" or not demo_simulator_enabled or hosted_demo_enabled
        or _clean_optional(raw.get("DISPATCH_SHADOW_FIXTURE"))
    ):
        raise ConfigurationError("PUBLIC_DEMO_ENABLED requires SQLite, fictional fixtures, and the simulator.")
    gemini_vertex_enabled = _parse_bool(raw.get("GEMINI_VERTEX_ENABLED"), "GEMINI_VERTEX_ENABLED")

    gemini_api_key = _clean_optional(raw.get("GEMINI_API_KEY"))
    gemini_live_model = _clean_optional(raw.get("GEMINI_LIVE_MODEL"))
    enterprise_app_id = _clean_optional(raw.get("ENTERPRISE_APP_ID"))
    agent_engine_resource = _clean_optional(raw.get("AGENT_ENGINE_RESOURCE"))

    if voice_mode == "gemini":
        missing = []
        if gemini_vertex_enabled and not store_cfg.google_cloud_project:
            missing.append("GOOGLE_CLOUD_PROJECT")
        if not gemini_vertex_enabled and not gemini_api_key:
            missing.append("GEMINI_API_KEY")
        if not gemini_live_model:
            missing.append("GEMINI_LIVE_MODEL")
        if missing:
            raise ConfigurationError(
                f"Missing non-placeholder configuration for VOICE_MODE=gemini: {', '.join(missing)}"
            )

    token_values: dict[str, str] = {}
    for key in ("CALLER_TOKEN", "DISPATCHER_TOKEN", "ENTERPRISE_SERVICE_TOKEN"):
        val = raw.get(key)
        if public_demo_enabled:
            # Public role credentials are minted independently per browser.
            # No global role credential is accepted by the public middleware.
            token_values[key] = token_urlsafe(32)
            continue
        if _is_placeholder(val):
            raise ConfigurationError(
                f"{key} must be configured with a non-placeholder secret token."
            )
        cleaned = val.strip()  # type: ignore[union-attr]
        if len(cleaned) < 8:
            raise ConfigurationError(
                f"{key} must be at least 8 characters long."
            )
        token_values[key] = cleaned

    if len(set(token_values.values())) != 3:
        raise ConfigurationError(
            "CALLER_TOKEN, DISPATCHER_TOKEN, and ENTERPRISE_SERVICE_TOKEN must all be distinct."
        )

    proposal_ttl_seconds = _parse_int(
        raw.get("PROPOSAL_TTL_SECONDS"), "PROPOSAL_TTL_SECONDS", default=120
    )
    session_ttl_seconds = _parse_int(
        raw.get("SESSION_TTL_SECONDS"), "SESSION_TTL_SECONDS", default=1800
    )

    return Settings(
        voice_mode=voice_mode,
        store_mode=store_cfg.store_mode,
        demo_simulator_enabled=demo_simulator_enabled,
        sqlite_db_path=store_cfg.sqlite_db_path,
        google_cloud_project=store_cfg.google_cloud_project,
        google_cloud_location=store_cfg.google_cloud_location,
        gemini_api_key=gemini_api_key,
        gemini_live_model=gemini_live_model,
        enterprise_app_id=enterprise_app_id,
        agent_engine_resource=agent_engine_resource,
        caller_token=token_values["CALLER_TOKEN"],
        dispatcher_token=token_values["DISPATCHER_TOKEN"],
        enterprise_service_token=token_values["ENTERPRISE_SERVICE_TOKEN"],
        proposal_ttl_seconds=proposal_ttl_seconds,
        session_ttl_seconds=session_ttl_seconds,
        hosted_demo_enabled=hosted_demo_enabled,
        gemini_vertex_enabled=gemini_vertex_enabled,
        public_demo_enabled=public_demo_enabled,
        dispatch_shadow_fixture=Path(raw["DISPATCH_SHADOW_FIXTURE"]) if raw.get("DISPATCH_SHADOW_FIXTURE") else None,
    )
