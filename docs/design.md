# Design standard: entities, buttons, switches and services

Every new surface in this integration — a sensor, a switch, a button, a service — is chosen with the rules on this
page, so the integration stays consistent as it grows and so the result reads as native to Home Assistant. The
rules are grounded in Home Assistant's own entity documentation and in the service-response design introduced in
Home Assistant 2023.7, not in a house style.

## Principles

1. **State is an entity; the action that flips it is that entity's method.** If Home Assistant can read a state
   from the frame, users see that state on an entity, and the action that changes it is the entity's own method
   (`switch.turn_on`), never a parallel domain service.
2. **Use the platform that matches what the thing really is.** A control entity brings the right UI, the right
   voice-assistant type and the right features with it; a bespoke service brings none of those.
3. **Buttons are for momentary actions with no persisted state.** Something that stays on or off after you press
   it is a switch. A button is never paired with a sensor to show what the button did.
4. **Queries with parameters are response services; fixed-window summaries are sensors.** The precedent is the
   core `calendar.get_events` service. A sensor whose window the user cannot change is not a substitute for a
   ranged query, and a service that only returns a count is not a query.
5. **Don't duplicate a core platform's services.** When an object is already a calendar, a to-do list, an update
   entity and so on, that platform's services are the surface. A domain service is allowed only when it needs
   parameters the platform cannot carry.

## Decision ladder

Take the first rung that fits.

| # | Question | Surface | Examples in this integration |
|---|---|---|---|
| 1 | Is it a value or state Home Assistant only observes? | `sensor` (scalar or count), `binary_sensor` (on/off, not controllable), `image`, `event` | `all_chores`, `all_meals`, the sleep-mode diagnostic, the latest-photo image, the Calendar Plus status |
| 2 | Is it a writable scalar setting? | `number`, `select`, `time`, or `switch` for on/off — not a service | brightness, slideshow speed, sleep and wake times, sleep mode, the sleeping switch |
| 3 | Is it a momentary action with no persisted state? | `button` — with a `ButtonDeviceClass` when one fits, and a config or diagnostic `entity_category` when it is secondary | restart, identify or sync-now class actions |
| 4 | Is the object already modelled by a core platform? | that platform and its services | events → `calendar.*`, chores and lists → `todo.*`, releases → `update` |
| 5 | Is it a query with parameters (a range, a filter, paging)? | a response service (`supports_response=ONLY`), modelled on `calendar.get_events` | `get_events`, `get_rewards`, `get_calendars` |
| 6 | Otherwise: an action on an object that is not an entity, with parameters, or a bulk or one-shot command | a domain service through the shared write handler (authentication and error translation) | `create_*`, `update_*`, `delete_*`, `complete_chore`, `redeem_reward`, `plan_meal`, `upload_media` |

Two tie-breakers:

- If rungs 2 and 6 both fit, the entity wins (principle 1).
- If a state changes on its own — a timer, the sleep schedule, the Skylight app — it still belongs on a switch.
  A light switched off by its own timer is still a switch; what matters is that the device reports the state.

## Rules for each surface

- **Switches.** State comes from the device (`is_on` from the payload), is set optimistically after a write and is
  corrected by the next poll. Name the state ("Sleeping"), not the action ("Sleep now").
- **Buttons.** No state of their own beyond Home Assistant's last-press timestamp. Name the action ("Restart").
- **Summary sensors.** A fixed, documented window (the seven-day coordinator fetch): the count is the state, the
  rows are attributes. Anything a user would want for another window belongs on rung 5.
- **Response services.** `supports_response=ONLY`, inputs validated with voluptuous, plain JSON-able return value,
  response shape documented in the README. They never write to the device.
- **Write services.** One object type per verb set; `create_*` returns the new identifier; names are `verb_noun`.
  Every field appears in `services.yaml`, `strings.json` and `translations/en.json` (a parity test enforces this),
  and examples use the `1234567` placeholder convention (a guard test enforces this).

## Decisions made with this standard

| Surface | Question | Rung | Decision | Status |
|---|---|---|---|---|
| Sleep now / wake now | button, switch or service? | 2 | `switch.<frame>_sleeping`. On a Calendar frame the app's `start_sleep` / `end_sleep` only set a server flag (#85), so the switch works through the sleep schedule at its edges: on moves `sleeps_at` to the next minute, off moves `wakes_at` to the next minute and then puts the schedule back; the state is the schedule and the clock. Other frame roles keep the flag actions. The state persists after the press, and an alarm automation is a plain `switch.turn_on` / `turn_off`. | decided, shipping in 3.6 |
| Meals over a date range | sensor or service? | 5 | `skylight.get_meals` response service with `start` and `end`; the `all_meals` sensor remains the fixed-window summary. | decided, not yet shipped |
| The whole recipe box | sensor or service? | 5 | `skylight.get_recipes` response service, filtered by `query` and `slot`. Recipe texts are long and rarely change, so they are not sensor attributes. | shipped (#89, next release) |
| Delete an uploaded photo | service or entity? | 6 | `skylight.delete_photo` (photos are not entities; administrator-only, like `upload_media`), paired with a `skylight.get_photos` response service on rung 5 to find identifiers. | shipped in v3.5.0 |
| Calendar Plus status | sensor or switch? | 1 | `binary_sensor` in the diagnostic category: observed, not controllable. | decided, not yet shipped |
| Complete a chore | service or to-do platform? | 4 / 6 | Chores are `todo` entities, so `todo.update_item` completes them. `skylight.complete_chore` stays because it carries an assignee and a completion date the to-do services cannot. | shipped |
| Frame settings | service or entity? | 2 | Every writable setting the frame reports is a control entity (number, select, time or switch), never a `set_*` service. | shipped |
| Picking the frame | `frame_id` field or `target:`? | — | Keep the `frame_id` field on every service, optional when one frame is configured. See "Decided: targeting" below. | decided 2026-12-15, kept |

## Decided: targeting

Home Assistant's convention for services that act on a device is a `target:` (device or entity); every service
here instead takes a `frame_id` field, applied uniformly — a deliberate convention, not an oversight. Settled
2026-12-15: **keep `frame_id`** for this major. Migrating to device targets would change all twenty services and
force every existing automation to be rewritten during a deprecation window, for a convention gain no user has
asked for. Revisit for the next major version: a `target:` that resolves the frame from the device registry,
with `frame_id` accepted alongside it for one release. Until then, new services take `frame_id` like the rest,
so the surface stays uniform.

## Sources

- Home Assistant contributor documentation: [Button entity](https://developers.home-assistant.io/docs/core/entity/button/)
  and [Switch entity](https://developers.home-assistant.io/docs/core/entity/switch/) — "Pick the platform that
  matches what the thing really is."
- Home Assistant 2023.7 release notes: [Services can now respond](https://www.home-assistant.io/blog/2023/07/05/release-20237/)
  — service responses, introduced with the calendar event query as the example.
