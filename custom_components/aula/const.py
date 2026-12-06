from collections import namedtuple

STARTUP = r"""
                _
     /\        | |
    /  \  _   _| | __ _
   / /\ \| | | | |/ _` |
  / ____ \ |_| | | (_| |
 /_/    \_\__,_|_|\__,_|
Aula integration, version: %s
This is a custom integration
If you have any issues with this you need to open an issue here:
https://github.com/scaarup/aula/issues
-------------------------------------------------------------------
"""

DOMAIN = "aula"
API = "https://www.aula.dk/api/v"
API_VERSION = "25"
MIN_UDDANNELSE_API = "https://api.minuddannelse.net/aula"
MEEBOOK_API = "https://app.meebook.com/aulaapi"
SYSTEMATIC_API = "https://systematic-momo.dk/api/aula"
EASYIQ_API = "https://api.easyiqcloud.dk/api/aula"
EASYIQ_SKOLEPORTAL_API = "https://skoleportal.easyiqcloud.dk"
# Docendo ugeplan: unofficial, the same endpoint Docendo's Aula widget (0057) calls.
# GET /weekplan?currentWeekNumber=YYYY-Www&userProfile=guardian
# Headers: "authorization: Baerer <widget JWT>" (sic), "aulasessionuuid: <JWT sub>".
# Response: data.weekPlans[] per class: {name, note (HTML), events[] (UTC times)}.
DOCENDO_API = "https://app.docendo.dk/aula/v2"
# Skolemad (Pay4it, Aula widget 0118): read-only lookup of school meal orders.
SKOLEMAD_WIDGET = "0118"
SKOLEMAD_API = "https://kkapi.pay4it.dk/V2/Wallet/AulaSchoolInfoV2"
CONF_SCHOOLSCHEDULE = "schoolschedule"
CONF_UGEPLAN = "ugeplan"
CONF_MU_OPGAVER = "mu_opgaver"
CONF_MEETINGS = "meetings"
CONF_TEACHER_FULL_NAME = "teacher_full_name"  # Deprecated, kept for migration only
CONF_TEACHER_NAME_DISPLAY = "teacher_name_display"
TEACHER_NAME_INITIALS = "initials"
TEACHER_NAME_FULL = "full_name"
TEACHER_NAME_FIRST_NAME_INITIALS = "first_name_initials"


def resolve_teacher_name_display(data):
    """Return the configured teacher-name display mode, migrating the old boolean flag."""
    return data.get(
        CONF_TEACHER_NAME_DISPLAY,
        TEACHER_NAME_FULL if data.get(CONF_TEACHER_FULL_NAME, False) else TEACHER_NAME_INITIALS,
    )


CONF_SCHOOLSCHEDULE_EMOJI = "schoolschedule_emoji"

# Meetings booked through Aula's time-slot picker (skole-hjem-samtaler,
# forældresamtaler). Parents book them weeks ahead, so they are fetched further
# ahead than the 14-day school schedule.
MEETING_TYPES = ("school_home_meeting", "parental_meeting")
MEETINGS_DAYS_AHEAD = 100
MEETINGS_REFRESH_MINUTES = 30
# Aula's calendar API answers 403 to any request spanning more than 50 days.
CALENDAR_MAX_SPAN_DAYS = 50

SUBJECT_EMOJIS = {
    "dansk": "📖",
    "matematik": "🔢",
    "engelsk": "🇬🇧",
    "tysk": "🇩🇪",
    "fransk": "🇫🇷",
    "spansk": "🇪🇸",
    "idræt": "🤸",
    "musik": "🎵",
    "billedkunst": "🎨",
    "historie": "📜",
    "geografi": "🌍",
    "biologi": "🧬",
    "fysik/kemi": "🧪",
    "natur/teknologi": "🔬",
    "samfundsfag": "🏛️",
    "kristendomskundskab": "⛪",
    "håndværk og design": "🔨",
    "madkundskab": "🍳",
    "sløjd": "🪚",
    "håndarbejde": "🧵",
    "svømning": "🏊",
    "trivselstime": "🤝",
}
DEFAULT_SUBJECT_EMOJI = "📚"


def get_subject_emoji(title):
    """Return an emoji for a lesson title, matching known subjects as substrings."""
    lowered = title.lower()
    for keyword, emoji in SUBJECT_EMOJIS.items():
        if keyword in lowered:
            return emoji
    return DEFAULT_SUBJECT_EMOJI


# Authentication method constants
CONF_MITID_USERNAME = "mitid_username"
CONF_MITID_PASSWORD = "mitid_password"  # Optional, for TOKEN method
CONF_MITID_TOKEN = "mitid_token"  # Optional, for TOKEN method
CONF_AUTH_METHOD = "auth_method"
CONF_MITID_IDENTITY = (
    "mitid_identity"  # Optional, for multiple identity selection (1-based index)
)
CONF_MITID_USE_TOKEN = "mitid_use_token"
CONF_MITID_PRIVATE_ORGANISATION = "mitid_private_organisation"
AUTH_METHOD_APP = "APP"
AUTH_METHOD_TOKEN = "TOKEN"

# Token storage keys
CONF_ACCESS_TOKEN = "access_token"
CONF_REFRESH_TOKEN = "refresh_token"
CONF_TOKEN_EXPIRES_AT = "token_expires_at"

# Number of days ahead to fetch planned presence (komme/gå) for.
PRESENCE_TEMPLATE_DAYS = 14
