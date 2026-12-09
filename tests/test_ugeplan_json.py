import json
import os

from custom_components.aula.client import (
    docendo_plans_for_child,
    format_docendo_weekplans,
    parse_docendo_payload,
    ugeplan_to_data,
)


def test_empty_values_give_none():
    assert ugeplan_to_data(None) is None
    assert ugeplan_to_data("") is None
    assert ugeplan_to_data("   ") is None
    assert ugeplan_to_data("<br>") is None


def test_splits_at_headings_with_weekday():
    html = (
        "<h2>Uge 45</h2><h3>Vigtig information</h3><br><b>Tur</b> (<i>Anna</i>)<br>Tag tøj med<br>"
        "<br><h3>Mandag 03/11</h3><b>08:00-09:00 Dansk</b><br><i>Bo</i><br>Læs side 4<br>"
        "<h3>Tirsdag 04/11</h3><b>08:00-09:00 Matematik</b><br>"
    )
    data = ugeplan_to_data(html)
    headings = [s["heading"] for s in data["sections"]]
    assert headings == ["Uge 45", "Vigtig information", "Mandag 03/11", "Tirsdag 04/11"]
    general = data["sections"][1]
    assert "weekday" not in general
    assert general["text"] == "Tur (Anna)\nTag tøj med"
    assert data["sections"][2]["weekday"] == 0
    assert data["sections"][2]["text"] == "08:00-09:00 Dansk\nBo\nLæs side 4"
    assert data["sections"][3]["weekday"] == 1
    assert "<" not in json.dumps(data)


def test_text_before_first_heading_and_lists():
    data = ugeplan_to_data("<p>Hej alle</p><ul><li>Gym</li><li>Madpakke</li></ul><h3>Fredag</h3>Hyggedag")
    assert data["sections"][0] == {"heading": "", "text": "Hej alle\n- Gym\n- Madpakke"}
    assert data["sections"][1] == {"heading": "Fredag", "text": "Hyggedag", "weekday": 4}


def test_plain_text_without_headings():
    data = ugeplan_to_data("Ingen overskrifter her")
    assert data == {"sections": [{"heading": "", "text": "Ingen overskrifter her"}]}


def test_bold_lines_split_free_text_without_headings():
    html = (
        "<p><strong>Onsdag: Skakdag</strong></p><p><strong><u>Dansk</u></strong></p>"
        "<p><u>Mandag</u> har vi prøve.</p><p><strong><u>Historie</u></strong><br>Karl Gustav</p>"
        "<p>Vi <strong>skal</strong> have fri</p>"
    )
    data = ugeplan_to_data(html)
    assert [(s["heading"], s["text"]) for s in data["sections"]] == [
        ("Onsdag: Skakdag", ""),
        ("Dansk", "Mandag har vi prøve."),
        ("Historie", "Karl Gustav\nVi skal have fri"),
    ]


def test_bold_lines_are_not_headings_when_real_headings_exist():
    data = ugeplan_to_data("<h3>Mandag</h3><b>08:00 Dansk</b><br>Læs")
    assert len(data["sections"]) == 1
    assert data["sections"][0]["text"] == "08:00 Dansk\nLæs"


def test_script_is_dropped_and_result_is_json_serialisable():
    data = ugeplan_to_data("<h3>Mandag</h3>Hej<script>alert(1)</script>")
    assert "alert" not in json.dumps(data)
    json.dumps(data)


def test_docendo_output():
    path = os.path.join(os.path.dirname(__file__), "fixtures", "docendo_weekplan.json")
    with open(path, encoding="utf-8") as f:
        payload = json.load(f)
    plans = parse_docendo_payload(payload)
    html = format_docendo_weekplans(plans)
    data = ugeplan_to_data(html)
    assert data is not None and data["sections"]
    assert all(isinstance(s["text"], str) for s in data["sections"])
    assert any("weekday" in s for s in data["sections"])


# Meebook: sections built from Meebook's own data (date and subjects per item)

from custom_components.aula.client import meebook_ugeplan_data

MEEBOOK_PERSON = {
    "name": "Alma Hansen",
    "weekPlan": [
        {
            "date": "mandag 7. dec.",
            "tasks": [
                {"id": 1, "type": "comment", "pill": "billedkunst", "content": "Julesokker. Vi ser 2.As teater."},
                {"id": 2, "type": "comment", "pill": "Dansk, Matematik", "content": "Stationer\r\nOg mere"},
            ],
        },
        {"date": "tirsdag 8. dec.", "tasks": []},
        {
            "date": "onsdag 9. dec.",
            "tasks": [
                {"id": 3, "type": "assignment", "pill": "Ingen fag tilknyttet", "title": "Husk bøger"},
                {"id": 4, "type": "comment", "pill": "Dansk", "content": "Biblioteket. \\n\\nLæs videre."},
            ],
        },
    ],
}


def test_meebook_sections_have_iso_date_weekday_and_subjects():
    data = meebook_ugeplan_data(MEEBOOK_PERSON, "2026-W50")
    sections = data["sections"]
    assert [(s["date"], s["weekday"]) for s in sections] == [
        ("2026-12-07", 0),
        ("2026-12-07", 0),
        ("2026-12-08", 1),
        ("2026-12-09", 2),
        ("2026-12-09", 2),
    ]
    assert sections[0] == {
        "heading": "mandag 7. dec.",
        "weekday": 0,
        "date": "2026-12-07",
        "subjects": ["billedkunst"],
        "text": "Julesokker. Vi ser 2.As teater.",
    }
    assert sections[1]["subjects"] == ["Dansk", "Matematik"]
    assert "<" not in json.dumps(data)


def test_meebook_empty_day_and_item_without_subject():
    sections = meebook_ugeplan_data(MEEBOOK_PERSON, "2026-W50")["sections"]
    assert sections[2] == {"heading": "tirsdag 8. dec.", "weekday": 1, "date": "2026-12-08", "text": ""}
    assert "subjects" not in sections[3] and sections[3]["text"] == "Husk bøger"


def test_meebook_text_newlines():
    sections = meebook_ugeplan_data(MEEBOOK_PERSON, "2026-W50")["sections"]
    assert sections[1]["text"] == "Stationer\nOg mere"
    assert sections[4]["text"] == "Biblioteket. \n\nLæs videre."


def test_meebook_bad_input_gives_none():
    assert meebook_ugeplan_data(MEEBOOK_PERSON, "bad") is None
    assert meebook_ugeplan_data({}, "2026-W50") is None
    assert meebook_ugeplan_data({"weekPlan": [{"date": "?", "tasks": []}]}, "2026-W50") is None


# EasyIQ: sections built from EasyIQ SkolePortal data and top-level general_note

from types import SimpleNamespace

from custom_components.aula import sensor as aula_sensor
from custom_components.aula.client import (
    Client,
    easyiq_ugeplan_data,
    parse_easyiq_weekly_letter,
)
from custom_components.aula.const import DOMAIN

EASYIQ_EVENTS = [
    {
        "StartTime": "2026-12-08T10:00:00",
        "EndTime": "2026-12-08T11:30:00",
        "CoursesDisplay": "Dansk, Matematik",
        "Title": "Stationer",
        "OwnerName": "Anna",
        "Description": '<p class="MsoNormal" style="color:red">Husk <strong>blyant</strong><script>alert(1)</script></p>',
        "IsVisible": True,
    },
    {
        "StartTime": "2026-12-07T08:00:00",
        "EndTime": "2026-12-07T09:00:00",
        "CoursesDisplay": "Dansk",
        "Title": "Læsning",
        "OwnerName": "Bo",
        "Description": "<p>Læs side 4</p><ul><li>Medbring bog</li></ul>",
        "IsVisible": "true",
    },
    {
        "StartTime": "2026-12-09T00:00:00",
        "EndTime": "2026-12-09T00:00:00",
        "CoursesDisplay": "",
        "Title": "Juleklip",
        "OwnerName": "Lene",
        "Description": "<p>Tag saks med</p>",
        "IsAllDay": True,
        "IsVisible": True,
    },
    {
        "StartTime": "2026-12-10T08:00:00",
        "EndTime": "2026-12-10T09:00:00",
        "CoursesDisplay": "Musik",
        "Title": "Skjult lektion",
        "Description": "<p>Skal ikke med</p>",
        "IsVisible": False,
    },
]

EASYIQ_WEEKLY_LETTER = {
    "Show": True,
    "IsVisible": True,
    "Text": "<p>F&aelig;lles info</p>",
    "WeekPlans": [
        {
            "ActivityName": "0.A",
            "IsVisible": "true",
            "Text": '<p class="MsoNormal" style="color:red">K&aelig;re for&aelig;ldre<br />Husk regnt&oslash;j<script>alert(1)</script></p>',
        },
        {
            "ActivityName": "0.B",
            "IsVisible": False,
            "Text": "<p>Skjult tekst</p>",
        },
    ],
}


def test_easyiq_sections_sorted_with_iso_date_subjects_and_general_note():
    data = easyiq_ugeplan_data(EASYIQ_EVENTS, EASYIQ_WEEKLY_LETTER)
    assert data["general_note"] == "Fælles info\n\nKære forældre\nHusk regntøj"
    sections = data["sections"]
    assert [s["heading"] for s in sections] == [
        "Vigtig information",
        "Mandag 07/12",
        "Tirsdag 08/12",
    ]
    assert sections[0] == {
        "heading": "Vigtig information",
        "date": "2026-12-09",
        "text": "Juleklip (Lene)\nTag saks med",
    }
    assert "weekday" not in sections[0]
    assert "subjects" not in sections[0]

    assert sections[1] == {
        "heading": "Mandag 07/12",
        "weekday": 0,
        "date": "2026-12-07",
        "subjects": ["Dansk"],
        "text": "08:00-09:00 Læsning\nBo\nLæs side 4\n- Medbring bog",
    }
    assert sections[2] == {
        "heading": "Tirsdag 08/12",
        "weekday": 1,
        "date": "2026-12-08",
        "subjects": ["Dansk", "Matematik"],
        "text": "10:00-11:30 Stationer\nAnna\nHusk blyant",
    }
    assert all("Generelt om ugen" not in s["heading"] for s in sections)
    assert "Skjult" not in json.dumps(data)
    assert "alert" not in json.dumps(data)
    assert "<" not in json.dumps(data)
    json.dumps(data)


def test_easyiq_weekly_letter_visibility_and_sanitization():
    assert parse_easyiq_weekly_letter({"IsVisible": False, "Text": "<p>Skjult</p>"}) == (None, None)
    assert parse_easyiq_weekly_letter({"WeekPlans": [{"IsVisible": "false", "Text": "<p>Skjult</p>"}]}) == (None, None)
    assert parse_easyiq_weekly_letter({"IsVisible": True, "Text": "<script>alert(1)</script>"}) == (None, None)

    hidden_data = easyiq_ugeplan_data(
        [EASYIQ_EVENTS[1]],
        {"IsVisible": False, "Text": "<p>Skjult</p>", "WeekPlans": [{"IsVisible": "0", "Text": "<p>Også skjult</p>"}]},
    )
    assert "general_note" not in hidden_data
    assert len(hidden_data["sections"]) == 1


def test_easyiq_only_general_note_without_events():
    data = easyiq_ugeplan_data([], {"IsVisible": True, "Text": "<p>Kun ugebrev i denne uge</p>"})
    assert data == {
        "general_note": "Kun ugebrev i denne uge",
        "sections": [],
    }


def test_easyiq_all_day_and_bad_inputs():
    all_day_event = [
        {
            "StartTime": "2026-12-11T00:00:00",
            "EndTime": "2026-12-11T00:00:00",
            "CoursesDisplay": "Idræt",
            "Title": "Svømning",
            "Description": "<p>Husk badetøj</p>",
            "IsAllDay": True,
        }
    ]
    data = easyiq_ugeplan_data({"Events": all_day_event})
    assert data == {
        "sections": [
            {
                "heading": "Fredag 11/12",
                "weekday": 4,
                "date": "2026-12-11",
                "subjects": ["Idræt"],
                "text": "Svømning\nHusk badetøj",
            }
        ]
    }
    assert easyiq_ugeplan_data(None) is None
    assert easyiq_ugeplan_data([]) is None
    assert easyiq_ugeplan_data({}) is None


def test_sensor_prefers_easyiq_structured_data(monkeypatch):
    monkeypatch.setattr(aula_sensor, "ugeplan", True, raising=False)
    monkeypatch.setattr(aula_sensor, "mu_opgaver", False, raising=False)

    client = object.__new__(Client)
    client.widgets = {}
    client.presence = {"101": 0}
    client._daily_overview = {}
    client._presence_templates = {}
    client.ugep_attr = {"Alma": "<h2>Uge 50</h2>"}
    client.ugepnext_attr = {"Alma": "<h2>Uge 51</h2>"}
    client.ugep_meebook_attr = {}
    client.ugepnext_meebook_attr = {}
    easyiq_this = easyiq_ugeplan_data([EASYIQ_EVENTS[1]], EASYIQ_WEEKLY_LETTER)
    easyiq_next = easyiq_ugeplan_data([], {"IsVisible": True, "Text": "<p>Næste uges brev</p>"})
    client.ugep_easyiq_attr = {"Alma": easyiq_this}
    client.ugepnext_easyiq_attr = {"Alma": easyiq_next}

    hass = SimpleNamespace(data={DOMAIN: {"client": client}})
    sensor = aula_sensor.AulaSensor(hass, coordinator=None, child={"id": 101, "name": "Alma Hansen"})
    attrs = sensor.extra_state_attributes

    assert attrs["ugeplan"] == "<h2>Uge 50</h2>"
    assert attrs["ugeplan_json"] == easyiq_this
    assert attrs["ugeplan_next_json"] == easyiq_next
