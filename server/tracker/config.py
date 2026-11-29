# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Byron Marohn
import os
from dataclasses import dataclass, field


@dataclass
class TrackerConfig:
    db_path: str = "tracker.db"
    app_packages: list[str] = field(default_factory=lambda: ["com.playmonumenta"])
    fingerprint_frame_count: int = 3
    expiry_days: int = 14
    verbose: bool = True
    # Discord user IDs allowed to run /purge. Empty list = no one can run it.
    purge_allowed_users: list[str] = field(default_factory=list[str])
    # Network API bearer tokens (see NETWORK_API.md's "Attribution" section).
    api_token_default_ttl_hours: int = 30 * 24
    api_token_max_ttl_hours: int = 365 * 24


def from_env() -> TrackerConfig:
    db_path = os.environ.get("DB_PATH", "tracker.db")
    raw_packages = os.environ.get("APP_PACKAGES", "com.playmonumenta")
    app_packages = [p.strip() for p in raw_packages.split(",") if p.strip()]
    verbose = os.environ.get("VERBOSE", "true").lower() not in ("false", "0", "no")
    expiry_days = int(os.environ.get("EXPIRY_DAYS", "14"))
    raw_purge = os.environ.get("DISCORD_PURGE_USERS", "")
    purge_allowed_users = [u.strip() for u in raw_purge.split(",") if u.strip()]
    api_token_default_ttl_hours = int(os.environ.get("API_TOKEN_DEFAULT_TTL_HOURS", "720"))
    api_token_max_ttl_hours = int(os.environ.get("API_TOKEN_MAX_TTL_HOURS", "8760"))
    return TrackerConfig(
        db_path=db_path,
        app_packages=app_packages,
        verbose=verbose,
        expiry_days=expiry_days,
        purge_allowed_users=purge_allowed_users,
        api_token_default_ttl_hours=api_token_default_ttl_hours,
        api_token_max_ttl_hours=api_token_max_ttl_hours,
    )
