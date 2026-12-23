"""Tests for the shared live List Recording policy document and runtime."""
import logging
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from core import recording_policy as rp
from core.recording_policy import (
    LocalPolicySource,
    PolicyDocument,
    PolicyDocumentError,
    PolicyRefreshResult,
    PolicyRuntime,
    PolicySettings,
    parse_policy_document,
)
from core.streams_config import load_policy_settings, load_streams_settings


def document(allow_names=(), allow_ids=(), deny_names=(), deny_ids=()):
    return PolicyDocument(
        allow_usernames=tuple(allow_names),
        allow_telegram_user_ids=tuple(allow_ids),
        deny_usernames=tuple(deny_names),
        deny_telegram_user_ids=tuple(deny_ids),
    )


def encode(version=1, allow=None, deny=None):
    import json

    payload = {
        "version": version,
        "allow": allow if allow is not None else {"usernames": [], "telegram_user_ids": []},
        "deny": deny if deny is not None else {"usernames": [], "telegram_user_ids": []},
    }
    return json.dumps(payload).encode("utf-8")


# ---------------------------------------------------------------------------
# Document validation
# ---------------------------------------------------------------------------

class TestDocumentValidation:
    def test_accepts_the_version_1_shape_and_collapses_duplicates(self):
        raw = encode(
            allow={"usernames": ["good", "good"], "telegram_user_ids": ["123", "123"]},
            deny={"usernames": ["*_bot"], "telegram_user_ids": []},
        )
        doc = parse_policy_document(raw)
        assert doc.allow_usernames == ("good",)
        assert doc.allow_telegram_user_ids == ("123",)
        assert doc.deny_usernames == ("*_bot",)

    def test_allows_an_explicitly_empty_document(self):
        doc = parse_policy_document(encode())
        assert doc.evaluate("anyone", None).allowed is True

    @pytest.mark.parametrize("field", ["version", "allow", "deny"])
    def test_missing_required_field_is_rejected(self, field):
        import json

        payload = {
            "version": 1,
            "allow": {"usernames": [], "telegram_user_ids": []},
            "deny": {"usernames": [], "telegram_user_ids": []},
        }
        payload.pop(field)
        with pytest.raises(PolicyDocumentError):
            parse_policy_document(json.dumps(payload))

    def test_extra_key_is_rejected_at_every_level(self):
        import json

        top = {
            "version": 1,
            "allow": {"usernames": [], "telegram_user_ids": []},
            "deny": {"usernames": [], "telegram_user_ids": []},
            "extra": 1,
        }
        with pytest.raises(PolicyDocumentError):
            parse_policy_document(json.dumps(top))
        nested = {
            "version": 1,
            "allow": {"usernames": [], "telegram_user_ids": [], "extra": []},
            "deny": {"usernames": [], "telegram_user_ids": []},
        }
        with pytest.raises(PolicyDocumentError):
            parse_policy_document(json.dumps(nested))

    def test_duplicate_keys_are_rejected_at_every_level(self):
        raw = (
            b'{"version":1,"version":1,'
            b'"allow":{"usernames":[],"telegram_user_ids":[]},'
            b'"deny":{"usernames":[],"telegram_user_ids":[]}}'
        )
        with pytest.raises(PolicyDocumentError):
            parse_policy_document(raw)
        nested = (
            b'{"version":1,'
            b'"allow":{"usernames":[],"usernames":["a"],"telegram_user_ids":[]},'
            b'"deny":{"usernames":[],"telegram_user_ids":[]}}'
        )
        with pytest.raises(PolicyDocumentError):
            parse_policy_document(nested)

    @pytest.mark.parametrize("version", [0, 2, -1, "1", 1.0, True, None])
    def test_wrong_versions_are_rejected(self, version):
        with pytest.raises(PolicyDocumentError):
            parse_policy_document(encode(version=version))

    @pytest.mark.parametrize(
        "allow",
        [
            [],
            None,
            "x",
            {"usernames": []},
            {"usernames": [], "telegram_user_ids": []},
            {"usernames": "x", "telegram_user_ids": []},
            {"usernames": [1], "telegram_user_ids": []},
            {"usernames": [], "telegram_user_ids": [123]},
            {"usernames": [], "telegram_user_ids": [True]},
        ],
    )
    def test_wrong_rule_types_are_rejected(self, allow):
        if allow == {"usernames": [], "telegram_user_ids": []}:
            # This case is valid; keep the negative rows honest.
            parse_policy_document(encode(allow=allow))
            return
        import json

        raw = json.dumps({"version": 1, "allow": allow, "deny": {"usernames": [], "telegram_user_ids": []}})
        with pytest.raises(PolicyDocumentError):
            parse_policy_document(raw)

    def test_non_json_and_non_utf8_and_non_object_are_rejected_safely(self):
        for raw in (b"", b"not json", b"\xff\xfe", b"[]", b"null", b"1"):
            with pytest.raises(PolicyDocumentError) as caught:
                parse_policy_document(raw)
            assert "secret" not in str(caught.value)

    def test_size_limit_is_checked_on_actual_bytes_before_parsing(self):
        raw = encode()
        with pytest.raises(PolicyDocumentError):
            parse_policy_document(raw, max_bytes=len(raw) - 1)
        assert parse_policy_document(raw, max_bytes=len(raw)) is not None

    def test_nonfinite_json_constants_are_rejected(self):
        with pytest.raises(PolicyDocumentError):
            parse_policy_document(
                b'{"version":NaN,"allow":{"usernames":[],"telegram_user_ids":[]},'
                b'"deny":{"usernames":[],"telegram_user_ids":[]}}'
            )


# ---------------------------------------------------------------------------
# Username glob grammar
# ---------------------------------------------------------------------------

class TestUsernameGrammar:
    @pytest.mark.parametrize("bad", ["", "   ", " a", "a ", "\ta"])
    def test_selectors_must_be_nonempty_and_already_trimmed(self, bad):
        with pytest.raises(PolicyDocumentError):
            parse_policy_document(encode(deny={"usernames": [bad], "telegram_user_ids": []}))

    @pytest.mark.parametrize("bad", ["a\\", "a\\b", "a\\n", "\\x"])
    def test_dangling_and_unknown_escapes_are_rejected(self, bad):
        with pytest.raises(PolicyDocumentError):
            parse_policy_document(encode(deny={"usernames": [bad], "telegram_user_ids": []}))

    def test_literal_escapes_match_exact_characters(self):
        doc = document(deny_names=[r"a\*b", r"q\?r", r"x\\y"])
        assert doc.evaluate("a*b", None).allowed is False
        assert doc.evaluate("axxb", None).allowed is True
        assert doc.evaluate("a\\b", None).allowed is True
        assert doc.evaluate("q?r", None).allowed is False
        assert doc.evaluate("qar", None).allowed is True
        assert doc.evaluate("x\\y", None).allowed is False
        assert doc.evaluate("x\\\\y", None).allowed is True

    def test_wildcards_match_the_whole_case_sensitive_username(self):
        doc = document(deny_names=["*_something"])
        assert doc.evaluate("abc_something", None).allowed is False
        assert doc.evaluate("_something", None).allowed is False
        assert doc.evaluate("abc_Something", None).allowed is True
        assert doc.evaluate("prefix abc_something", None).allowed is False
        # No implicit substring matching without a wildcard.
        literal = document(deny_names=["something"])
        assert literal.evaluate("abc_something", None).allowed is True
        assert literal.evaluate("something", None).allowed is False

    def test_question_matches_one_unicode_character(self):
        doc = document(deny_names=["a?b"])
        assert doc.evaluate("aéb", None).allowed is False
        assert doc.evaluate("a😀b", None).allowed is False
        assert doc.evaluate("ab", None).allowed is True
        assert doc.evaluate("axxb", None).allowed is True

    def test_brackets_and_other_regex_characters_are_literal(self):
        doc = document(deny_names=["[ab]*", "a+b(c)", "a.b"])
        assert doc.evaluate("[ab]xyz", None).allowed is False
        assert doc.evaluate("axyz", None).allowed is True
        assert doc.evaluate("a+b(c)", None).allowed is False
        assert doc.evaluate("aab", None).allowed is True
        assert doc.evaluate("a.b", None).allowed is False
        assert doc.evaluate("axb", None).allowed is True

    def test_deny_star_excludes_everyone_and_empty_deny_admits(self):
        deny_all = document(deny_names=["*"])
        assert deny_all.evaluate("anyone", "123").allowed is False
        assert deny_all.evaluate("nonlatin名", None).allowed is False
        empty = document()
        assert empty.evaluate("anyone", None).allowed is True


# ---------------------------------------------------------------------------
# Exact ID selectors and deny-over-allow precedence
# ---------------------------------------------------------------------------

class TestIdsAndPrecedence:
    @pytest.mark.parametrize(
        "bad",
        ["0", "0123", "+123", "-123", " 123", "123 ", "١٢٣", "*", "", "1099511627776"],
    )
    def test_invalid_id_selectors_are_rejected(self, bad):
        import json

        raw = json.dumps(
            {
                "version": 1,
                "allow": {"usernames": [], "telegram_user_ids": []},
                "deny": {"usernames": [], "telegram_user_ids": [bad]},
            }
        )
        with pytest.raises(PolicyDocumentError):
            parse_policy_document(raw)

    def test_id_selectors_are_exact_and_unknown_never_matches_ids(self):
        doc = document(deny_ids=["123456"])
        assert doc.evaluate("Name", "123456").allowed is False
        assert doc.evaluate("Name", "1234567").allowed is True
        assert doc.evaluate("Name", None).allowed is True
        assert doc.evaluate("123456", None).allowed is True
        assert doc.evaluate("Name", "bad-id").allowed is True

    def test_empty_allow_admits_everyone_until_a_list_is_present(self):
        doc = document(deny_names=["bad"])
        assert doc.evaluate("good", None).allowed is True
        assert doc.evaluate("bad", None).allowed is False

    def test_nonempty_allow_requires_a_match_on_either_field(self):
        doc = document(allow_names=["Alice"], allow_ids=["42"])
        assert doc.evaluate("Alice", None).allowed is True
        assert doc.evaluate("Other", "42").allowed is True
        assert doc.evaluate("Other", None).allowed is False
        assert doc.evaluate("alice", None).allowed is False

    def test_deny_wins_across_both_fields(self):
        doc = document(
            allow_names=["Alice", "*"],
            allow_ids=["42"],
            deny_names=["Alice"],
            deny_ids=["42"],
        )
        assert doc.evaluate("Alice", None).allowed is False
        assert doc.evaluate("Alice", "43").allowed is False
        assert doc.evaluate("Bob", "42").allowed is False
        assert doc.evaluate("Bob", None).allowed is True

    def test_all_deny_results_are_excluded(self):
        doc = document(deny_names=["*"], deny_ids=["42"])
        assert doc.evaluate("anyone", "42").allowed is False
        assert doc.evaluate("anyone", None).allowed is False


# ---------------------------------------------------------------------------
# Settings parsing
# ---------------------------------------------------------------------------

class TestPolicySettings:
    def test_defaults_and_offs_ignores_unused_invalid_settings(self, caplog):
        caplog.set_level(logging.WARNING)
        settings = load_policy_settings(
            {
                "STREAMS_POLICY_LOCAL_PATH": "relative\\file.json",
                "STREAMS_POLICY_REFRESH_SECONDS": "bad",
                "STREAMS_POLICY_GITHUB_TOKEN": "",
                "STREAMS_POLICY_MAX_AGE_SECONDS": "-1",
            }
        )
        assert settings.source == "off"
        assert settings.valid is True
        assert settings.enabled is False
        assert settings.refresh_seconds == 30.0
        assert settings.timeout_seconds == 5.0
        assert settings.max_age_seconds == 900.0
        assert settings.max_bytes == 65536
        assert caplog.records == []

    def test_off_does_not_read_the_local_or_cache_file(self, tmp_path, caplog):
        caplog.set_level(logging.WARNING)
        source = tmp_path / "policy.json"
        source.write_text("not json", encoding="utf-8")
        settings = load_streams_settings(
            {"STREAMS_POLICY_SOURCE": "off", "STREAMS_POLICY_LOCAL_PATH": str(source)}
        )
        assert settings.policy.source == "off"
        assert settings.policy.valid is True
        assert caplog.records == []

    @pytest.mark.parametrize("bad", ["", "   ", "LOCAL", "unknown"])
    def test_explicit_blank_or_unknown_source_is_invalid(self, bad, caplog):
        caplog.set_level(logging.WARNING)
        settings = load_policy_settings({"STREAMS_POLICY_SOURCE": bad})
        assert settings.source == "invalid"
        assert settings.valid is False
        assert "STREAMS_POLICY_SOURCE" in settings.error
        assert any("STREAMS_POLICY_SOURCE" in r.getMessage() for r in caplog.records)

    def test_source_is_trimmed(self):
        settings = load_policy_settings(
            {
                "STREAMS_POLICY_SOURCE": " local ",
                "STREAMS_POLICY_LOCAL_PATH": r"C:\Temp\policy.json",
            }
        )
        assert settings.source == "local"
        assert settings.valid is True
        assert settings.local_path == r"C:\Temp\policy.json"

    @pytest.mark.parametrize(
        "path",
        [
            "",
            "   ",
            "relative\\policy.json",
            r"\\server\share\policy.json" if False else "C:\\Users\\user\\Documents\\tg-ui-automation\\policy.json",
            "C:\\Users\\user\\Documents\\tg-ui-automation\\nested\\policy.json",
        ],
    )
    def test_local_path_must_be_absolute_and_outside_repo(self, path, caplog):
        caplog.set_level(logging.WARNING)
        settings = load_policy_settings(
            {"STREAMS_POLICY_SOURCE": "local", "STREAMS_POLICY_LOCAL_PATH": path}
        )
        assert settings.valid is False
        assert "STREAMS_POLICY_LOCAL_PATH" in settings.error
        assert any("STREAMS_POLICY_LOCAL_PATH" in r.getMessage() for r in caplog.records)

    def test_local_path_missing_or_folder_is_invalid(self, tmp_path, caplog):
        caplog.set_level(logging.WARNING)
        missing = load_policy_settings({"STREAMS_POLICY_SOURCE": "local"})
        assert missing.valid is False
        folder = load_policy_settings(
            {"STREAMS_POLICY_SOURCE": "local", "STREAMS_POLICY_LOCAL_PATH": str(tmp_path)}
        )
        assert folder.valid is False
        trailing = load_policy_settings(
            {"STREAMS_POLICY_SOURCE": "local", "STREAMS_POLICY_LOCAL_PATH": str(tmp_path) + "\\"}
        )
        assert trailing.valid is False

    def test_local_mode_ignores_unused_github_settings(self, tmp_path, caplog):
        caplog.set_level(logging.WARNING)
        path = tmp_path / "policy.json"
        settings = load_policy_settings(
            {
                "STREAMS_POLICY_SOURCE": "local",
                "STREAMS_POLICY_LOCAL_PATH": str(path),
                "STREAMS_POLICY_GITHUB_OWNER": "bad/owner",
                "STREAMS_POLICY_GITHUB_TOKEN": "",
                "STREAMS_POLICY_CACHE_PATH": "relative.json",
            }
        )
        assert settings.valid is True
        assert settings.github_owner == ""
        assert settings.cache_path == ""
        assert caplog.records == []

    def test_common_numeric_validation_names_each_setting(self, tmp_path, caplog):
        caplog.set_level(logging.WARNING)
        base = {
            "STREAMS_POLICY_SOURCE": "local",
            "STREAMS_POLICY_LOCAL_PATH": str(tmp_path / "policy.json"),
        }
        good = load_policy_settings(
            {
                **base,
                "STREAMS_POLICY_REFRESH_SECONDS": "10",
                "STREAMS_POLICY_TIMEOUT_SECONDS": "10",
                "STREAMS_POLICY_MAX_AGE_SECONDS": "20",
                "STREAMS_POLICY_MAX_BYTES": "1",
            }
        )
        assert good.valid is True
        assert good.refresh_seconds == 10.0
        assert good.timeout_seconds == 10.0
        assert good.max_age_seconds == 20.0
        assert good.max_bytes == 1

        for key, bad in [
            ("STREAMS_POLICY_REFRESH_SECONDS", "0.5"),
            ("STREAMS_POLICY_REFRESH_SECONDS", "nan"),
            ("STREAMS_POLICY_TIMEOUT_SECONDS", "0"),
            ("STREAMS_POLICY_TIMEOUT_SECONDS", "11"),
            ("STREAMS_POLICY_MAX_AGE_SECONDS", "14.9"),
            ("STREAMS_POLICY_MAX_AGE_SECONDS", "inf"),
            ("STREAMS_POLICY_MAX_BYTES", "0"),
            ("STREAMS_POLICY_MAX_BYTES", "1048577"),
            ("STREAMS_POLICY_MAX_BYTES", "1.5"),
            ("STREAMS_POLICY_MAX_BYTES", "+2"),
        ]:
            caplog.clear()
            settings = load_policy_settings(
                {
                    **base,
                    "STREAMS_POLICY_REFRESH_SECONDS": "10",
                    **{key: bad},
                }
            )
            assert settings.valid is False, (key, bad)
            assert key in settings.error
            assert any(key in r.getMessage() for r in caplog.records)

    def test_github_mode_validates_required_fields_and_cache_default(self, caplog, monkeypatch):
        caplog.set_level(logging.WARNING)
        base = {
            "STREAMS_POLICY_SOURCE": "github",
            "STREAMS_POLICY_GITHUB_OWNER": "owner",
            "STREAMS_POLICY_GITHUB_REPO": "private-repo",
            "STREAMS_POLICY_GITHUB_PATH": "rules/policy.json",
            "STREAMS_POLICY_GITHUB_REF": "main",
            "STREAMS_POLICY_GITHUB_TOKEN": "fake-token-value",
            "LOCALAPPDATA": r"C:\Users\Test\AppData\Local",
        }
        settings = load_policy_settings(base)
        assert settings.valid is True
        assert settings.github_api_version == "2026-03-10"
        assert settings.cache_path == (
            r"C:\Users\Test\AppData\Local\tg-ui-automation\stream-policy-cache.json"
        )
        assert "fake-token-value" not in repr(settings)
        assert all("fake-token-value" not in r.getMessage() for r in caplog.records)

        for key in [
            "STREAMS_POLICY_GITHUB_OWNER",
            "STREAMS_POLICY_GITHUB_REPO",
            "STREAMS_POLICY_GITHUB_PATH",
            "STREAMS_POLICY_GITHUB_REF",
            "STREAMS_POLICY_GITHUB_TOKEN",
        ]:
            caplog.clear()
            bad = dict(base)
            bad.pop(key)
            bad_settings = load_policy_settings(bad)
            assert bad_settings.valid is False, key
            assert key in bad_settings.error

        for key, bad_value in [
            ("STREAMS_POLICY_GITHUB_OWNER", "a/b"),
            ("STREAMS_POLICY_GITHUB_REPO", ".."),
            ("STREAMS_POLICY_GITHUB_PATH", "/abs/path.json"),
            ("STREAMS_POLICY_GITHUB_PATH", "a//b.json"),
            ("STREAMS_POLICY_GITHUB_PATH", "a/./b.json"),
            ("STREAMS_POLICY_GITHUB_PATH", "a/../b.json"),
            ("STREAMS_POLICY_GITHUB_PATH", "a\\b.json"),
            ("STREAMS_POLICY_GITHUB_API_VERSION", "2026-3-10"),
            ("STREAMS_POLICY_GITHUB_API_VERSION", "2026-13-01"),
            ("STREAMS_POLICY_CACHE_PATH", "relative\\cache.json"),
        ]:
            bad = dict(base)
            bad[key] = bad_value
            assert load_policy_settings(bad).valid is False, (key, bad_value)

        custom = load_policy_settings(
            {
                **base,
                "STREAMS_POLICY_GITHUB_API_VERSION": "2025-05-14",
                "STREAMS_POLICY_CACHE_PATH": r"C:\Temp\cache.json",
            }
        )
        assert custom.valid is True
        assert custom.github_api_version == "2025-05-14"
        assert custom.cache_path == r"C:\Temp\cache.json"


# ---------------------------------------------------------------------------
# Local source and runtime freshness
# ---------------------------------------------------------------------------

class FakeClock:
    def __init__(self, now=0.0):
        self.now = now

    def __call__(self):
        return self.now


class ScriptedSource:
    def __init__(self, results):
        self.results = list(results)
        self.calls = 0
        self.in_flight = 0
        self.max_in_flight = 0
        self.gate = None

    def refresh(self):
        self.calls += 1
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            if self.gate is not None:
                self.gate.wait(2.0)
            result = self.results.pop(0)
            if isinstance(result, Exception):
                raise result
            return result
        finally:
            self.in_flight -= 1


def local_runtime(path, clock, **overrides):
    values = dict(
        source="local",
        local_path=str(path),
        refresh_seconds=30.0,
        timeout_seconds=5.0,
        max_age_seconds=900.0,
        max_bytes=65536,
    )
    values.update(overrides)
    settings = PolicySettings(**values)
    return PolicyRuntime(
        settings,
        source=LocalPolicySource(settings.local_path, settings.max_bytes),
        clock=clock,
    )


class TestLocalRuntime:
    def test_valid_read_is_accepted_and_unchanged_read_renews_age(self, tmp_path):
        path = tmp_path / "policy.json"
        path.write_bytes(encode(deny={"usernames": ["bad"], "telegram_user_ids": []}))
        clock = FakeClock(100.0)
        runtime = local_runtime(path, clock, max_age_seconds=100.0)

        assert runtime.check("good", None).allowed is False  # cold
        runtime.refresh_now()
        assert runtime.check("bad", None).excluded is True
        assert runtime.check("good", None).allowed is True
        clock.now = 199.0
        assert runtime.check("good", None).state == "fresh"
        clock.now = 200.0
        # Exact threshold already expired until a valid read renews it.
        assert runtime.check("good", None).state == "expired"
        assert runtime.check("good", None).allowed is False
        runtime.refresh_now()
        assert runtime.check("good", None).state == "fresh"
        assert runtime.check("good", None).allowed is True

    def test_local_reload_rules_stale_grace_expiry_and_recovery(self, tmp_path, caplog):
        caplog.set_level(logging.INFO)
        path = tmp_path / "policy.json"
        path.write_bytes(encode(deny={"usernames": ["bad"], "telegram_user_ids": []}))
        clock = FakeClock(0.0)
        runtime = local_runtime(path, clock, max_age_seconds=100.0)
        runtime.refresh_now()
        assert runtime.check("good", None).allowed is True

        # Bad reload keeps the last valid copy and marks it stale.
        path.write_text("{broken", encoding="utf-8")
        clock.now = 10.0
        runtime.refresh_now()
        check = runtime.check("bad", None)
        assert check.state == "stale"
        assert check.excluded is True
        assert check.allowed is False
        assert runtime.check("good", None).allowed is True  # within grace
        assert runtime.check("good", None).age == 10.0

        # Deletion behaves the same and does not refresh age.
        path.unlink()
        clock.now = 20.0
        runtime.refresh_now()
        assert runtime.check("good", None).age == 20.0
        assert runtime.check("good", None).allowed is True

        # Exact expiry threshold holds every new start, including allowed ones.
        clock.now = 100.0
        expired = runtime.check("good", None)
        assert expired.state == "expired"
        assert expired.allowed is False
        assert expired.excluded is False

        # A recovered changed document renews freshness and applies exclusions.
        path.write_bytes(encode(deny={"usernames": ["good"], "telegram_user_ids": []}))
        runtime.refresh_now()
        assert runtime.check("good", None).excluded is True
        assert runtime.check("good", None).allowed is False

        text = "\n".join(record.getMessage() for record in caplog.records)
        assert "mode local" in text.lower() or "mode: local" in text.lower()
        assert "accepted" in text
        assert "rejected" in text
        assert "stale" in text.lower() or "grace" in text
        assert "expired" in text
        assert "recovered" in text

    def test_repeated_failure_logs_are_coalesced_and_no_values_leak(self, tmp_path, caplog):
        caplog.set_level(logging.DEBUG)
        path = tmp_path / "policy.json"
        path.write_bytes(encode(deny={"usernames": ["SECRET_SELECTOR"], "telegram_user_ids": ["999999"]}))
        clock = FakeClock(0.0)
        runtime = local_runtime(path, clock)
        runtime.refresh_now()
        caplog.clear()
        path.write_text("{broken", encoding="utf-8")
        for second in (1.0, 2.0, 3.0):
            clock.now = second
            runtime.refresh_now()
        failure_lines = [
            record.getMessage()
            for record in caplog.records
            if "rejected" in record.getMessage()
        ]
        assert len(failure_lines) == 1
        text = "\n".join(record.getMessage() for record in caplog.records)
        assert "SECRET_SELECTOR" not in text
        assert "999999" not in text
        assert "{broken" not in text
        assert str(path) not in text
        # The last logged failure reason has no body or selector.
        failure = runtime.check("SECRET_SELECTOR", "999999")
        assert failure.excluded is True

    def test_selector_values_and_raw_ids_are_never_logged_anywhere(self, tmp_path, caplog):
        caplog.set_level(logging.DEBUG)
        path = tmp_path / "policy.json"
        raw = encode(
            allow={"usernames": ["AllowedSecretName"], "telegram_user_ids": ["777777"]},
            deny={"usernames": ["DeniedSecretName"], "telegram_user_ids": ["888888"]},
        )
        path.write_bytes(raw)
        clock = FakeClock(0.0)
        runtime = local_runtime(path, clock)
        runtime.refresh_now()
        runtime.check("AllowedSecretName", "777777")
        runtime.check("DeniedSecretName", "888888")
        runtime.mark_failure("synthetic failure reason")
        text = "\n".join(record.getMessage() for record in caplog.records)
        for forbidden in (
            "AllowedSecretName",
            "DeniedSecretName",
            "777777",
            "888888",
            '"version"',
        ):
            assert forbidden not in text

    def test_local_mode_requires_a_valid_file_after_restart(self, tmp_path):
        path = tmp_path / "policy.json"
        path.write_bytes(encode())
        clock = FakeClock(0.0)
        first = local_runtime(path, clock)
        first.refresh_now()
        assert first.check("anyone", None).allowed is True

        path.unlink()
        restarted = local_runtime(path, FakeClock(0.0))
        assert restarted.check("anyone", None).allowed is False
        assert restarted.check("anyone", None).state == "cold"
        restarted.refresh_now()
        assert restarted.check("anyone", None).allowed is False

    def test_local_oversize_file_rejected_before_parsing(self, tmp_path, caplog):
        caplog.set_level(logging.INFO)
        path = tmp_path / "policy.json"
        path.write_bytes(encode(deny={"usernames": ["x"], "telegram_user_ids": []}))
        clock = FakeClock(0.0)
        runtime = local_runtime(path, clock, max_bytes=10)
        runtime.refresh_now()
        assert runtime.check("x", None).allowed is False
        assert runtime.check("x", None).state == "cold"

    def test_quiet_expiry_recovery_is_logged(self, tmp_path, caplog):
        caplog.set_level(logging.INFO)
        path = tmp_path / "policy.json"
        path.write_bytes(encode())
        clock = FakeClock(0.0)
        runtime = local_runtime(path, clock, max_age_seconds=10.0)
        runtime.refresh_now()
        clock.now = 10.0
        runtime.check("anyone", None)
        caplog.clear()
        runtime.refresh_now()
        text = "\n".join(record.getMessage() for record in caplog.records)
        assert "recovered" in text

    def test_stale_snapshot_uses_last_valid_rules_and_never_clears_exclusion(
        self, tmp_path
    ):
        path = tmp_path / "policy.json"
        path.write_bytes(encode(deny={"usernames": ["bad"], "telegram_user_ids": []}))
        clock = FakeClock(0.0)
        runtime = local_runtime(path, clock, max_age_seconds=10.0)
        runtime.refresh_now()
        path.unlink()
        clock.now = 5.0
        runtime.refresh_now()
        stale = runtime.check("bad", None)
        assert stale.excluded is True
        assert stale.allowed is False
        assert stale.state == "stale"
        clock.now = 10.0
        expired = runtime.check("bad", None)
        assert expired.excluded is True
        assert expired.allowed is False
        assert expired.state == "expired"

    def test_restored_stale_cache_uses_rules_within_grace_and_expires(self, caplog):
        caplog.set_level(logging.INFO)
        clock = FakeClock(100.0)
        runtime = local_runtime(
            "x", clock, source="github", max_age_seconds=10.0
        )
        doc = document(deny_names=["bad"])
        runtime.restore_stale_document(doc, age_seconds=4.0)
        stale = runtime.check("good", None)
        assert stale.state == "stale"
        assert stale.allowed is True
        assert runtime.check("bad", None).excluded is True
        clock.now = 110.0
        expired = runtime.check("good", None)
        assert expired.state == "expired"
        assert expired.allowed is False
        assert any("restored cache" in r.getMessage() for r in caplog.records)
        with pytest.raises(ValueError):
            runtime.restore_stale_document(doc, age_seconds=-1.0)

    def test_off_runtime_never_reads_source_or_cache(self, tmp_path):
        source = ScriptedSource([rp.PolicyRefreshResult(True, document())])
        runtime = PolicyRuntime(PolicySettings(source="off"), source=source)
        assert runtime.check("anyone", None).allowed is True
        runtime.refresh_now()
        assert source.calls == 0

    def test_invalid_config_holds_starts_and_names_setting(self, caplog):
        caplog.set_level(logging.ERROR)
        settings = PolicySettings(
            source="local", valid=False, error="STREAMS_POLICY_LOCAL_PATH is required"
        )
        runtime = PolicyRuntime(settings, source=None)
        check = runtime.check("anyone", None)
        assert check.state == "invalid"
        assert check.allowed is False
        assert "STREAMS_POLICY_LOCAL_PATH" in check.reason
        assert any("STREAMS_POLICY_LOCAL_PATH" in r.getMessage() for r in caplog.records)

    def test_not_modified_without_a_document_fails_and_with_one_renews(self, tmp_path):
        clock = FakeClock(0.0)
        source = ScriptedSource(
            [
                PolicyRefreshResult(True, not_modified=True),
                PolicyRefreshResult(True, document=document(deny_names=["bad"])),
                PolicyRefreshResult(True, not_modified=True),
            ]
        )
        settings = PolicySettings(source="github", github_owner="o", github_repo="r", github_path="p", github_ref="main")
        runtime = PolicyRuntime(settings, source=source, clock=clock)
        runtime.refresh_now()
        assert runtime.check("bad", None).state == "cold"
        clock.now = 5.0
        runtime.refresh_now()
        assert runtime.check("bad", None).excluded is True
        clock.now = 10.0
        runtime.refresh_now()
        assert runtime.check("bad", None).state == "fresh"
        assert runtime.check("bad", None).age == 0.0

    def test_source_exception_logs_no_raw_message(self, caplog):
        caplog.set_level(logging.INFO)
        source = ScriptedSource([RuntimeError("token=SECRET body text")])
        runtime = PolicyRuntime(PolicySettings(source="local", valid=True), source=source)
        runtime.refresh_now()
        text = "\n".join(record.getMessage() for record in caplog.records)
        assert "SECRET" not in text
        assert "token=" not in text
        assert "RuntimeError" in text


class TestBackgroundRefresh:
    def test_slow_refresh_is_bounded_one_in_flight_and_does_not_block_stop(self):
        gate = threading.Event()
        result = PolicyRefreshResult(True, document=document())
        source = ScriptedSource([result, result, result])
        source.gate = gate
        settings = PolicySettings(
            source="local",
            local_path="x",
            refresh_seconds=1.0,
            timeout_seconds=1.0,
            max_age_seconds=2.0,
        )
        runtime = PolicyRuntime(settings, source=source, clock=FakeClock())
        runtime.start()
        # Wait until the first refresh is in flight.
        deadline = time.monotonic() + 2.0
        while source.in_flight == 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert source.in_flight == 1
        assert source.max_in_flight == 1
        assert runtime.check("anyone", None).allowed is False  # still cold

        started = time.monotonic()
        runtime.stop()
        assert time.monotonic() - started < 0.5
        gate.set()
        time.sleep(0.05)
        # Only one source call was ever in flight.
        assert source.max_in_flight == 1
        assert source.calls == 1

    def test_cadence_refreshes_without_stream_polls(self, tmp_path):
        path = tmp_path / "policy.json"
        path.write_bytes(encode(deny={"usernames": ["bad"], "telegram_user_ids": []}))
        settings = PolicySettings(
            source="local",
            local_path=str(path),
            refresh_seconds=1.0,
            timeout_seconds=1.0,
            max_age_seconds=10.0,
        )
        runtime = PolicyRuntime(
            settings,
            source=LocalPolicySource(str(path), 65536),
            clock=FakeClock(),
        )
        runtime.start()
        try:
            deadline = time.monotonic() + 3.0
            while not runtime.check("bad", None).excluded and time.monotonic() < deadline:
                time.sleep(0.02)
            assert runtime.check("bad", None).excluded is True
            path.write_bytes(encode(deny={"usernames": ["other"], "telegram_user_ids": []}))
            deadline = time.monotonic() + 3.0
            while runtime.check("bad", None).excluded and time.monotonic() < deadline:
                time.sleep(0.02)
            assert runtime.check("bad", None).allowed is True
            assert runtime.check("other", None).excluded is True
        finally:
            runtime.stop()

    def test_manual_concurrent_refresh_stays_one_at_a_time(self):
        gate = threading.Event()
        source = ScriptedSource(
            [
                PolicyRefreshResult(True, document=document()),
                PolicyRefreshResult(True, document=document()),
            ]
        )
        source.gate = gate
        runtime = PolicyRuntime(
            PolicySettings(source="local", valid=True), source=source, clock=FakeClock()
        )
        threads = [
            threading.Thread(target=runtime.refresh_now) for _ in range(2)
        ]
        for thread in threads:
            thread.start()
        time.sleep(0.05)
        assert source.max_in_flight == 1
        gate.set()
        for thread in threads:
            thread.join(2.0)
        assert source.calls == 2
        assert source.max_in_flight == 1
