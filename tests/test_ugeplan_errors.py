"""A failing weekly plan source must not stop the integration from setting up."""

from unittest.mock import MagicMock, patch

import pytest
import requests

from custom_components.aula.client import EASYIQ_WIDGETS, Client

CHILD = {
    "id": 1,
    "userId": 11,
    "name": "Own Child",
    "institutionCode": "A1",
    "institutionProfile": {"institutionName": "School A"},
}


def _client():
    client = Client.__new__(Client)
    client.apiurl = "https://x/?"
    client._ensure_valid_token = lambda: None
    client._get_access_token_param = lambda: ""
    client._get_csrf_token = lambda: None
    client._update_skolemad = lambda: None
    client._profiles = [
        {"children": [CHILD], "institutionProfiles": [{"institutionCode": "A1"}]}
    ]
    client.presence = {}
    client.widgets = {EASYIQ_WIDGETS[0]: "EasyIQ"}
    client.get_token = lambda *args: "Bearer token"
    client._schoolschedule = False
    client._meetings = False
    client._mu_opgaver = False
    client._ugeplan = True
    client.ugep_attr = {}
    client.ugepnext_attr = {}
    client.ugep_events = {}
    client.easyiq_login_ids = {}

    def get(url, **kwargs):
        resp = MagicMock()
        if "getProfilesByLogin" in url:
            resp.json.return_value = {"status": {"message": "OK"}}
        elif "getProfileContext" in url:
            resp.json.return_value = {"data": {"userId": "guardian"}}
        else:
            resp.json.return_value = {"data": {}}
        return resp

    client._session = MagicMock()
    client._session.get.side_effect = get
    return client


def _update(client, **post):
    """Run update_data with SkolePortal unavailable, so the legacy API is used."""
    with (
        patch("custom_components.aula.client.requests.Session") as session,
        patch("custom_components.aula.client.requests.post", **post),
    ):
        session.return_value.post.return_value = MagicMock(status_code=500, text="")
        return client.update_data()


def _empty_body():
    response = MagicMock(status_code=200, text="")
    response.json.side_effect = requests.exceptions.JSONDecodeError(
        "Expecting value", "", 0
    )
    return response


def test_easyiq_legacy_empty_body(caplog):
    client = _client()
    assert _update(client, return_value=_empty_body()) is True
    assert "Own" not in client.ugep_attr
    assert "Own" not in client.ugepnext_attr
    assert "non-JSON response for Own; keeping previous ugeplan" in caplog.text


@pytest.mark.parametrize("body", [{}, {"Events": None}])
def test_easyiq_legacy_unexpected_json(body):
    response = MagicMock(status_code=200)
    response.json.return_value = body
    assert _update(_client(), return_value=response) is True


def test_easyiq_legacy_failure_keeps_previous_ugeplan():
    client = _client()
    client.ugep_attr["Own"] = "previous"
    assert _update(client, return_value=_empty_body()) is True
    assert client.ugep_attr["Own"] == "previous"


def test_easyiq_legacy_network_error(caplog):
    error = requests.exceptions.ReadTimeout("Read timed out")
    assert _update(_client(), side_effect=error) is True
    assert "EasyIQ legacy API call failed for Own" in caplog.text


def test_other_ugeplan_failure_is_logged_for_both_weeks(caplog):
    client = _client()
    client.get_token = MagicMock(side_effect=requests.exceptions.ConnectionError())
    assert client.update_data() is True
    assert caplog.text.count("Could not fetch ugeplaner for week") == 2
