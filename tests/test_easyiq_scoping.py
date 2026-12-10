from unittest.mock import MagicMock

import pytest
import requests

from custom_components.aula import client as aula_client
from custom_components.aula.client import (
    Client,
    easyiq_candidate_widgets,
    easyiq_child_scope,
    is_easyiq_visible,
)


def _resp(status_code=200, json_data=None, text="", json_exc=None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text or ("" if json_data is None else "json")
    if json_exc is not None:
        resp.json.side_effect = json_exc
    else:
        resp.json.return_value = json_data
    return resp


def _make_client():
    client = object.__new__(Client)
    client.widgets = {"0001": "EasyIQ", "0142": "EasyIQ SkolePortal"}
    client._children = [
        {
            "id": 1,
            "userId": "u1",
            "name": "Alma Hansen",
            "institutionProfile": {"institutionCode": "111111", "institutionName": "Skole A"},
        },
        {
            "id": 2,
            "userId": "u2",
            "name": "Emil Hansen",
            "institutionCode": "222222",
            "institutionProfile": {"institutionName": "Daginstitution B"},
        },
        {
            "id": 3,
            "userId": "u3",
            "name": "Freja Hansen",
            "institutionProfile": {"institutionCode": "111111", "institutionName": "Skole A"},
        },
    ]
    client._institutionProfiles = ["111111", "222222"]
    client._childuserids = ["u1", "u2", "u3"]
    client.ugep_attr = {}
    client.ugepnext_attr = {}
    client.ugep_events = {}
    client.easyiq_login_ids = {}
    client.get_token = lambda wid: f"Bearer tok-{wid}"
    return client


def test_is_easyiq_visible_variants():
    assert is_easyiq_visible(None) is True
    assert is_easyiq_visible(True) is True
    assert is_easyiq_visible("true") is True
    assert is_easyiq_visible(" 1 ") is True
    assert is_easyiq_visible("YES") is True
    assert is_easyiq_visible(False) is False
    assert is_easyiq_visible("false") is False
    assert is_easyiq_visible("0") is False
    assert is_easyiq_visible("no") is False


def test_easyiq_candidate_widgets_preserves_preference_order():
    assert easyiq_candidate_widgets({"0142": "Portal", "0001": "Legacy", "0004": "Meebook"}) == [
        "0001",
        "0142",
    ]
    assert easyiq_candidate_widgets({"0004": "Meebook"}) == []


def test_easyiq_child_scope_filters_by_child_institution():
    children = _make_client()._children
    assert easyiq_child_scope(children, "u1", ["111111", "222222"], ["u1", "u2", "u3"]) == (
        ["111111"],
        ["u1", "u3"],
    )
    # Extended-access style child with top-level institutionCode only
    assert easyiq_child_scope(children, "u2", ["111111", "222222"], ["u1", "u2", "u3"]) == (
        ["222222"],
        ["u2"],
    )
    # Fallback when child has no institutionCode
    assert easyiq_child_scope([], "u9", ["111111", "222222"], ["u1", "u2"]) == (
        ["111111", "222222"],
        ["u1", "u2"],
    )


def test_multi_widget_fallback_and_scoped_headers(monkeypatch):
    client = _make_client()
    seen_auth_headers = []
    seen_weekplan_params = []
    legacy_calls = []

    class FakeSession:
        def get(self, url, headers=None, params=None, **kwargs):
            if url.endswith("/UgeplanWidget"):
                return _resp(200, text="ok")
            if url.endswith("/Calendar/CalendarGetWeekplanEvents"):
                return _resp(
                    200,
                    json_data=[
                        {
                            "CoursesDisplay": "Dansk",
                            "Title": "Læsning",
                            "Description": "<p>Side 4</p>",
                            "OwnerName": "Bo",
                            "StartTime": "2026-12-07T08:00:00",
                            "EndTime": "2026-12-07T09:00:00",
                            "IsVisible": True,
                        }
                    ],
                )
            if url.endswith("/Calendar/WeekPlan"):
                seen_weekplan_params.append(params)
                return _resp(
                    200,
                    json_data={"IsVisible": True, "Text": "<p>God uge</p>"},
                )
            raise AssertionError(f"Unexpected GET {url}")

        def post(self, url, headers=None, **kwargs):
            seen_auth_headers.append(headers)
            if headers["Authorization"] == "Bearer tok-0001":
                return _resp(401, text="Unauthorized", json_exc=ValueError("not json"))
            return _resp(
                200,
                json_data={"loginId": 42, "child": "u1", "activityFilter": "act-99"},
            )

    def fake_legacy_post(url, json=None, headers=None, **kwargs):
        legacy_calls.append({"url": url, "json": json, "headers": headers})
        return _resp(404, text="<html>Not found</html>", json_exc=ValueError("not json"))

    monkeypatch.setattr(aula_client.requests, "Session", FakeSession)
    monkeypatch.setattr(aula_client.requests, "post", fake_legacy_post)

    ok = client._update_easyiq_child_weekplan(
        "u1",
        "Alma",
        "2026-W50",
        "this",
        "guardian-1",
        "csrf-1",
        "2026-12-07T00:00:00",
        ["0001", "0142"],
    )

    assert ok is True
    assert len(legacy_calls) == 1
    assert legacy_calls[0]["headers"]["x-aula-institutionfilter"] == "111111"
    assert legacy_calls[0]["json"]["institutionFilter"] == ["111111"]

    assert len(seen_auth_headers) == 2
    for hdrs in seen_auth_headers:
        assert hdrs["X-InstitutionFilter"] == "111111"
        assert hdrs["X-ChildFilter"] == "u1,u3"

    assert seen_weekplan_params == [
        {"loginId": "42", "activityFilter": "act-99", "date": "2026-12-07T00:00:00"}
    ]
    assert "Læsning" in client.ugep_attr["Alma"]
    assert "God uge" in client.ugep_attr["Alma"]
    assert len(client.ugep_events["Alma"]) == 2


def test_child_mismatch_falls_back_to_next_widget_without_legacy(monkeypatch):
    client = _make_client()
    legacy_calls = []
    weekplan_params = []

    class FakeSession:
        def get(self, url, headers=None, params=None, **kwargs):
            if url.endswith("/UgeplanWidget"):
                return _resp(200, text="ok")
            if url.endswith("/Calendar/CalendarGetWeekplanEvents"):
                return _resp(
                    200,
                    json_data=[
                        {
                            "CoursesDisplay": "Musik",
                            "Title": "Sang",
                            "Description": "<p>Vi synger</p>",
                            "StartTime": "2026-12-08T09:00:00",
                            "EndTime": "2026-12-08T10:00:00",
                            "IsVisible": True,
                        },
                        {
                            "CoursesDisplay": "Dansk",
                            "Title": "Skjult event",
                            "Description": "<p>Skal skjules</p>",
                            "StartTime": "2026-12-08T10:00:00",
                            "EndTime": "2026-12-08T11:00:00",
                            "IsVisible": False,
                        },
                        {
                            "CoursesDisplay": "Matematik",
                            "Title": "Også skjult",
                            "Description": "<p>Tekst</p>",
                            "StartTime": "2026-12-08T11:00:00",
                            "EndTime": "2026-12-08T12:00:00",
                            "IsVisible": "false",
                        },
                    ],
                )
            if url.endswith("/Calendar/WeekPlan"):
                weekplan_params.append(params)
                return _resp(200, json_data={"IsVisible": False, "Text": ""})
            raise AssertionError(f"Unexpected GET {url}")

        def post(self, url, headers=None, **kwargs):
            if headers["Authorization"] == "Bearer tok-0001":
                return _resp(200, json_data={"loginId": 10, "child": "u1"})
            return _resp(200, json_data={"loginId": 20, "child": "u2"})

    monkeypatch.setattr(aula_client.requests, "Session", FakeSession)
    monkeypatch.setattr(
        aula_client.requests,
        "post",
        lambda *a, **kw: legacy_calls.append((a, kw)),
    )

    ok = client._update_easyiq_child_weekplan(
        "u2",
        "Emil",
        "2026-W50",
        "this",
        "guardian-1",
        None,
        "2026-12-07T00:00:00",
        ["0001", "0142"],
    )

    assert ok is True
    assert legacy_calls == []
    assert weekplan_params == [
        {"loginId": "20", "activityFilter": "", "date": "2026-12-07T00:00:00"}
    ]
    assert "Sang" in client.ugep_attr["Emil"]
    assert "Skjult" not in client.ugep_attr["Emil"]
    assert "Også skjult" not in client.ugep_attr["Emil"]
    assert [ev.summary for ev in client.ugep_events["Emil"]] == ["Sang"]


@pytest.mark.parametrize(
    "legacy_result",
    [
        _resp(404, text="<html>Not found</html>", json_exc=ValueError("not json")),
        _resp(200, json_data={"error": "missing events"}),
        requests.RequestException("network timeout"),
    ],
)
def test_failed_refresh_preserves_existing_ugeplan(monkeypatch, legacy_result):
    client = _make_client()
    client.ugep_attr["Alma"] = "<h2>Uge 50</h2><p>Sidste kendte plan</p>"

    class FailingSession:
        def get(self, url, **kwargs):
            return _resp(500, text="err", json_exc=ValueError("err"))

        def post(self, url, **kwargs):
            return _resp(500, text="err", json_exc=ValueError("err"))

    def fake_post(*args, **kwargs):
        if isinstance(legacy_result, Exception):
            raise legacy_result
        return legacy_result

    monkeypatch.setattr(aula_client.requests, "Session", FailingSession)
    monkeypatch.setattr(aula_client.requests, "post", fake_post)

    ok = client._update_easyiq_child_weekplan(
        "u1",
        "Alma",
        "2026-W50",
        "this",
        "guardian-1",
        None,
        "2026-12-07T00:00:00",
        ["0001", "0142"],
    )

    assert ok is False
    assert client.ugep_attr["Alma"] == "<h2>Uge 50</h2><p>Sidste kendte plan</p>"
