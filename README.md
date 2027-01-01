# Skylight for Home Assistant

A custom [Home Assistant](https://www.home-assistant.io/) integration for the [Skylight Calendar Frame](https://www.ourskylight.com/). It brings your frame's calendar events, chores, meals, Task Box, shopping and to-do lists, reward stars, and device settings (brightness, slideshow speed, sleep mode) into Home Assistant, and lets you send photos to the frame.

It talks to Skylight's cloud service, so it works with any Home Assistant installation that can reach the internet. The frame doesn't need to be on the same network.

> **Upgrading from v2.x or an older fork?** v3.0.0 is a breaking change. Read [Upgrading](#upgrading) before you update.

---

## Contents

- [Requirements](#requirements)
- [Installation](#installation): [Marketplace](#option-a-marketplace-recommended) · [Manual](#option-b-manual-installation)
- [Client library](#client-library)
- [Setup](#setup)
- [What you get](#what-you-get)
- [Dashboard examples](#dashboard-examples) · [Automation examples](#automation-examples)
- [Actions](#actions) · [Chores](#working-with-chores) · [Photos](#uploading-photos-and-videos) · [Calendar events](#creating-calendar-events)
- [Troubleshooting](#troubleshooting)
- [Upgrading](#upgrading)
- [Development and tests](#development-and-tests) · [Design standard](#design-standard)
- [The Skylight clients](#the-skylight-clients)

---

## The Skylight clients

Four clients, one wire. The canonical contract — an OpenAPI 3.1 spec with
per-operation provenance, per-domain digests, and a conformance matrix across
all of them — lives in its own repo,
[skylight-community/skylight-openapi](https://github.com/skylight-community/skylight-openapi),
rendered at
[skylight-community.github.io/skylight-openapi](https://skylight-community.github.io/skylight-openapi/).

| Repo | What it is | Status |
|---|---|---|
| [skylight-community/skylight-openapi](https://github.com/skylight-community/skylight-openapi) | The wire contract: the OpenAPI 3.1 spec, per-domain digests, and the cross-client conformance matrix. | Maintained |
| [skylight-community/skylight-api](https://github.com/skylight-community/skylight-api) | The Python SDK (`pip install skylight_api`): aiohttp-native, typed, refuses locally where the wire fails silently. | Beta, 0.x |
| [skylight-community/pyskylight](https://github.com/skylight-community/pyskylight) | The async Python client (aiohttp): an independent implementation of the same wire, consolidating into this ecosystem ([#94](https://github.com/skylight-community/skylight_calendar/issues/94)). | Beta, 2026.12.x |
| **[skylight-community/skylight_calendar](https://github.com/skylight-community/skylight_calendar)** | The Home Assistant integration (HACS): calendar events, chores, meals, lists, stars, Task Box, device settings and photo upload as entities and actions. | Maintained, 3.x |
| [skylight-community/skylight-cli](https://github.com/skylight-community/skylight-cli) | The terminal client, written in Blood: a noun-verb surface at parity with the SDK, names instead of ids, tokens that renew silently, an agent skill embedded in the binary. | Pre-alpha, personal use |

---

## Requirements

- Home Assistant **2026.12 or newer** (the release this integration is tested on), with any installation type: Home Assistant OS (Green, Yellow, Raspberry Pi, a virtual machine), Supervised, Container (Docker) or Core (Python virtual environment).
- A Skylight account that can sign in to the Skylight app, with at least one frame.
- For one-click installs and updates: the built-in **Marketplace**.

The YAML examples use current Home Assistant syntax (`action:` and `triggers:`).

---

<!-- ha-marketplace:exclude-start -->
## Installation

Every step works from a web browser on any computer, phone or tablet that can open Home Assistant.

### Option A: Marketplace (recommended)

Click this button to open Skylight in your Home Assistant's Marketplace:

[![Open your Home Assistant instance and open a repository inside the Marketplace.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=skylight-community&repository=skylight_calendar&category=integration)

Then select **Install**, check the version, select **Install** again, restart Home Assistant if asked, and continue with [Setup](#setup). Or step by step:

**Through the Marketplace.** HACS is built in as the Marketplace, so there's nothing extra to install, and Skylight is in its default catalog — no link to paste and no GitHub account needed.

1. Go to **Settings → Marketplace**. If this is your first visit, accept the first-run notice.
2. Search for **Skylight** and open it.
3. Select **Install**, check the version in the dialog, then select **Install** again.
4. If asked to restart, use the restart repair under **Settings → System → Repairs**.
5. Continue with [Setup](#setup).

If the search doesn't find it, your instance's catalog predates Skylight's listing (2026-12-14). The Marketplace refreshes its catalog every six hours, or restart Home Assistant to refresh it now. **Add from link** with `https://github.com/skylight-community/skylight_calendar` works as a fallback (choose **Integration** if asked; adding a link needs the Marketplace connected to a GitHub account).

You're told when updates are available. Installs made through HACS on an older release were moved to the Marketplace automatically by Home Assistant 2026.11.

### Option B: Manual installation

You need a folder named `skylight` inside the `custom_components` folder of your Home Assistant configuration folder, so that this file exists:

```text
<configuration folder>/custom_components/skylight/manifest.json
```

**1. Download the integration.** On the [repository page](https://github.com/skylight-community/skylight_calendar), select **Code → Download ZIP**, or download the latest release from the [Releases page](https://github.com/skylight-community/skylight_calendar/releases). Then unzip it:

- **Windows:** right-click the file → **Extract All…**
- **macOS:** double-click the file.
- **Linux or ChromeOS:** open it in your file manager, or run `unzip <file>.zip`.

Inside is `custom_components/skylight/`. That `skylight` folder is the one you copy.

**2. Find your configuration folder.** It's the folder that contains `configuration.yaml`. Where it is, and how you reach it, depends on how you run Home Assistant:

| Installation type | Configuration folder | Ways to copy files into it |
|---|---|---|
| **Home Assistant OS** or **Supervised** | `/config` (some add-ons show it as `/homeassistant`) | The **Samba share** add-on; the **Studio Code Server** or **File editor** add-on (upload from the browser); or the **Terminal & SSH** add-on with `scp` |
| **Container (Docker)** | The host folder you mapped to `/config`, for example `-v /opt/homeassistant:/config` | Copy into that host folder |
| **Core (Python virtual environment)** | `~/.homeassistant`, or the folder you pass with `--config` | Copy into it |

If you use the **Samba share** add-on, open the share from your computer:

- **Windows:** type `\\homeassistant.local\config` (or `\\<Home Assistant IP address>\config`) in File Explorer's address bar.
- **macOS:** in Finder, choose **Go → Connect to Server…** and enter `smb://homeassistant.local/config`.
- **Linux:** open `smb://homeassistant.local/config` in your file manager.

If you use **Terminal & SSH**, run this from a terminal on your computer (PowerShell on Windows 10 or 11, Terminal on macOS or Linux), in the unzipped folder:

```bash
scp -r custom_components/skylight root@homeassistant.local:/config/custom_components/
```

**3. Copy the folder.** Create a `custom_components` folder inside the configuration folder if there isn't one, then copy `skylight` into it. A common mistake is copying the whole download, which leaves an extra level such as `custom_components/skylight_calendar-main/custom_components/skylight/`. Home Assistant can't find the integration when it's nested like that.

**4. Restart Home Assistant**, then continue with [Setup](#setup).

To update a manual install later, replace the `skylight` folder with the new one and restart.
<!-- ha-marketplace:exclude-end -->

---

## Client library

The integration talks to Skylight through
[`skylight_api`](https://github.com/skylight-community/skylight-api), pinned in
the integration manifest — Home Assistant installs it at setup, and the test
suite runs against the same pinned version, so what the tests exercise is what
deploys. Never vendor a copy: fix the library, release, and bump the pin.

The wire's source of truth is its own repo —
[skylight-community/skylight-openapi](https://github.com/skylight-community/skylight-openapi)
(rendered at
[skylight-community.github.io/skylight-openapi](https://skylight-community.github.io/skylight-openapi/)):
the OpenAPI 3.1 contract with per-operation provenance, per-domain digests in
`docs/`, and a conformance matrix — and this integration is checked against it.

## Setup

1. Go to **Settings → Devices & Services → Add Integration** and choose **Skylight**, or use this button:

   [![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=skylight)
2. Enter the email and password you use in the Skylight app.
3. If your account has more than one frame, pick the one to add. To add another frame later, run **Add Integration → Skylight** again. Frames that are already set up aren't offered.

**How sign-in works.** Home Assistant signs in on Skylight's own sign-in page for you, over HTTPS, the same way your browser would, and links the account with OAuth2 (authorization code with PKCE). Your password is used once and isn't stored; Home Assistant keeps only the email (to fill it in next time) and a refresh token, which it renews automatically. You won't need to sign in again unless you sign out of Skylight everywhere or revoke access. The sign-in is only ever posted to Skylight's own domain, and never forwarded to another host by a redirect.

**Email verification.** If your Skylight account emails a verification code after the password, setup asks for it in a second step and finishes the sign-in itself — the password is sent once, the code step never repeats it. If that step doesn't complete, setup falls back to the browser route below, which handles verification natively.

If Skylight changes its sign-in page and direct sign-in stops working, setup switches to signing in from your browser instead: open the link it shows, sign in, then copy the `code` from the address bar of the page you land on (or the whole address) and paste it into Home Assistant within about 30 seconds. If you use two-factor authentication, finish the emailed verification code and reach your Skylight dashboard first, then open the link again: it returns the `code` immediately. The `code` is the one in the address bar, not the verification code Skylight emails.

### Polling intervals

**Settings → Devices & Services → Skylight → Configure** sets how often each kind of data is fetched, in seconds (30–7200):

| Option | Default | Covers |
|---|---|---|
| Calendar | 300 | Calendar events (14 days back to 60 days ahead; other dates are fetched when viewed) and connected calendars |
| Lists | 120 | Shopping and to-do lists |
| Chores, meals and rewards | 300 | Chores, meal plans, star totals, Task Box |
| Frame settings | 600 | Brightness, sleep schedule, other device settings |
| Photos | 900 | Latest frame photo |

Saving reloads the integration. Frame settings and connected-calendar lists are only downloaded when they've changed (`If-None-Match`), so polling those more often costs little. Chores, lists, rewards and photos are always downloaded in full, because Skylight doesn't reliably signal when those change.

---

## What you get

| HA platform | Entities | Notes |
|---|---|---|
| `calendar` | One combined calendar, plus one per Skylight source calendar | Polls 14 days back to 60 days ahead; a calendar view outside that range is fetched from Skylight when you open it (and falls back to the polled events if that fetch fails). `calendar.get_events` works. Create events on the combined calendar; edit and delete them on any writable source calendar. |
| `todo` | One per Skylight list (Grocery, To-Do, custom lists), plus one chore list per family member | Add, rename, complete and delete. A chore added to a person's list is assigned to them, and its due date sets the chore's day; added without one it is undated, and clearing the date later clears it on Skylight too. |
| `sensor` | See [Sensors](#sensors) | Full details are in each sensor's attributes, for dashboards and automations. |
| `switch` | Sleeping, sleep mode, night light, show captions, show heart, blur effect, start sound, side by side | Changes the frame directly. **Sleeping** puts the screen to sleep now and wakes it; the rest are settings. |
| `number` | Brightness (1–255), slideshow speed (0–240 s), night light brightness, sleep sound volume | Changes the frame directly. The frame ignores a brightness of 0, so 1 is the lowest you can set. |
| `time` | Sleeps at, wakes at | The frame's sleep schedule. |
| `binary_sensor` | Calendar Plus, Screen asleep (deprecated), activated | Read-only. *Calendar Plus* (diagnostic) is whether the frame has Calendar Plus, as the frame reports it — the thing star removal needs; *Screen asleep* is whether the display is off right now — the same state as the **Sleeping** switch, which can also act on it, so it stays only for existing automations and will be removed in a future release. The *sleep mode* switch is whether the schedule is on. |
| `image` | Latest frame photo | |

Entities are only created for settings your frame reports. What Skylight reports varies by hardware, and a missing setting means "not supported on this frame" rather than "off". `sleep_mode`, `nightlight_color`, `sleep_sound`, `slideshow_style` and `timezone` are read-only diagnostic sensors instead of drop-down controls: only one value of each has ever been seen, and a guessed list of options would give controls that fail. One setting can be reported but empty: `sensor.<frame>_sleep_sound` reads `off` when the frame reports `sleep_sound: null` — no sleep sound selected — which is how the frame says "none", and the app shows it the same way.

**Sleeping** (`switch.<frame>_sleeping`) puts the screen to sleep now and wakes it. It is separate from **Sleep mode**, which arms the schedule. A Calendar frame has no "sleep now" command of its own — it only follows its sleep schedule — so the switch works through that schedule: turning it on moves *Sleeps at* to a minute or two from now (remembering the real time), and the screen sleeps when that minute passes; turning it off moves *Wakes at* to a minute or two from now and then puts both times back, and the screen wakes. Allow one to two minutes either way. The switch turns on the moment you turn it on — the screen follows when the minute passes — and its `pending` attribute says when; **Screen asleep** shows the screen itself. Turning it on again before that minute changes nothing. A natural wake — the schedule reaching *Wakes at* — turns it off on its own and the remembered time is put back then; turning it on again right after turning it off — within the first minute or so, while the frame can still be told in time — keeps the screen asleep; once the wake is less than a minute away it puts the schedule back and starts a fresh sleep instead. If the frame is asleep on its own schedule, turning Sleeping off can't wake it early: change *Wakes at* instead. Sleep mode must be on for the schedule to act. **While an override is in motion the frame's real sleep schedule is temporarily changed** — the Skylight app shows the moved *Sleeps at* / *Wakes at* until it is put back, which happens on its own at the latest when the frame next wakes. Everything runs on the frame's own time zone, which the frame reports; a *Sleeps at* or *Wakes at* you change meanwhile is kept.

### Sensors

Entity IDs are built from your frame's name and each family member's name. The examples on this page use a frame named **Family** and people named **Alex** and **Sam**. Look up your own IDs in **Developer Tools → States**.

| Entity | State | Attributes |
|---|---|---|
| `sensor.<frame>_chores_today` | Number of chores | `chores[]` (id, summary, description, emoji, status, reward_points, start_date, start_time, completed_on, recurrence_rrule, routine, assignee_id, assignee) and `by_status` |
| `sensor.<person>_chores_today` | Number of chores for that person | Same `chores[]` as above, for that person only |
| `sensor.<frame>_meals_today` | Number of meals | `meals[]` (id, summary, category, recipe_title, recipe_description, note, recurrence_rrule, instances) and `by_slot` |
| `sensor.<frame>_all_chores` | Number of chores on the frame, every family member included | `chores[]` — one entry per chore with its `assignee_id`, dates, status and reward — and `by_status` counts, so an automation can read out or count chores across the whole family; the per-member `chores today` sensors and the to-do lists cover one person at a time. |
| `sensor.<frame>_all_meals` | Number of meals this week | `meals[]` (same fields as `meals_today` plus `dates[]`, the in-window occurrence dates) and `by_slot`, `by_date` |
| `sensor.<frame>_breakfast_today`, `_lunch_today`, `_dinner_today`, `_snack_today` (named after the frame's own slot labels) | Meal names separated by commas, or `none` | `category_id` (this slot's ID on your frame — what `meal_category_id` wants in `plan_meal` and `create_recipe`; IDs differ per account) and full details in `meals[]` A slot you switched off in the Skylight app has no sensor. |
| `sensor.<person>_stars` | Current star balance | One per family member |
| `sensor.<frame>_task_box` | Number of items | `items[]`: reusable chore templates the frame picks from when adding a chore (summary, emoji, reward_points, routine) |
| `image.<frame>_latest_photo` | Most recent photo | Videos on the frame are skipped: the entity shows the newest item that is a photo. Skylight only returns photos sent by the account you signed in with, not photos other people sent to the same frame. |

### Skylight Buddy

A Buddy paired to the frame gets its own device in Home Assistant, named as in the Skylight app:

| HA platform | Entities | Notes |
|---|---|---|
| `switch` | Night light; one `<label> alarm` per alarm | Turns that alarm on or off. Attributes: `time`, `rrule`, `fires_on`, `sound`, `volume`, `snoozable`. |
| `number` | Night light brightness, sleep sound volume; `<label> alarm volume` per alarm | |
| `time` | `<label> alarm time` per alarm | Sent as `HH:MM`. |

Alarms created in the Skylight app appear after the next frame-settings poll. A Buddy's `wakes_at` and `sleeps_at` are separate from its alarms and read `null`.

---

## Dashboard examples

Every sensor keeps the full record for each item in its attributes, so a **Markdown card** with a template can show whatever detail you want. Replace `family`, `alex` and `sam` with the names in your own entity IDs.

### Today's chores (whole family)

```yaml
type: markdown
title: Today's chores
content: |
  {% for c in state_attr('sensor.family_chores_today', 'chores') or [] %}
  ### {{ c.emoji or '📋' }} {{ c.summary }}
  {% if c.description %}> {{ c.description }}{% endif %}
  - **Assigned to:** {{ c.assignee or 'Anyone' }}
  - **Reward:** ⭐ {{ c.reward_points or 0 }}
  - **Status:** {{ c.status }}{% if c.start_time %} · Due at {{ c.start_time }}{% endif %}
  {% if c.recurrence_rrule %}- **Repeats:** `{{ c.recurrence_rrule }}`{% endif %}

  {% endfor %}
```

### Today's chores (one person)

```yaml
type: markdown
title: Alex's chores today
content: |
  {% set chores = state_attr('sensor.alex_chores_today', 'chores') or [] %}
  {% if chores | length == 0 %}
  🎉 Nothing on your list today.
  {% else %}
  {% for c in chores %}
  - {{ c.emoji or '☐' }} **{{ c.summary }}** {% if c.status == 'complete' %}✅{% endif %}
    {% if c.reward_points %}⭐ {{ c.reward_points }}{% endif %}
    {% if c.start_time %}· {{ c.start_time }}{% endif %}
  {% endfor %}
  {% endif %}
```

### Today's meals

```yaml
type: markdown
title: Today's meals
content: |
  {% for m in state_attr('sensor.family_meals_today', 'meals') or [] %}
  ### {{ m.category }}: {{ m.summary }}
  {% if m.recipe_title and m.recipe_title != m.summary %}*Recipe:* **{{ m.recipe_title }}**{% endif %}
  {% if m.recipe_description %}{{ m.recipe_description }}{% endif %}
  {% if m.note %}> Note: {{ m.note }}{% endif %}

  {% endfor %}
```

The per-slot sensors have the meal name as their state, so ordinary entity cards work:

```yaml
type: glance
title: Today's menu
entities:
  - entity: sensor.family_breakfast_today
    name: Breakfast
  - entity: sensor.family_lunch_today
    name: Lunch
  - entity: sensor.family_dinner_today
    name: Dinner
```

### Task Box

```yaml
type: markdown
title: Task Box
content: |
  {% for t in state_attr('sensor.family_task_box', 'items') or [] %}
  - {{ t.emoji or '☐' }} **{{ t.summary }}**{% if t.reward_points %} · ⭐ {{ t.reward_points }}{% endif %}{% if t.routine %} · _routine_{% endif %}
  {% endfor %}
```

### Lists, stars and calendar

The built-in cards work as they are:

```yaml
type: todo-list
entity: todo.grocery_list
```

```yaml
type: glance
title: Family stars
entities:
  - sensor.alex_stars
  - sensor.sam_stars
```

```yaml
type: calendar
entities:
  - calendar.family_calendar
```

Skylight list items only have a name: no description, due date or reward. Use a chore if you need those.

---

## Automation examples

**Read out today's chores at breakfast** (use your own text-to-speech and speaker entities):

```yaml
alias: Morning chores announcement
triggers:
  - trigger: time
    at: "07:30:00"
actions:
  - action: tts.speak
    target:
      entity_id: tts.google_translate_en_com
    data:
      media_player_entity_id: media_player.kitchen_display
      message: >
        Good morning. Today's chores:
        {% for c in state_attr('sensor.family_chores_today', 'chores') or [] %}
        {{ c.assignee or 'Someone' }}: {{ c.summary }}.
        {% endfor %}
```

**Celebrate a star milestone:**

```yaml
alias: Star milestone
triggers:
  - trigger: numeric_state
    entity_id: sensor.sam_stars
    above: 100
actions:
  - action: notify.notify
    data:
      message: "🎉 Sam just passed 100 stars!"
```

**Sleep the frame when the alarm is armed** (and the mirror image — `switch.turn_off` on `to: disarmed` — wakes it):

```yaml
alias: Frame sleeps when we leave
triggers:
  - trigger: state
    entity_id: alarm_control_panel.home
    to: armed_away
actions:
  - action: switch.turn_on
    target:
      entity_id: switch.kitchen_sleeping
```

**Dinner reminder with the dish name:**

```yaml
alias: Dinner reminder
triggers:
  - trigger: time
    at: "17:00:00"
conditions:
  - condition: template
    value_template: "{{ states('sensor.family_dinner_today') != 'none' }}"
actions:
  - action: notify.notify
    data:
      message: "Dinner in one hour: {{ states('sensor.family_dinner_today') }}"
```

**Dim the frame at night:**

```yaml
alias: Skylight night dim
triggers:
  - trigger: time
    at: "21:00:00"
actions:
  - action: number.set_value
    target:
      entity_id: number.family_brightness
    data:
      value: 40
```

---

## Actions

All actions are in the `skylight` domain, and you can try them in **Developer Tools → Actions**. Each takes an optional `frame_id`, which you only need when more than one frame is set up. After a successful call, the affected data refreshes straight away instead of waiting for the next poll.

| Action | What it does |
|---|---|
| `skylight.upload_media` | Send a photo or short video to the frame. See [Uploading photos and videos](#uploading-photos-and-videos). |
| `skylight.create_event` | Add a calendar event, optionally for one or more family members. `calendar` puts it on a connected calendar instead of the frame's own. See [Creating calendar events](#creating-calendar-events). |
| `skylight.get_calendars` | List the calendars connected to the frame (name, account, IDs and whether each is editable), for the `calendar` field. Returns data. |
| `skylight.get_photos` | List the photos and videos on the frame with their IDs, newest first, to find the `photo_id` for `delete_photo` (`message_id` is the old field name, still accepted). Returns data. |
| `skylight.get_events` | List events with their IDs and family members. Returns data. |
| `skylight.get_meals` | List planned meals between two dates with slot, recipe and per-date counts. Returns data. |
| `skylight.get_recipes` | List every recipe saved on the frame with its ID, text and meal slot, including recipes that aren't on the meal plan. Returns data. |
| `skylight.update_event` | Change an event's title, time, notes, place or family members. |
| `skylight.delete_event` | Permanently delete one event. |
| `skylight.create_chore` | Add a chore for one or more family members. Skylight creates one chore per person. |
| `skylight.update_chore` | Change the reward and/or emoji of an existing chore. |
| `skylight.complete_chore` | Complete a chore and credit a chosen family member, including up-for-grabs chores. |
| `skylight.delete_chore` | Permanently delete a chore, including every occurrence of a repeating one. |
| `skylight.create_task` | Add an unscheduled item to the Task Box. |
| `skylight.create_list` | Create a shopping or to-do list. Skylight requires a colour: it defaults to Cyan, and any Skylight palette name (Sprout, Blue, Coral, …) or hex value is accepted (matched without regard to case or surrounding spaces); anything else is refused before the list is created. |
| `skylight.delete_list` | Permanently delete a list and its items. |
| `skylight.delete_photo` | Permanently delete one uploaded photo or video from the frame. |
| `skylight.create_reward` | Add a reward that can be bought with stars. Skylight stores one reward per family member, so this creates one per ID given. |
| `skylight.get_rewards` | List rewards with their IDs, star cost and family member, to find the `reward_id` and `category_id` for `redeem_reward`. Returns data. |
| `skylight.redeem_reward` | Spend a family member's stars on a reward. |
| `skylight.add_stars` | Give stars to family members (by name with `who`, or by `category_ids`) without a chore, like the app's Give stars. |
| `skylight.remove_stars` | Take stars away from family members. Skylight only allows this with a Calendar Plus subscription; the integration checks first and refuses with a clear message instead of Skylight's rejection. |
| `skylight.create_recipe` | Add a recipe to the meal planner. Returns the new `recipe_id` if you ask for a response. |
| `skylight.plan_meal` | Put a recipe in a meal slot on a given day. |
| `skylight.add_recipe_to_grocery_list` | Add a recipe's ingredients to the default grocery list. |

**Who can run them.** When a signed-in Home Assistant user runs an action (from Developer Tools, a dashboard button and so on), that user needs control of the frame's calendar entity, and `upload_media` and `delete_photo` also need an administrator. Calls with no user attached, such as most automations, are allowed.

**Finding IDs.** Family member `category_id`s, meal slot `meal_category_id`s and `recipe_id`s are in the sensor attributes above. For example, `sensor.<frame>_chores_today` lists each chore's `assignee_id`, and `sensor.<frame>_meals_today` shows each meal's recipe and slot. Meal slot IDs differ per account, so don't copy one from another household: each Breakfast/Lunch/Dinner/Snack sensor shows its own as `category_id`. A list's `list_id` is the last part of the matching todo entity's unique ID. A photo or video's `photo_id` (`message_id` is the old field name, still accepted) comes from `skylight.get_photos`, or the `id` attribute of `image.<frame>_latest_photo` for the newest one.

```yaml
# Plan Tuesday's dinner and send the ingredients to the grocery list
- action: skylight.plan_meal
  data:
    date: "2026-09-01"
    meal_category_id: "1234567"   # your frame's Dinner slot — the Dinner sensor's category_id
    recipe_id: "1234567"
- action: skylight.add_recipe_to_grocery_list
  data:
    recipe_id: "1234567"
```

---

## Working with chores

### Chore IDs

Each chore in `sensor.<frame>_chores_today` has an `id` in one of three forms:

| Form | Example | Used for |
|---|---|---|
| Series ID | `12345` | One-off chores, and chores that repeat after completion |
| Series ID + date | `12345-2026-11-04` | One day of a repeating all-day chore |
| Series ID + date + time | `12345-2026-11-04-1400` | One day of a repeating chore scheduled at a time of day (here 14:00) |

Pass IDs exactly as listed. Don't add a date to a bare ID, and keep the date and time on an occurrence ID even when you complete it late.

### Creating chores

```yaml
# Saturday bin duty: one chore each for two people
action: skylight.create_chore
data:
  summary: Take out the bins
  start: "2026-09-05"
  start_time: "17:30:00"
  assignees: ["Alex", "Sam"]   # or category_ids: ["1234567"]
  description: Green bin this week
```

Names are matched against the frame's family members, ignoring case. A frame's category list also includes calendars such as `US Holidays`; those are rejected rather than silently used. An unknown name gets an error that lists the valid names.

You can also add a chore to a family member's to-do list in Home Assistant. It's assigned to them, and its due date becomes the chore's day. An item added without a due date is an undated chore — Skylight lists it without a date until one is set, from the Skylight app or by giving the item a due date in Home Assistant.

### Chores that repeat after completion

`skylight.create_chore` accepts `renewal_interval` and `renewal_unit` (`day`, `week` or `month`) together. Skylight schedules the next one from the day it was actually completed, so a 30-day chore finished late on 4 November is next due on 4 December.

```yaml
action: skylight.create_chore
data:
  summary: Replace pre-filter
  up_for_grabs: true
  renewal_interval: 30
  renewal_unit: day
```

`start` optionally sets the first due date. Without it the chore is undated: Skylight lists it without a date until one is set. Don't combine renewal with `recurrence_set` or `recurring_until`.

### Changing a chore's reward or emoji

`skylight.update_chore` changes `reward_points`, `emoji`, or both. Fields you leave out stay the same, and `reward_points: 0` removes the reward. It doesn't complete the chore or award stars.

```yaml
action: skylight.update_chore
data:
  chore_id: "12345"
  emoji: 🧹
  reward_points: 1
```

Use the series ID: for `12345-2026-11-04`, pass `12345`. The change applies to every occurrence. Creating and editing are separate calls, so if an edit fails, retry only the edit, not the create.

### Completing a chore for someone

Ticking a chore on a family member's to-do list completes it for them. `skylight.complete_chore` also handles up-for-grabs chores, which aren't on anyone's list, by naming who gets the stars:

```yaml
action: skylight.complete_chore
data:
  chore_id: "12345-2026-11-04"
  assignee: Alex          # or category_id: "67890"
```

- Give exactly one of `assignee` (case doesn't matter) or `category_id`. Names that match more than one person, and calendar categories, are rejected.
- `completed_on` is the day it was done. The default is today in Home Assistant's time zone.
- The action checks the chore first: it skips one that's already complete and refuses one assigned to someone else.
- Failures are reported back to the automation and not retried. Don't run two completions of the same chore at once: someone could change it in the Skylight app between the check and the update, and Skylight offers no way to make the call safe to repeat.
- The name only chooses who gets credit; it doesn't identify who pressed the button. If you run this from a phone notification or dashboard button, map the Home Assistant user to a family member yourself instead of trusting a name from the button.

### Deleting chores

Remove an assigned chore from its family member's to-do list, or call `skylight.delete_chore` with its ID. That action is the only way to remove an up-for-grabs chore. An occurrence ID deletes the whole series.

---

## Uploading photos and videos

`skylight.upload_media` sends an image or short video to the frame the same way the Skylight app does.

**Formats:** jpg, jpeg, png, gif, heic, heif, webp, mp4, mov, m4v. Files are limited to **50 MB**; anything larger is refused before it is read, so a stray long video can't fill Home Assistant's memory.

**Where the file must be.** `file_path` is a path on the machine running Home Assistant, not on your computer or phone. Home Assistant only lets integrations read files in allowed folders. The `www` folder in your configuration folder (`/config/www`) is allowed by default. To use other folders, list them under `allowlist_external_dirs` in `configuration.yaml`, and include `/config/www` too, because setting the list replaces the default:

```yaml
homeassistant:
  allowlist_external_dirs:
    - /config/www
    - /media
```

On Home Assistant OS, Supervised and Container, write paths the way Home Assistant sees them (`/config/...`), even if the files live somewhere else on the host. On Core, use the real path, such as `/home/you/.homeassistant/www/photo.jpg`.

```yaml
action: skylight.upload_media
data:
  file_path: /config/www/family_photo.jpg
  caption: Sunday brunch    # optional
```

**Send a doorbell snapshot to the frame:**

```yaml
alias: Doorbell to Skylight
triggers:
  - trigger: state
    entity_id: binary_sensor.front_door
    to: "on"
actions:
  - action: camera.snapshot
    target:
      entity_id: camera.front_door
    data:
      filename: /config/www/skylight_doorbell.jpg
  - action: skylight.upload_media
    data:
      file_path: /config/www/skylight_doorbell.jpg
      caption: Someone at the door!
```

Captions only appear on frames with Skylight Plus. Free accounts accept the caption, but the frame doesn't show it. The caption you sent is read back by `skylight.get_photos` either way.

After an upload, `image.<frame>_latest_photo` refreshes within a few seconds instead of waiting for the next photo poll.

**Delete an uploaded photo or video.** `skylight.get_photos` lists what is on the frame, newest first, with each item's `id`, `caption`, `sender_name`, `created_at`, `asset_type`, `status` and `sender_id` (the caption and sender name are read from each item's details — one request per item); the newest is also the `id` attribute of `image.<frame>_latest_photo` (they differ when the newest item is a video: the entity shows the newest *photo*). It returns `photos` (one row per item: `id`, `caption`, `created_at`, `asset_type`, `status`, `sender_id`), `count`, and `has_more`, which means more may exist beyond the `limit` (1–100, default 25). `skylight.delete_photo` removes one for good; like `upload_media`, a signed-in user needs to be an administrator. For a doorbell snapshot that should not stay on the frame all day:

```yaml
- action: skylight.get_photos
  response_variable: photos
- action: skylight.delete_photo
  data:
    photo_id: "{{ photos.photos[0].id }}"
```

---

## Creating calendar events

Use Home Assistant's `calendar.create_event` action on the combined `calendar.<frame>_calendar` entity. Skylight puts the event on whichever source calendar is set as the default for new events. You can edit and delete events on any source calendar Skylight reports as writable; read-only subscriptions (holiday feeds, imported `webcal` calendars) don't offer those options.

```yaml
action: calendar.create_event
target:
  entity_id: calendar.family_calendar
data:
  summary: Dentist
  start_date_time: "2026-09-01 14:00:00"
  end_date_time: "2026-09-01 15:00:00"
  location: Dr Smith's office
```

### Events for a family member

`calendar.create_event` can't say whose event it is, so events made with it show up unassigned. Use `skylight.create_event` to give an event to one or more family members, which is useful for children who don't have a calendar of their own. Names are matched case-insensitively against the frame's profiles, and the event shows in each person's colour.

```yaml
action: skylight.create_event
data:
  summary: Dentist
  start: "2026-09-01 14:00:00"   # end defaults to one hour later
  assignees: [Alex]
  location: Dr Smith's office
```

Pass a bare date for an all-day event. As with Home Assistant's calendar actions, the end date of an all-day event is exclusive, so a two-day trip on 1 and 2 September is `start: "2026-09-01"`, `end: "2026-09-03"`. Events created this way go on the frame's own Skylight calendar unless you pass `calendar`: the name of a connected Google or iCloud calendar, or `account/name` when two share a name. `skylight.get_calendars` lists the connected calendars; only editable ones are accepted.

### Changing or deleting an event

`calendar.get_events` doesn't return event IDs or who an event is for, so use `skylight.get_events` to find the event, then pass its `event_id` to `skylight.update_event` or `skylight.delete_event`. Only the fields you pass to `update_event` change; `assignees` replaces the list, and an empty list unassigns the event.

```yaml
action: skylight.get_events
data:
  start: "2026-12-16"
  end: "2026-12-16"
  query: pajama
response_variable: found
```

### Repeating events

Skylight returns every occurrence of a repeating event as its own event, so each occurrence shows in the calendar in Home Assistant on its own day. Skylight applies an edit or deletion addressed at **any one occurrence of a repeating event** to the whole event — there is no way to change one day on its own. So repeating events can't be edited or deleted from Home Assistant's calendar: when you try, Home Assistant marks the event as repeating and asks whether you mean only this event or this and future events, and either answer is refused with an explanation rather than silently changing every day. The refusal is made on the event itself, not on what the client asked for: an occurrence's id has the shape `<series id>-<start time>`, and any edit or delete addressed at an id of that shape is refused — including one sent through the websocket API with only the id, and including a bare series id while any of its occurrences is in the polled range. To change a whole repeating event on purpose, use `skylight.update_event` or `skylight.delete_event` with the `event_id` of any of its occurrences, or use the Skylight app. Single-occurrence exceptions can only be made in the Skylight app.

### Reading the meal plan for a date range

The `All meals` sensor covers the week ahead; `skylight.get_meals` answers any range with the same rows (`slot`, `dates`, `recipe_title`, `note`), plus `by_slot` and `by_date` counts. `slot` filters by the frame's own label, case-insensitively.

```yaml
action: skylight.get_meals
data:
  start: "2026-12-20"
  end: "2026-12-26"
  slot: dinner
response_variable: dinners
```

`dinners.meals` is a list; `dinners.by_date["2026-12-22"]` is how many meals land on that day.

### Reading the recipe box

`skylight.get_recipes` returns every saved recipe, whether or not it is on the meal plan. `query` filters by name and `slot` by the frame's own label, both case-insensitively.

```yaml
action: skylight.get_recipes
data:
  slot: dinner
response_variable: box
```

`box.recipes` is a list sorted by name. Each recipe has `recipe_id`, `summary` (its name), `description` (ingredients and steps as one text), `meal_category_id` and `slot`.

`skylight.create_recipe` returns the new `recipe_id`, so one script can create a recipe and plan it:

```yaml
- action: skylight.create_recipe
  data:
    summary: Tomato soup
    description: "Ingredients:\n- 6 tomatoes\n- 1 onion"
    meal_category_id: "1234567"   # your frame's Dinner slot
  response_variable: created
- action: skylight.plan_meal
  data:
    date: "2026-12-22"
    meal_category_id: "1234567"   # your frame's Dinner slot
    recipe_id: "{{ created.recipe_id }}"
```

Pass `meal_category_id` even though the action lists it as optional: Skylight refuses a recipe without a slot (`API version does not support categoryless recipes`). The reply is Skylight's own create response, which carries the new record; should it ever arrive without an ID, `recipe_id` is `null` rather than an error — the recipe already exists by then, and an error would invite a retry that creates a second copy.

```yaml
action: skylight.update_event
data:
  event_id: "{{ found.events[0].event_id }}"
  start: "2026-12-16"        # all day
  assignees: [Alex]
```

---

## Troubleshooting

| Problem | What to check |
|---|---|
| **Skylight** isn't listed in **Add Integration** | Restart Home Assistant after installing, then refresh the browser page. For a manual install, check that `custom_components/skylight/manifest.json` is directly inside the configuration folder, with no extra folder level (see [Manual installation](#option-b-manual-installation)). |
| A chore added to a list isn't shown yet | The list refreshes on its next poll, about ten seconds after a change. Wait for it rather than adding the chore again. |
| "Wrong email or password" | Check that the same email and password sign you in to the Skylight app. If you've forgotten the password, reset it from Skylight's sign-in page. |
| A calendar I disconnected (or renamed) still shows | A source calendar the frame no longer lists goes **unavailable** on the next poll and its entity is removed when the integration next reloads; a calendar that comes back reuses the same entity. A renamed calendar keeps its entity id and shows the new name after the next poll. |
| Setup shows a link and asks for a code | Signing in directly didn't work (Skylight may have changed its page). Follow the steps on screen, and please [open an issue](https://github.com/skylight-community/skylight_calendar/issues) with the warning from **Settings → System → Logs**. |
| Browser sign-in keeps returning to the sign-in page | Try another browser or a private window, or clear cookies for `ourskylight.com`. |
| Calendar shows no events | Events are polled 14 days back to 60 days ahead; other dates are fetched when you view them. If that fetch fails (Skylight unreachable), only the polled range is shown and the log says `showing the polled window only`. |
| A new list doesn't appear | Wait for the next lists poll (2 minutes by default) or reload the integration. |
| Editing or deleting a repeating event is refused | On purpose: Skylight applies any change to the whole event, so Home Assistant can't change one day or only the future days. Change the whole repeating event with `skylight.update_event` / `skylight.delete_event`, or single days in the Skylight app; see [Repeating events](#repeating-events). |
| No star sensor or to-do list for someone | They need a full family member profile on the frame, not only a calendar. |
| Task Box sensor shows 0 | It only counts reusable chore templates. If you don't use the Task Box, that's expected. |
| The Breakfast/Lunch/Dinner/Snack sensors are missing | The frame's meal categories couldn't be read before the integration set up. Reload the integration once Skylight answers; the sensors are created then. |
| `... is not under a path Home Assistant is allowed to read` | The photo is outside an allowed folder. Move it to `/config/www` or your media folder, or allow its folder as shown in [Uploading photos and videos](#uploading-photos-and-videos). |
| `... uploads are limited to 50 MB.` | The file is too big for Home Assistant to read into memory. Trim or compress it, or send a shorter clip. |
| `... → 200 with a non-JSON body`, `... non-JSON response`, `... unexpected response shape`, `... → 200 but malformed ...; cannot upload` | Skylight's API answered with a web page or an unexpected document instead of data — maintenance, a captive portal or a WAF page. Try again later; if it persists, check the host's network and DNS. |
| `Initial photos refresh failed — continuing without it for now` (or `Initial Buddy refresh failed ...`) | The photo feed or the Buddy list didn't answer during setup; the rest of the integration came up and the missing entities appear on the next poll. The warning appears once per setup; the reason after the colon says why. Recurring poll failures show as Home Assistant's own `Error fetching skylight … data` lines. An authentication failure during that first refresh fails setup and raises the re-auth prompt instead. |
| Ticking a timed repeating chore fails with `422` | Update to the latest version ([#18](https://github.com/skylight-community/skylight_calendar/issues/18)). |

For more detail, turn on debug logging, reproduce the problem, then look in **Settings → System → Logs**. Either select **Enable debug logging** on the Skylight integration's page, or add this to `configuration.yaml` and restart:

```yaml
logger:
  default: info
  logs:
    custom_components.skylight: debug
```

When you [open an issue](https://github.com/skylight-community/skylight_calendar/issues), include the relevant log lines with tokens and personal details removed.

---

## Upgrading

### To v3.0.0 (domain renamed)

The integration's domain changed from `skylight_calendar` to `skylight`. Every entity ID, action name and config entry has to be set up again:

1. **Settings → Devices & Services → Skylight → ⋮ → Delete**.
2. In the Marketplace, open **Skylight**, open its **⋮** menu and select **Reinstall** — or **Install another version** to pick one. For a manual install, copy in the new `skylight` folder and delete the old `custom_components/skylight_calendar` folder.
3. Restart Home Assistant.
4. **Add Integration → Skylight** and sign in again.
5. Update automations and dashboards that use `skylight_calendar.*` entity IDs or the `skylight_calendar.upload_media` action. The action is now `skylight.upload_media`; check **Developer Tools → States** for the new entity IDs.

### From releases before v2

v2 switched to signing in through the browser (OAuth2), with no manual token copying. Remove the old integration and add it again.

### Changes in v2.x

- **v2.1.0:** per-source calendars, per-person chore sensors, per-slot meal sensors, `image` / `switch` / `number` platforms for frame controls, reconfigure flow; OAuth2 rewritten as authorization code with PKCE; brightness, slideshow speed and sleep mode now sent to the device endpoint.
- **v2.0.0:** rewritten around Skylight's OAuth2 API (`Skylight-Api-Version: 2026-05-01`); new `todo` and `sensor` platforms; automatic refresh-token rotation; several corrections to how Skylight's data is read.

---

## Development and tests

The tests run offline. They don't need Home Assistant, a Skylight account or a network connection. They load the integration's real code with Home Assistant and Skylight replaced by test doubles, and one file runs the real API client against a local fake server. Use Python 3.12 or newer.

In the repository folder, create a virtual environment, install the test dependencies and run the tests.

**Windows (PowerShell):**

```powershell
py -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -r tests\requirements.txt
python -m unittest discover -s tests -v
```

If PowerShell refuses to run the activate script, run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once, or use `.venv\Scripts\activate.bat` from Command Prompt instead.

**macOS and Linux:**

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r tests/requirements.txt
python -m unittest discover -s tests -v
```

The tests check the code against Skylight's behavior as recorded from the Skylight apps. They don't replace trying a change on a real frame.

---

## Design standard

Whether something new becomes a sensor, a switch, a button or a service is decided by one set of rules, so the integration stays consistent as it grows: [docs/design.md](docs/design.md). The short version: state you only observe is a sensor; a setting you can change is a control entity (number, select, time or switch); a momentary action with no state of its own is a button; a query with a range or filter is a service that returns a response, like `calendar.get_events`; everything else — an action on something that isn't an entity — is a service. New surfaces, and changes to existing ones, follow that page.

---

## Credits

[MegaTheLEGEND/skylight_calendar](https://github.com/skylight-community/skylight_calendar). OAuth2 rewrite and platform expansion by [@devinslick](https://github.com/devinslick) (thank you so much!). Chore features by [@Shafty199](https://github.com/Shafty199).

## License

MIT. See [LICENSE](LICENSE).
