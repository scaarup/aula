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

from custom_components.aula.client import meebook_ugeplan_data, ugeplan_data_for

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
    assert sections[2] == {"heading": "tirsdag 8. dec.", "weekday": 1, "date": "2026-12-08", "subjects": [], "text": ""}
    assert sections[3]["subjects"] == [] and sections[3]["text"] == "Husk bøger"


def test_meebook_text_newlines():
    sections = meebook_ugeplan_data(MEEBOOK_PERSON, "2026-W50")["sections"]
    assert sections[1]["text"] == "Stationer\nOg mere"
    assert sections[4]["text"] == "Biblioteket. \n\nLæs videre."


def test_meebook_bad_input_gives_none():
    assert meebook_ugeplan_data(MEEBOOK_PERSON, "bad") is None
    assert meebook_ugeplan_data({}, "2026-W50") is None
    assert meebook_ugeplan_data({"weekPlan": [{"date": "?", "tasks": []}]}, "2026-W50") is None


def test_ugeplan_data_for_uses_meebook_data_only_for_the_html_it_was_built_from():
    data = meebook_ugeplan_data(MEEBOOK_PERSON, "2026-W50")
    html = "<h3>mandag 7. dec.</h3><b>billedkunst</b><br>Julesokker<br><br>"
    assert ugeplan_data_for(html, (html, data)) is data
    # Another source has written the plan since: split its HTML instead
    other = "<h3>Mandag 7/12</h3>Docendo-tekst"
    assert ugeplan_data_for(other, (html, data))["sections"][0]["text"] == "Docendo-tekst"
    # No Meebook data at all
    assert ugeplan_data_for(other)["sections"][0]["heading"] == "Mandag 7/12"
    assert ugeplan_data_for(None, None) is None
