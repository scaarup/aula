[![Current Release](https://img.shields.io/github/release/scaarup/aula/all.svg?style=plastic)](https://github.com/scaarup/aula/releases) [![Github All Releases](https://img.shields.io/github/downloads/scaarup/aula/total.svg?style=plastic)](https://github.com/scaarup/aula/releases) [![hacs_badge](https://img.shields.io/badge/HACS-Default-41BDF5.svg?style=plastic)](https://github.com/hacs/integration)

# Aula

This is a custom component for Home Assistant to integrate Aula.

- Installable and updatable via HACS
- UI config flow
- School schedules as Home Assistant calendars
- Booked meetings (skole-hjem-samtaler, forældresamtaler) as Home Assistant calendars (opt-in)
- "Ugeplaner/Ugenoter" from "Min Uddannelse", "Meebook", "EasyIQ" and "Docendo"
- "Opgaver" from "Min Uddannelse"
- Messages - if there are unread messages, we turn a binary sensor on and populate it with the message details.
- "Huskelisten" from "Systematic"
- Use the builtin service to interact directly with Aulas API.

  "Ugeplaner/ugenoter/huskelisten" are stored as sensor attributes. Can be rendered like:

  ```yaml
  {{ state_attr("sensor.hojelse_skole_emilie", "ugeplan") }}
  ```

  And visualized in your dashboard with the markdown card:

  ```yaml
  type: markdown
  content: '{{ state_attr("sensor.hojelse_skole_emilie", "ugeplan") }}'
  title: Ugeplan for Emilie
  ```

  Another example using vertical-stack and collapsable-cards:

  ![image](https://user-images.githubusercontent.com/8055470/200306258-1c9e98ff-75d9-4111-994c-a69833e40c61.png)

```yaml
type: vertical-stack
cards:
  - type: custom:collapsable-cards
    title: Ugeplan Emilie
    cards:
      - type: markdown
        content: '{{ state_attr("sensor.hojelse_skole_emilie", "ugeplan") }}'
  - type: custom:collapsable-cards
    title: Ugeplan Emilie, næste uge
    cards:
      - type: markdown
        content: '{{ state_attr("sensor.hojelse_skole_emilie", "ugeplan_next") }}'
  - type: custom:collapsable-cards
    title: Ugeplan Rasmus
    cards:
      - type: markdown
        content: '{{ state_attr("sensor.hojelse_skole_rasmus", "ugeplan") }}'
  - type: custom:collapsable-cards
    title: Ugeplan Rasmus, næste uge
    cards:
      - type: markdown
        content: '{{ state_attr("sensor.hojelse_skole_rasmus", "ugeplan_next") }}'
```

   ![image](https://user-images.githubusercontent.com/8055470/199254249-3bf441bc-7dce-4f5d-a809-d119d20a7b2b.png)

- Lots of small fixes and optimizations

## Installation

#### HACS

- Ensure that HACS is installed.
- Search for and install the "Aula" integration.
- Restart Home Assistant.

#### Manual installation

- Download the latest release.
- Unpack the release and copy the custom_components/aula directory into the custom_components directory of your Home Assistant installation.
- Restart Home Assistant.

## Setup

Shortcut:<br>
[![](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=aula)

- Go to Settings -> Integrations -> Add Integration
- Search for "Aula" and follow the instructions in the config flow.

### Booked meetings (samtaler)

Enable "booked meetings" when adding the integration, or later under the integration's
**Configure** options. Each child then gets a `calendar.samtaler_<name>` calendar with
the time you booked for every skole-hjem-samtale and forældresamtale in Aula — only
your own booked slot, not the whole booking period, and not other families' slots.
Events are titled with the child's first name, e.g. "Emilie: Skole-hjem-samtale".
Meetings are looked up 100 days ahead and refreshed every 30 minutes. A meeting you have
not booked a time for yet does not appear.

### Ugeplaner (weekly plans)

Enable "ugeplaner" when adding the integration, or later under **Configure**. The
integration picks the ugeplan source from the widgets your school has enabled in Aula:

| Source | Aula widget |
|---|---|
| Min Uddannelse | 0029 / 0023 |
| Meebook | 0004 |
| EasyIQ | 0001 / 0128 / 0142 |
| Docendo | 0057 |

This week's and next week's plan are stored in the `ugeplan` and `ugeplan_next`
attributes of the child's sensor. For EasyIQ and Docendo, lessons are also added to the
child's "Ugeplan <name>" calendar.

The same plans are also available as structured data in `ugeplan_json` and
`ugeplan_next_json` (no HTML). The plan is split at its headings, so you can pick a
day or the general information without parsing HTML:

```yaml
sections:
  - heading: "Vigtig information"
    text: "..."
  - heading: "Mandag 03/11"
    weekday: 0          # 0 = Monday, only set when the heading starts with a weekday
    text: "08:00-09:00 Dansk\n..."
```

```yaml
# Today's plan, e.g. for a notification or TTS
{{ (state_attr("sensor.hojelse_skole_emilie", "ugeplan_json").sections
    | selectattr("weekday", "defined") | selectattr("weekday", "eq", now().weekday())
    | map(attribute="text") | list)[0] | default("Ingen ugeplan i dag") }}
```

The value is empty when there is no plan. How well the sections map to days depends on
how the school's source structures its plan. Plans without headings (Min Uddannelse free
text) are split at short bold lines such as a subject name, and have no `weekday`. `ugeplan` and `ugeplan_next` are unchanged.

**Meebook:** Meebook delivers its plan structured, so `ugeplan_json` is built from that data instead of splitting the HTML. There is one section per item, and each has a `date` (ISO) and, when the item has a subject, a `subjects` list in addition to `heading`, `weekday` and `text`. `subjects` is left out when the item has no subject. A day without items gets one section with empty text. This makes it possible to match an item to a lesson by its subject:

```yaml
sections:
  - heading: "mandag 7. dec."
    weekday: 0
    date: "2026-12-07"
    subjects: ["Dansk"]
    text: "Vi arbejder i stationer..."
```

**EasyIQ:** EasyIQ SkolePortal (widgets `0001` / `0128` / `0142`) also builds `ugeplan_json` / `ugeplan_next_json` directly from EasyIQ's structured data with `date` (ISO) and `subjects` on scheduled items. When "Generelt om ugen" is visible and non-empty, it is exposed as a top-level `general_note` field (plain text) instead of inside `sections`:

```yaml
general_note: "Kære forældre..."
sections:
  - heading: "Mandag 07/12"
    weekday: 0
    date: "2026-12-07"
    subjects: ["Dansk"]
    text: "08:00-09:00 Læsning\nBo\nLæs side 4"
```

**Docendo:** Docendo returns one weekplan per class. The plan is matched to a child by the
class shown in Aula (e.g. "4I"), ignoring case, spaces and punctuation. With one child, an
unmatched plan is still shown; with several children, a plan that matches none of their
classes is skipped (logged at debug level). Docendo plans are refreshed every 30 minutes.

> Ugeplaner are read through the same unofficial widget endpoints that Aula's own web
> page uses, and can change without notice. If an update breaks them, you can go back to
> the previous version in HACS (Aula → ⋮ → Redownload → pick the version).

### Known issues
- You must use the guardian MitID, childlogin is not supported.
- The config flow does not currently support a reconfiguration. Meaning when your password expires, the integration must be deleted and added again, in order to update the password.

## Support
Join our Discord https://discord.gg/SnfRg3DWG6 and feel free to ask in #homeassistant
