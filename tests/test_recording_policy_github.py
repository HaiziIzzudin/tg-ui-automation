"""Tests for the private GitHub policy source, cache, and safe diagnostics."""
import dataclasses
import datetime
import json
import logging
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import core.recording_policy as rp
from core.recording_policy import (
    GitHubPolicySource,
    LocalPolicySource,
    PolicyDocument,
    PolicyRuntime,
    PolicySettings,
    build_policy_source,
    parse_policy_document,
)
from core.streams_config import load_policy_settings

TOKEN = "ghp_SYNTHETIC_SECRET_TOKEN_123456"


def encode(version=1, allow=None, deny=None):
    payload = {
        "version": version,
        "allow": allow
        if allow is not None
        else {"usernames": [], "telegram_user_ids": []},
        "deny": deny
        if deny is not None
        else {"usernames": [], "telegram_user_ids": []},
    }
    return json.dumps(payload).encode("utf-8")


class FakeClock:
    def __init__(self, now=0.0):
        self.now = now

    def __call__(self):
        return self.now


class FakeWall:
    def __init__(self, now=None):
        if now is None:
            now = datetime.datetime(2026, 12, 23, 10, 0, tzinfo=datetime.timezone.utc)
        self.now = now

    def __call__(self):
        return self.now.timestamp()

    def advance(self, seconds):
        self.now = self.now + datetime.timedelta(seconds=seconds)


class FakeResponse:
    def __init__(self, status=200, body=b"", headers=None):
        self.status = status
        self.code = status
        self._body = body if isinstance(body, bytes) else bytes(body)
        self._index = 0
        self.headers = dict(headers or {})
        self.closed = False

    def getcode(self):
        return self.status

    def read(self, amount=-1):
        if amount is None or amount < 0:
            chunk = self._body[self._index :]
            self._index = len(self._body)
            return chunk
        chunk = self._body[self._index : self._index + amount]
        self._index += len(chunk)
        return chunk

    def close(self):
        self.closed = True


class ScriptedTransport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []
        self.gate = None
        self.entered = threading.Event()

    def __call__(self, url, headers, timeout):
        self.requests.append({"url": url, "headers": dict(headers), "timeout": timeout})
        self.entered.set()
        if self.gate is not None:
            self.gate.wait(2.0)
        item = self.responses.pop(0)
        if callable(item):
            item = item(url, headers)
        if isinstance(item, Exception):
            raise item
        return item


def github_env(tmp_path, **overrides):
    env = {
        "STREAMS_POLICY_SOURCE": "github",
        "STREAMS_POLICY_GITHUB_OWNER": "acme-owner",
        "STREAMS_POLICY_GITHUB_REPO": "private-rules",
        "STREAMS_POLICY_GITHUB_PATH": "rules/policy.json",
        "STREAMS_POLICY_GITHUB_REF": "main",
        "STREAMS_POLICY_GITHUB_TOKEN": TOKEN,
        "STREAMS_POLICY_CACHE_PATH": str(tmp_path / "cache" / "policy-cache.json"),
        "STREAMS_POLICY_REFRESH_SECONDS": "30",
        "STREAMS_POLICY_TIMEOUT_SECONDS": "5",
        "STREAMS_POLICY_MAX_AGE_SECONDS": "900",
        "STREAMS_POLICY_MAX_BYTES": "65536",
        "LOCALAPPDATA": str(tmp_path / "localappdata"),
    }
    env.update(overrides)
    return env


def make_settings(tmp_path, **overrides):
    return load_policy_settings(github_env(tmp_path, **overrides))


def fast_settings(tmp_path, **overrides):
    values = {
        "STREAMS_POLICY_REFRESH_SECONDS": "1",
        "STREAMS_POLICY_TIMEOUT_SECONDS": "1",
        "STREAMS_POLICY_MAX_AGE_SECONDS": "10",
    }
    values.update(overrides)
    return make_settings(tmp_path, **values)


def make_source(tmp_path, transport, clock=None, wall=None, settings=None):
    settings = settings or make_settings(tmp_path)
    return GitHubPolicySource(
        settings,
        transport=transport,
        clock=clock or FakeClock(),
        wall_clock=wall or FakeWall(),
    )


def make_runtime(tmp_path, transport, clock=None, wall=None, settings=None):
    clock = clock or FakeClock()
    settings = settings or make_settings(tmp_path)
    source = make_source(
        tmp_path, transport, clock=clock, wall=wall, settings=settings
    )
    return settings, source, PolicyRuntime(
        settings, source=source, clock=clock, auto_log_mode=False
    )


def cache_payload(tmp_path):
    path = tmp_path / "cache" / "policy-cache.json"
    return json.loads(path.read_text(encoding="utf-8"))


def write_cache(tmp_path, payload):
    path = tmp_path / "cache" / "policy-cache.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


class TestGitHubRequestAndAcceptance:
    def test_valid_200_uses_exact_endpoint_headers_and_accepts_policy(self, tmp_path):
        transport = ScriptedTransport(
            [
                FakeResponse(
                    200,
                    encode(deny={"usernames": ["blocked"], "telegram_user_ids": []}),
                    headers={"ETag": '"etag-one"'},
                )
            ]
        )
        settings, source, runtime = make_runtime(tmp_path, transport)
        result = runtime.refresh_now()
        assert result.ok is True
        assert result.not_modified is False
        assert runtime.check("blocked", None).excluded is True
        assert runtime.check("allowed", None).allowed is True
        request = transport.requests[0]
        assert request["url"] == (
            "https://api.github.com/repos/acme-owner/private-rules/"
            "contents/rules/policy.json?ref=main"
        )
        assert TOKEN not in request["url"]
        headers = request["headers"]
        assert headers["Accept"] == "application/vnd.github.raw+json"
        assert headers["X-GitHub-Api-Version"] == "2026-03-10"
        assert headers["Authorization"] == "Bearer " + TOKEN
        assert "If-None-Match" not in headers
        assert request["timeout"] == 5.0

    def test_url_components_are_individually_percent_encoded(self, tmp_path):
        settings = make_settings(
            tmp_path,
            STREAMS_POLICY_GITHUB_OWNER="owner.name",
            STREAMS_POLICY_GITHUB_REPO="repo+name",
            STREAMS_POLICY_GITHUB_PATH="folder name/rules #1.json",
            STREAMS_POLICY_GITHUB_REF="feature/next?x=1",
        )
        source = make_source(tmp_path, ScriptedTransport([]), settings=settings)
        url = source._url()
        assert url == (
            "https://api.github.com/repos/owner.name/repo%2Bname/contents/"
            "folder%20name/rules%20%231.json?ref=feature%2Fnext%3Fx%3D1"
        )
        assert TOKEN not in url

    def test_conditional_304_with_matching_copy_renews_age_and_cache(
        self, tmp_path
    ):
        clock = FakeClock(0.0)
        wall = FakeWall()
        transport = ScriptedTransport(
            [
                FakeResponse(
                    200,
                    encode(deny={"usernames": ["blocked"], "telegram_user_ids": []}),
                    headers={"ETag": '"etag-one"'},
                ),
                FakeResponse(304, b""),
            ]
        )
        settings, source, runtime = make_runtime(
            tmp_path, transport, clock=clock, wall=wall
        )
        runtime.refresh_now()
        assert runtime.check("good", None).state == "fresh"
        old_cache = cache_payload(tmp_path)
        clock.now = 20.0
        wall.advance(20)
        result = runtime.refresh_now()
        assert result.ok is True and result.not_modified is True
        assert runtime.check("good", None).age == 0.0
        assert transport.requests[1]["headers"]["If-None-Match"] == '"etag-one"'
        new_cache = cache_payload(tmp_path)
        assert new_cache["confirmed_at"] != old_cache["confirmed_at"]
        assert new_cache["body"] == old_cache["body"]
        assert new_cache["etag"] == '"etag-one"'
        assert new_cache["source"] == old_cache["source"]

    def test_bare_304_without_valid_matching_copy_fails(self, tmp_path):
        transport = ScriptedTransport([FakeResponse(304, b"")])
        _settings, _source, runtime = make_runtime(tmp_path, transport)
        result = runtime.refresh_now()
        assert result.ok is False
        assert "not-modified" in result.reason
        assert runtime.check("anyone", None).allowed is False
        assert runtime.check("anyone", None).state == "cold"
        assert "If-None-Match" not in transport.requests[0]["headers"]

    def test_cache_contains_source_identity_and_no_token(self, tmp_path):
        transport = ScriptedTransport(
            [
                FakeResponse(
                    200,
                    encode(deny={"usernames": ["blocked"], "telegram_user_ids": []}),
                    headers={"ETag": '"etag-one"'},
                )
            ]
        )
        _settings, _source, runtime = make_runtime(tmp_path, transport)
        runtime.refresh_now()
        raw = (tmp_path / "cache" / "policy-cache.json").read_text(
            encoding="utf-8"
        )
        assert TOKEN not in raw
        payload = json.loads(raw)
        assert payload["source"] == {
            "owner": "acme-owner",
            "repo": "private-rules",
            "path": "rules/policy.json",
            "ref": "main",
            "api_version": "2026-03-10",
        }
        assert payload["etag"] == '"etag-one"'
        assert payload["confirmed_at"].endswith("Z")

    def test_bad_duplicate_and_oversize_bodies_never_replace_or_renew(
        self, tmp_path, caplog
    ):
        caplog.set_level(logging.INFO)
        clock = FakeClock(0.0)
        wall = FakeWall()
        good = encode(
            deny={"usernames": ["blocked"], "telegram_user_ids": []}
        )
        duplicate = (
            b'{"version":1,"version":1,'
            b'"allow":{"usernames":[],"telegram_user_ids":[]},'
            b'"deny":{"usernames":[],"telegram_user_ids":[]}}'
        )
        transport = ScriptedTransport(
            [
                FakeResponse(200, good, headers={"ETag": '"one"'}),
                FakeResponse(200, b"{broken", headers={"ETag": '"bad"'}),
                FakeResponse(200, duplicate, headers={"ETag": '"dup"'}),
                FakeResponse(200, encode(deny={"usernames": ["blocked", "another"], "telegram_user_ids": []}), headers={"ETag": '"big"'}),
            ]
        )
        settings = make_settings(tmp_path)
        settings = dataclasses.replace(settings, max_bytes=len(good))
        _settings, _source, runtime = make_runtime(
            tmp_path, transport, clock=clock, wall=wall, settings=settings
        )
        runtime.refresh_now()
        cache_before = (tmp_path / "cache" / "policy-cache.json").read_bytes()

        clock.now = 5.0
        wall.advance(5)
        bad = runtime.refresh_now()
        assert bad.ok is False
        assert runtime.check("blocked", None).excluded is True
        assert runtime.check("blocked", None).state == "stale"
        assert runtime.check("blocked", None).age == 5.0
        assert (tmp_path / "cache" / "policy-cache.json").read_bytes() == cache_before

        clock.now = 10.0
        assert runtime.refresh_now().ok is False
        assert "duplicate" in caplog.text.lower()
        assert runtime.check("blocked", None).excluded is True
        assert runtime.check("blocked", None).age == 10.0

        clock.now = 15.0
        oversized = runtime.refresh_now()
        assert oversized.ok is False
        assert "too large" in oversized.reason
        # Cache still has the original valid body and age keeps aging.
        assert (tmp_path / "cache" / "policy-cache.json").read_bytes() == cache_before
        assert runtime.check("blocked", None).age == 15.0

        # New valid content can still be accepted and apply exclusions.
        transport.responses.append(
            FakeResponse(
                200,
                encode(deny={"usernames": ["blocked", "new"], "telegram_user_ids": []}),
                headers={"ETag": '"new"'},
            )
        )
        clock.now = 20.0
        recovered = runtime.refresh_now()
        assert recovered.ok is False  # still larger than max_bytes on old source? no
        # The response was larger than this deliberately tight byte limit, so
        # accept that it stays rejected; a limit-sized valid document recovers.
        transport.responses.append(
            FakeResponse(
                200,
                encode(deny={"usernames": ["new"], "telegram_user_ids": []}),
                headers={"ETag": '"new"'},
            )
        )
        clock.now = 25.0
        assert runtime.refresh_now().ok is True
        assert runtime.check("new", None).excluded is True
        assert runtime.check("blocked", None).allowed is True
        assert runtime.check("blocked", None).age == 0.0

    def test_timeout_keeps_last_valid_rules_and_does_not_block_stop(
        self, tmp_path, caplog
    ):
        caplog.set_level(logging.INFO)
        clock = FakeClock(0.0)
        transport = ScriptedTransport(
            [
                FakeResponse(
                    200,
                    encode(deny={"usernames": ["blocked"], "telegram_user_ids": []}),
                    headers={"ETag": '"one"'},
                )
            ]
        )
        settings = make_settings(tmp_path)
        settings = dataclasses.replace(
            settings,
            refresh_seconds=0.05,
            timeout_seconds=0.05,
            max_age_seconds=10.0,
        )
        source = make_source(
            tmp_path, transport, clock=clock, settings=settings
        )
        runtime = PolicyRuntime(
            settings, source=source, clock=clock, auto_log_mode=False
        )
        runtime.refresh_now()
        gate = threading.Event()
        transport.gate = gate
        transport.responses.append(
            FakeResponse(200, encode(deny={"usernames": ["other"], "telegram_user_ids": []}))
        )
        clock.now = 5.0
        before = time.monotonic()
        result = runtime.refresh_now()
        assert time.monotonic() - before < 0.5
        assert result.ok is False
        assert "timed out" in result.reason
        assert runtime.check("blocked", None).excluded is True
        assert runtime.check("blocked", None).state == "stale"
        assert runtime.check("blocked", None).age == 5.0
        # Another refresh does not start a second request while the first is
        # still alive, and stop remains fast.
        second = runtime.refresh_now()
        assert second.ok is False
        assert len(transport.requests) == 2
        started = time.monotonic()
        runtime.stop()
        assert time.monotonic() - started < 0.5
        gate.set()
        deadline = time.monotonic() + 2.0
        while len(transport.requests) < 2 or source._request_in_flight:
            if time.monotonic() > deadline:
                break
            time.sleep(0.01)
        assert TOKEN not in caplog.text
        assert "timed out" in caplog.text.lower()

    def test_http_auth_redirect_and_rate_limit_errors_are_safe_and_never_replace(
        self, tmp_path, caplog
    ):
        caplog.set_level(logging.INFO)
        clock = FakeClock(0.0)
        transport = ScriptedTransport(
            [
                FakeResponse(
                    200,
                    encode(deny={"usernames": ["blocked"], "telegram_user_ids": []}),
                    headers={"ETag": '"one"'},
                ),
                FakeResponse(302, b"redirect", headers={"Location": "https://evil.test/"}),
                FakeResponse(401, b"token=SECRET_BODY"),
                FakeResponse(403, b"forbidden SECRET_BODY"),
                FakeResponse(404, b"missing SECRET_BODY"),
                FakeResponse(500, b"server SECRET_BODY"),
                FakeResponse(429, b"rate SECRET_BODY", headers={"Retry-After": "60"}),
            ]
        )
        _settings, _source, runtime = make_runtime(
            tmp_path, transport, clock=clock
        )
        runtime.refresh_now()
        expected = [
            (302, "redirected"),
            (401, "401"),
            (403, "403"),
            (404, "404"),
            (500, "500"),
            (429, "rate limit"),
        ]
        for index, (status, word) in enumerate(expected, start=1):
            clock.now = float(index * 5)
            result = runtime.refresh_now()
            assert result.ok is False
            assert word in result.reason
            assert runtime.check("blocked", None).excluded is True
            assert runtime.check("blocked", None).state == "stale"
            assert runtime.check("blocked", None).age == float(index * 5)
        text = "\n".join(record.getMessage() for record in caplog.records)
        for forbidden in (
            TOKEN,
            "SECRET_BODY",
            "evil.test",
            "token=",
        ):
            assert forbidden not in text
        for result_text in ("evil.test", "SECRET_BODY"):
            assert all(result_text not in (r["url"]) for r in transport.requests)

    def test_retry_headers_delay_next_request_and_keep_normal_cadence(
        self, tmp_path
    ):
        clock = FakeClock(0.0)
        wall = FakeWall()
        transport = ScriptedTransport(
            [
                FakeResponse(
                    200,
                    encode(),
                    headers={"ETag": '"one"'},
                ),
                FakeResponse(
                    429,
                    b"",
                    headers={"Retry-After": "60"},
                ),
                FakeResponse(
                    200,
                    encode(deny={"usernames": ["new"], "telegram_user_ids": []}),
                    headers={"ETag": '"two"'},
                ),
            ]
        )
        _settings, _source, runtime = make_runtime(
            tmp_path, transport, clock=clock, wall=wall
        )
        runtime.refresh_now()
        clock.now = 5.0
        wall.advance(5)
        limited = runtime.refresh_now()
        assert limited.ok is False
        assert limited.retry_after > 0
        assert len(transport.requests) == 2
        for seconds in (10.0, 30.0, 60.0):
            clock.now = seconds
            wall.now = wall.now
            blocked = runtime.refresh_now()
            assert blocked.ok is False
            assert "retry delay" in blocked.reason
            assert len(transport.requests) == 2
        clock.now = 65.001
        wall.advance(60.001)
        recovered = runtime.refresh_now()
        assert recovered.ok is True
        assert len(transport.requests) == 3
        assert runtime.check("new", None).excluded is True

    def test_rate_limit_reset_header_and_retry_after_http_date(self, tmp_path):
        wall = FakeWall()
        clock = FakeClock(0.0)
        reset_epoch = wall.now.timestamp() + 120

        def second_response(url, headers):
            return FakeResponse(
                503,
                b"SECRET",
                headers={
                    "Retry-After": email_date(
                        wall.now + datetime.timedelta(seconds=90)
                    )
                },
            )

        transport = ScriptedTransport(
            [
                FakeResponse(
                    403,
                    b"SECRET",
                    headers={
                        "X-RateLimit-Remaining": "0",
                        "X-RateLimit-Reset": str(int(reset_epoch)),
                    },
                ),
                second_response,
            ]
        )
        _settings, source, runtime = make_runtime(
            tmp_path, transport, clock=clock, wall=wall
        )
        first = runtime.refresh_now()
        assert first.ok is False
        assert "rate limit" in first.reason
        assert 115 < first.retry_after <= 125
        clock.now = 60.0
        assert "retry delay" in runtime.refresh_now().reason
        assert len(transport.requests) == 1
        clock.now = 200.0
        wall.advance(200)
        second = runtime.refresh_now()
        assert second.ok is False
        assert "503" in second.reason
        assert 85 < second.retry_after <= 95

    def test_redirect_handler_refuses_every_redirect(self):
        import urllib.error
        import urllib.request

        request = urllib.request.Request(
            "https://api.github.com/repos/o/r/contents/p",
            headers={"Authorization": "Bearer " + TOKEN},
        )
        handler = rp._NoRedirectHandler()
        with pytest.raises(urllib.error.HTTPError):
            handler.redirect_request(
                request, None, 302, "Found", {}, "https://evil.test/"
            )

    def test_transport_exception_never_leaks_raw_message(self, tmp_path, caplog):
        caplog.set_level(logging.INFO)
        transport = ScriptedTransport(
            [RuntimeError("token=" + TOKEN + " body SECRET")]
        )
        _settings, _source, runtime = make_runtime(tmp_path, transport)
        result = runtime.refresh_now()
        assert result.ok is False
        assert "SECRET" not in result.reason
        assert TOKEN not in result.reason
        text = "\n".join(record.getMessage() for record in caplog.records)
        assert "SECRET" not in text
        assert TOKEN not in text


def email_date(moment):
    from email.utils import format_datetime

    return format_datetime(moment)


class TestCacheRestoreAndValidation:
    def _write_good_cache(self, tmp_path, wall, *, deny_names=("blocked",)):
        transport = ScriptedTransport(
            [
                FakeResponse(
                    200,
                    encode(deny={"usernames": list(deny_names), "telegram_user_ids": []}),
                    headers={"ETag": '"cached"'},
                )
            ]
        )
        settings, source, runtime = make_runtime(
            tmp_path, transport, clock=FakeClock(), wall=wall
        )
        runtime.refresh_now()
        return transport

    def test_valid_cache_restores_stale_and_304_renews(self, tmp_path, caplog):
        caplog.set_level(logging.INFO)
        wall = FakeWall()
        self._write_good_cache(tmp_path, wall)
        wall.advance(4)
        transport = ScriptedTransport([FakeResponse(304, b"")])
        clock = FakeClock(100.0)
        settings, source, runtime = make_runtime(
            tmp_path,
            transport,
            clock=clock,
            wall=wall,
            settings=fast_settings(tmp_path),
        )
        check = runtime.check("blocked", None)
        assert check.state == "stale"
        assert check.excluded is True
        assert check.allowed is False
        assert abs(check.age - 4.0) < 0.001
        assert runtime.check("good", None).allowed is True
        assert runtime.check("good", None).state == "stale"
        assert "restored cache" in caplog.text
        result = runtime.refresh_now()
        assert result.ok is True and result.not_modified is True
        assert transport.requests[0]["headers"]["If-None-Match"] == '"cached"'
        assert runtime.check("good", None).state == "fresh"
        assert runtime.check("good", None).age == 0.0
        # Monotonic age starts at load and expires at exact threshold.
        clock.now = 110.0
        wall.advance(1000)  # wall clock changes must not extend monotonic age
        # Fresh was renewed at clock 100; 10s later with max_age 10 expires.
        assert runtime.check("good", None).state == "expired"

    def test_restored_cache_age_expires_at_exact_threshold_on_monotonic_clock(
        self, tmp_path
    ):
        wall = FakeWall()
        self._write_good_cache(tmp_path, wall)
        wall.advance(4)
        clock = FakeClock(50.0)
        transport = ScriptedTransport([])
        settings, source, runtime = make_runtime(
            tmp_path,
            transport,
            clock=clock,
            wall=wall,
            settings=fast_settings(tmp_path),
        )
        assert runtime.check("blocked", None).excluded is True
        assert runtime.check("good", None).allowed is True
        clock.now = 55.999
        assert runtime.check("good", None).allowed is True
        clock.now = 56.0
        check = runtime.check("good", None)
        assert check.state == "expired"
        assert check.allowed is False
        assert runtime.check("blocked", None).excluded is True

    @pytest.mark.parametrize(
        "mutation, expected",
        [
            ("future", "future"),
            ("expired", "expired"),
            ("wrong_owner", "different source"),
            ("wrong_api_version", "different source"),
            ("wrong_path", "different source"),
            ("malformed_json", "malformed"),
            ("duplicate_key", "malformed"),
            ("bad_body", "policy body"),
            ("bad_timestamp", "confirmation time"),
        ],
    )
    def test_invalid_cache_is_rejected_without_using_etag(
        self, tmp_path, mutation, expected, caplog
    ):
        caplog.set_level(logging.WARNING)
        wall = FakeWall()
        self._write_good_cache(tmp_path, wall)
        payload = cache_payload(tmp_path)
        if mutation == "future":
            payload["confirmed_at"] = rp._format_utc_timestamp(
                wall.now + datetime.timedelta(seconds=5)
            )
        elif mutation == "expired":
            payload["confirmed_at"] = rp._format_utc_timestamp(
                wall.now - datetime.timedelta(seconds=901)
            )
        elif mutation == "wrong_owner":
            payload["source"]["owner"] = "other-owner"
        elif mutation == "wrong_api_version":
            payload["source"]["api_version"] = "2025-05-14"
        elif mutation == "wrong_path":
            payload["source"]["path"] = "other/policy.json"
        elif mutation == "bad_timestamp":
            payload["confirmed_at"] = "2026-12-23T10:00:00"
        elif mutation == "bad_body":
            payload["body"] = "{broken"
        if mutation == "malformed_json":
            (tmp_path / "cache" / "policy-cache.json").write_text(
                "{broken", encoding="utf-8"
            )
        elif mutation == "duplicate_key":
            (tmp_path / "cache" / "policy-cache.json").write_text(
                '{"version":1,"version":1}', encoding="utf-8"
            )
        else:
            write_cache(tmp_path, payload)
        transport = ScriptedTransport([FakeResponse(304, b"")])
        settings, source, runtime = make_runtime(
            tmp_path, transport, clock=FakeClock(0.0), wall=wall
        )
        check = runtime.check("good", None)
        assert check.state == "cold"
        assert check.allowed is False
        result = runtime.refresh_now()
        assert result.ok is False
        assert "If-None-Match" not in transport.requests[0]["headers"]
        text = "\n".join(record.getMessage() for record in caplog.records)
        assert expected in text.lower()
        assert TOKEN not in text

    def test_local_mode_never_reads_github_cache_and_github_never_falls_back(
        self, tmp_path
    ):
        wall = FakeWall()
        self._write_good_cache(tmp_path, wall)
        local_path = tmp_path / "missing-local.json"
        local_settings = PolicySettings(
            source="local",
            local_path=str(local_path),
            refresh_seconds=1.0,
            timeout_seconds=1.0,
            max_age_seconds=10.0,
        )
        local_runtime = PolicyRuntime(
            local_settings,
            source=LocalPolicySource(str(local_path), 65536),
            clock=FakeClock(),
        )
        local_runtime.refresh_now()
        assert local_runtime.check("good", None).state == "cold"
        assert local_runtime.check("good", None).allowed is False

        # A fresh GitHub start with a valid local file present still never
        # switches to local mode on a GitHub outage.
        other = tmp_path / "github-only"
        other.mkdir()
        local_good = other / "local-good.json"
        local_good.write_bytes(encode())
        failing_transport = ScriptedTransport([RuntimeError("offline")])
        settings, source, github_runtime = make_runtime(
            other,
            failing_transport,
            clock=FakeClock(),
            wall=wall,
            settings=make_settings(
                other, STREAMS_POLICY_LOCAL_PATH=str(local_good)
            ),
        )
        github_runtime.refresh_now()
        assert github_runtime.check("good", None).state == "cold"
        assert github_runtime.check("good", None).allowed is False

    def test_cache_write_failure_keeps_in_memory_policy_and_etag(
        self, tmp_path, caplog
    ):
        caplog.set_level(logging.WARNING)
        # A directory at the cache path passes direct PolicySettings but makes
        # the atomic write fail on every attempt.
        settings = make_settings(tmp_path)
        settings = dataclasses.replace(
            settings, cache_path=str(tmp_path / "cache-dir")
        )
        (tmp_path / "cache-dir").mkdir()
        clock = FakeClock(0.0)
        wall = FakeWall()
        transport = ScriptedTransport(
            [
                FakeResponse(
                    200,
                    encode(deny={"usernames": ["blocked"], "telegram_user_ids": []}),
                    headers={"ETag": '"one"'},
                ),
                FakeResponse(200, encode(), headers={"ETag": '"two"'}),
                FakeResponse(304, b""),
            ]
        )
        _settings, source, runtime = make_runtime(
            tmp_path,
            transport,
            clock=clock,
            wall=wall,
            settings=settings,
        )
        first = runtime.refresh_now()
        assert first.ok is True
        assert runtime.check("blocked", None).excluded is True
        warnings = [r.getMessage() for r in caplog.records if "cache could not be written" in r.getMessage()]
        assert len(warnings) == 1
        assert TOKEN not in caplog.text

        clock.now = 5.0
        wall.advance(5)
        second = runtime.refresh_now()
        assert second.ok is True
        assert transport.requests[1]["headers"]["If-None-Match"] == '"one"'
        # Same failure reason is coalesced while still not invalidating data.
        warnings = [r.getMessage() for r in caplog.records if "cache could not be written" in r.getMessage()]
        assert len(warnings) == 1

        clock.now = 10.0
        wall.advance(5)
        third = runtime.refresh_now()
        assert third.ok is True and third.not_modified is True
        assert transport.requests[2]["headers"]["If-None-Match"] == '"two"'
        assert runtime.check("blocked", None).allowed is True
        assert runtime.check("blocked", None).age == 0.0
        # No stray temp files remain after failed atomic replacements.
        strays = list(tmp_path.glob(".stream-policy-*.tmp"))
        assert strays == []

    def test_restart_after_outage_uses_cache_within_grace_and_expires_after(
        self, tmp_path
    ):
        wall = FakeWall()
        self._write_good_cache(tmp_path, wall)
        wall.advance(100)
        transport = ScriptedTransport([RuntimeError("offline")])
        clock = FakeClock(0.0)
        settings, source, runtime = make_runtime(
            tmp_path, transport, clock=clock, wall=wall
        )
        assert runtime.check("blocked", None).state == "stale"
        runtime.refresh_now()
        check = runtime.check("good", None)
        assert check.allowed is True
        assert check.state == "stale"
        assert abs(check.age - 100.0) < 0.001
        clock.now = 800.0
        assert runtime.check("good", None).state == "expired"
        assert runtime.check("good", None).allowed is False
        # Restart after expiry: no stale cache is restored at all.
        wall.advance(800)
        settings2, source2, runtime2 = make_runtime(
            tmp_path, ScriptedTransport([]), clock=FakeClock(0.0), wall=wall
        )
        assert runtime2.check("good", None).state == "cold"
        assert runtime2.check("good", None).allowed is False

    def test_local_and_github_produce_identical_decisions_for_same_file(
        self, tmp_path
    ):
        raw = encode(
            allow={
                "usernames": ["Allowed", "a?c"],
                "telegram_user_ids": ["777"],
            },
            deny={
                "usernames": ["*_bot", r"literal\*star"],
                "telegram_user_ids": ["888"],
            },
        )
        local_path = tmp_path / "local-policy.json"
        local_path.write_bytes(raw)
        local_settings = PolicySettings(
            source="local",
            local_path=str(local_path),
            refresh_seconds=1.0,
            timeout_seconds=1.0,
            max_age_seconds=100.0,
        )
        local_runtime = PolicyRuntime(
            local_settings,
            source=LocalPolicySource(str(local_path), 65536),
            clock=FakeClock(0.0),
        )
        local_runtime.refresh_now()
        transport = ScriptedTransport(
            [FakeResponse(200, raw, headers={"ETag": '"same"'})]
        )
        _settings, _source, github_runtime = make_runtime(
            tmp_path, transport, clock=FakeClock(0.0), wall=FakeWall()
        )
        github_runtime.refresh_now()
        people = [
            ("Allowed", None),
            ("Allowed", "888"),
            ("Other", "777"),
            ("Other", "999"),
            ("abc", None),
            ("aXc", None),
            ("name_bot", None),
            ("name_Bot", None),
            ("literal*star", None),
            ("literalXstar", None),
            ("名", "777"),
            ("Other", None),
        ]
        for username, telegram_id in people:
            local_check = local_runtime.check(username, telegram_id)
            github_check = github_runtime.check(username, telegram_id)
            assert (
                local_check.allowed,
                local_check.excluded,
                local_check.reason,
            ) == (
                github_check.allowed,
                github_check.excluded,
                github_check.reason,
            )


class TestGitHubSettingsValidation:
    def test_invalid_applicable_settings_hold_starts_and_ignore_unused_source(self):
        base = github_env(Path("C:/Temp"))
        for key, bad in [
            ("STREAMS_POLICY_GITHUB_OWNER", "a/b"),
            ("STREAMS_POLICY_GITHUB_REPO", ".."),
            ("STREAMS_POLICY_GITHUB_PATH", "a//b.json"),
            ("STREAMS_POLICY_GITHUB_REF", "   "),
            ("STREAMS_POLICY_GITHUB_TOKEN", ""),
            ("STREAMS_POLICY_GITHUB_TOKEN", "two words"),
            ("STREAMS_POLICY_GITHUB_API_VERSION", "1999-12-31"),
            ("STREAMS_POLICY_GITHUB_API_VERSION", "2026-02-30"),
            ("STREAMS_POLICY_CACHE_PATH", "relative.json"),
            ("STREAMS_POLICY_CACHE_PATH", r"C:\Users\user\Documents\tg-ui-automation\cache.json"),
        ]:
            env = dict(base)
            env[key] = bad
            settings = load_policy_settings(env)
            assert settings.valid is False, (key, bad)
            assert key in settings.error
            runtime = PolicyRuntime(settings, source=None, clock=FakeClock())
            assert runtime.check("anyone", None).allowed is False
            assert key in runtime.check("anyone", None).reason
        # Local mode ignores the GitHub-only values.
        local = load_policy_settings(
            {
                "STREAMS_POLICY_SOURCE": "local",
                "STREAMS_POLICY_LOCAL_PATH": "C:\\Temp\\policy.json",
                "STREAMS_POLICY_GITHUB_TOKEN": "",
                "STREAMS_POLICY_GITHUB_API_VERSION": "bad",
                "STREAMS_POLICY_CACHE_PATH": "relative.json",
            }
        )
        assert local.valid is True
        assert TOKEN not in repr(make_settings(Path("C:/Temp")))
