"""Portable settings values for the live List Recording policy.

This module holds only the shared value object and default literals used by
the settings loader and the cleanup-only bundle. The recorder's policy
matching, refresh loop and network transport stay in ``recording_policy``.
"""

import os
from dataclasses import dataclass, field

# ---------------------------------------------------------------------------
# Settings defaults (defined here so the runtime and settings loader agree)
# ---------------------------------------------------------------------------

DEFAULT_POLICY_SOURCE = "off"
DEFAULT_POLICY_REFRESH_SECONDS = 30.0
DEFAULT_POLICY_TIMEOUT_SECONDS = 5.0
DEFAULT_POLICY_MAX_AGE_SECONDS = 900.0
DEFAULT_POLICY_MAX_BYTES = 65536
DEFAULT_POLICY_GITHUB_API_VERSION = "2026-03-10"

POLICY_SOURCE_OFF = "off"
POLICY_SOURCE_LOCAL = "local"
POLICY_SOURCE_GITHUB = "github"
POLICY_SOURCE_INVALID = "invalid"

VALID_POLICY_SOURCES = (
    POLICY_SOURCE_OFF,
    POLICY_SOURCE_LOCAL,
    POLICY_SOURCE_GITHUB,
)


@dataclass(frozen=True)
class PolicySettings:
    """Policy settings read once at List Recorder startup.

    ``source`` is one of ``off``, ``local``, ``github`` or ``invalid`` when
    the setting itself was blank/unknown.  ``valid`` is False for invalid
    applicable settings; ``error`` then names the settings to fix without
    carrying raw values, selectors, paths or credentials.  Unused
    source-specific fields stay at empty/default values.
    """

    source: str = POLICY_SOURCE_OFF
    valid: bool = True
    error: str = ""
    local_path: str = ""
    github_owner: str = ""
    github_repo: str = ""
    github_path: str = ""
    github_ref: str = ""
    github_token: str = field(default="", repr=False)
    github_api_version: str = DEFAULT_POLICY_GITHUB_API_VERSION
    cache_path: str = ""
    refresh_seconds: float = DEFAULT_POLICY_REFRESH_SECONDS
    timeout_seconds: float = DEFAULT_POLICY_TIMEOUT_SECONDS
    max_age_seconds: float = DEFAULT_POLICY_MAX_AGE_SECONDS
    max_bytes: int = DEFAULT_POLICY_MAX_BYTES

    @property
    def enabled(self) -> bool:
        return self.source != POLICY_SOURCE_OFF


def default_policy_cache_path(env=None) -> str:
    """Return the private default GitHub cache path for this account."""
    source = env if env is not None else os.environ
    local_app_data = (
        source.get("LOCALAPPDATA")
        or os.environ.get("LOCALAPPDATA")
        or os.path.join(os.path.expanduser("~"), "AppData", "Local")
    )
    return os.path.join(str(local_app_data), "tg-ui-automation", "stream-policy-cache.json")
