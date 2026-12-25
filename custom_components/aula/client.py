import logging
import requests
import datetime
import pytz
import asyncio
import threading
import datetime
import base64
import urllib.parse
import html
import uuid
from bs4 import BeautifulSoup, CData, Comment, Declaration, Doctype, ProcessingInstruction
import json, re
from .const import (
    PRESENCE_TEMPLATE_DAYS,
    API,
    API_VERSION,
    MIN_UDDANNELSE_API,
    MEEBOOK_API,
    SYSTEMATIC_API,
    EASYIQ_API,
    EASYIQ_SKOLEPORTAL_API,
    SKOLEMAD_API,
    SKOLEMAD_WIDGET,
    DOCENDO_API,
    MEETING_TYPES,
    MEETINGS_DAYS_AHEAD,
    MEETINGS_REFRESH_MINUTES,
    CALENDAR_MAX_SPAN_DAYS,
)
from homeassistant.exceptions import ConfigEntryNotReady, ConfigEntryAuthFailed
from homeassistant.components.calendar import CalendarEvent
from homeassistant.util import dt as dt_util
from .aula_login_client.client import AulaLoginClient
from .aula_login_client.exceptions import AulaAuthenticationError, NetworkError

_LOGGER = logging.getLogger(__name__)

# Widgets that can mint a token for the Min Uddannelse "opgaveliste" endpoint,
# in order of preference. 0030 is the dedicated "MU Opgaver" widget; 0023
# ("MinUddannelse - SSO") is accepted by the same endpoint and is available at
# schools that do not expose 0030 to guardians.
MU_OPGAVER_WIDGETS = ("0030", "0023")

# Widgets that can mint a token for the Min Uddannelse "ugebrev" endpoint,
# in order of preference. 0029 is the dedicated "Ugenoter" widget; 0023
# ("MinUddannelse - SSO") is accepted by the same endpoint and is available at
# schools that do not expose 0029 to guardians.
MU_UGEPLAN_WIDGETS = ("0029", "0023")

# Widgets that can mint a token for the EasyIQ Ugeplan endpoint,
# in order of preference.
EASYIQ_WIDGETS = ("0001", "0128", "00142", "0142")

# Widget that mints a token for the Docendo weekplan endpoint.
DOCENDO_WIDGET = "0057"
# Weekplans change rarely, so Docendo is not asked on every 5-minute update.
DOCENDO_REFRESH_MINUTES = 30
DOCENDO_DEFAULT_LESSON_MINUTES = 45

DANISH_WEEKDAYS = ("mandag", "tirsdag", "onsdag", "torsdag", "fredag", "lørdag", "søndag")



def _hhmm(value):
    """Convert 'HH:MM:SS' to 'HH:MM'; leave anything else untouched."""
    if isinstance(value, str) and len(value) == 8 and value.count(":") == 2:
        return None if value == "23:59:00" else value[:5]
    return value


def presence_template_day(day):
    """Flatten one Aula presence day template (komme/gå plan) to sensor-friendly data."""
    return {
        "date": day.get("byDate"),
        "activityType": day.get("activityType"),
        "entryTime": _hhmm(day.get("entryTime")),
        "exitTime": _hhmm(day.get("exitTime")),
        "exitWith": day.get("exitWith"),
        "comment": day.get("comment"),
        "spareTimeActivity": day.get("spareTimeActivity"),
        "selfDeciderStartTime": _hhmm(day.get("selfDeciderStartTime")),
        "selfDeciderEndTime": _hhmm(day.get("selfDeciderEndTime")),
        "isOnVacation": day.get("isOnVacation", False),
    }

def decode_mu_deeplink(url):
    """Return the MinUddannelse page URL embedded in an opgave "url" field.

    Min Uddannelse returns a redirect wrapper whose last path segment is the
    base64 of the (url-encoded) real page URL. That redirect only works inside
    an authenticated browser session, so linking to the decoded URL directly
    gives a link that works from a dashboard. Returns None if it cannot be
    decoded.
    """
    if not url:
        return None
    try:
        encoded = url.rsplit("/", 1)[-1]
        encoded = encoded + "=" * (-len(encoded) % 4)
        decoded = urllib.parse.unquote(base64.b64decode(encoded).decode("utf-8"))
        return decoded or None
    except Exception:
        _LOGGER.debug("Could not decode Min Uddannelse deep link: " + str(url))
        return None


def calendar_date_chunks(start, days, max_span=CALENDAR_MAX_SPAN_DAYS):
    """Split ``days`` from ``start`` into (start, end) date pairs Aula accepts."""
    chunks = []
    end = start + datetime.timedelta(days=days)
    while start < end:
        chunk_end = min(start + datetime.timedelta(days=max_span), end)
        chunks.append((start, chunk_end))
        start = chunk_end
    return chunks


def mu_opgave_content(opgave):
    """Return supported text content as HTML, or an empty string."""
    content = opgave.get("indhold")
    if not content or opgave.get("indholdsType", "text") != "text":
        return ""
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except json.JSONDecodeError:
            _LOGGER.warning("Could not decode Min Uddannelse assignment content as JSON")
            return ""
    if not isinstance(content, dict) or not isinstance(content.get("text"), str):
        _LOGGER.warning("Unexpected Min Uddannelse assignment content format")
        return ""
    return content["text"] if content["text"].strip() else ""


def skolemad_week_start(now):
    """Return local midnight on the Monday of the week containing `now`."""
    return (now - datetime.timedelta(days=now.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )


def parse_skolemad_wallets(data):
    """Parse a Pay4it AulaSchoolInfoV2 response into {first_name: {date: dish|None}}.

    Each wallet is one child: {"Name": "Full Name", "Dates": {"YYYY-MM-DDT..": [dish, ...]}}.
    An empty dish list means nothing is ordered that day (None).
    """
    result = {}
    for wallet in (data or {}).get("Wallets") or []:
        name = str(wallet.get("Name") or "").split()
        if not name:
            continue
        days = {}
        for date_str, dishes in sorted((wallet.get("Dates") or {}).items()):
            days[date_str[:10]] = "; ".join(dishes) if dishes else None
        result[name[0]] = days
    return result


def mu_opgaver_data(opgaver, child_name):
    """Return automation-friendly assignments for one child's full name."""
    result = []
    for opgave in opgaver:
        if opgave.get("kuvertnavn", "").split() != child_name.split():
            continue
        content = mu_opgave_content(opgave)
        soup = BeautifulSoup(content, "html.parser")
        for tag in soup(["script", "style"]):
            tag.decompose()
        result.append({
            "id": opgave.get("id"),
            "titel": opgave["title"],
            "dato": opgave.get("afleveringsdato"),
            "ugedag": opgave.get("ugedag"),
            "fag": [
                hold.get("fagNavn") or hold.get("navn", "")
                for hold in opgave.get("hold", [])
            ],
            "indhold": soup.get_text(" ", strip=True),
        })
    return result


def format_mu_opgaver(opgaver, first_name):
    """Render one child's opgaver as the HTML used for the sensor attribute."""
    _ugep = ""
    for opgave in opgaver:
        if opgave["kuvertnavn"].split()[0] != first_name:
            continue
        title = opgave["title"]
        link = decode_mu_deeplink(opgave.get("url") or "")
        if link:
            title = '<a href="' + link + '" target="_blank">' + title + "</a>"
        _ugep = _ugep + "<h2>" + title + "</h2>"
        _ugep = _ugep + "<h3>" + opgave["kuvertnavn"] + "</h3>"
        _ugep = _ugep + "Ugedag: " + opgave["ugedag"] + "<br>"
        _ugep = _ugep + "Type: " + opgave["opgaveType"] + "<br>"
        status = "✅ Færdig" if opgave.get("erFaerdig") else "⬜ Ikke færdig"
        _ugep = _ugep + "Status: " + status + "<br>"
        for hold in opgave["hold"]:
            _ugep = _ugep + "Hold: " + hold["navn"] + "<br>"
        try:
            _ugep = _ugep + "Forløb: " + opgave["forloeb"]["navn"]
        except (KeyError, TypeError):
            _LOGGER.debug("Did not find forloeb key: " + str(opgave))
        content = mu_opgave_content(opgave)
        if content:
            _ugep = _ugep + "<br>" + content + "<br>"
    return _ugep


def extract_ugeplan_title(description):
    if not description:
        return ""
    soup = BeautifulSoup(description, "html.parser")
    for tag in soup.find_all(["h1", "h2", "h3"]):
        title = tag.get_text(" ", strip=True)
        if title:
            return html.unescape(title).strip()
    return ""


def extract_ugeplan_notice_title(description):
    title = extract_ugeplan_title(description)
    if title:
        return title
    text = BeautifulSoup(description or "", "html.parser").get_text("\n")
    return next((line.strip() for line in text.splitlines() if line.strip()), "")


WIDGET_TOKEN_EXPIRY_LEEWAY = 60  # seconds before JWT exp to treat as expired


def _jwt_payload(jwt):
    """Return the decoded JSON payload dict of a JWT without verifying it, or None."""
    if not isinstance(jwt, str):
        return None
    raw = jwt.removeprefix("Bearer ").strip()
    parts = raw.split(".")
    if len(parts) < 2:
        return None
    try:
        payload = parts[1]
        payload = payload + "=" * (-len(payload) % 4)
        decoded = json.loads(base64.urlsafe_b64decode(payload))
    except (IndexError, ValueError, AttributeError, TypeError):
        return None
    return decoded if isinstance(decoded, dict) else None


def jwt_subject(jwt):
    """Return the "sub" claim of a JWT without verifying it, or None."""
    payload = _jwt_payload(jwt)
    sub = payload.get("sub") if payload else None
    return sub if isinstance(sub, str) and sub else None


def jwt_expiration(jwt):
    """Return the "exp" claim of a JWT as a float Unix timestamp, or None."""
    payload = _jwt_payload(jwt)
    if not payload:
        return None
    exp = payload.get("exp")
    if isinstance(exp, bool) or not isinstance(exp, (int, float)):
        return None
    return float(exp)


def is_jwt_expired(jwt, now=None, leeway=WIDGET_TOKEN_EXPIRY_LEEWAY):
    """Return True if a JWT has an 'exp' claim that is expired or within leeway seconds.

    Tokens without a numeric 'exp' claim return False so non-JWT tokens keep working.
    """
    exp = jwt_expiration(jwt)
    if exp is None:
        return False
    if now is None:
        now = dt_util.utcnow().timestamp()
    return exp <= now + leeway


DOCENDO_LESSON_FIELDS = (
    ("description", None),
    ("learningGoal", "Læringsmål"),
    ("notesForStudents", "Elevforberedelse"),
)

# Tags and attributes kept when third-party ugeplan HTML is put in a sensor
# attribute, which dashboards may render without sanitizing it.
SAFE_HTML_TAGS = {"p", "br", "b", "strong", "i", "em", "u", "ul", "ol", "li", "h2", "h3", "h4", "a", "span", "div"}
SAFE_HTML_ATTRS = {"a": {"href"}}


def sanitize_html(value):
    """Return third-party HTML reduced to a small allowlist of tags and attributes."""
    if not isinstance(value, str) or not value.strip():
        return ""
    soup = BeautifulSoup(value, "html.parser")
    # Browsers can end comments and CDATA early, turning their content into markup.
    for node in soup.find_all(string=lambda s: isinstance(s, (Comment, CData, Declaration, Doctype, ProcessingInstruction))):
        node.extract()
    for tag in soup.find_all(True):
        if tag.decomposed:
            continue
        if tag.name in ("script", "style", "iframe", "object", "embed"):
            tag.decompose()
            continue
        if tag.name not in SAFE_HTML_TAGS:
            tag.unwrap()
            continue
        allowed = SAFE_HTML_ATTRS.get(tag.name, set())
        for attr in list(tag.attrs):
            if attr not in allowed:
                del tag.attrs[attr]
        href = tag.get("href")
        if href and not href.lower().startswith(("https://", "http://")):
            del tag.attrs["href"]
    return str(soup)


def text_field(item, key):
    """Return a string field of a Docendo object, or "" if missing or not a string."""
    value = item.get(key)
    return value.strip() if isinstance(value, str) else ""


def parse_docendo_payload(payload):
    """Return the weekplans of a Docendo response, or raise ValueError.

    The error describes only the shape of the payload, never its content, as
    the content holds class names and teachers' notes.
    """
    data = payload.get("data") if isinstance(payload, dict) else None
    plans = data.get("weekPlans") if isinstance(data, dict) else None
    if not isinstance(plans, list):
        keys = sorted(payload)[:10] if isinstance(payload, dict) else []
        raise ValueError(
            f"unexpected Docendo payload: {type(payload).__name__} with keys {keys}, "
            f"data is {type(data).__name__}, weekPlans is {type(plans).__name__}"
        )
    return [plan for plan in plans if isinstance(plan, dict)]


def child_first_name(child):
    """Return the key the ugeplan attributes use for a child: the first name, or the id."""
    parts = (child.get("name") or "").split()
    return parts[0] if parts else str(child.get("id"))


def docendo_plans_for_child(plans, class_name):
    """Return (plans, matched) for one child's class.

    Docendo returns the plans for all of the guardian's children in one call,
    named after the class (e.g. "4I"). Aula exposes the child's class as
    institutionProfile.metadata. Names are compared ignoring case, whitespace
    and punctuation, so "4.I" and "4 i" match "4I". If nothing matches, or the
    class name is empty, all plans are returned with matched=False and the
    caller decides whether to use them.
    """

    def normalize(name):
        return re.sub(r"[\W_]", "", name if isinstance(name, str) else "").lower()

    wanted = normalize(class_name)
    if wanted:
        matched = [p for p in plans if normalize(p.get("name")) == wanted]
        if matched:
            return matched, True
    return plans, False


def docendo_lessons(plan):
    """Return (event, start, end) for the lessons of a weekplan, sorted by start.

    Only lessons with text and a valid start are kept. A missing or invalid end
    (not after the start) becomes DOCENDO_DEFAULT_LESSON_MINUTES after the start,
    as Home Assistant rejects calendar events without a duration.
    """
    lessons = []
    events = plan.get("events")
    for ev in events if isinstance(events, list) else []:
        if not isinstance(ev, dict) or not any(text_field(ev, key) for key, _ in DOCENDO_LESSON_FIELDS):
            continue
        start = parse_docendo_time(ev.get("startTime"))
        if start is None:
            continue
        end = parse_docendo_time(ev.get("endTime"))
        if end is None or end <= start:
            end = start + datetime.timedelta(minutes=DOCENDO_DEFAULT_LESSON_MINUTES)
        lessons.append((ev, start, end))
    return sorted(lessons, key=lambda lesson: lesson[1])


def parse_docendo_time(value):
    """Parse a Docendo timestamp (UTC; naive values are taken as UTC) into local time, or None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = dt_util.parse_datetime(value)
    except (TypeError, ValueError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_util.UTC)
    return dt_util.as_local(parsed)


def html_to_text(value):
    """Return the plain text of an HTML fragment, or "" for empty or non-string input."""
    if not isinstance(value, str) or not value.strip():
        return ""
    return BeautifulSoup(value, "html.parser").get_text("\n").strip()


def format_docendo_weekplans(plans):
    """Render Docendo weekplans as the HTML used for the sensor attribute."""
    _ugep = ""
    for plan in plans:
        _ugep += "<h2>Ugeplan for " + html.escape(text_field(plan, "name")) + "</h2>"
        _ugep += sanitize_html(plan.get("note"))
        current_day = None
        for ev, start, end in docendo_lessons(plan):
            if start.date() != current_day:
                current_day = start.date()
                _ugep += f"<h3>{DANISH_WEEKDAYS[start.weekday()]} {start.day}/{start.month}</h3>"
            _ugep += "<b>" + html.escape(text_field(ev, "title")) + "</b> "
            _ugep += start.strftime("%H:%M") + "-" + end.strftime("%H:%M") + "<br>"
            for key, label in DOCENDO_LESSON_FIELDS:
                content = sanitize_html(ev.get(key))
                if content:
                    _ugep += ("<i>" + label + ":</i> " if label else "") + content
            _ugep += "<br>"
    return _ugep


def easyiq_event_end(start_dt, end_dt):
    """Return a usable end for a timed EasyIQ event.

    A missing end, or one that is not after the start, becomes one hour after the
    start: Home Assistant rejects calendar events with a negative duration, which
    would otherwise fail the whole config entry setup.
    """
    if end_dt is None or end_dt <= start_dt:
        return start_dt + datetime.timedelta(hours=1)
    return end_dt


def docendo_calendar_events(plans):
    """Return the lessons of Docendo weekplans as calendar events."""
    events = []
    for plan in plans:
        for ev, start, end in docendo_lessons(plan):
            summary = text_field(ev, "title") or "Ugeplan"
            if len(plans) > 1:
                summary += " (" + text_field(plan, "name") + ")"
            description = ""
            for key, label in DOCENDO_LESSON_FIELDS:
                text = html_to_text(ev.get(key))
                if text and label:
                    text = label + ": " + text
                if text:
                    description = (description + "\n\n" if description else "") + text
            events.append(
                CalendarEvent(
                    summary=summary,
                    start=start,
                    end=end,
                    description=description or None,
                )
            )
    return events


def parse_easyiq_weekly_letter(payload):
    """Return (html, text) for EasyIQ SkolePortal's "Generelt om ugen" weekly letter.

    The payload comes from GET /Calendar/WeekPlan. Its shape is
    {"Show", "Text", "IsVisible", "Beskrivelse", "WeekPlans": [{"ActivityName", "Text",
    "IsVisible", "Beskrivelse"}, ...]}. Text is HTML. Only visible, non-empty texts are used.
    Returns (None, None) when there is no letter.
    """
    if not isinstance(payload, dict):
        return None, None
    parts = []

    def _add(item):
        if not isinstance(item, dict):
            return
        visible = item.get("IsVisible", True)
        if isinstance(visible, str):
            visible = visible.strip().lower() in ("true", "1", "yes")
        text = sanitize_html((item.get("Text") or "").strip())
        if visible and text:
            parts.append(text)

    _add(payload)
    for week_plan in payload.get("WeekPlans") or []:
        _add(week_plan)
    if not parts:
        return None, None
    plain = []
    for part in parts:
        soup = BeautifulSoup(part, "html.parser")
        for br in soup.find_all("br"):
            br.replace_with("\n")
        lines = [p.get_text().replace("\xa0", " ").strip() for p in soup.find_all(["p", "li", "div"])] or [
            soup.get_text().replace("\xa0", " ").strip()
        ]
        plain.append("\n".join(line for line in lines if line))
    return "".join(parts), "\n\n".join(p for p in plain if p) or None


def is_ugeplan_all_day(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes")
    return value == 1


class Client:
    huskeliste = {}
    presence = {}
    ugep_attr = {}
    ugepnext_attr = {}
    ugep_events = {}
    mu_opgaver_attr = {}
    mu_opgaver_next_attr = {}
    skolemad_attr = {}
    widgets = {}
    tokens = {}

    def __init__(
        self,
        mitid_username,
        auth_method="APP",
        mitid_password=None,
        mitid_token=None,
        schoolschedule=True,
        ugeplan=True,
        mu_opgaver=True,
        stored_tokens=None,
        unread_messages=0,
        mitid_identity=1,
        hass=None,
        config_entry=None,
        meetings=False,
    ):
        self._mitid_username = mitid_username
        self._auth_method = auth_method
        self._mitid_password = mitid_password
        self._mitid_token = mitid_token
        self._mitid_identity = mitid_identity

        self._birthday_cache = {}
        self._birthday_cache_time = {}

        # Store Home Assistant references for token persistence
        self._hass = hass
        self._config_entry = config_entry

        # Initialize AulaLoginClient
        self._aula_client = AulaLoginClient(
            mitid_username=mitid_username,
            mitid_password=mitid_password,
            mitid_token=mitid_token,
            auth_method=auth_method,
            verbose=False,
            debug=False,
        )

        # Set up identity selector callback
        def identity_selector(identity_names):
            """Select identity based on configured preference."""
            if self._mitid_identity <= len(identity_names):
                _LOGGER.info(
                    f"Auto-selecting identity {self._mitid_identity}: {identity_names[self._mitid_identity-1]}"
                )
                return str(self._mitid_identity)
            else:
                _LOGGER.warning(
                    f"Configured identity {self._mitid_identity} not available, using first identity"
                )
                return "1"

        self._aula_client.identity_selector = identity_selector

        # Feature flags
        self._schoolschedule = schoolschedule
        self._ugeplan = ugeplan
        self._mu_opgaver = mu_opgaver
        self._meetings = meetings

        # Meetings (samtaler) found in Aula's calendar, refreshed every
        # MEETINGS_REFRESH_MINUTES rather than on every 5-minute update.
        self.meetings = []
        self._meetings_fetched_at = None

        # Docendo weekplans per week, as (fetched_at, plans), refreshed every
        # DOCENDO_REFRESH_MINUTES. A dedicated session keeps Aula's cookies
        # away from Docendo. tests/test_docendo.py (make_client) mirrors these.
        self._docendo_cache = {}
        self._docendo_session = requests.Session()
        self._docendo_children = set()
        self._docendo_failing = False

        # Token storage
        self._tokens = stored_tokens or {}

        # Token refresh lock to prevent concurrent refresh attempts
        self._token_refresh_lock = threading.Lock()

        # HTTP session
        self._session = None
        self.unread_messages = unread_messages
        self.easyiq_login_ids = {}
        self._mu_session = requests.Session()
        self.mu_opgaver_data_attr = {}
        self.mu_opgaver_next_data_attr = {}
        self._skolemad_fetched = None

    def _get_mu_web_opgaver(self, pupil_id, week):
        """Read the entire ISO week's descriptions, without a weekday filter."""
        with self._mu_session.get(
            "https://www.minuddannelse.net/api/forloebsafvikling/opgaver/getOpgaveliste",
            params={"tidspunkt": week, "elevId": pupil_id},
            headers={
                "Accept": "application/json",
                "X-Requested-With": "XMLHttpRequest",
            },
            timeout=20,
            allow_redirects=False,
        ) as response:
            if response.status_code in (301, 302, 303, 307, 308, 401, 403):
                return None
            response.raise_for_status()
            if response.text.strip().strip('"') == "Unauthorized":
                return None
            if response.text.lstrip().lower().startswith(("<!doctype html", "<html")):
                return None
            data = response.json()
            if not isinstance(data, dict) or not isinstance(data.get("opgaver"), list):
                raise ValueError("Unexpected MU web assignment response")
            if not all(isinstance(item, dict) for item in data["opgaver"]):
                raise ValueError("Unexpected MU web assignment item")
            return data["opgaver"]

    def _open_mu_web_session(self, login_url, widget, guardian):
        """Exchange the widget token for cookies without forwarding credentials."""
        token = self.get_token(widget)
        if not token:
            raise ValueError("No MU widget token available")
        params = {
            "assuranceLevel": "2",
            "childFilter": ",".join(self._childuserids),
            "isMobileApp": "false",
            "placement": "narrow",
            "sessionUUID": guardian,
            "userProfile": "guardian",
        }
        url = login_url
        for hop in range(7):
            parsed = urllib.parse.urlsplit(url)
            valid_host = parsed.hostname in (
                "api.minuddannelse.net",
                "www.minuddannelse.net",
                "minuddannelse.net",
            )
            if (
                parsed.scheme != "https"
                or not valid_host
                or parsed.port not in (None, 443)
                or parsed.username is not None
                or parsed.password is not None
            ):
                raise ValueError("Unexpected MU login redirect destination")
            with self._mu_session.get(
                url,
                params=params if hop == 0 else None,
                headers={"Authorization": token} if hop == 0 else {},
                timeout=20,
                allow_redirects=False,
            ) as response:
                if response.status_code in (301, 302, 303, 307, 308):
                    location = response.headers.get("Location")
                    if not location:
                        raise ValueError("MU login redirect has no destination")
                    url = urllib.parse.urljoin(response.url, location)
                    continue
                response.raise_for_status()
                if response.status_code != 200:
                    raise ValueError("Unexpected MU login response")
                return
        raise ValueError("Too many MU login redirects")

    def _enrich_mu_opgaver(self, opgaver, week, widget, guardian):
        """Add web descriptions by pupil and assignment ID, keeping widget metadata."""
        pupils = {}
        for opgave in opgaver:
            redirect_url = opgave.get("url")
            if not isinstance(redirect_url, str):
                continue
            redirect = urllib.parse.urlsplit(redirect_url)
            if (
                redirect.scheme != "https"
                or redirect.netloc != "api.minuddannelse.net"
                or not redirect.path.startswith("/aula/redirect/")
                or redirect.query
                or redirect.fragment
            ):
                continue
            target = decode_mu_deeplink(redirect_url)
            if not target:
                continue
            parsed = urllib.parse.urlsplit(target)
            match = re.fullmatch(r"/Node/minuge/([0-9]+)/?", parsed.path)
            if (
                parsed.scheme != "https"
                or parsed.netloc != "www.minuddannelse.net"
                or not match
            ):
                continue
            pupil_id = match.group(1)
            if pupil_id not in pupils:
                pupils[pupil_id] = (redirect_url, [])
            pupils[pupil_id][1].append(opgave)

        if opgaver and not pupils:
            _LOGGER.warning(
                "MU assignment descriptions unavailable: no supported pupil links"
            )
            return

        login_attempted = False
        for pupil_id, (login_url, assignments) in pupils.items():
            stage = "reading web assignments"
            try:
                details = self._get_mu_web_opgaver(pupil_id, week)
                if details is None and not login_attempted:
                    login_attempted = True
                    stage = "opening MU SSO session"
                    self._open_mu_web_session(login_url, widget, guardian)
                    stage = "reading web assignments after SSO"
                    details = self._get_mu_web_opgaver(pupil_id, week)
                if details is None:
                    raise ValueError("MU web session is not authenticated")
                by_id = {
                    item["id"].replace("-", "").lower(): item
                    for item in details
                    if isinstance(item.get("id"), str)
                }
                matched = 0
                for assignment in assignments:
                    assignment_id = assignment.get("id")
                    if not isinstance(assignment_id, str):
                        continue
                    detail = by_id.get(assignment_id.replace("-", "").lower())
                    if detail is None or "indhold" not in detail:
                        continue
                    assignment["indhold"] = detail["indhold"]
                    assignment["indholdsType"] = detail.get("indholdsType", "text")
                    matched += 1
                if matched < len(assignments):
                    _LOGGER.warning(
                        "MU descriptions matched %s of %s assignments for one pupil (%s)",
                        matched,
                        len(assignments),
                        week,
                    )
                else:
                    _LOGGER.debug(
                        "MU descriptions matched %s assignments (%s)", matched, week
                    )
            except (requests.RequestException, ValueError) as err:
                # Request exceptions may contain credential-bearing redirect URLs.
                _LOGGER.warning(
                    "Could not fetch MU assignment descriptions (%s, %s, %s); "
                    "keeping assignment metadata",
                    week,
                    stage,
                    type(err).__name__,
                )

    def _get_access_token_param(self):
        if self._tokens and "access_token" in self._tokens:
            return "&access_token=" + self._tokens["access_token"]
        return ""

    def _get_csrf_token(self):
        """Get CSRF token from session cookies, or None if not available."""
        cookies = self._session.cookies.get_dict()
        return cookies.get("Csrfp-Token")

    def custom_api_call(self, uri, post_data):
        csrf_token = self._get_csrf_token()
        headers = {"content-type": "application/json"}
        if csrf_token:
            headers["csrfp-token"] = csrf_token
        _LOGGER.debug("custom_api_call: Making API call to " + self.apiurl + uri)
        if post_data == 0:
            response = self._session.get(
                self.apiurl + uri + self._get_access_token_param(),
                headers=headers,
                verify=True,
            )
        else:
            try:
                # Check if post_data is valid JSON
                json.loads(post_data)
            except json.JSONDecodeError as e:
                _LOGGER.error("Invalid json supplied as post_data")
                error_msg = {"result": "Fail - invalid json supplied as post_data"}
                return error_msg
            _LOGGER.debug("custom_api_call: post_data:" + post_data)
            response = self._session.post(
                self.apiurl + uri + self._get_access_token_param(),
                headers=headers,
                json=json.loads(post_data),
                verify=True,
            )
        _LOGGER.debug(response.text)
        try:
            res = response.json()
        except:
            res = {"raw_response": response.text}
        return res

    def _persist_tokens(self):
        """Persist the current token set to the config entry.

        Called from executor threads; hops to the event loop because
        async_update_entry is a callback. Best effort - a failure here does not
        invalidate the token that was just obtained.
        """
        if not (self._hass and self._config_entry):
            return

        # Local import: __init__ imports this module at load time.
        from . import async_update_tokens

        try:
            asyncio.run_coroutine_threadsafe(
                async_update_tokens(
                    self._hass, self._config_entry, dict(self._tokens)
                ),
                self._hass.loop,
            ).result(timeout=5)
        except Exception as err:
            _LOGGER.warning("Failed to persist renewed Aula tokens: %s", err)

    def login(self, force_refresh=False):
        """Authenticate with Aula using MitID OAuth 2.0 flow."""
        _LOGGER.info("Starting MitID authentication")

        try:
            # Check if we have valid stored tokens
            if self._tokens:
                self._aula_client.tokens = self._tokens
                token_check = self._aula_client.check_token_expiration()

                # Log token status
                expires_in = token_check.get("expires_in", 0)
                if expires_in > 0:
                    hours = int(expires_in // 3600)
                    minutes = int((expires_in % 3600) // 60)
                    _LOGGER.info(f"Token expires in {hours}h {minutes}m ({int(expires_in)}s)")
                else:
                    _LOGGER.info(f"Token status: {token_check.get('reason', 'unknown')}")

                # If token looks valid and not forced to refresh, try to use it
                if token_check.get("valid", False) and not force_refresh:
                    _LOGGER.info("Using valid stored tokens")
                    self._apply_token_to_session(self._tokens["access_token"])
                    try:
                        return self._verify_api_access()
                    except (ConfigEntryNotReady, Exception) as e:
                        _LOGGER.warning(
                            f"Stored token rejected by API: {e}. Attempting refresh."
                        )

                # If we are here, token is expired, rejected, or force_refresh requested.
                _LOGGER.info("Attempting to refresh token")
                if self._aula_client.renew_access_token():
                    # Update local tokens
                    self._tokens = self._aula_client.tokens
                    self._apply_token_to_session(self._tokens["access_token"])
                    _LOGGER.info("Token refreshed successfully")

                    # The server rotates the refresh token on every renewal, so
                    # write the new set back to the config entry.
                    self._persist_tokens()

                    return self._verify_api_access()
                else:
                    _LOGGER.warning("Token refresh failed.")
                    raise ConfigEntryAuthFailed("Token expired and refresh failed")

            # Need fresh authentication
            _LOGGER.info("Performing fresh MitID authentication")
            auth_result = self._aula_client.authenticate()

            if not auth_result.get("success", False):
                error_msg = auth_result.get("error", "Unknown authentication error")
                _LOGGER.error(f"MitID authentication failed: {error_msg}")
                raise ConfigEntryNotReady(f"MitID authentication failed: {error_msg}")

            # Store new tokens
            self._tokens = auth_result["tokens"]
            self._apply_token_to_session(self._tokens["access_token"])
            self._persist_tokens()

            # Verify API access
            return self._verify_api_access()

        except ConfigEntryAuthFailed:
            raise
        except NetworkError as e:
            # Not an auth failure: keep the tokens and let Home Assistant retry.
            _LOGGER.warning(f"Aula login server unreachable: {e}")
            raise ConfigEntryNotReady(f"Aula login server unreachable: {e}") from e
        except Exception as e:
            _LOGGER.error(f"Login failed: {str(e)}")
            raise ConfigEntryNotReady(f"Login failed: {str(e)}")

    def _apply_token_to_session(self, access_token):
        """Initialize session for API calls. Token is passed as query parameter, not header."""
        if not self._session:
            self._session = requests.Session()

        # Don't set Authorization header - Aula API expects token as query parameter
        # Setting both causes 400 Bad Request errors
        self._session.headers.update(
            {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:109.0) Gecko/20100101 Firefox/115.0",
            }
        )

    def _verify_api_access(self):
        """Verify API access with current token."""
        # Find the API url in case of a version change
        self.apiurl = API + API_VERSION
        apiver = int(API_VERSION)
        api_success = False
        max_version_attempts = 20  # Prevent infinite loop

        while not api_success and apiver < int(API_VERSION) + max_version_attempts:
            _LOGGER.debug("Trying API at " + self.apiurl)
            try:
                ver = self._session.get(
                    self.apiurl
                    + "?method=profiles.getProfilesByLogin"
                    + self._get_access_token_param(),
                    verify=True,
                )

                if ver.status_code == 410:
                    _LOGGER.debug(
                        "API was expected at "
                        + self.apiurl
                        + " but responded with HTTP 410. The integration will automatically try a newer version and everything may work fine."
                    )
                    apiver += 1
                    self.apiurl = API + str(apiver)
                elif ver.status_code == 403:
                    msg = "Access to Aula API was denied. Token may be invalid or expired."
                    _LOGGER.error(msg)
                    raise ConfigEntryNotReady(msg)
                elif ver.status_code == 400:
                    # Bad request - log details and raise error (don't increment version)
                    _LOGGER.error(f"API returned 400 Bad Request. Response: {ver.text[:500]}")
                    raise ConfigEntryNotReady("API returned 400 Bad Request - check token format")
                elif ver.status_code == 200:
                    ver_json = ver.json()
                    ver_data = ver_json.get("data") if ver_json else None
                    if not ver_data or "profiles" not in ver_data:
                        raise ConfigEntryNotReady("API returned 200 but no profile data")
                    self._profiles = ver_data["profiles"]
                    api_success = True
                else:
                    _LOGGER.error(f"Unexpected API response: {ver.status_code}")
                    raise ConfigEntryNotReady(f"Unexpected API response: {ver.status_code}")
            except Exception as e:
                _LOGGER.error(f"API verification error: {str(e)}")
                raise

        _LOGGER.debug("Found API on " + self.apiurl)

        # Get profile context
        profile_context_response = self._session.get(
            self.apiurl
            + "?method=profiles.getProfileContext&portalrole=guardian"
            + self._get_access_token_param(),
            verify=True,
        ).json()
        profile_context_data = profile_context_response.get("data") if profile_context_response else None
        if not profile_context_data:
            raise ConfigEntryNotReady("Could not get profile context - API returned no data")
        self._profilecontext = profile_context_data.get("institutionProfile", {}).get("relations", [])

        _LOGGER.info("MitID authentication successful")
        _LOGGER.debug(
            "Config - schoolschedule: "
            + str(self._schoolschedule)
            + ", config - ugeplaner: "
            + str(self._ugeplan)
            + ", config - MU opgaver: "
            + str(self._mu_opgaver)
        )
        return True

    def _update_meetings(self):
        """Fetch meetings (samtaler) for all children, MEETINGS_DAYS_AHEAD ahead."""
        now = datetime.datetime.now(datetime.timezone.utc)
        if self._meetings_fetched_at and now - self._meetings_fetched_at < datetime.timedelta(
            minutes=MEETINGS_REFRESH_MINUTES
        ):
            return

        csrf_token = self._get_csrf_token()
        headers = {"content-type": "application/json"}
        if csrf_token:
            headers["csrfp-token"] = csrf_token

        meetings = {}
        for start, end in calendar_date_chunks(now.date(), MEETINGS_DAYS_AHEAD):
            post_data = {
                "instProfileIds": [int(childid) for childid in self._childids],
                "resourceIds": [],
                "start": start.strftime("%Y-%m-%d 00:00:00.0000+0000"),
                "end": end.strftime("%Y-%m-%d 00:00:00.0000+0000"),
            }
            try:
                res = self._session.post(
                    self.apiurl
                    + "?method=calendar.getEventsByProfileIdsAndResourceIds"
                    + self._get_access_token_param(),
                    json=post_data,
                    headers=headers,
                    verify=True,
                )
                data = res.json()
                status = data["status"]["code"]
                events = data["data"] if status == 0 else None
            except (requests.RequestException, ValueError, KeyError, TypeError) as err:
                _LOGGER.warning("Could not fetch Aula meetings: %s", err)
                return
            if events is None:
                # Keep the previous meetings rather than showing none.
                _LOGGER.warning(
                    "Aula refused the meetings request for %s to %s (status %s)",
                    start,
                    end,
                    status,
                )
                return
            for event in events:
                # A meeting spanning two chunks is returned by both.
                if event.get("type") in MEETING_TYPES:
                    meetings[event["id"]] = event

        self.meetings = list(meetings.values())
        self._meetings_fetched_at = now
        _LOGGER.debug("Found %s Aula meetings", len(self.meetings))

    def get_child_class_groups(self):
        """Return each child's main class group."""

        if not self._ensure_valid_token():
            _LOGGER.warning("Unable to retrieve Aula groups: token is not valid")
            return {}

        if not self._children:
            return {}

        params = [
            ("method", "groups.getGroupsByContext"),
        ]

        # Aula expects the institution profile ID, which is child["id"]
        for child in self._children:
            params.append(
                ("childInstitutionProfileIds[]", str(child["id"]))
            )
        if self._tokens and "access_token" in self._tokens:
            params.append(
                ("access_token", self._tokens["access_token"])
            )

        try:
            response = self._session.get(
                self.apiurl,
                params=params,
                verify=True,
            )

            response.raise_for_status()
            result = response.json()

            if result.get("status", {}).get("message") != "OK":
                _LOGGER.warning(
                    "groups.getGroupsByContext returned unexpected status: %s",
                    result.get("status"),
                )
                return {}

            contexts = result.get("data", [])

            child_groups = {}

            for child in self._children:
                child_id = child["id"]
                profile_id = child["profileId"]
                child_name = child["name"]

                institution_profile = child.get(
                    "institutionProfile", {}
                )

                class_name = institution_profile.get("metadata")

                if not class_name:
                    _LOGGER.debug(
                        "No class metadata found for %s",
                        child_name,
                    )
                    continue

                # Find this child's group context
                context = next(
                    (
                        item
                        for item in contexts
                        if item.get("profileId") == profile_id
                    ),
                    None,
                )

                if not context:
                    _LOGGER.warning(
                        "No Aula group context found for %s",
                        child_name,
                    )
                    continue

                # Match the actual class group, e.g.
                # metadata "2BA" -> group named "2BA"
                class_group = next(
                    (
                        group
                        for group in context.get("groups", [])
                        if group.get("name") == class_name
                    ),
                    None,
                )

                if not class_group:
                    _LOGGER.warning(
                        "Could not find Aula group '%s' for %s",
                        class_name,
                        child_name,
                    )
                    continue

                child_groups[child_id] = {
                    "child_name": child_name,
                    "class_name": class_name,
                    "group_id": class_group["id"],
                }

                _LOGGER.debug(
                    "Aula class group for %s: %s (%s)",
                    child_name,
                    class_name,
                    class_group["id"],
                )

            return child_groups

        except Exception as err:
            _LOGGER.warning(
                "Unable to retrieve Aula child groups: %s",
                err,
            )
            return {}

    def get_class_birthdays(self, group_id):
        """Return classmates with birthdays for an Aula class group."""

        if not group_id:
            return []

        now = datetime.datetime.now(datetime.timezone.utc)
        cached = self._birthday_cache.get(group_id)
        cached_at = self._birthday_cache_time.get(group_id)

        if cached is not None and cached_at is not None:
            if now - cached_at < datetime.timedelta(hours=24):
                _LOGGER.debug(
                    "Using cached birthday list for Aula group %s",
                    group_id,
            )
            return cached

        if not self._ensure_valid_token():
            _LOGGER.warning(
                "Unable to retrieve Aula birthdays: token is not valid"
            )
            return []

        birthdays = []
        seen_profiles = set()

        page = 1

        while page < 50:
            try:
                params = {
                    "method": "profiles.getContactlist",
                    "groupId": str(group_id),
                    "filter": "child",
                    "field": "name",
                    "page": str(page),
                    "order": "asc",
                }
                
                if self._tokens and "access_token" in self._tokens:
                    params["access_token"] = self._tokens["access_token"]

                response = self._session.get(
                    self.apiurl,
                    params=params,
                    verify=True,
                )

                response.raise_for_status()

                if response.status_code != 200:
                    _LOGGER.warning(
                        "Aula contact list failed for group %s, page %s: "
                        "HTTP %s - %s",
                        group_id,
                        page,
                        response.status_code,
                        response.text[:1000],
                    )
                    break

                result = response.json()

                if result.get("status", {}).get("message") != "OK":
                    _LOGGER.warning(
                        "profiles.getContactlist returned unexpected status "
                        "for group %s: %s",
                        group_id,
                        result.get("status"),
                    )
                    break

                contacts = result.get("data", [])

                if not contacts:
                    break

                for contact in contacts:
                    if contact.get("role") != "child":
                        continue

                    birthday = contact.get("birthday")
                    full_name = contact.get("fullName")
                    profile_id = contact.get("profileId")

                    if not birthday or not full_name:
                        continue

                    if profile_id in seen_profiles:
                        continue

                    seen_profiles.add(profile_id)

                    birthdays.append(
                        {
                            "profile_id": profile_id,
                            "name": full_name,
                            "birthday": birthday,
                        }
                    )

                page += 1

            except Exception as err:
                _LOGGER.warning(
                    "Unable to retrieve Aula contact list for group %s: %s",
                    group_id,
                    err,
                )
                break

        _LOGGER.debug(
            "Found %s classmates with birthdays in Aula group %s",
            len(birthdays),
            group_id,
        )

        self._birthday_cache[group_id] = birthdays
        self._birthday_cache_time[group_id] = now

        return birthdays

    def get_widgets(self):
        widgets_response = self._session.get(
            self.apiurl
            + "?method=profiles.getProfileContext"
            + self._get_access_token_param(),
            verify=True,
        ).json()
        widgets_data = widgets_response.get("data") if widgets_response else None
        if not widgets_data:
            _LOGGER.warning("Could not get widgets - API returned no data")
            return
        detected_widgets = widgets_data.get("pageConfiguration", {}).get("widgetConfigurations", [])
        for widget in detected_widgets:
            widgetid = str(widget["widget"]["widgetId"])
            widgetname = widget["widget"]["name"]
            self.widgets[widgetid] = widgetname
        _LOGGER.info("Widgets found: " + str(self.widgets))

    def _update_skolemad(self):
        """Read this and next week's school meal orders from Pay4it.

        Read-only: calls the same endpoint the Aula "Skolemad" widget (0118)
        uses to show orders. Throttled to one fetch per 30 minutes.
        Result: self.skolemad_attr[first_name] = {"this": {date: dish|None},
        "next": {...}}.
        """
        now = dt_util.now()
        last = self._skolemad_fetched
        if last is not None and now - last < datetime.timedelta(minutes=30):
            return
        if len(self.widgets) == 0:
            self.get_widgets()
        if SKOLEMAD_WIDGET not in self.widgets:
            return
        token = self.get_token(SKOLEMAD_WIDGET)
        if not token:
            return
        raw_token = token[len("Bearer "):] if token.startswith("Bearer ") else token
        monday = skolemad_week_start(now)
        result = {}
        for key, start in (("this", monday), ("next", monday + datetime.timedelta(weeks=1))):
            response = self._session.post(
                SKOLEMAD_API,
                json={
                    "aulaToken": raw_token,
                    "childs": list(self._childuserids),
                    "date": start.isoformat(),
                },
                headers={
                    "Accept": "application/json, text/plain, */*",
                    "Origin": "https://www.aula.dk",
                    "Referer": "https://www.aula.dk/",
                },
                timeout=20,
                verify=True,
            )
            if response.status_code != 200:
                _LOGGER.warning(
                    f"Skolemad: HTTP {response.status_code} for week of {start.date()}"
                )
                return
            for first_name, days in parse_skolemad_wallets(response.json()).items():
                result.setdefault(first_name, {"this": {}, "next": {}})[key] = days
        self.skolemad_attr = result
        self._skolemad_fetched = now
        _LOGGER.debug(f"Skolemad: updated orders for {', '.join(result) or 'no children'}")

    def _fetch_widget_token(self, widgetid):
        """Request a widget token from Aula.

        Returns (token, unauthorized) where token is 'Bearer <token>' or None,
        and unauthorized is True when Aula rejected the request with 401/403.
        """
        _LOGGER.debug("Requesting new token for widget " + widgetid)
        try:
            response = self._session.get(
                self.apiurl
                + "?method=aulaToken.getAulaToken&widgetId="
                + widgetid
                + self._get_access_token_param(),
                verify=True,
            )
            status_code = getattr(response, "status_code", 200)
            if status_code in (401, 403):
                _LOGGER.debug(
                    "Token request for widget %s was rejected (HTTP %s)",
                    widgetid,
                    status_code,
                )
                return None, True
            token_response = response.json()
        except (requests.RequestException, ValueError) as err:
            _LOGGER.warning("Could not get token for widget %s: %s", widgetid, err)
            return None, False

        self._bearertoken = (
            token_response.get("data") if isinstance(token_response, dict) else None
        )
        if not self._bearertoken:
            _LOGGER.warning(f"Could not get token for widget {widgetid}")
            return None, False

        return "Bearer " + str(self._bearertoken), False

    def _refresh_session_for_widget(self, widgetid, reason):
        """Drop cached widget tokens and force a fresh Aula session login.

        Returns True when login(force_refresh=True) succeeds, False otherwise.
        """
        _LOGGER.debug(
            "Token for widget %s %s; refreshing Aula session and retrying once",
            widgetid,
            reason,
        )
        self.tokens.clear()
        old_session = self._session
        self._session = None
        try:
            self.login(force_refresh=True)
        except Exception as login_err:
            if self._session is None:
                self._session = old_session
            _LOGGER.warning(
                "Failed to refresh Aula session for widget %s (%s): %s",
                widgetid,
                reason,
                login_err,
            )
            return False
        return True

    def get_token(self, widgetid, mock=False):
        now = dt_util.utcnow()
        if widgetid in self.tokens:
            token, timestamp = self.tokens[widgetid]
            if (
                now - timestamp < datetime.timedelta(minutes=1)
                and not is_jwt_expired(token, now=now.timestamp())
            ):
                _LOGGER.debug("Reusing existing token for widget " + widgetid)
                return token
            self.tokens.pop(widgetid, None)
        if mock:
            return "MockToken"

        token, unauthorized = self._fetch_widget_token(widgetid)
        now = dt_util.utcnow()
        expired = bool(token) and is_jwt_expired(token, now=now.timestamp())

        if unauthorized or expired:
            reason = (
                "was rejected by Aula"
                if unauthorized
                else f"is expired (exp={jwt_expiration(token)})"
            )
            if not self._refresh_session_for_widget(widgetid, reason):
                return None
            token, _ = self._fetch_widget_token(widgetid)
            if not token:
                return None
            now = dt_util.utcnow()
            if is_jwt_expired(token, now=now.timestamp()):
                _LOGGER.warning(
                    "Token for widget %s is still expired after session refresh",
                    widgetid,
                )
                return None
        elif not token:
            return None

        self.tokens[widgetid] = (token, now)
        return token

    def _get_mu_opgaver_response(self, widget, get_payload):
        """GET the MU Opgaver list. On an expired token, refresh the session and retry once."""

        def request():
            return requests.get(
                MIN_UDDANNELSE_API + get_payload,
                headers={
                    "Authorization": self.get_token(widget),
                    "accept": "application/json",
                },
                verify=True,
            )

        response = request()
        if response.status_code == 401:
            if not self._refresh_session_for_widget(
                widget, "was rejected by MU Opgaver (401)"
            ):
                return response
            response = request()
        return response

    def _docendo_failed(self, message, *args):
        """Log a Docendo failure: a warning the first time, then debug until it recovers."""
        if self._docendo_failing:
            _LOGGER.debug(message, *args)
        else:
            _LOGGER.warning(message, *args)
            self._docendo_failing = True

    def fetch_docendo_weekplans(self, week):
        """Return the Docendo weekplans for one week ("YYYY-Www"), or None.

        Plans are cached for DOCENDO_REFRESH_MINUTES, and entries older than
        14 days are dropped. When a refresh fails, the last plans fetched for
        that week are returned instead. A 401/403 drops the cached widget
        token, so the next attempt mints a new one.
        """
        now = dt_util.utcnow()
        cached = self._docendo_cache.get(week)
        if cached and now - cached[0] < datetime.timedelta(minutes=DOCENDO_REFRESH_MINUTES):
            return cached[1]

        token = self.get_token(DOCENDO_WIDGET)
        if not token:
            return cached[1] if cached else None
        jwt = token.removeprefix("Bearer ").strip()
        headers = {
            "accept": "application/json",
            # Docendo's own Aula widget sends this misspelled scheme. Switch to
            # "Bearer" if Docendo ever starts rejecting it.
            "authorization": "Baerer " + jwt,
            "origin": "https://www.aula.dk",
            "referer": "https://www.aula.dk/",
        }
        session_uuid = jwt_subject(jwt)
        if session_uuid:
            headers["aulasessionuuid"] = session_uuid
        else:
            _LOGGER.debug("Docendo token has no 'sub' claim, sending no aulasessionuuid")

        try:
            response = self._docendo_session.get(
                DOCENDO_API + "/weekplan",
                params={"currentWeekNumber": week, "userProfile": "guardian"},
                headers=headers,
                timeout=(5, 15),
                verify=True,
            )
            if response.status_code in (401, 403):
                self.tokens.pop(DOCENDO_WIDGET, None)
            response.raise_for_status()
            plans = parse_docendo_payload(response.json())
        except requests.exceptions.JSONDecodeError:
            self._docendo_failed("Docendo ugeplan for %s is not JSON (HTTP %s)", week, response.status_code)
            return cached[1] if cached else None
        except requests.RequestException as err:
            self._docendo_failed("Docendo ugeplan request for %s failed: %s", week, err)
            return cached[1] if cached else None
        except ValueError as err:
            self._docendo_failed("Could not parse Docendo ugeplan for %s: %s", week, err)
            return cached[1] if cached else None

        if self._docendo_failing:
            _LOGGER.info("Docendo ugeplan is available again")
            self._docendo_failing = False
        _LOGGER.debug("Docendo ugeplan for %s: %s", week, [text_field(p, "name") for p in plans])
        self._docendo_cache = {
            w: entry for w, entry in self._docendo_cache.items() if now - entry[0] < datetime.timedelta(days=14)
        }
        self._docendo_cache[week] = (now, plans)
        return plans

    def update_docendo_weekplans(self, thisweek, nextweek):
        """Put the Docendo weekplans for this and next week on the matching children.

        Only children whose class has a Docendo plan are written, so siblings
        whose ugeplan comes from another provider are left alone. With a single
        child, an unmatched plan is still shown. Once Docendo has written a
        child, a week that comes back without a plan for them (e.g. a holiday)
        clears that week instead of keeping last week's plan. Calendar events
        are built for both weeks and assigned in one step.
        """
        weeks = {"this": self.fetch_docendo_weekplans(thisweek), "next": self.fetch_docendo_weekplans(nextweek)}
        if weeks["this"] is None and weeks["next"] is None:
            return

        for child in self._children:
            first_name = child_first_name(child)
            class_name = (child.get("institutionProfile") or {}).get("metadata")
            events = []
            for thisnext, plans in weeks.items():
                if plans is None:
                    continue
                child_plans, matched = docendo_plans_for_child(plans, class_name)
                if child_plans and (matched or len(self._children) == 1):
                    _ugep = format_docendo_weekplans(child_plans)
                    events.extend(docendo_calendar_events(child_plans))
                    self._docendo_children.add(first_name)
                elif first_name in self._docendo_children:
                    _ugep = ""
                else:
                    _LOGGER.debug("No Docendo weekplan matches class %r for %s", class_name, first_name)
                    continue
                if thisnext == "this":
                    self.ugep_attr[first_name] = _ugep
                else:
                    self.ugepnext_attr[first_name] = _ugep
            if first_name in self._docendo_children:
                self.ugep_events[first_name] = events

    def _fetch_easyiq_skoleportal_weekplan(
        self, easyiq_widget, child_userid, first_name, guardian, target_date
    ):
        """Fetch one child's EasyIQ SkolePortal weekplan, retrying once on HTTP 401."""

        def attempt(token, csrf_token):
            easyiq_session = requests.Session()
            easyiq_headers = {
                "Authorization": token,
                "Referer": "https://skoleportal.easyiqcloud.dk/UgeplanWidget",
                "Origin": "https://skoleportal.easyiqcloud.dk",
                "X-UserProfile": "guardian",
                "X-Login": guardian,
                "X-InstitutionFilter": ",".join(self._institutionProfiles),
                "X-ChildFilter": ",".join(self._childuserids),
                "X-Child": str(child_userid),
                "X-WidgetInstanceId": str(uuid.uuid4()),
                "X-Requested-With": "XMLHttpRequest",
                "Content-Type": "application/json",
                "Accept": "application/json, text/plain, */*",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/115.0.0.0 Safari/537.36",
            }
            if csrf_token:
                easyiq_headers["csrfp-token"] = csrf_token

            result = {
                "success": False,
                "auth_response": False,
                "unauthorized": False,
                "events": [],
                "weekly_letter_html": None,
                "weekly_letter_text": None,
                "token": token,
                "csrf_token": csrf_token,
            }
            login_id = None
            activity_filter = None

            try:
                # 1. Access UgeplanWidget page to initialize session
                widget_resp = easyiq_session.get(
                    EASYIQ_SKOLEPORTAL_API + "/UgeplanWidget",
                    headers=easyiq_headers,
                    params={"token": token.removeprefix("Bearer ").strip()},
                    verify=True,
                    timeout=10,
                )
                if getattr(widget_resp, "status_code", 200) == 401:
                    result["unauthorized"] = True
                    return result

                # 2. Authenticate user to get child loginId
                auth_resp = easyiq_session.post(
                    EASYIQ_SKOLEPORTAL_API + "/Aula/AuthenticateAulaUser",
                    headers={
                        **easyiq_headers,
                        "Content-Length": "0",
                    },
                    verify=True,
                    timeout=10,
                )
                _LOGGER.debug(
                    "EasyIQ Skoleportal Auth status %s for %s: %r",
                    auth_resp.status_code,
                    first_name,
                    auth_resp.text[:500],
                )

                if auth_resp.status_code == 401:
                    result["unauthorized"] = True
                    return result

                if auth_resp.status_code == 200:
                    try:
                        auth_json = auth_resp.json()
                        if isinstance(auth_json, dict):
                            result["auth_response"] = True
                            auth_child = auth_json.get("child") or auth_json.get("Child")
                            candidate_login_id = (
                                auth_json.get("loginId")
                                or auth_json.get("LoginId")
                                or auth_json.get("id")
                                or auth_json.get("Id")
                            )
                            if auth_child and str(auth_child) != str(child_userid):
                                _LOGGER.info(
                                    "EasyIQ Ugeplan is unavailable for child %s; response belongs to child %s",
                                    child_userid,
                                    auth_child,
                                )
                            else:
                                login_id = candidate_login_id
                                if login_id:
                                    self.easyiq_login_ids[str(child_userid)] = str(login_id)
                                activity_filter = auth_json.get("activityFilter") or auth_json.get(
                                    "ActivityFilter"
                                )
                                _LOGGER.debug(
                                    "Extracted EasyIQ loginId=%s for %s (child=%s)",
                                    login_id,
                                    first_name,
                                    child_userid,
                                )
                        else:
                            _LOGGER.debug(
                                "EasyIQ Auth response is not a dict for %s: %r",
                                first_name,
                                auth_resp.text[:200],
                            )
                    except Exception as json_e:
                        _LOGGER.debug(
                            "Could not parse auth_json for %s: %s (text: %r)",
                            first_name,
                            json_e,
                            auth_resp.text[:200],
                        )

                if login_id:
                    params = {
                        "loginId": str(login_id),
                        "date": target_date,
                        "courseFilter": "-1",
                        "textFilter": "",
                        "ownWeekPlan": "false",
                    }
                    if activity_filter:
                        params["activityFilter"] = str(activity_filter)

                    events_resp = easyiq_session.get(
                        EASYIQ_SKOLEPORTAL_API + "/Calendar/CalendarGetWeekplanEvents",
                        headers=easyiq_headers,
                        params=params,
                        verify=True,
                        timeout=10,
                    )
                    _LOGGER.debug(
                        "EasyIQ Skoleportal events status %s for %s (loginId=%s): %r",
                        events_resp.status_code,
                        first_name,
                        login_id,
                        events_resp.text[:500],
                    )

                    if events_resp.status_code == 401:
                        result["unauthorized"] = True
                        return result

                    if events_resp.status_code == 200:
                        try:
                            raw_events = events_resp.json()
                            if isinstance(raw_events, list):
                                result["success"] = True
                                result["events"] = raw_events
                            elif isinstance(raw_events, dict):
                                result["success"] = True
                                result["events"] = (
                                    raw_events.get("Events")
                                    or raw_events.get("events")
                                    or raw_events.get("data")
                                    or raw_events.get("items")
                                    or raw_events.get("WeekPlan")
                                    or []
                                )
                            else:
                                _LOGGER.debug(
                                    "EasyIQ Skoleportal returned unexpected JSON type for %s: %s",
                                    first_name,
                                    type(raw_events).__name__,
                                )
                        except Exception as json_e:
                            _LOGGER.debug(
                                "Could not parse events JSON for %s: %s (text: %r)",
                                first_name,
                                json_e,
                                events_resp.text[:200],
                            )
                    else:
                        _LOGGER.debug(
                            "EasyIQ Skoleportal returned non-200 response for %s: %r",
                            first_name,
                            events_resp.text[:200],
                        )

                    # 4. "Generelt om ugen": the teachers' weekly letter, a separate call.
                    if result["success"]:
                        try:
                            letter_resp = easyiq_session.get(
                                EASYIQ_SKOLEPORTAL_API + "/Calendar/WeekPlan",
                                headers=easyiq_headers,
                                params={
                                    "loginId": str(login_id),
                                    "activityFilter": "",
                                    "date": target_date,
                                },
                                verify=True,
                                timeout=10,
                            )
                            if letter_resp.status_code == 200:
                                result["weekly_letter_html"], result["weekly_letter_text"] = (
                                    parse_easyiq_weekly_letter(letter_resp.json())
                                )
                            else:
                                _LOGGER.debug(
                                    "EasyIQ weekly letter returned %s for %s",
                                    letter_resp.status_code,
                                    first_name,
                                )
                        except Exception as letter_e:
                            _LOGGER.debug(
                                "Could not fetch EasyIQ weekly letter for %s: %s",
                                first_name,
                                letter_e,
                            )
            except Exception as err:
                _LOGGER.warning("EasyIQ Skoleportal API call failed for %s: %s", first_name, err)

            return result

        token = self.get_token(easyiq_widget)
        if not token:
            return {
                "success": False,
                "auth_response": False,
                "unauthorized": False,
                "events": [],
                "weekly_letter_html": None,
                "weekly_letter_text": None,
                "token": None,
                "csrf_token": None,
            }

        csrf_token = self._get_csrf_token()
        result = attempt(token, csrf_token)
        if result["unauthorized"]:
            if not self._refresh_session_for_widget(
                easyiq_widget, "was rejected by EasyIQ SkolePortal (401)"
            ):
                result["token"] = None
                return result
            token = self.get_token(easyiq_widget)
            if not token:
                result["token"] = None
                return result
            csrf_token = self._get_csrf_token()
            result = attempt(token, csrf_token)
        return result

    def _update_easyiq_legacy_weekplan(
        self, token, csrf_token, child_userid, first_name, guardian, week, thisnext
    ):
        """Fetch one child's legacy EasyIQ weekplan, preserving last-known data on error."""
        import calendar

        if not token:
            return False

        easyiq_legacy_headers = {
            "x-aula-institutionfilter": str(self._institutionProfiles[0]) if self._institutionProfiles else "",
            "x-aula-userprofile": "guardian",
            "Authorization": token,
            "accept": "application/json",
            "origin": "https://www.aula.dk",
            "referer": "https://www.aula.dk/",
            "authority": "api.easyiqcloud.dk",
        }
        if csrf_token:
            easyiq_legacy_headers["csrfp-token"] = csrf_token

        _LOGGER.debug("EasyIQ legacy headers " + str(easyiq_legacy_headers))
        post_data = {
            "sessionId": guardian,
            "currentWeekNr": week,
            "userProfile": "guardian",
            "institutionFilter": self._institutionProfiles,
            "childFilter": [child_userid],
        }
        _LOGGER.debug("EasyIQ legacy post data " + str(post_data))
        try:
            ugeplaner = requests.post(
                EASYIQ_API + "/weekplaninfo",
                json=post_data,
                headers=easyiq_legacy_headers,
                verify=True,
                timeout=10,
            )
        except requests.RequestException as err:
            _LOGGER.warning(
                "EasyIQ legacy API call failed for %s: %s; keeping previous ugeplan",
                first_name,
                err,
            )
            return False

        _LOGGER.debug("EasyIQ legacy response " + str(ugeplaner.text))
        if getattr(ugeplaner, "status_code", 200) != 200:
            _LOGGER.warning(
                "EasyIQ legacy API returned HTTP %s for %s; keeping previous ugeplan",
                ugeplaner.status_code,
                first_name,
            )
            return False

        try:
            payload = ugeplaner.json()
        except ValueError:
            _LOGGER.warning(
                "EasyIQ legacy API returned non-JSON response for %s; keeping previous ugeplan",
                first_name,
            )
            return False

        events = payload.get("Events") if isinstance(payload, dict) else None
        if not isinstance(events, list):
            _LOGGER.warning(
                "EasyIQ legacy API response had no Events list for %s; keeping previous ugeplan",
                first_name,
            )
            return False

        _ugep = "<h2>" + " Uge " + week.split("-W")[1] + "</h2>"

        def findDay(date):
            day, month, year = (int(i) for i in date.split(" "))
            dayNumber = calendar.weekday(year, month, day)
            days = [
                "Mandag",
                "Tirsdag",
                "Onsdag",
                "Torsdag",
                "Fredag",
                "Lørdag",
                "Søndag",
            ]
            return days[dayNumber]

        def is_correct_format(date_string, format):
            try:
                datetime.datetime.strptime(date_string, format)
                return True
            except ValueError:
                _LOGGER.debug("Could not parse timestamp: " + str(date_string))
                return False

        for i in events:
            if not isinstance(i, dict):
                continue
            if is_correct_format(i.get("start", ""), "%Y/%m/%d %H:%M"):
                _LOGGER.debug("No Event")
                start_datetime = datetime.datetime.strptime(
                    i["start"], "%Y/%m/%d %H:%M"
                )
                end_datetime = datetime.datetime.strptime(
                    i["end"], "%Y/%m/%d %H:%M"
                )
                if start_datetime.date() == end_datetime.date():
                    formatted_day = findDay(start_datetime.strftime("%d %m %Y"))
                    formatted_start = start_datetime.strftime(" %H:%M")
                    formatted_end = end_datetime.strftime("- %H:%M")
                    dresult = f"{formatted_day} {formatted_start} {formatted_end}"
                else:
                    formatted_start = findDay(start_datetime.strftime("%d %m %Y"))
                    formatted_end = findDay(end_datetime.strftime("%d %m %Y"))
                    dresult = f"{formatted_start} {formatted_end}"
                _ugep = _ugep + "<br><b>" + dresult + "</b><br>"
                if i.get("itemType") == "5":
                    _ugep = _ugep + "<br><b>" + str(i.get("title", "")) + "</b><br>"
                else:
                    _ugep = _ugep + "<br><b>" + str(i.get("ownername", "")) + "</b><br>"
                _ugep = _ugep + str(i.get("description", "")) + "<br>"
            else:
                _LOGGER.debug("None")

        if thisnext == "this":
            self.ugep_attr[first_name] = _ugep
        elif thisnext == "next":
            self.ugepnext_attr[first_name] = _ugep
        _LOGGER.debug("EasyIQ legacy result: " + str(_ugep))
        return True

    def _update_easyiq_child_weekplan(
        self, easyiq_widget, child_userid, first_name, guardian, week, target_date, thisnext
    ):
        """Update one child's EasyIQ weekplan, preserving last-known data on transient errors."""

        def parse_dt(dt_str):
            if not dt_str or not isinstance(dt_str, str):
                return None
            clean_str = dt_str.split("+")[0].split("Z")[0].split(".")[0].replace("T", " ").strip()
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M", "%Y-%m-%d", "%Y/%m/%d"):
                try:
                    return datetime.datetime.strptime(clean_str, fmt)
                except ValueError:
                    pass
            return None

        days = ["Mandag", "Tirsdag", "Onsdag", "Torsdag", "Fredag", "Lørdag", "Søndag"]

        skoleportal = self._fetch_easyiq_skoleportal_weekplan(
            easyiq_widget, child_userid, first_name, guardian, target_date
        )

        if skoleportal["success"]:
            events_list = skoleportal["events"]
            weekly_letter_html = skoleportal["weekly_letter_html"]
            weekly_letter_text = skoleportal["weekly_letter_text"]
            week_num_str = week.split("-W")[-1] if "-W" in week else week
            _ugep = f"<h2>Uge {week_num_str}</h2>"
            if weekly_letter_html:
                _ugep += f"<h3>Generelt om ugen</h3>{weekly_letter_html}"

            events_by_day = {}
            important_notes = []

            for item in events_list:
                if not isinstance(item, dict):
                    continue
                course = (item.get("CoursesDisplay") or "").strip()
                raw_title = (
                    item.get("Title")
                    or item.get("title")
                    or item.get("subject")
                    or item.get("Subject")
                    or item.get("name")
                    or item.get("Name")
                    or ""
                ).strip()
                desc = (
                    item.get("Description")
                    or item.get("description")
                    or item.get("text")
                    or item.get("Text")
                    or item.get("content")
                    or item.get("Content")
                    or ""
                ).strip()
                description_title = extract_ugeplan_title(desc)
                is_notice = not course
                title = (
                    raw_title
                    or (extract_ugeplan_notice_title(desc) if is_notice else description_title)
                    or course
                    or "Ugeplan"
                )
                owner = (
                    item.get("OwnerName")
                    or item.get("ownername")
                    or item.get("ownerName")
                    or item.get("teacher")
                    or item.get("Teacher")
                    or ""
                ).strip()
                start_str = (
                    item.get("StartTime")
                    or item.get("start")
                    or item.get("Start")
                    or item.get("startDate")
                    or item.get("startDateTime")
                )
                end_str = (
                    item.get("EndTime")
                    or item.get("end")
                    or item.get("End")
                    or item.get("endDate")
                    or item.get("endDateTime")
                )

                start_dt = parse_dt(start_str)
                end_dt = parse_dt(end_str)

                if start_dt and not is_notice:
                    day_name = days[start_dt.weekday()]
                    day_date = start_dt.date()
                    time_str = start_dt.strftime("%H:%M")
                    if end_dt:
                        time_str += f"-{end_dt.strftime('%H:%M')}"

                    day_key = (day_date, day_name)
                    if day_key not in events_by_day:
                        events_by_day[day_key] = []
                    events_by_day[day_key].append(
                        {
                            "time": time_str,
                            "title": title or owner,
                            "desc": desc,
                            "owner": owner if title else "",
                        }
                    )
                elif title or desc:
                    important_notes.append({"title": title, "desc": desc, "owner": owner})

            if important_notes:
                _ugep += "<h3>Vigtig information</h3>"
                for note in important_notes:
                    if note["title"]:
                        _ugep += f"<br><b>{note['title']}</b>"
                    if note["owner"]:
                        _ugep += f" (<i>{note['owner']}</i>)"
                    if note["title"] or note["owner"]:
                        _ugep += "<br>"
                    if note["desc"]:
                        clean_desc = sanitize_html(note["desc"])
                        if clean_desc:
                            _ugep += f"{clean_desc}<br>"

            if events_by_day:
                for (day_date, day_name), day_events in sorted(
                    events_by_day.items(), key=lambda x: x[0][0]
                ):
                    _ugep += f"<br><h3>{day_name} {day_date.strftime('%d/%m')}</h3>"
                    for ev in day_events:
                        _ugep += f"<b>{ev['time']} {ev['title']}</b><br>"
                        if ev["owner"]:
                            _ugep += f"<i>{ev['owner']}</i><br>"
                        if ev["desc"]:
                            clean_desc = sanitize_html(ev["desc"])
                            if clean_desc:
                                _ugep += f"{clean_desc}<br>"

            if thisnext == "this":
                self.ugep_attr[first_name] = _ugep
            elif thisnext == "next":
                self.ugepnext_attr[first_name] = _ugep

            if first_name not in self.ugep_events or thisnext == "this":
                self.ugep_events[first_name] = []

            for item in events_list:
                if not isinstance(item, dict):
                    continue
                course = (item.get("CoursesDisplay") or "").strip()
                raw_title = (
                    item.get("Title")
                    or item.get("title")
                    or item.get("subject")
                    or item.get("Subject")
                    or item.get("name")
                    or item.get("Name")
                    or ""
                ).strip()
                raw_desc = (
                    item.get("Description")
                    or item.get("description")
                    or item.get("text")
                    or item.get("Text")
                    or item.get("content")
                    or item.get("Content")
                    or ""
                ).strip()
                item_desc = (
                    html.unescape(BeautifulSoup(raw_desc, "html.parser").get_text(separator=" ")).strip()
                    if raw_desc
                    else ""
                )
                description_title = extract_ugeplan_title(raw_desc)
                is_notice = not course
                item_title = (
                    raw_title
                    or (extract_ugeplan_notice_title(raw_desc) if is_notice else description_title)
                    or course
                    or "Ugeplan"
                )
                item_owner = (
                    item.get("OwnerName")
                    or item.get("ownername")
                    or item.get("ownerName")
                    or item.get("teacher")
                    or item.get("Teacher")
                    or ""
                ).strip()
                start_str = (
                    item.get("StartTime")
                    or item.get("start")
                    or item.get("Start")
                    or item.get("startDate")
                    or item.get("startDateTime")
                )
                end_str = (
                    item.get("EndTime")
                    or item.get("end")
                    or item.get("End")
                    or item.get("endDate")
                    or item.get("endDateTime")
                )

                start_dt = parse_dt(start_str)
                end_dt = parse_dt(end_str)
                is_all_day = is_ugeplan_all_day(item.get("IsAllDay")) or is_notice

                summary = item_title
                if item_owner and item_owner != item_title:
                    summary += f" ({item_owner})"
                if not summary:
                    summary = "Ugeplan"

                if start_dt:
                    has_time = not is_all_day and (
                        start_dt.hour != 0
                        or start_dt.minute != 0
                        or (end_dt and (end_dt.hour != 0 or end_dt.minute != 0))
                    )
                    if has_time:
                        ev_start = start_dt.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)
                        ev_end = easyiq_event_end(start_dt, end_dt).replace(
                            tzinfo=dt_util.DEFAULT_TIME_ZONE
                        )
                    else:
                        ev_start = start_dt.date()
                        if end_dt and end_dt.date() > start_dt.date():
                            ev_end = end_dt.date() + datetime.timedelta(days=1)
                        else:
                            ev_end = start_dt.date() + datetime.timedelta(days=1)
                else:
                    try:
                        y, w = week.split("-W")
                        m_date = datetime.date.fromisocalendar(int(y), int(w), 1)
                    except Exception:
                        m_date = datetime.date.today()
                    ev_start = m_date
                    ev_end = m_date + datetime.timedelta(days=1)

                self.ugep_events[first_name].append(
                    CalendarEvent(
                        summary=summary,
                        start=ev_start,
                        end=ev_end,
                        description=item_desc or None,
                    )
                )
            if weekly_letter_text:
                try:
                    y, w = week.split("-W")
                    letter_monday = datetime.date.fromisocalendar(int(y), int(w), 1)
                except Exception:
                    letter_monday = datetime.date.today()
                self.ugep_events[first_name].append(
                    CalendarEvent(
                        summary="Generelt om ugen",
                        start=letter_monday,
                        end=letter_monday + datetime.timedelta(days=5),
                        description=weekly_letter_text,
                    )
                )
            _LOGGER.debug("EasyIQ Skoleportal result for %s: %s", first_name, _ugep)
            return True

        if not skoleportal["auth_response"] and skoleportal["token"]:
            return self._update_easyiq_legacy_weekplan(
                skoleportal["token"],
                skoleportal["csrf_token"],
                child_userid,
                first_name,
                guardian,
                week,
                thisnext,
            )

        return False

    def _ensure_valid_token(self):
        """Ensure we have a valid access token, refresh if needed.

        This method handles token refresh with proper error handling to prevent
        coordinator update failures. Token refresh is non-blocking and uses
        runtime storage to avoid triggering config entry reload cycles.

        Returns:
            bool: True if token is valid or refresh succeeded, False on critical failure
        """
        # Check if we have tokens at all
        if not self._tokens:
            _LOGGER.warning("No tokens available, performing full login")
            try:
                self.login()
                return True
            except Exception as e:
                _LOGGER.error(f"Login failed during token validation: {e}")
                # Don't raise - let coordinator handle the failure gracefully
                return False

        # Check token expiration
        try:
            self._aula_client.tokens = self._tokens
            token_check = self._aula_client.check_token_expiration()
        except Exception as e:
            _LOGGER.warning(f"Error checking token expiration: {e}, assuming token is valid")
            # If we can't check expiration, assume token is valid and continue
            # The API call will fail if token is actually invalid, and we'll handle it then
            return True

        # If token is valid, no refresh needed
        if token_check.get("valid", False):
            return True

        # Token needs refresh - use lock to prevent concurrent refresh attempts
        reason = token_check.get("reason", "expired")
        _LOGGER.info(f"Token needs refresh: {reason}")

        # Try to acquire lock, but don't block if another refresh is in progress
        if not self._token_refresh_lock.acquire(blocking=False):
            _LOGGER.debug("Token refresh already in progress, skipping concurrent attempt")
            # If refresh is in progress, assume it will succeed and continue
            # The next update cycle will verify if refresh succeeded
            return True

        try:
            # Perform token refresh
            try:
                if self._aula_client.renew_access_token():
                    refresh_result = {
                        "success": True,
                        "tokens": self._aula_client.tokens,
                    }
                    self._tokens = refresh_result["tokens"]
                    self._apply_token_to_session(self._tokens["access_token"])
                    _LOGGER.info("Token refreshed successfully")

                    # The server rotates the refresh token on every renewal, so
                    # write the new set back to the config entry.
                    self._persist_tokens()

                    return True
                else:
                    _LOGGER.warning("Token refresh failed, attempting re-authentication...")
                    try:
                        self.login()
                        return True
                    except Exception as e:
                        _LOGGER.error(f"Re-authentication failed: {e}")
                        # Don't raise - let coordinator handle gracefully
                        return False
            except NetworkError as e:
                # Re-authenticating would hit the same server; the refresh
                # token is kept and the next attempt retries the renewal.
                _LOGGER.warning(f"Aula login server unreachable, will retry: {e}")
                return False
            except Exception as e:
                _LOGGER.error(f"Token refresh error: {e}, attempting re-authentication...")
                try:
                    self.login()
                    return True
                except Exception as e2:
                    _LOGGER.error(f"Re-authentication failed after refresh error: {e2}")
                    # Don't raise - let coordinator handle gracefully
                    return False
        finally:
            # Always release the lock
            self._token_refresh_lock.release()

    ###

    def update_data(self):
        # Ensure valid token before making API calls
        self._ensure_valid_token()

        is_logged_in = False
        if self._session:
            response = self._session.get(
                self.apiurl
                + "?method=profiles.getProfilesByLogin"
                + self._get_access_token_param(),
                verify=True,
            ).json()
            is_logged_in = response["status"]["message"] == "OK"

        _LOGGER.debug("is_logged_in? " + str(is_logged_in))

        if not is_logged_in:
            self.login()

        # Children with extended access ("udvidet adgang", e.g. a bonus parent)
        # are only returned by getProfileContext, not by getProfilesByLogin.
        # Fetched before the child lists are reset, so other platforms never
        # see a half-built list.
        extended_institutions = []
        try:
            context = self._session.get(
                self.apiurl
                + "?method=profiles.getProfileContext&portalrole=guardian"
                + self._get_access_token_param(),
                verify=True,
            ).json()
            extended_institutions = (context.get("data") or {}).get(
                "institutions"
            ) or []
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Could not fetch extended-access children: %s", err)

        self._childnames = {}
        self._institutions = {}
        self._childuserids = []
        self._childids = []
        self._children = []
        self._institutionProfiles = []
        self._childrenFirstNamesAndUserIDs = {}
        for profile in self._profiles:
            for child in profile["children"]:
                self._childnames[child["id"]] = child["name"]
                self._institutions[child["id"]] = child["institutionProfile"][
                    "institutionName"
                ]
                self._children.append(child)
                self._childids.append(str(child["id"]))
                self._childuserids.append(str(child["userId"]))
                self._childrenFirstNamesAndUserIDs[child["userId"]] = child[
                    "name"
                ].split()[0]
            for institutioncode in profile["institutionProfiles"]:
                if (
                    str(institutioncode["institutionCode"])
                    not in self._institutionProfiles
                ):
                    self._institutionProfiles.append(
                        str(institutioncode["institutionCode"])
                    )
        # Add the extended-access children fetched above.
        for institution in extended_institutions:
            for child in institution.get("children") or []:
                if str(child.get("id")) in self._childids:
                    continue
                try:
                    child = dict(child)
                    child["institutionProfile"] = {
                        "institutionName": institution.get("name")
                    }
                    self._childnames[child["id"]] = child["name"]
                    self._institutions[child["id"]] = institution.get("name")
                    self._children.append(child)
                    self._childids.append(str(child["id"]))
                    self._childuserids.append(str(child["userId"]))
                    self._childrenFirstNamesAndUserIDs[child["userId"]] = child[
                        "name"
                    ].split()[0]
                    if str(child["institutionCode"]) not in self._institutionProfiles:
                        self._institutionProfiles.append(str(child["institutionCode"]))
                except (KeyError, TypeError, AttributeError) as err:
                    _LOGGER.warning("Could not add extended-access child: %s", err)
        _LOGGER.debug("Child ids and names: " + str(self._childnames))
        _LOGGER.debug("Child ids and institution names: " + str(self._institutions))
        _LOGGER.debug("Institution codes: " + str(self._institutionProfiles))

        self._daily_overview = {}
        for i, child in enumerate(self._children):
            response = self._session.get(
                self.apiurl
                + "?method=presence.getDailyOverview&childIds[]="
                + str(child["id"])
                + self._get_access_token_param(),
                verify=True,
            ).json()
            response_data = response.get("data") if response else None
            if response_data and len(response_data) > 0:
                self.presence[str(child["id"])] = 1
                self._daily_overview[str(child["id"])] = response_data[0]
            else:
                _LOGGER.debug(
                    "Unable to retrieve presence data from Aula from child with id "
                    + str(child["id"])
                    + ". Some data will be missing from sensor entities."
                )
                self.presence[str(child["id"])] = 0
        _LOGGER.debug("Child ids and presence data status: " + str(self.presence))

        # Planned presence (komme/gå) for the coming days, from the same
        # endpoint the Aula app uses for the week view.
        self._presence_templates = {}
        presence_ids = [
            str(child["id"])
            for child in self._children
            if self.presence.get(str(child["id"])) == 1
        ]
        if presence_ids:
            try:
                today = dt_util.now().date()
                to_date = today + datetime.timedelta(days=PRESENCE_TEMPLATE_DAYS)
                response = self._session.get(
                    self.apiurl
                    + "?method=presence.getPresenceTemplates"
                    + "".join(
                        "&filterInstitutionProfileIds[]=" + child_id
                        for child_id in presence_ids
                    )
                    + "&fromDate="
                    + today.isoformat()
                    + "&toDate="
                    + to_date.isoformat()
                    + self._get_access_token_param(),
                    verify=True,
                ).json()
                weeks = (response.get("data") or {}).get("presenceWeekTemplates") or []
                for week in weeks:
                    profile_id = str((week.get("institutionProfile") or {}).get("id"))
                    self._presence_templates[profile_id] = [
                        presence_template_day(day)
                        for day in (week.get("dayTemplates") or [])
                    ]
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Could not fetch planned presence templates: %s", err)
        _LOGGER.debug("Presence templates: " + str(self._presence_templates))

        # Messages:
        mesres = self._session.get(
            self.apiurl
            + "?method=messaging.getThreads&sortOn=date&orderDirection=desc&page=0"
            + self._get_access_token_param(),
            verify=True,
        )
        # _LOGGER.debug("mesres "+str(mesres.text))
        self.unread_messages = 0
        unread = 0
        self.message = {}
        mesres_json = mesres.json()
        threads = mesres_json.get("data", {}).get("threads") if mesres_json else None
        for mes in threads or []:
            if not mes["read"]:
                # self.unread_messages = 1
#                print("unread mes "+str(mes))
                unread = 1
                threadid = mes["id"]
                break
        # if self.unread_messages == 1:
        if unread == 1:
            # _LOGGER.debug("tid "+str(threadid))
            threadres = self._session.get(
                self.apiurl
                + "?method=messaging.getMessagesForThread&threadId="
                + str(threadid)
                + "&page=0"
                + self._get_access_token_param(),
                verify=True,
            )
            # _LOGGER.debug("threadres "+str(threadres.text))
            threadres_json = threadres.json()
            if threadres_json.get("status", {}).get("code") == 403:
                self.message["text"] = (
                    "Log ind på Aula med MitID for at læse denne besked."
                )
                self.message["sender"] = "Ukendt afsender"
                self.message["subject"] = "Følsom besked"
                self.unread_messages = 1
            elif threadres_json.get("data") and threadres_json["data"].get("messages"):
                for message in threadres_json["data"]["messages"]:
                    if message["messageType"] == "Message":
                        try:
                            self.message["text"] = message["text"]["html"]
                        except:
                            try:
                                self.message["text"] = message["text"]
                            except:
                                self.message["text"] = "intet indhold..."
                                _LOGGER.warning(
                                    "There is an unread message, but we cannot get the text."
                                )
                        try:
                            self.message["sender"] = message["sender"]["fullName"]
                        except:
                            self.message["sender"] = "Ukendt afsender"
                        try:
                            self.message["subject"] = threadres_json["data"].get(
                                "subject", ""
                            )
                        except:
                            self.message["subject"] = ""
                        self.unread_messages = 1
                        break

        # Calendar:
        if self._schoolschedule is True:
            instProfileIds = ",".join(self._childids)
            csrf_token = self._get_csrf_token()
            headers = {"content-type": "application/json"}
            if csrf_token:
                headers["csrfp-token"] = csrf_token
            start = datetime.datetime.now(datetime.timezone.utc).strftime(
                "%Y-%m-%d 00:00:00.0000%z"
            )
            _end = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(
                days=14
            )
            end = _end.strftime("%Y-%m-%d 00:00:00.0000%z")
            post_data = (
                '{"instProfileIds":['
                + instProfileIds
                + '],"resourceIds":[],"start":"'
                + start
                + '","end":"'
                + end
                + '"}'
            )
            _LOGGER.debug("Fetching calendars...")
            # _LOGGER.debug("Calendar post-data: "+str(post_data))
            res = self._session.post(
                self.apiurl
                + "?method=calendar.getEventsByProfileIdsAndResourceIds"
                + self._get_access_token_param(),
                data=post_data,
                headers=headers,
                verify=True,
            )
            try:
                with open("skoleskema.json", "w") as skoleskema_json:
                    json.dump(res.text, skoleskema_json)
            except:
                _LOGGER.warning(
                    "Got the following reply when trying to fetch calendars: "
                    + str(res.text)
                )
        # End of calendar
        if self._meetings is True:
            self._update_meetings()
        # MU Opgaver:
        if self._mu_opgaver is True:
            try:
                guardian = self._session.get(
                    self.apiurl
                    + "?method=profiles.getProfileContext&portalrole=guardian"
                    + self._get_access_token_param(),
                    verify=True,
                ).json()["data"]["userId"]
            except Exception as e:
                _LOGGER.warning(
                    f"Error retrieving MU Opgaver: Empty or ambiguous response: {e}"
                )
                return
            childUserIds = ",".join(self._childuserids)

            if len(self.widgets) == 0:
                self.get_widgets()
            mu_widget = next(
                (widget for widget in MU_OPGAVER_WIDGETS if widget in self.widgets),
                None,
            )
            if mu_widget is None:
                _LOGGER.error(
                    "You have enabled Min Uddannelse Opgaver, but we cannot find any supported widgets (0030,0023) in Aula."
                )

            def mu_opgaver(week, thisnext):
                if mu_widget is not None:
                    _LOGGER.debug("In the MU Opgaver flow, using widget " + mu_widget)
                    get_payload = (
                        "/opgaveliste?assuranceLevel=2&childFilter="
                        + childUserIds
                        + "&currentWeekNumber="
                        + week
                        + "&isMobileApp=false&placement=narrow&sessionUUID="
                        + guardian
                        + "&userProfile=guardian"
                    )
                    mu_opgaver = self._get_mu_opgaver_response(mu_widget, get_payload)
                    _LOGGER.debug(
                        "MU Opgaver status_code " + str(mu_opgaver.status_code)
                    )
                    _LOGGER.debug("MU Opgaver response " + str(mu_opgaver.text))
                    mu_opgaver_json = mu_opgaver.json()
                    opgaver_list = mu_opgaver_json.get("opgaver", []) if mu_opgaver_json else []
                    self._enrich_mu_opgaver(opgaver_list, week, mu_widget, guardian)
                    for full_name in self._childnames.items():
                        name_parts = full_name[1].split()
                        first_name = name_parts[0]
                        _ugep = format_mu_opgaver(opgaver_list, first_name)
                        if thisnext == "this":
                            self.mu_opgaver_attr[first_name] = _ugep
                            self.mu_opgaver_data_attr[str(full_name[0])] = mu_opgaver_data(
                                opgaver_list, full_name[1]
                            )
                        elif thisnext == "next":
                            self.mu_opgaver_next_attr[first_name] = _ugep
                            self.mu_opgaver_next_data_attr[str(full_name[0])] = mu_opgaver_data(
                                opgaver_list, full_name[1]
                            )
                        _LOGGER.debug("MU Opgaver result: " + str(_ugep))

            now = dt_util.now()
            thisweek = now.strftime("%G-W%V")
            nextweek = (now + datetime.timedelta(weeks=1)).strftime("%G-W%V")
            mu_opgaver(thisweek, "this")
            mu_opgaver(nextweek, "next")
        # End of MU Opgaver

        # Skolemad (Pay4it widget 0118), read-only.
        try:
            self._update_skolemad()
        except Exception as e:  # never let skolemad break the rest of the update
            _LOGGER.warning(f"Skolemad: update failed: {e}")

        # Ugeplaner:
        if self._ugeplan is True:
            guardian_response = self._session.get(
                self.apiurl
                + "?method=profiles.getProfileContext&portalrole=guardian"
                + self._get_access_token_param(),
                verify=True,
            ).json()
            guardian_data = guardian_response.get("data") if guardian_response else None
            if not guardian_data or "userId" not in guardian_data:
                _LOGGER.warning("Could not get guardian userId for ugeplaner")
                return True
            guardian = guardian_data["userId"]
            childUserIds = ",".join(self._childuserids)

            if len(self.widgets) == 0:
                self.get_widgets()
            mu_uge_widget = next(
                (widget for widget in MU_UGEPLAN_WIDGETS if widget in self.widgets),
                None,
            )
            if (
                mu_uge_widget is None
                and "0004" not in self.widgets
                and "0062" not in self.widgets
                and DOCENDO_WIDGET not in self.widgets
                and not any(widget in self.widgets for widget in EASYIQ_WIDGETS)
            ):
                _LOGGER.error(
                    "You have enabled ugeplaner, but we cannot find any supported widgets in Aula "
                    "(Min Uddannelse 0029/0023, Meebook 0004, Docendo 0057, Systematic 0062, EasyIQ %s).",
                    "/".join(EASYIQ_WIDGETS),
                )
            if mu_uge_widget is not None and "0004" in self.widgets:
                _LOGGER.warning(
                    "Multiple sources for ugeplaner is untested and might cause problems."
                )

            def ugeplan(week, thisnext):
                if mu_uge_widget is not None:
                    token = self.get_token(mu_uge_widget)
                    get_payload = (
                        "/ugebrev?assuranceLevel=2&childFilter="
                        + childUserIds
                        + "&currentWeekNumber="
                        + week
                        + "&isMobileApp=false&placement=narrow&sessionUUID="
                        + guardian
                        + "&userProfile=guardian"
                    )
                    ugeplaner = requests.get(
                        MIN_UDDANNELSE_API + get_payload,
                        headers={"Authorization": token, "accept": "application/json"},
                        verify=True,
                    )
                    # _LOGGER.debug("ugeplaner status_code "+str(ugeplaner.status_code))
                    # _LOGGER.debug("ugeplaner response "+str(ugeplaner.text))
                    try:
                        for person in ugeplaner.json()["personer"]:
                            ugeplan = person["institutioner"][0]["ugebreve"][0][
                                "indhold"
                            ]
                            if thisnext == "this":
                                self.ugep_attr[person["navn"].split()[0]] = ugeplan
                            elif thisnext == "next":
                                self.ugepnext_attr[person["navn"].split()[0]] = ugeplan
                    except:
                        _LOGGER.debug("Cannot fetch ugeplaner, so setting as empty")
                        _LOGGER.debug("ugeplaner response " + str(ugeplaner.text))
                easyiq_widget = next(
                    (widget for widget in EASYIQ_WIDGETS if widget in self.widgets),
                    None,
                )
                if easyiq_widget is not None:
                    _LOGGER.debug(f"In the EasyIQ flow using widget {easyiq_widget}")
                    try:
                        year, week_num = week.split("-W")
                        target_date = datetime.date.fromisocalendar(
                            int(year), int(week_num), 1
                        ).strftime("%Y-%m-%dT00:00:00")
                    except Exception:
                        target_date = datetime.datetime.now().strftime("%Y-%m-%dT00:00:00")

                    for child_userid, first_name in self._childrenFirstNamesAndUserIDs.items():
                        self._update_easyiq_child_weekplan(
                            easyiq_widget,
                            child_userid,
                            first_name,
                            guardian,
                            week,
                            target_date,
                            thisnext,
                        )

                if "0062" in self.widgets:
                    _LOGGER.debug("In the Huskelisten flow...")
                    token = self.get_token("0062", False)
                    huskelisten_headers = {
                        "Accept": "application/json, text/plain, */*",
                        "Accept-Encoding": "gzip, deflate, br",
                        "Accept-Language": "en-US,en;q=0.9,da;q=0.8",
                        "Aula-Authorization": token,
                        "Origin": "https://www.aula.dk",
                        "Referer": "https://www.aula.dk/",
                        "Sec-Fetch-Dest": "empty",
                        "Sec-Fetch-Mode": "cors",
                        "Sec-Fetch-Site": "cross-site",
                        "User-Agent": "Mozilla/5.0 (X11; CrOS x86_64 15183.51.0) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/108.0.0.0 Safari/537.36",
                        "zone": "Europe/Copenhagen",
                    }

                    children = "&children=".join(self._childuserids)
                    institutions = "&institutions=".join(self._institutionProfiles)
                    timedelta = datetime.datetime.now() + datetime.timedelta(days=7)
                    From = datetime.datetime.now().strftime("%Y-%m-%d")
                    dueNoLaterThan = timedelta.strftime("%Y-%m-%d")
                    get_payload = (
                        "/reminders/v1?children="
                        + children
                        + "&from="
                        + From
                        + "&dueNoLaterThan="
                        + dueNoLaterThan
                        + "&widgetVersion=1.10&userProfile=guardian&sessionId="
                        + self._mitid_username
                        + "&institutions="
                        + institutions
                    )
                    _LOGGER.debug(
                        "Huskelisten get_payload: " + SYSTEMATIC_API + get_payload
                    )
                    #
                    mock_huskelisten = 0
                    #
                    if mock_huskelisten == 1:
                        _LOGGER.warning("Using mock data for Huskelisten.")
                        mock_huskelisten = '[{"userName":"Emilie efternavn","userId":164625,"courseReminders":[],"assignmentReminders":[],"teamReminders":[{"id":76169,"institutionName":"Holme Skole","institutionId":183,"dueDate":"2022-11-29T23:00:00Z","teamId":65240,"teamName":"2A","reminderText":"Onsdagslektie: Matematikfessor.dk: Sænk skibet med plus.","createdBy":"Peter ","lastEditBy":"Peter ","subjectName":"Matematik"},{"id":76598,"institutionName":"Holme Skole","institutionId":183,"dueDate":"2022-12-06T23:00:00Z","teamId":65240,"teamName":"2A","reminderText":"Julekalender på Skoledu.dk: I skal forsøge at løse dagens kalenderopgave. opgaven kan også godt løses dagen efter.","createdBy":"Peter ","lastEditBy":"Peter Riis","subjectName":"Matematik"},{"id":76599,"institutionName":"Holme Skole","institutionId":183,"dueDate":"2022-12-13T23:00:00Z","teamId":65240,"teamName":"2A","reminderText":"Julekalender på Skoledu.dk: I skal forsøge at løse dagens kalenderopgave. opgaven kan også godt løses dagen efter.","createdBy":"Peter ","lastEditBy":"Peter ","subjectName":"Matematik"},{"id":76600,"institutionName":"Holme Skole","institutionId":183,"dueDate":"2022-12-20T23:00:00Z","teamId":65240,"teamName":"2A","reminderText":"Julekalender på Skoledu.dk: I skal forsøge at løse dagens kalenderopgave. opgaven kan også godt løses dagen efter.","createdBy":"Peter Riis","lastEditBy":"Peter Riis","subjectName":"Matematik"}]},{"userName":"Karla","userId":77882,"courseReminders":[],"assignmentReminders":[{"id":0,"institutionName":"Holme Skole","institutionId":183,"dueDate":"2022-12-08T11:00:00Z","courseId":297469,"teamNames":["5A","5B"],"teamIds":[65271,65258],"courseSubjects":[],"assignmentId":5027904,"assignmentText":"Skriv en novelle"}],"teamReminders":[{"id":76367,"institutionName":"Holme Skole","institutionId":183,"dueDate":"2022-11-30T23:00:00Z","teamId":65258,"teamName":"5A","reminderText":"Læse resten af kap.1 fra Ternet Ninja ( kopiark) Læs det hele højt eller vælg et afsnit. ","createdBy":"Christina ","lastEditBy":"Christina ","subjectName":"Dansk"}]},{"userName":"Vega  ","userId":206597,"courseReminders":[],"assignmentReminders":[],"teamReminders":[]}]'
                        data = json.loads(mock_huskelisten, strict=False)
                    else:
                        response = requests.get(
                            SYSTEMATIC_API + get_payload,
                            headers=huskelisten_headers,
                            verify=True,
                        )
                        try:
                            data = json.loads(response.text, strict=False)
                        except (json.JSONDecodeError, ValueError):
                            _LOGGER.error(
                                "Could not parse the response from Huskelisten as json."
                            )
                            data = None
                        # _LOGGER.debug("Huskelisten raw response: "+str(response.text))

                    if not isinstance(data, list):
                        if data is not None:
                            _LOGGER.warning("Unexpected response type from Huskelisten: " + str(type(data)) + ". Response: " + str(data)[:200])
                    else:
                        for person in data:
                            name = person["userName"].split()[0]
                            _LOGGER.debug("Huskelisten for " + name)
                            huskel = ""
                            reminders = person["teamReminders"]
                            if len(reminders) > 0:
                                for reminder in reminders:
                                    local_timezone = (
                                        datetime.datetime.now(datetime.timezone.utc)
                                        .astimezone()
                                        .tzinfo
                                    )
                                    due_date = datetime.datetime.strptime(
                                        reminder["dueDate"], "%Y-%m-%dT%H:%M:%SZ"
                                    )
                                    local_due_date = (
                                        due_date.replace(tzinfo=datetime.timezone.utc)
                                        .astimezone(local_timezone)
                                        .strftime("%A %d. %B")
                                    )
                                    huskel = huskel + "<h3>" + local_due_date + "</h3>"
                                    subjectName = (
                                        reminder["subjectName"]
                                        if "subjectName" in reminder
                                        else ""
                                    )
                                    huskel = huskel + "<b>" + subjectName + "</b><br>"
                                    huskel = (
                                        huskel + "af " + reminder["createdBy"] + "<br><br>"
                                    )
                                    content = re.sub(
                                        r"([0-9]+)(\.)", r"\1\.", reminder["reminderText"]
                                    )
                                    huskel = huskel + content + "<br><br>"
                            else:
                                huskel = huskel + str(name) + " har ingen påmindelser."
                            self.huskeliste[name] = huskel

                # End Huskelisten
                if "0004" in self.widgets:
                    # Try Meebook:
                    _LOGGER.debug("In the Meebook flow...")
                    token = self.get_token("0004")
                    # _LOGGER.debug("Token "+token)
                    headers = {
                        "authority": "app.meebook.com",
                        "accept": "application/json",
                        "authorization": token,
                        "dnt": "1",
                        "origin": "https://www.aula.dk",
                        "referer": "https://www.aula.dk/",
                        "sessionuuid": self._mitid_username,
                        "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/107.0.0.0 Safari/537.36",
                        "x-version": "1.0",
                    }
                    childFilter = "&childFilter[]=".join(self._childuserids)
                    institutionFilter = "&institutionFilter[]=".join(
                        self._institutionProfiles
                    )
                    get_payload = (
                        "/relatedweekplan/all?currentWeekNumber="
                        + week
                        + "&userProfile=guardian&childFilter[]="
                        + childFilter
                        + "&institutionFilter[]="
                        + institutionFilter
                    )

                    mock_meebook = 0
                    if mock_meebook == 1:
                        _LOGGER.warning("Using mock data for Meebook ugeplaner.")
                        mock_meebook = '[{"id":490000,"name":"Emilie efternavn","unilogin":"lud...","weekPlan":[{"date":"mandag 28. nov.","tasks":[{"id":3069630,"type":"comment","author":"Met...","group":"3.a - ugeplan","pill":"Ingen fag tilknyttet","content":"I denne uge er der omlagt uge p\u00e5 hele skolen.\n\nMandag har vi \nKlippeklistredag:\n\nMan m\u00e5 gerne have nissehuer p\u00e5 :)\n\nMedbring gerne en god saks, limstift, skabeloner mm. \n\nB\u00f8rnene skal ogs\u00e5 medbringe et vasket syltet\u00f8jsglas eller lign., som vi skal male p\u00e5. S\u00f8rg gerne for at der ikke er m\u00e6rker p\u00e5:-)\n\n1. lektion: Morgenb\u00e5nd med l\u00e6sning/opgaver\n\n2. lektion: \nVi laver f\u00e6lles julenisser efter en bestemt skabelon.\n\n3. - 5. lektion: \nVi julehygger med musik og kreative projekter. Vi pynter vores f\u00e6lles juletr\u00e6, og synger julesange. \n\n6. lektion:\nAfslutning og oprydning.","editUrl":"https://app.meebook.com//arsplaner/dlap//956783//202248"}]},{"date":"tirsdag 29. nov.","tasks":[{"id":3069630,"type":"comment","author":"Met...","group":"3.a - ugeplan","pill":"Ingen fag tilknyttet","content":"Omlagt uge:\n\n1. lektion\nMorgenb\u00e5nd med l\u00e6sning og opgaver.\n\n2. lektion\nVi starter p\u00e5 storylineforl\u00f8b om jul. Vi taler om nisser og danner nissefamilier i klassen.\n\n3.-5. lektion\nVi lave et juleprojekt med filt...\n\n6. lektion\nVi arbejder med en kreativ opgave om v\u00e5benskold.","editUrl":"https://app.meebook.com//arsplaner/dlap//956783//202248"}]},{"date":"onsdag 30. nov.","tasks":[{"id":3069630,"type":"comment","author":"Met...","group":"3.a - ugeplan","pill":"Ingen fag tilknyttet","content":"Omlagt uge:\n\n1. -2. lektion\nVi skal til foredrag med SOS B\u00f8rnebyerne om omvendt julekalender.\n\n3-4. lektion\nVi skriver nissehistorier om nissefamilierne.\n\n5.-6. lektion\nVi laver jule-postel\u00f8b, hvor posterne skal l\u00e6ses med en kodel\u00e6ser.","editUrl":"https://app.meebook.com//arsplaner/dlap//956783//202248"}]},{"date":"torsdag 1. dec.","tasks":[{"id":3069630,"type":"comment","author":"Met...","group":"3.a - ugeplan","pill":"Ingen fag tilknyttet","content":"Omlagt uge:\n\n1. lektion\nMorgenb\u00e5nd med l\u00e6sning og opgaver. \nVi arbejder med l\u00e6s og forst\u00e5 i en julehistorie.\n\n2.-5. lektion\nVi skal arbejde med et kreativt juleprojekt, hvor der laves huse til nisserne.\n\n6. lektion\nSe SOS b\u00f8rnebyernes julekalender og afrunding af dagen.","editUrl":"https://app.meebook.com//arsplaner/dlap//956783//202248"}]},{"date":"fredag 2. dec.","tasks":[{"id":3069630,"type":"comment","author":"Met...","group":"3.a - ugeplan","pill":"Ingen fag tilknyttet","content":"1. lektion\nMorgenb\u00e5nd med l\u00e6sning og opgaver samt julehygge, hvor vi l\u00e6ser julehistorie \n\n2. lektion:\nVi skal lave et julerim og skrive det ind p\u00e5 en flot julenisse samt tegne nissen. \n\n3.-4. lektion\nVi skal lave jule-postel\u00f8b p\u00e5 skolen. \n\n5.. lektion\nVi skal l\u00f8se et hemmeligt kodebrev ved hj\u00e6lp af en kodel\u00e6ser. \n\nVi evaluerer og afrunder ugen.","editUrl":"https://app.meebook.com//arsplaner/dlap//956783//202248"}]}]},{"id":630000,"name":"Ann...","unilogin":"ann...","weekPlan":[{"date":"mandag 28. nov.","tasks":[{"id":3090189,"type":"comment","author":"May...","group":"0C (22/23)","pill":"B\u00f8rnehaveklasse, B\u00f8rnehaveklassen, Dansk, Matematik","content":"I dag skal vi h\u00f8re om jul i Norge og lave Norsk julepynt.\nEfter 12 pausen skal vi h\u00f8re om julen i Danmark f\u00f8r juletr\u00e6et og andestegen.\nVi skal farvel\u00e6gge g\u00e5rdnisserne der passede p\u00e5 g\u00e5rdene i gamle dage.","editUrl":"https://app.meebook.com//arsplaner/dlap//899210//202248"}]},{"date":"tirsdag 29. nov.","tasks":[{"id":3090189,"type":"comment","author":"May...","group":"0C (22/23)","pill":"B\u00f8rnehaveklasse, B\u00f8rnehaveklassen, Dansk, Matematik","content":"I dag skal vi arbejde med julen i Gr\u00f8nland og lave gr\u00f8nlandske julehuse.\nEfter 12 pausen skal vi h\u00f8re om JUletr\u00e6et der flytter ind i de danske stuer. Vi skal tale om hvor det stammer fra og hvad der var p\u00e5 juletr\u00e6et i gamle dage . Blandt andet den spiselige pynt.\nVi taler om Peters jul og at der ikke altid har v\u00e6ret en stjerne i toppen. Vi klipper storke til juletr\u00e6stoppen","editUrl":"https://app.meebook.com//arsplaner/dlap//899210//202248"}]},{"date":"onsdag 30. nov.","tasks":[{"id":3090189,"type":"comment","author":"May...","group":"0C (22/23)","pill":"B\u00f8rnehaveklasse, B\u00f8rnehaveklassen, Dansk, Matematik","content":"I dag st\u00e5r den p\u00e5 Jul i Finland og finske juletraditioner. Vi klipper finske julestjerner.\nEfter pausen skal vi arbejde videre med jul og julepynt gennem tiden i dk. \nVi skal tale om hvorfor der er flag, trompeter og trommer p\u00e5 tr\u00e6et (krigen i 1864) og vi skal lave gammeldags silkeroser og musetrapper til tr\u00e6et","editUrl":"https://app.meebook.com//arsplaner/dlap//899210//202248"}]},{"date":"torsdag 1. dec.","tasks":[{"id":3090189,"type":"comment","author":"May...","group":"0C (22/23)","pill":"B\u00f8rnehaveklasse, B\u00f8rnehaveklassen, Dansk, Matematik","content":"I dag skal vi p\u00e5 en juletur med hygge og posl\u00f8b til trylleskoven \nBussen k\u00f8rer os derud kl 10 og vi er senest tilbage n\u00e5r skoledagen slutter .\nHusk at f\u00e5 varmt praktisk t\u00f8j p\u00e5 og en turtaske med en let tilg\u00e6ngelig madpakke der kan spises i det fri. Regnbukser eller overtr\u00e6ksbukser s\u00e5 man kan sidde p\u00e5 jorden.","editUrl":"https://app.meebook.com//arsplaner/dlap//899210//202248"}]},{"date":"fredag 2. dec.","tasks":[{"id":3090189,"type":"comment","author":"May...","group":"0C (22/23)","pill":"B\u00f8rnehaveklasse, B\u00f8rnehaveklassen, Dansk, Matematik","content":"Klippe/ klistre dag .\nHusk at tage lim, saks og kaffe m.m., kop og tallerkner med hjemmefra. Hvis i tager kage med er det til en buffet i klassen.","editUrl":"https://app.meebook.com//arsplaner/dlap//899210//202248"}]}]}]'
                        data = json.loads(mock_meebook, strict=False)
                    else:
                        response = requests.get(
                            MEEBOOK_API + get_payload, headers=headers, verify=True
                        )
                        try:
                            data = json.loads(response.text, strict=False)
                        except (json.JSONDecodeError, ValueError):
                            _LOGGER.warning("Could not parse the response from Meebook as json. Response: " + str(response.text[:200]))
                            data = None
                        # _LOGGER.debug("Meebook ugeplan raw response from week "+week+": "+str(response.text))

                    if isinstance(data, dict) and "message" in data and "expired" in str(data["message"]).lower():
                        _LOGGER.debug("Meebook token expired, resetting session and retrying...")
                        self.tokens.pop("0004", None)
                        self._session = None
                        try:
                            self.login(force_refresh=True)
                        except Exception as login_err:
                            _LOGGER.warning(f"Failed to refresh Aula session after Meebook token expiry: {login_err}")
                        token = self.get_token("0004")
                        if token:
                            headers["authorization"] = token
                            response = requests.get(
                                MEEBOOK_API + get_payload, headers=headers, verify=True
                            )
                            try:
                                data = json.loads(response.text, strict=False)
                            except (json.JSONDecodeError, ValueError):
                                _LOGGER.warning("Could not parse the response from Meebook as json after token refresh. Response: " + str(response.text[:200]))
                                data = None

                    if not isinstance(data, list):
                        if isinstance(data, dict) and "exceptionMessage" in data:
                            _LOGGER.warning(
                                "Ignoring error in fetching data from Meebook. Error exception message: "
                                + data["exceptionMessage"]
                            )
                        elif data is not None:
                            _LOGGER.warning("Unexpected response type from Meebook: " + str(type(data)) + ". Response: " + str(data)[:200])
                    else:
                        for person in data:
                            _LOGGER.debug("Meebook ugeplan for " + person["name"])
                            ugep = ""
                            ugeplan = person["weekPlan"]
                            for day in ugeplan:
                                ugep = ugep + "<h3>" + day["date"] + "</h3>"
                                if len(day["tasks"]) > 0:
                                    for task in day["tasks"]:
                                        if not task["pill"] == "Ingen fag tilknyttet":
                                            ugep = (
                                                ugep + "<b>" + task["pill"] + "</b><br>"
                                            )
                                        author = task.get("author")
                                        if author:
                                            ugep = ugep + author + "<br><br>"
                                        if (
                                            task["type"] == "comment"
                                            or task["type"] == "task"
                                        ):
                                            content = re.sub(
                                                r"([0-9]+)(\.)",
                                                r"\1\.",
                                                task["content"],
                                            )
                                        elif task["type"] == "assignment":
                                            content = re.sub(
                                                r"([0-9]+)(\.)", r"\1\.", task["title"]
                                            )
                                        ugep = ugep + content + "<br><br>"
                                else:
                                    ugep = ugep + "-"
                            try:
                                name = person["name"].split()[0]
                            except:
                                name = person["name"]
                            if thisnext == "this":
                                self.ugep_attr[name] = ugep
                            elif thisnext == "next":
                                self.ugepnext_attr[name] = ugep

            now = datetime.datetime.now() + datetime.timedelta(weeks=1)
            thisweek = datetime.datetime.now().strftime("%G-W%V")
            nextweek = now.strftime("%G-W%V")
            # A broken weekly plan source must not stop the rest of the update,
            # as that would make the whole integration fail to set up.
            for week, thisnext in ((thisweek, "this"), (nextweek, "next")):
                try:
                    ugeplan(week, thisnext)
                except Exception:
                    _LOGGER.warning(
                        "Could not fetch ugeplaner for week %s", week, exc_info=True
                    )
            if DOCENDO_WIDGET in self.widgets:
                self.update_docendo_weekplans(thisweek, nextweek)
            # _LOGGER.debug("End result of ugeplan object: "+str(self.ugep_attr))
        # End of Ugeplaner
        return True
