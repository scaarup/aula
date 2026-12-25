"""Tests for widget JWT expiry handling, EasyIQ SkolePortal 401 retry, and ugeplan preservation."""

import base64
import datetime
import json

import pytest
import requests
from homeassistant.components.calendar import CalendarEvent
from homeassistant.util import dt as dt_util

from custom_components.aula.client import (
    WIDGET_TOKEN_EXPIRY_LEEWAY,
    Client,
    is_jwt_expired,
    jwt_expiration,
    jwt_subject,
)


def fake_jwt(claims):
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return "header." + payload + ".signature"


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=None):
        self.status_code = status_code
        self._payload = payload
        if text is None:
            self.text = json.dumps(payload) if payload is not None else ""
        else:
            self.text = text

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class FakeCookies:
    def __init__(self, values=None):
        self._values = dict(values or {})

    def get_dict(self):
        return dict(self._values)


class FakeAulaSession:
    def __init__(self, responses, csrf_token="csrf-1"):
        self._responses = list(responses)
        self.cookies = FakeCookies({"Csrfp-Token": csrf_token} if csrf_token else {})
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append(url)
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def make_client(session=None, on_login=None):
    client = object.__new__(Client)
    client.apiurl = "https://www.aula.dk/api/v25/"
    client._tokens = {"access_token": "aula-access"}
    client.tokens = {}
    client._bearertoken = None
    client._session = session or FakeAulaSession([])
    client._institutionProfiles = ["12345"]
    client._childuserids = ["child-1"]
    client.easyiq_login_ids = {}
    client.ugep_attr = {}
    client.ugepnext_attr = {}
    client.ugep_events = {}
    client.login_calls = []

    def login(force_refresh=False):
        client.login_calls.append(force_refresh)
        if on_login is not None:
            return on_login(client, force_refresh)
        return True

    client.login = login
    return client


@pytest.fixture(autouse=True)
def copenhagen_time_zone():
    original = dt_util.DEFAULT_TIME_ZONE
    dt_util.set_default_time_zone(dt_util.get_time_zone("Europe/Copenhagen"))
    yield
    dt_util.set_default_time_zone(original)


# JWT helpers


def test_jwt_expiration_decodes_bare_and_bearer_tokens():
    token = fake_jwt({"sub": "user-1", "exp": 1_800_000_000})
    assert jwt_expiration(token) == 1_800_000_000.0
    assert jwt_expiration("Bearer " + token) == 1_800_000_000.0
    assert jwt_subject("Bearer " + token) == "user-1"


@pytest.mark.parametrize(
    "token",
    [
        None,
        "",
        "not-a-jwt",
        "Bearer opaque-token",
        fake_jwt({}),
        fake_jwt({"exp": "1800000000"}),
        fake_jwt({"exp": True}),
        "header." + base64.urlsafe_b64encode(b"[1,2]").decode().rstrip("=") + ".sig",
    ],
)
def test_jwt_expiration_returns_none_for_invalid_or_missing_exp(token):
    assert jwt_expiration(token) is None
    assert is_jwt_expired(token, now=1_800_000_000) is False


def test_is_jwt_expired_respects_leeway():
    now = 1_800_000_000
    assert is_jwt_expired(fake_jwt({"exp": now - 86400 * 3}), now=now) is True
    assert is_jwt_expired(fake_jwt({"exp": now + WIDGET_TOKEN_EXPIRY_LEEWAY}), now=now) is True
    assert is_jwt_expired(fake_jwt({"exp": now + WIDGET_TOKEN_EXPIRY_LEEWAY + 1}), now=now) is False


# Client.get_token


def test_get_token_reuses_valid_cached_token():
    now = dt_util.utcnow()
    valid_jwt = fake_jwt({"exp": int(now.timestamp()) + 3600})
    session = FakeAulaSession([])
    client = make_client(session=session)
    client.tokens["0128"] = ("Bearer " + valid_jwt, now)

    assert client.get_token("0128") == "Bearer " + valid_jwt
    assert session.calls == []
    assert client.login_calls == []


def test_get_token_evicts_expired_cached_token_within_one_minute():
    now = dt_util.utcnow()
    expired_jwt = fake_jwt({"exp": int(now.timestamp()) + 30})
    fresh_jwt = fake_jwt({"exp": int(now.timestamp()) + 3600})
    session = FakeAulaSession([FakeResponse(200, {"data": fresh_jwt})])
    client = make_client(session=session)
    client.tokens["0128"] = ("Bearer " + expired_jwt, now)

    assert client.get_token("0128") == "Bearer " + fresh_jwt
    assert len(session.calls) == 1
    assert client.login_calls == []


def test_get_token_refreshes_session_once_when_aula_returns_expired_jwt():
    now = int(dt_util.utcnow().timestamp())
    expired_jwt = fake_jwt({"exp": now - 3 * 86400})
    fresh_jwt = fake_jwt({"exp": now + 3600})

    old_session = FakeAulaSession([FakeResponse(200, {"data": expired_jwt})], csrf_token="old-csrf")
    new_session = FakeAulaSession([FakeResponse(200, {"data": fresh_jwt})], csrf_token="new-csrf")

    def on_login(client, force_refresh):
        client._session = new_session

    client = make_client(session=old_session, on_login=on_login)
    client.tokens["0030"] = ("Bearer stale-other-widget", dt_util.utcnow())

    token = client.get_token("0128")

    assert token == "Bearer " + fresh_jwt
    assert client.login_calls == [True]
    assert len(old_session.calls) == 1
    assert len(new_session.calls) == 1
    assert "0030" not in client.tokens
    assert client.tokens["0128"][0] == "Bearer " + fresh_jwt


def test_get_token_returns_none_without_looping_when_retry_also_expired(caplog):
    now = int(dt_util.utcnow().timestamp())
    expired_1 = fake_jwt({"exp": now - 3600})
    expired_2 = fake_jwt({"exp": now - 10})

    old_session = FakeAulaSession([FakeResponse(200, {"data": expired_1})])
    new_session = FakeAulaSession([FakeResponse(200, {"data": expired_2})])

    def on_login(client, force_refresh):
        client._session = new_session

    client = make_client(session=old_session, on_login=on_login)

    assert client.get_token("0128") is None
    assert client.login_calls == [True]
    assert len(old_session.calls) == 1
    assert len(new_session.calls) == 1
    assert "0128" not in client.tokens
    assert "still expired" in caplog.text


def test_get_token_restores_session_and_returns_none_when_refresh_fails(caplog):
    now = int(dt_util.utcnow().timestamp())
    expired_jwt = fake_jwt({"exp": now - 100})
    old_session = FakeAulaSession([FakeResponse(200, {"data": expired_jwt})])

    def failing_login(client, force_refresh):
        raise RuntimeError("login server down")

    client = make_client(session=old_session, on_login=failing_login)

    assert client.get_token("0128") is None
    assert client.login_calls == [True]
    assert client._session is old_session
    assert "0128" not in client.tokens
    assert "Failed to refresh Aula session" in caplog.text


def test_get_token_refreshes_once_when_aula_rejects_with_401():
    now = int(dt_util.utcnow().timestamp())
    fresh_jwt = fake_jwt({"exp": now + 3600})
    old_session = FakeAulaSession([FakeResponse(401, {"status": {"code": 401}})])
    new_session = FakeAulaSession([FakeResponse(200, {"data": fresh_jwt})])

    def on_login(client, force_refresh):
        client._session = new_session

    client = make_client(session=old_session, on_login=on_login)

    assert client.get_token("0128") == "Bearer " + fresh_jwt
    assert client.login_calls == [True]


def test_get_token_handles_opaque_non_jwt_token_and_network_error():
    session = FakeAulaSession([FakeResponse(200, {"data": "opaque-token"})])
    client = make_client(session=session)
    assert client.get_token("0128") == "Bearer opaque-token"
    assert client.login_calls == []

    err_session = FakeAulaSession([requests.exceptions.Timeout("timed out")])
    err_client = make_client(session=err_session)
    assert err_client.get_token("0128") is None
    assert err_client.login_calls == []


# MU Opgaver 401 retry


def test_mu_opgaver_retries_once_on_401_and_restores_session_on_failed_refresh(monkeypatch):
    now = int(dt_util.utcnow().timestamp())
    jwt_1 = fake_jwt({"exp": now + 3600})
    jwt_2 = fake_jwt({"exp": now + 7200})

    old_session = FakeAulaSession([FakeResponse(200, {"data": jwt_1})])
    new_session = FakeAulaSession([FakeResponse(200, {"data": jwt_2})])

    def on_login(client, force_refresh):
        client._session = new_session

    client = make_client(session=old_session, on_login=on_login)
    mu_responses = [FakeResponse(401, {"error": "expired"}), FakeResponse(200, {"opgaver": []})]
    seen_auth = []

    def fake_get(url, headers=None, **kwargs):
        seen_auth.append(headers.get("Authorization"))
        return mu_responses.pop(0)

    monkeypatch.setattr("custom_components.aula.client.requests.get", fake_get)

    resp = client._get_mu_opgaver_response("0030", "/opgaveliste")
    assert resp.status_code == 200
    assert client.login_calls == [True]
    assert seen_auth == ["Bearer " + jwt_1, "Bearer " + jwt_2]

    # Failed refresh preserves _session
    fail_session = FakeAulaSession([FakeResponse(200, {"data": jwt_1})])
    fail_client = make_client(
        session=fail_session,
        on_login=lambda c, fr: (_ for _ in ()).throw(RuntimeError("offline")),
    )
    monkeypatch.setattr(
        "custom_components.aula.client.requests.get",
        lambda url, headers=None, **kwargs: FakeResponse(401, {"error": "expired"}),
    )
    resp = fail_client._get_mu_opgaver_response("0030", "/opgaveliste")
    assert resp.status_code == 401
    assert fail_client._session is fail_session


# EasyIQ SkolePortal 401 retry & last-known ugeplan preservation


class FakeEasyIQSession:
    def __init__(self, get_responses, post_responses, recorded):
        self._get = get_responses
        self._post = post_responses
        self._recorded = recorded

    def get(self, url, headers=None, params=None, **kwargs):
        self._recorded.append(("GET", url, dict(headers or {}), dict(params or {})))
        item = self._get.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def post(self, url, headers=None, **kwargs):
        self._recorded.append(("POST", url, dict(headers or {}), {}))
        item = self._post.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def sample_skoleportal_event():
    return {
        "CoursesDisplay": "Dansk",
        "Title": "Læsning",
        "Description": "<p>Læs side 10</p>",
        "OwnerName": "Mette",
        "StartTime": "2026-12-07T08:00:00",
        "EndTime": "2026-12-07T09:00:00",
    }


def test_easyiq_skoleportal_retries_once_on_auth_401_and_updates_ugeplan(monkeypatch):
    now = int(dt_util.utcnow().timestamp())
    jwt_1 = fake_jwt({"exp": now + 3600})
    jwt_2 = fake_jwt({"exp": now + 7200})

    old_session = FakeAulaSession([FakeResponse(200, {"data": jwt_1})], csrf_token="csrf-old")
    new_session = FakeAulaSession([FakeResponse(200, {"data": jwt_2})], csrf_token="csrf-new")

    def on_login(client, force_refresh):
        client._session = new_session

    client = make_client(session=old_session, on_login=on_login)
    client.ugep_attr["Arthur"] = "<h2>Uge 49</h2><p>Gammel plan</p>"

    recorded = []
    get_responses = [
        FakeResponse(200, text="<html>widget</html>"),  # attempt 1: /UgeplanWidget
        FakeResponse(200, text="<html>widget</html>"),  # attempt 2: /UgeplanWidget
        FakeResponse(200, [sample_skoleportal_event()]),  # attempt 2: events
        FakeResponse(200, {"IsVisible": True, "Text": "<p>God uge!</p>"}),  # attempt 2: weekly letter
    ]
    post_responses = [
        FakeResponse(401, text="Unauthorized"),  # attempt 1: /AuthenticateAulaUser -> 401
        FakeResponse(200, {"loginId": "999", "child": "child-1"}),  # attempt 2: auth 200
    ]
    monkeypatch.setattr(
        "custom_components.aula.client.requests.Session",
        lambda: FakeEasyIQSession(get_responses, post_responses, recorded),
    )

    ok = client._update_easyiq_child_weekplan(
        "0128", "child-1", "Arthur", "guardian-1", "2026-W50", "2026-12-07T00:00:00", "this"
    )

    assert ok is True
    assert client.login_calls == [True]
    assert "<h2>Uge 50</h2>" in client.ugep_attr["Arthur"]
    assert "Læsning" in client.ugep_attr["Arthur"]
    assert "God uge!" in client.ugep_attr["Arthur"]
    assert len(client.ugep_events["Arthur"]) == 2
    # Retry used refreshed token and refreshed CSRF cookie
    retry_auth = [r for r in recorded if r[0] == "POST"][1]
    assert retry_auth[2]["Authorization"] == "Bearer " + jwt_2
    assert retry_auth[2]["csrfp-token"] == "csrf-new"


def test_easyiq_skoleportal_retries_once_on_events_401(monkeypatch):
    now = int(dt_util.utcnow().timestamp())
    jwt_1 = fake_jwt({"exp": now + 3600})
    jwt_2 = fake_jwt({"exp": now + 7200})

    old_session = FakeAulaSession([FakeResponse(200, {"data": jwt_1})])
    new_session = FakeAulaSession([FakeResponse(200, {"data": jwt_2})])

    client = make_client(
        session=old_session,
        on_login=lambda c, fr: setattr(c, "_session", new_session),
    )

    recorded = []
    get_responses = [
        FakeResponse(200, text="<html>widget</html>"),
        FakeResponse(401, text="Token expired"),  # attempt 1: events -> 401
        FakeResponse(200, text="<html>widget</html>"),
        FakeResponse(200, [sample_skoleportal_event()]),  # attempt 2: events -> 200
        FakeResponse(404, text="no letter"),
    ]
    post_responses = [
        FakeResponse(200, {"loginId": "999", "child": "child-1"}),
        FakeResponse(200, {"loginId": "999", "child": "child-1"}),
    ]
    monkeypatch.setattr(
        "custom_components.aula.client.requests.Session",
        lambda: FakeEasyIQSession(get_responses, post_responses, recorded),
    )

    ok = client._update_easyiq_child_weekplan(
        "0128", "child-1", "Arthur", "guardian-1", "2026-W50", "2026-12-07T00:00:00", "this"
    )

    assert ok is True
    assert client.login_calls == [True]
    assert "Læsning" in client.ugep_attr["Arthur"]


def test_easyiq_preserves_last_known_ugeplan_on_persistent_401(monkeypatch):
    now = int(dt_util.utcnow().timestamp())
    jwt_1 = fake_jwt({"exp": now + 3600})
    jwt_2 = fake_jwt({"exp": now + 7200})

    old_session = FakeAulaSession([FakeResponse(200, {"data": jwt_1})])
    new_session = FakeAulaSession([FakeResponse(200, {"data": jwt_2})])
    client = make_client(
        session=old_session,
        on_login=lambda c, fr: setattr(c, "_session", new_session),
    )

    existing_html = "<h2>Uge 50</h2><p>Bevar mig</p>"
    existing_events = [
        CalendarEvent(
            summary="Dansk",
            start=datetime.date(2026, 12, 7),
            end=datetime.date(2026, 12, 8),
        )
    ]
    client.ugep_attr["Arthur"] = existing_html
    client.ugep_events["Arthur"] = list(existing_events)

    recorded = []
    get_responses = [
        FakeResponse(200, text="<html>widget</html>"),
        FakeResponse(200, text="<html>widget</html>"),
    ]
    post_responses = [
        FakeResponse(401, text="Unauthorized"),
        FakeResponse(401, text="Still unauthorized"),
    ]
    monkeypatch.setattr(
        "custom_components.aula.client.requests.Session",
        lambda: FakeEasyIQSession(get_responses, post_responses, recorded),
    )
    monkeypatch.setattr(
        "custom_components.aula.client.requests.post",
        lambda *args, **kwargs: FakeResponse(401, text="Unauthorized"),
    )

    ok = client._update_easyiq_child_weekplan(
        "0128", "child-1", "Arthur", "guardian-1", "2026-W50", "2026-12-07T00:00:00", "this"
    )

    assert ok is False
    assert client.login_calls == [True]  # only retried once
    assert client.ugep_attr["Arthur"] == existing_html
    assert client.ugep_events["Arthur"] == existing_events


def test_easyiq_preserves_last_known_ugeplan_when_token_missing_or_refresh_fails(monkeypatch):
    # Case 1: get_token returns None (e.g. token stayed expired after refresh)
    now = int(dt_util.utcnow().timestamp())
    expired_jwt = fake_jwt({"exp": now - 600})
    session = FakeAulaSession([FakeResponse(200, {"data": expired_jwt})])
    client = make_client(
        session=session,
        on_login=lambda c, fr: (_ for _ in ()).throw(RuntimeError("login down")),
    )
    client.ugep_attr["Arthur"] = "<h2>Uge 50</h2><p>Sidst kendte</p>"
    client.ugepnext_attr["Arthur"] = "<h2>Uge 51</h2><p>Næste uge</p>"

    monkeypatch.setattr(
        "custom_components.aula.client.requests.Session",
        lambda: (_ for _ in ()).throw(AssertionError("should not call EasyIQ without a token")),
    )
    monkeypatch.setattr(
        "custom_components.aula.client.requests.post",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("should not call legacy EasyIQ")),
    )

    assert (
        client._update_easyiq_child_weekplan(
            "0128", "child-1", "Arthur", "guardian-1", "2026-W50", "2026-12-07T00:00:00", "this"
        )
        is False
    )
    assert client.ugep_attr["Arthur"] == "<h2>Uge 50</h2><p>Sidst kendte</p>"
    assert client.ugepnext_attr["Arthur"] == "<h2>Uge 51</h2><p>Næste uge</p>"


@pytest.mark.parametrize(
    "legacy_response",
    [
        FakeResponse(500, text="Internal Server Error"),
        FakeResponse(401, text="Unauthorized"),
        FakeResponse(200, payload=ValueError("not json"), text="<html>err</html>"),
        FakeResponse(200, payload={"error": "no events key"}),
        requests.exceptions.ConnectionError("connection reset"),
    ],
)
def test_easyiq_legacy_preserves_last_known_ugeplan_on_errors(monkeypatch, legacy_response):
    client = make_client()
    client.ugep_attr["Arthur"] = "<h2> Uge 50</h2><br><b>Mandag</b><br>Matematik<br>"

    def fake_post(*args, **kwargs):
        if isinstance(legacy_response, Exception):
            raise legacy_response
        return legacy_response

    monkeypatch.setattr("custom_components.aula.client.requests.post", fake_post)

    ok = client._update_easyiq_legacy_weekplan(
        "Bearer valid", "csrf-1", "child-1", "Arthur", "guardian-1", "2026-W50", "this"
    )

    assert ok is False
    assert client.ugep_attr["Arthur"] == "<h2> Uge 50</h2><br><b>Mandag</b><br>Matematik<br>"


def test_easyiq_legacy_updates_ugeplan_on_valid_response(monkeypatch):
    client = make_client()
    payload = {
        "Events": [
            {
                "start": "2026/12/07 08:00",
                "end": "2026/12/07 09:00",
                "itemType": "5",
                "title": "Dansk",
                "description": "Læs kapitel 2",
            }
        ]
    }
    monkeypatch.setattr(
        "custom_components.aula.client.requests.post",
        lambda *args, **kwargs: FakeResponse(200, payload=payload),
    )

    ok = client._update_easyiq_legacy_weekplan(
        "Bearer valid", "csrf-1", "child-1", "Arthur", "guardian-1", "2026-W50", "this"
    )

    assert ok is True
    assert "<h2> Uge 50</h2>" in client.ugep_attr["Arthur"]
    assert "Dansk" in client.ugep_attr["Arthur"]
    assert "Læs kapitel 2" in client.ugep_attr["Arthur"]


def test_easyiq_skoleportal_retries_once_on_widget_page_401(monkeypatch):
    now = int(dt_util.utcnow().timestamp())
    jwt_1 = fake_jwt({"exp": now + 3600})
    jwt_2 = fake_jwt({"exp": now + 7200})

    old_session = FakeAulaSession([FakeResponse(200, {"data": jwt_1})])
    new_session = FakeAulaSession([FakeResponse(200, {"data": jwt_2})])
    client = make_client(
        session=old_session,
        on_login=lambda c, fr: setattr(c, "_session", new_session),
    )

    recorded = []
    get_responses = [
        FakeResponse(401, text="Unauthorized"),  # attempt 1: /UgeplanWidget -> 401
        FakeResponse(200, text="<html>widget</html>"),  # attempt 2: /UgeplanWidget
        FakeResponse(200, [sample_skoleportal_event()]),
        FakeResponse(404, text="no letter"),
    ]
    post_responses = [
        FakeResponse(200, {"loginId": "999", "child": "child-1"}),
    ]
    monkeypatch.setattr(
        "custom_components.aula.client.requests.Session",
        lambda: FakeEasyIQSession(get_responses, post_responses, recorded),
    )

    ok = client._update_easyiq_child_weekplan(
        "0128", "child-1", "Arthur", "guardian-1", "2026-W50", "2026-12-07T00:00:00", "this"
    )

    assert ok is True
    assert client.login_calls == [True]
    assert "Læsning" in client.ugep_attr["Arthur"]


def test_easyiq_skoleportal_401_with_failed_refresh_preserves_ugeplan_and_session(monkeypatch):
    now = int(dt_util.utcnow().timestamp())
    jwt_1 = fake_jwt({"exp": now + 3600})
    old_session = FakeAulaSession([FakeResponse(200, {"data": jwt_1})])
    client = make_client(
        session=old_session,
        on_login=lambda c, fr: (_ for _ in ()).throw(RuntimeError("login server down")),
    )
    client.ugep_attr["Arthur"] = "<h2>Uge 50</h2><p>Gammel god plan</p>"

    recorded = []
    monkeypatch.setattr(
        "custom_components.aula.client.requests.Session",
        lambda: FakeEasyIQSession(
            [FakeResponse(200, text="<html>widget</html>")],
            [FakeResponse(401, text="Unauthorized")],
            recorded,
        ),
    )
    monkeypatch.setattr(
        "custom_components.aula.client.requests.post",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("should not call legacy EasyIQ")),
    )

    ok = client._update_easyiq_child_weekplan(
        "0128", "child-1", "Arthur", "guardian-1", "2026-W50", "2026-12-07T00:00:00", "this"
    )

    assert ok is False
    assert client.login_calls == [True]
    assert client._session is old_session
    assert client.ugep_attr["Arthur"] == "<h2>Uge 50</h2><p>Gammel god plan</p>"


def test_easyiq_skoleportal_events_500_preserves_last_known_ugeplan(monkeypatch):
    now = int(dt_util.utcnow().timestamp())
    jwt_1 = fake_jwt({"exp": now + 3600})
    client = make_client(session=FakeAulaSession([FakeResponse(200, {"data": jwt_1})]))
    client.ugep_attr["Arthur"] = "<h2>Uge 50</h2><p>Bevar mig</p>"

    recorded = []
    monkeypatch.setattr(
        "custom_components.aula.client.requests.Session",
        lambda: FakeEasyIQSession(
            [
                FakeResponse(200, text="<html>widget</html>"),
                FakeResponse(500, text="Server Error"),
            ],
            [FakeResponse(200, {"loginId": "999", "child": "child-1"})],
            recorded,
        ),
    )

    ok = client._update_easyiq_child_weekplan(
        "0128", "child-1", "Arthur", "guardian-1", "2026-W50", "2026-12-07T00:00:00", "this"
    )

    assert ok is False
    assert client.login_calls == []
    assert client.ugep_attr["Arthur"] == "<h2>Uge 50</h2><p>Bevar mig</p>"

