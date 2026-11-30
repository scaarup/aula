import datetime

from custom_components.aula.client import easyiq_event_end

START = datetime.datetime(2026, 12, 4, 12, 0)


def test_valid_end_is_kept():
    end = datetime.datetime(2026, 12, 4, 13, 30)
    assert easyiq_event_end(START, end) == end


def test_missing_end_defaults_to_one_hour():
    assert easyiq_event_end(START, None) == START + datetime.timedelta(hours=1)


def test_end_before_start_defaults_to_one_hour():
    end = datetime.datetime(2026, 12, 4, 11, 45)
    assert easyiq_event_end(START, end) == START + datetime.timedelta(hours=1)


def test_end_equal_to_start_defaults_to_one_hour():
    assert easyiq_event_end(START, START) == START + datetime.timedelta(hours=1)
