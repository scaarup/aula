from .const import DOMAIN
import logging
from datetime import datetime, timedelta
from homeassistant.util import dt as dt_util
from homeassistant.helpers.entity import Entity
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant import config_entries, core
from homeassistant.helpers import entity_platform

import voluptuous as vol
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
import homeassistant.helpers.config_validation as cv

_LOGGER = logging.getLogger(__name__)

from .const import (
    CONF_UGEPLAN,
    CONF_MU_OPGAVER,
    CONF_MITID_USERNAME,
    CONF_MITID_PASSWORD,
    CONF_AUTH_METHOD,
    AUTH_METHOD_APP,
    CONF_MITID_IDENTITY,
    DOMAIN,
)

API_CALL_SERVICE_NAME = "api_call"
API_CALL_SCHEMA = vol.Schema(
    {
        vol.Required("uri"): cv.string,
        vol.Optional("post_data"): cv.string,
    }
)

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: core.HomeAssistant,
    config_entry: config_entries.ConfigEntry,
    async_add_entities,
):
    """Setup sensors from a config entry created in the integrations UI."""
    config = hass.data[DOMAIN][config_entry.entry_id]

    if config_entry.options:
        config.update(config_entry.options)

    # Extract configuration with MitID parameters
    mitid_username = config[CONF_MITID_USERNAME]
    auth_method = config.get(CONF_AUTH_METHOD, AUTH_METHOD_APP)
    mitid_password = config.get(CONF_MITID_PASSWORD)
    mitid_identity = config.get(CONF_MITID_IDENTITY, 1)
    stored_tokens = config.get("stored_tokens")

    client = hass.data[DOMAIN]["client"]

    async def async_update_data():
        try:
            await hass.async_add_executor_job(client.update_data)
        except ConfigEntryNotReady as err:
            # e.g. the login server is unreachable: retry on the next update
            # instead of logging it as an unexpected error.
            raise UpdateFailed(str(err)) from err

    coordinator = DataUpdateCoordinator(
        hass,
        _LOGGER,
        name="sensor",
        update_method=async_update_data,
        update_interval=timedelta(minutes=5),
    )

    # Immediate refresh
    await coordinator.async_request_refresh()

    entities = []
    # Ensure data is updated before creating entities
    # (coordinator refresh above handles this, but we need data for entity creation loop)
    if not client.presence:
        await hass.async_add_executor_job(client.update_data)

    for i, child in enumerate(client._children):
        # _LOGGER.debug("Presence data for child "+str(child["id"])+" : "+str(client.presence[str(child["id"])]))
        if client.presence[str(child["id"])] == 1:
            if str(child["id"]) in client._daily_overview:
                _LOGGER.debug(
                    "Found presence data for childid "
                    + str(child["id"])
                    + " adding sensor entity."
                )
                entities.append(AulaSensor(hass, coordinator, child))
        else:
            entities.append(AulaSensor(hass, coordinator, child))

    global ugeplan
    global mu_opgaver
    if config[CONF_UGEPLAN]:
        ugeplan = True
    else:
        ugeplan = False
    if config.get(CONF_MU_OPGAVER, True):
        mu_opgaver = True
    else:
        mu_opgaver = False
    async_add_entities(entities, update_before_add=True)

    def custom_api_call_service(call: ServiceCall) -> ServiceResponse:
        if "post_data" in call.data and len(call.data["post_data"]) > 0:
            data = client.custom_api_call(call.data["uri"], call.data["post_data"])
        else:
            data = client.custom_api_call(call.data["uri"], 0)
        return data

    hass.services.async_register(
        DOMAIN,
        API_CALL_SERVICE_NAME,
        custom_api_call_service,
        schema=API_CALL_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )


class AulaSensor(Entity):
    def __init__(self, hass, coordinator, child) -> None:
        self._hass = hass
        self._coordinator = coordinator
        self._child = child
        self._client = hass.data[DOMAIN]["client"]

    @property
    def name(self):
        childname = self._client._childnames[self._child["id"]].split()[0]
        institution = self._client._institutions[self._child["id"]]
        return institution + " " + childname

    @property
    def state(self):
        """
        0 = IKKE KOMMET
        1 = SYG
        2 = FERIE/FRI
        3 = KOMMET/TIL STEDE
        4 = PÅ TUR
        5 = SOVER
        7 = PHYSICAL PLACEMENT (Mere info in "location")
        8 = HENTET/GÅET
        """
        if self._client.presence[str(self._child["id"])] == 1:
            states = [
                "Ikke kommet",
                "Syg",
                "Ferie/Fri",
                "Kommet/Til stede",
                "På tur",
                "Sover",
                "6",
                "7",
                "Gået",
                "9",
                "10",
                "11",
                "12",
                "13",
                "14",
                "15",
            ]
            daily_info = self._client._daily_overview[str(self._child["id"])]
            if daily_info["status"] == 7 and daily_info.get('location') is not None:
                return daily_info['location'].get('name', states[daily_info["status"]])
            return states[daily_info["status"]]
        else:
            _LOGGER.debug("Setting state to n/a for child " + str(self._child["id"]))
            return "n/a"

    @property
    def extra_state_attributes(self):
        if self._client.presence[str(self._child["id"])] == 1:
            daily_info = self._client._daily_overview[str(self._child["id"])]
            try:
                profilePicture = daily_info["institutionProfile"]["profilePicture"][
                    "url"
                ]
            except:
                profilePicture = None

        fields = [
            "location",
            "sleepIntervals",
            "checkInTime",
            "checkOutTime",
            "activityType",
            "entryTime",
            "exitTime",
            "exitWith",
            "comment",
            "spareTimeActivity",
            "selfDeciderStartTime",
            "selfDeciderEndTime",
        ]
        attributes = {}
        # _LOGGER.debug("Dump of ugep_attr: "+str(self._client.ugep_attr))
        # _LOGGER.debug("Dump of ugepnext_attr: "+str(self._client.ugepnext_attr))
        if mu_opgaver:
            attributes["mu_opgaver_data"] = self._client.mu_opgaver_data_attr.get(
                str(self._child["id"]), []
            )
            attributes["mu_opgaver_next_data"] = self._client.mu_opgaver_next_data_attr.get(
                str(self._child["id"]), []
            )
            #
            try:
                attributes["mu_opgaver"] = self._client.mu_opgaver_attr[
                    self._child["name"].split()[0]
                ]
            except:
                attributes["mu_opgaver"] = "Min Uddannelse Opgaver not available"
            try:
                attributes["mu_opgaver_next"] = self._client.mu_opgaver_next_attr[
                    self._child["name"].split()[0]
                ]
            except:
                attributes["mu_opgaver_next"] = "Not available"
                _LOGGER.debug(
                    "Could not get Min Uddannelse Opgaver for next week for child "
                    + str(self._child["name"].split()[0])
                    + ". Perhaps not available yet."
                )
        # Skolemad (Pay4it widget 0118).
        skolemad = self._client.skolemad_attr.get(self._child["name"].split()[0])
        if skolemad is not None:
            this_week = skolemad.get("this", {})
            attributes["skolemad_today"] = this_week.get(
                dt_util.now().strftime("%Y-%m-%d")
            )
            attributes["skolemad"] = this_week
            attributes["skolemad_next"] = skolemad.get("next", {})
        if ugeplan:
            if "0062" in self._client.widgets:
                try:
                    attributes["huskelisten"] = self._client.huskeliste[
                        self._child["name"].split()[0]
                    ]
                except:
                    attributes["huskelisten"] = "Not available"
            try:
                attributes["ugeplan"] = self._client.ugep_attr[
                    self._child["name"].split()[0]
                ]
            except:
                attributes["ugeplan"] = "Not available"
            try:
                attributes["ugeplan_next"] = self._client.ugepnext_attr[
                    self._child["name"].split()[0]
                ]
            except:
                attributes["ugeplan_next"] = "Not available"
                _LOGGER.debug(
                    "Could not get ugeplan for next week for child "
                    + str(self._child["name"].split()[0])
                    + ". Perhaps not available yet."
                )
        if self._client.presence[str(self._child["id"])] == 1:
            for attribute in fields:
                if attribute == "exitTime" and daily_info[attribute] == "23:59:00":
                    attributes[attribute] = None
                else:
                    try:
                        attributes[attribute] = datetime.strptime(
                            daily_info[attribute], "%H:%M:%S"
                        ).strftime("%H:%M")
                    except:
                        attributes[attribute] = daily_info[attribute]
            attributes["profilePicture"] = profilePicture
            attributes["institutionProfileId"] = daily_info["institutionProfile"]["id"]
        # Planned komme/gå for today and the coming days (list of dicts, one per date).
        attributes["presence_templates"] = getattr(
            self._client, "_presence_templates", {}
        ).get(str(self._child["id"]), [])
        return attributes

    @property
    def should_poll(self):
        """No need to poll. Coordinator notifies entity of updates."""
        return False

    @property
    def available(self):
        """Return if entity is available."""
        return self._coordinator.last_update_success

    @property
    def unique_id(self):
        unique_id = "aula" + str(self._child["id"])
        _LOGGER.debug("Unique ID for child " + str(self._child["id"]) + " " + unique_id)
        return unique_id

    @property
    def icon(self):
        return "mdi:account-school"

    async def async_update(self):
        """Update the entity. Only used by the generic entity update service."""
        await self._coordinator.async_request_refresh()

    async def async_added_to_hass(self):
        """When entity is added to hass."""
        self.async_on_remove(
            self._coordinator.async_add_listener(self.async_write_ha_state)
        )
