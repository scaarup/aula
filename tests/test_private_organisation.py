from custom_components.aula.aula_login_client.client import (
    PRIVATE_ORGANISATION_MESSAGE,
    _is_private_organisation_page,
)

BROKER_PAGE = (
    "<html><body><h1>Log ind på unilogin broker</h1>"
    "<p>Du er tilknyttet en privat organisation. Du skal vælge \"MitID for "
    "privat organisation\", som findes under \"Lokalt login\" i Loginvælgeren."
    "</p></body></html>"
)


def test_detects_private_organisation_page():
    assert _is_private_organisation_page(BROKER_PAGE)


def test_ignores_other_pages():
    assert not _is_private_organisation_page("<html><body>Bekræft</body></html>")
    assert not _is_private_organisation_page("")
    assert not _is_private_organisation_page(None)


def test_message_mentions_local_login():
    assert "Lokalt login" in PRIVATE_ORGANISATION_MESSAGE
