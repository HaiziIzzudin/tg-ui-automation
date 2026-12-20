"""Select the supported launch profile before project or third-party imports.

Only two profiles are supported: native Windows and native Android Termux.
The native Python ``android`` identifier selects Termux. Generic Linux, WSL
and older runtimes that report generic Linux are deliberately unsupported.
"""

import sys

WINDOWS = "windows"
ANDROID = "android"
UNSUPPORTED = "unsupported"

UNSUPPORTED_LAUNCHER_REASON = (
    "This command only runs on Windows. On Termux, only manual Daily "
    "Cleanup is supported."
)
UNSUPPORTED_MANUAL_REASON = (
    "This command only runs on Windows or Android Termux."
)


def select_platform(platform_value=None):
    """Return the launch profile for *platform_value* (default sys.platform)."""
    value = sys.platform if platform_value is None else platform_value
    if value == "win32":
        return WINDOWS
    if value == "android":
        return ANDROID
    return UNSUPPORTED
