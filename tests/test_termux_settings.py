"""Private JSON settings for the Android manual cleanup."""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import termux_settings


@pytest.fixture
def home(tmp_path):
    return tmp_path / "home"


def write_settings(home, data):
    path = home / ".config" / "tg-ui-automation" / "cleanup.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


class TestDefaults:
    def test_missing_file_uses_every_spec_default(self, home):
        settings = termux_settings.load_cleanup_settings(home=home)
        assert settings.log_level == "INFO"
        assert settings.ffmpeg_path == "ffmpeg"
        assert settings.disk_warn_gb == 10.0
        assert settings.disk_stop_gb == 2.0
        assert settings.empty_clips == "drop"
        assert settings.thin_days == "keep-going"
        assert settings.pictureless_day_file == "black"
        assert settings.stray_day_file == "adopt"
        assert settings.leftover_originals == "finish"
        assert Path(settings.staging_root) == home / "tg-ui-automation-staging"
        assert settings.originals == "move-to-recovery"
        assert settings.untrunc_path is None

    def test_default_path_is_the_private_config_file(self, home):
        path = termux_settings.default_settings_path(home=home)
        assert Path(path) == (
            home / ".config" / "tg-ui-automation" / "cleanup.json"
        )

    def test_default_file_at_the_private_path_is_read(self, home):
        write_settings(home, {"LOG_LEVEL": "DEBUG"})
        settings = termux_settings.load_cleanup_settings(home=home)
        assert settings.log_level == "DEBUG"

    def test_disk_levels_become_bytes(self, home):
        settings = termux_settings.load_cleanup_settings(home=home)
        assert settings.disk_warn_bytes == int(10 * 1024 ** 3)
        assert settings.disk_stop_bytes == int(2 * 1024 ** 3)


    def test_originals_choices_are_owned_by_the_shared_config(self):
        from core import config

        assert termux_settings._CHOICE_FIELDS["CLEANUP_ORIGINALS"][1:] == (
            config.ORIGINALS_MOVE,
            config.ORIGINALS_CHOICES,
        )
        assert not hasattr(termux_settings, "ORIGINALS_MOVE")


class TestOverrides:
    def test_every_spec_key_can_be_overridden(self, home, tmp_path):
        staging = tmp_path / "private staging"
        write_settings(
            home,
            {
                "LOG_LEVEL": "warning",
                "STREAMS_FFMPEG_PATH": "/data/data/com.termux/files/usr/bin/ffmpeg",
                "STREAMS_DISK_WARN_GB": 12.5,
                "STREAMS_DISK_STOP_GB": 3,
                "CLEANUP_EMPTY_CLIPS": "keep",
                "CLEANUP_THIN_DAYS": "refuse-thin",
                "CLEANUP_PICTURELESS_DAY_FILE": "sound-only",
                "CLEANUP_STRAY_DAY_FILE": "park-and-rebuild",
                "CLEANUP_LEFTOVER_ORIGINALS": "report-only",
                "CLEANUP_STAGING_ROOT": str(staging),
                "CLEANUP_ORIGINALS": "keep",
                "STREAMS_UNTRUNC_PATH": "/usr/bin/untrunc",
            },
        )
        settings = termux_settings.load_cleanup_settings(home=home)
        assert settings.log_level == "WARNING"
        assert settings.ffmpeg_path.endswith("/ffmpeg")
        assert settings.disk_warn_gb == 12.5
        assert settings.disk_stop_gb == 3.0
        assert settings.empty_clips == "keep"
        assert settings.thin_days == "refuse-thin"
        assert settings.pictureless_day_file == "sound-only"
        assert settings.stray_day_file == "park-and-rebuild"
        assert settings.leftover_originals == "report-only"
        assert settings.staging_root == str(staging)
        assert settings.originals == "keep"
        assert settings.untrunc_path == "/usr/bin/untrunc"

    def test_tilde_staging_root_expands_in_the_supplied_home(self, home):
        write_settings(home, {"CLEANUP_STAGING_ROOT": "~/staged"})
        settings = termux_settings.load_cleanup_settings(home=home)
        assert Path(settings.staging_root) == home / "staged"

    def test_environment_and_dotenv_do_not_overlay_settings(
        self, home, monkeypatch
    ):
        write_settings(home, {"LOG_LEVEL": "INFO"})
        monkeypatch.setenv("LOG_LEVEL", "DEBUG")
        monkeypatch.setenv("CLEANUP_ORIGINALS", "keep")
        monkeypatch.setenv("CLEANUP_STAGING_ROOT", "/tmp/from-env")
        settings = termux_settings.load_cleanup_settings(home=home)
        assert settings.log_level == "INFO"
        assert settings.originals == "move-to-recovery"
        assert Path(settings.staging_root) == home / "tg-ui-automation-staging"


class TestBadInput:
    @pytest.mark.parametrize(
        "key",
        [
            "CLEANUP_GATE",
            "CLEANUP_GATE_COUNT",
            "STREAMS_URL",
            "RECORDINGS_DIR",
            "TELEGRAM_PATH",
            "CLEANUP_TIME",
            "UNKNOWN_KEY",
        ],
    )
    def test_unknown_and_windows_keys_are_rejected(self, home, key):
        write_settings(home, {key: "off"})
        with pytest.raises(termux_settings.SettingsError) as raised:
            termux_settings.load_cleanup_settings(home=home)
        assert key in str(raised.value)

    def test_malformed_json_is_rejected(self, home):
        path = home / ".config" / "tg-ui-automation" / "cleanup.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json", encoding="utf-8")
        with pytest.raises(termux_settings.SettingsError):
            termux_settings.load_cleanup_settings(home=home)

    def test_top_level_must_be_an_object(self, home):
        path = write_settings(home, ["LOG_LEVEL", "INFO"])
        with pytest.raises(termux_settings.SettingsError):
            termux_settings.load_cleanup_settings(home=home)

    @pytest.mark.parametrize(
        "key,value",
        [
            ("LOG_LEVEL", "TRACE"),
            ("LOG_LEVEL", 10),
            ("STREAMS_FFMPEG_PATH", ""),
            ("STREAMS_FFMPEG_PATH", 3),
            ("STREAMS_DISK_WARN_GB", "10"),
            ("STREAMS_DISK_WARN_GB", 0),
            ("STREAMS_DISK_WARN_GB", -1),
            ("STREAMS_DISK_STOP_GB", True),
            ("STREAMS_DISK_STOP_GB", 20),
            ("CLEANUP_EMPTY_CLIPS", "maybe"),
            ("CLEANUP_THIN_DAYS", 1),
            ("CLEANUP_PICTURELESS_DAY_FILE", "none"),
            ("CLEANUP_STRAY_DAY_FILE", "delete"),
            ("CLEANUP_LEFTOVER_ORIGINALS", "yes"),
            ("CLEANUP_STAGING_ROOT", "relative/path"),
            ("CLEANUP_STAGING_ROOT", ""),
            ("CLEANUP_ORIGINALS", "delete"),
            ("STREAMS_UNTRUNC_PATH", "untrunc"),
            ("STREAMS_UNTRUNC_PATH", ""),
        ],
    )
    def test_malformed_values_are_rejected_naming_the_setting(
        self, home, key, value
    ):
        write_settings(home, {key: value})
        with pytest.raises(termux_settings.SettingsError) as raised:
            termux_settings.load_cleanup_settings(home=home)
        assert key in str(raised.value)

    def test_stop_level_must_be_below_warn_level(self, home):
        write_settings(
            home, {"STREAMS_DISK_WARN_GB": 2, "STREAMS_DISK_STOP_GB": 2}
        )
        with pytest.raises(termux_settings.SettingsError):
            termux_settings.load_cleanup_settings(home=home)
