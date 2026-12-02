import json
import os

import pytest

from custom_components.aula.client import _hhmm, presence_template_day


def load_json_fixture(filename):
    fixture_path = os.path.join(os.path.dirname(__file__), "fixtures", filename)
    with open(fixture_path) as f:
        return json.load(f)


@pytest.fixture
def weeks():
    return load_json_fixture("presence_templates.json")["data"]["presenceWeekTemplates"]


# _hhmm


@pytest.mark.parametrize(
    "value, expected",
    [
        ("14:30:00", "14:30"),
        ("08:05:59", "08:05"),
        ("00:00:00", "00:00"),
        ("23:59:00", None),  # Aula's "no time set" sentinel
        (None, None),
        ("", ""),
        ("14:30", "14:30"),  # already HH:MM, left untouched
        ("2026-12-02", "2026-12-02"),
        (1430, 1430),
    ],
)
def test_hhmm(value, expected):
    assert _hhmm(value) == expected


# presence_template_day


def test_day_from_fixture(weeks):
    day = weeks[0]["dayTemplates"][0]
    assert presence_template_day(day) == {
        "date": "2026-12-02",
        "activityType": 2,
        "entryTime": None,
        "exitTime": "14:30",
        "exitWith": None,
        "comment": "Går selv til bussen og tager til kor.",
        "spareTimeActivity": None,
        "selfDeciderStartTime": None,
        "selfDeciderEndTime": None,
        "isOnVacation": False,
    }


def test_day_with_exit_with(weeks):
    result = presence_template_day(weeks[1]["dayTemplates"][1])
    assert result["date"] == "2026-12-03"
    assert result["exitTime"] == "15:00"
    assert result["exitWith"] == "Forælder To (Mor)"
    assert result["activityType"] == 0


def test_all_time_fields_are_converted():
    day = {
        "byDate": "2026-12-04",
        "activityType": 3,
        "entryTime": "07:45:00",
        "exitTime": "23:59:00",
        "selfDeciderStartTime": "14:00:00",
        "selfDeciderEndTime": "16:30:00",
        "isOnVacation": False,
    }
    result = presence_template_day(day)
    assert result["entryTime"] == "07:45"
    assert result["exitTime"] is None
    assert result["selfDeciderStartTime"] == "14:00"
    assert result["selfDeciderEndTime"] == "16:30"


def test_drops_unused_keys(weeks):
    result = presence_template_day(weeks[0]["dayTemplates"][0])
    for key in ("id", "dayOfWeek", "repeatPattern", "vacation", "isDefaultEntryTime"):
        assert key not in result


def test_missing_keys_become_none_and_vacation_defaults_false():
    result = presence_template_day({})
    assert result["isOnVacation"] is False
    assert all(value is None for key, value in result.items() if key != "isOnVacation")
    assert set(result) == {
        "date",
        "activityType",
        "entryTime",
        "exitTime",
        "exitWith",
        "comment",
        "spareTimeActivity",
        "selfDeciderStartTime",
        "selfDeciderEndTime",
        "isOnVacation",
    }


def test_vacation_is_passed_through():
    result = presence_template_day({"byDate": "2026-12-24", "isOnVacation": True})
    assert result["isOnVacation"] is True


# Shape of the response the client iterates over


def test_fixture_has_one_week_entry_per_child(weeks):
    ids = [str(week["institutionProfile"]["id"]) for week in weeks]
    assert ids == ["2000001", "2000002"]
    assert len(set(ids)) == len(ids)


def test_fixture_days_stay_in_requested_range(weeks):
    # The fixture was captured with fromDate=2026-12-02&toDate=2026-12-03.
    for week in weeks:
        dates = [presence_template_day(d)["date"] for d in week["dayTemplates"]]
        assert dates == ["2026-12-02", "2026-12-03"]
