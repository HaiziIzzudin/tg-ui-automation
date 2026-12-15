import logging
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from core import config as config_module
from core.config import (
    Config,
    DEFAULT_CLEANUP_GATE,
    DEFAULT_CLEANUP_GATE_COUNT,
    DEFAULT_CLEANUP_GATE_POLL_SECONDS,
    DEFAULT_CLEANUP_GATE_SETTLE_SECONDS,
    parse_count,
    parse_int,
)

_GATE_KEYS = (
    "CLEANUP_GATE",
    "CLEANUP_GATE_COUNT",
    "CLEANUP_GATE_SETTLE_SECONDS",
    "CLEANUP_GATE_POLL_SECONDS",
)


@pytest.fixture(autouse=True)
def _absent_gate_settings(monkeypatch):
    for key in _GATE_KEYS:
        monkeypatch.delenv(key, raising=False)


def _gate_warnings(caplog, setting):
    return [
        record for record in caplog.records
        if record.levelno == logging.WARNING and setting in record.getMessage()
    ]


class TestParseCount:
    """The zero-allowed whole-number parser used by the threshold and settle."""

    @pytest.mark.parametrize("good,expected", [("0", 0), ("1", 1), ("42", 42), (" 7 ", 7)])
    def test_zero_and_positive_whole_numbers_are_accepted(self, good, expected):
        assert parse_count(good, 99) == expected

    def test_negative_warns_once_and_returns_default(self, caplog):
        with caplog.at_level("WARNING"):
            assert parse_count("-1", 5, "CLEANUP_GATE_COUNT") == 5
        warnings = caplog.records
        assert len(warnings) == 1
        message = warnings[0].getMessage()
        assert "CLEANUP_GATE_COUNT" in message
        assert "-1" in message
        assert "0 or up" in message
        assert "5" in message

    @pytest.mark.parametrize("bad", ["", "   "])
    def test_blank_warns_once_and_returns_default(self, caplog, bad):
        with caplog.at_level("WARNING"):
            assert parse_count(bad, 5, "CLEANUP_GATE_COUNT") == 5
        warnings = _gate_warnings(caplog, "CLEANUP_GATE_COUNT")
        assert len(warnings) == 1
        assert "0 or up" in warnings[0].getMessage()

    @pytest.mark.parametrize("bad", ["words", "3.5", "many", "--1"])
    def test_words_and_fractions_warn_once_and_return_default(self, caplog, bad):
        with caplog.at_level("WARNING"):
            assert parse_count(bad, 5, "CLEANUP_GATE_SETTLE_SECONDS") == 5
        warnings = _gate_warnings(caplog, "CLEANUP_GATE_SETTLE_SECONDS")
        assert len(warnings) == 1
        message = warnings[0].getMessage()
        assert bad in message
        assert "whole number" in message
        assert "0 or up" in message

    def test_none_warns_and_returns_default(self, caplog):
        with caplog.at_level("WARNING"):
            assert parse_count(None, 5) == 5
        assert len(caplog.records) == 1
        assert "whole number" in caplog.records[0].getMessage()

    def test_without_a_setting_name_the_warning_still_names_values(self, caplog):
        with caplog.at_level("WARNING"):
            assert parse_count("nope", 5) == 5
        message = caplog.records[0].getMessage()
        assert "'nope'" in message
        assert "whole number" in message
        assert "0 or up" in message


class TestParseIntSettingName:
    """The house parser keeps its old wording; a name adds setting and values."""

    def test_without_a_setting_name_the_warning_is_unchanged(self, caplog):
        with caplog.at_level("WARNING"):
            assert parse_int("0", 30) == 30
        assert caplog.records[0].getMessage() == (
            "Invalid integer '0': Non-positive value. Using default 30."
        )

    def test_with_a_setting_name_it_warns_once_naming_setting_and_values(self, caplog):
        with caplog.at_level("WARNING"):
            assert parse_int("0", 30, "CLEANUP_GATE_POLL_SECONDS") == 30
        assert len(caplog.records) == 1
        message = caplog.records[0].getMessage()
        assert "CLEANUP_GATE_POLL_SECONDS" in message
        assert "'0'" in message
        assert "1 or up" in message
        assert "30" in message


class TestGateSelector:
    """CLEANUP_GATE picks count, schedule or off; count by default."""

    def test_the_defaults_are_the_spec_values(self):
        assert DEFAULT_CLEANUP_GATE == "count"
        assert DEFAULT_CLEANUP_GATE_COUNT == 2
        assert DEFAULT_CLEANUP_GATE_SETTLE_SECONDS == 300
        assert DEFAULT_CLEANUP_GATE_POLL_SECONDS == 30

    def test_an_absent_line_takes_count_without_a_warning(self, caplog):
        with caplog.at_level("WARNING"):
            config = Config()
        assert config.cleanup_gate == "count"
        assert not _gate_warnings(caplog, "CLEANUP_GATE")

    @pytest.mark.parametrize("word", ["count", "schedule", "off", " COUNT ", "Off"])
    def test_accepts_the_three_words(self, monkeypatch, word):
        monkeypatch.setenv("CLEANUP_GATE", word)
        assert Config().cleanup_gate == word.strip().lower()

    @pytest.mark.parametrize("bad", ["", "   ", "sometimes", "Count rule", "both"])
    def test_blank_or_invalid_warns_once_then_count(self, monkeypatch, caplog, bad):
        monkeypatch.setenv("CLEANUP_GATE", bad)
        with caplog.at_level("WARNING"):
            config = Config()
        assert config.cleanup_gate == "count"
        warnings = _gate_warnings(caplog, "CLEANUP_GATE")
        assert len(warnings) == 1
        message = warnings[0].getMessage()
        if bad.strip():
            assert bad in message
        for word in ("count", "schedule", "off"):
            assert word in message


class TestGateThreshold:
    """CLEANUP_GATE_COUNT accepts zero (always hold) and positive counts."""

    def test_an_absent_line_takes_two_without_a_warning(self, caplog):
        with caplog.at_level("WARNING"):
            config = Config()
        assert config.cleanup_gate_count == 2
        assert not _gate_warnings(caplog, "CLEANUP_GATE_COUNT")

    @pytest.mark.parametrize("good,expected", [("0", 0), ("2", 2), (" 5 ", 5)])
    def test_zero_and_positive_are_real_answers(self, monkeypatch, good, expected):
        monkeypatch.setenv("CLEANUP_GATE_COUNT", good)
        assert Config().cleanup_gate_count == expected

    @pytest.mark.parametrize("bad", ["", "   ", "-1", "two", "2.5"])
    def test_blank_or_invalid_warns_once_naming_setting_and_values(
        self, monkeypatch, caplog, bad
    ):
        monkeypatch.setenv("CLEANUP_GATE_COUNT", bad)
        with caplog.at_level("WARNING"):
            config = Config()
        assert config.cleanup_gate_count == 2
        warnings = _gate_warnings(caplog, "CLEANUP_GATE_COUNT")
        assert len(warnings) == 1
        message = warnings[0].getMessage()
        if bad.strip():
            assert bad in message
        assert "whole number" in message
        assert "0 or up" in message
        assert "2" in message


class TestGateSettle:
    """CLEANUP_GATE_SETTLE_SECONDS accepts zero (begin at once) and up."""

    def test_an_absent_line_takes_300_without_a_warning(self, caplog):
        with caplog.at_level("WARNING"):
            config = Config()
        assert config.cleanup_gate_settle_seconds == 300
        assert not _gate_warnings(caplog, "CLEANUP_GATE_SETTLE_SECONDS")

    @pytest.mark.parametrize("good,expected", [("0", 0), ("300", 300), (" 60 ", 60)])
    def test_zero_and_positive_are_real_answers(self, monkeypatch, good, expected):
        monkeypatch.setenv("CLEANUP_GATE_SETTLE_SECONDS", good)
        assert Config().cleanup_gate_settle_seconds == expected

    @pytest.mark.parametrize("bad", ["", "   ", "-1", "five", "3.5"])
    def test_blank_or_invalid_warns_once_naming_setting_and_values(
        self, monkeypatch, caplog, bad
    ):
        monkeypatch.setenv("CLEANUP_GATE_SETTLE_SECONDS", bad)
        with caplog.at_level("WARNING"):
            config = Config()
        assert config.cleanup_gate_settle_seconds == 300
        warnings = _gate_warnings(caplog, "CLEANUP_GATE_SETTLE_SECONDS")
        assert len(warnings) == 1
        message = warnings[0].getMessage()
        if bad.strip():
            assert bad in message
        assert "whole number" in message
        assert "0 or up" in message
        assert "300" in message


class TestGatePoll:
    """CLEANUP_GATE_POLL_SECONDS keeps the house parser: 1 or up."""

    def test_an_absent_line_takes_30_without_a_warning(self, caplog):
        with caplog.at_level("WARNING"):
            config = Config()
        assert config.cleanup_gate_poll_seconds == 30
        assert not _gate_warnings(caplog, "CLEANUP_GATE_POLL_SECONDS")

    @pytest.mark.parametrize("good,expected", [("1", 1), ("30", 30), (" 15 ", 15)])
    def test_positive_whole_seconds_are_accepted(self, monkeypatch, good, expected):
        monkeypatch.setenv("CLEANUP_GATE_POLL_SECONDS", good)
        assert Config().cleanup_gate_poll_seconds == expected

    @pytest.mark.parametrize("bad", ["0", "", "   ", "-1", "fast", "1.5"])
    def test_zero_blank_and_invalid_warn_once_and_take_30(
        self, monkeypatch, caplog, bad
    ):
        monkeypatch.setenv("CLEANUP_GATE_POLL_SECONDS", bad)
        with caplog.at_level("WARNING"):
            config = Config()
        assert config.cleanup_gate_poll_seconds == 30
        warnings = _gate_warnings(caplog, "CLEANUP_GATE_POLL_SECONDS")
        assert len(warnings) == 1
        message = warnings[0].getMessage()
        if bad.strip():
            assert bad in message
        assert "1 or up" in message
        assert "30" in message


class TestNothingParkedIsBuilt:
    """No give-up setting, --force or --by-hand exists anywhere."""

    def test_config_source_has_no_parked_names(self):
        source = Path(config_module.__file__).read_text(encoding="utf-8")
        for parked in (
            "CLEANUP_GATE_GIVE_UP_HOURS",
            "give_up_hours",
            "--force",
            "--by-hand",
        ):
            assert parked not in source

    def test_config_object_has_no_parked_attributes(self):
        config = Config()
        assert not hasattr(config, "cleanup_gate_give_up_hours")
        assert not hasattr(config, "cleanup_gate_give_up")
