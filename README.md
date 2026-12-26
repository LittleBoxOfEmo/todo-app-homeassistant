# Todo App for Home Assistant

Custom integration for the self-hosted Todo App server. It adds:

- **A to-do list entity per list** (`todo.todo_app_<user>_<list>`): add, rename, complete,
  delete and reorder items, set due dates and descriptions. Grocery items show their
  quantity as `milk (2 l)`; renaming such an item keeps the quantity separate.
- **Sensors**: open tasks per list, *Tasks due today* (all lists, Home Assistant's local
  date; overdue tasks in attributes), *Current store* (from the app's store presence,
  `none` when not in a store).
- **Services**: `todo_app.smart_add` (free text / voice) and `todo_app.set_store`
  (tell the app which store someone is in).
- **Reminders** as phone notifications with **Done** and **Snooze** buttons.
- **Events** `todo_app_task_completed` (`list`, `list_id`, `title`, `task_id`) and
  `todo_app_reminder` (`title`, `task_id`, `list`, `due_date`, `reminder_at`).

Updates are pushed over the server's WebSocket (`local_push`); a full refresh also
runs every 5 minutes as a fallback. New lists show up as new entities automatically;
deleted lists are removed.

Requires Home Assistant 2025.8 or newer.

## Install

### Marketplace (Home Assistant 2026.11 and newer)

**Settings → Marketplace → Add from link**, enter
`https://github.com/LittleBoxOfEmo/todo-app-homeassistant`, install *Todo App* and restart
Home Assistant. Adding a repository needs a connected GitHub account (read access to public data).

### HACS (older versions)

**HACS → ⋮ → Custom repositories**, add the same address with type **Integration**, install
*Todo App* and restart Home Assistant.

### Manual

Copy `custom_components/todo_app` into your Home Assistant `config/custom_components/`
folder and restart.

## Configure

1. In the Todo App, create an API token (Settings → API tokens). It starts with `tda_`.
   (Without the UI: `POST /api/tokens {"name": "Home Assistant"}` with a logged-in
   device token.)
2. In Home Assistant: **Settings → Devices & services → Add integration → Todo App**.
3. Enter the server URL (e.g. `http://192.168.1.10:8790`) and the token.

Each household member can add their own account; entities are per account. If a token
is revoked, Home Assistant asks for a new one (re-authentication).

## Reminders

Reminders go to all phones (devices with the Home Assistant app) of the person who uses the account.
With the add-on this works without any setting: opening the app from the sidebar links the account to the
Home Assistant user. With a separate server there is no such link; the phones are then used only if they
all belong to one Home Assistant user. If no phone is found, Home Assistant shows a message under
**Settings → Repairs**.

In the integration's **Configure** dialog you can select specific phones instead, and set the snooze time
and the page that opens on tap (default: the task in the add-on; needs add-on 1.0.2). The notification disappears when the
task is done, deleted or gets another reminder time.

Reminders also go out while the Todo App server cannot be reached. After a restart, reminders missed
by at most 2 hours are sent late; none is sent twice.

Lists that you hide from Home Assistant or lock in the app have no entities, sensors or events here.
Their reminders still go to the phone; for a locked list without the task's title.

## Places, stores and messages

These need add-on (server) 1.2.0. They go to the same phones as the reminders.

- **Reminder at a place**: set in the app, sent once when the person arrives at or leaves the zone. The integration sends the
  names of your zones to the app.
- **Shopping list at a store**: after 2 minutes in the zone of a store, one notification shows the open items of the grocery
  lists; a tap opens the list. It disappears when the person leaves or everything is bought. The zone is the one chosen
  for the store in the app, otherwise the zone with the store's name. The app then also knows the store, so no automation with
  `todo_app.set_store` is needed for your own account. Hidden and locked lists are not shown.
- **Messages about shared lists**: a task was assigned to you; somebody finished a task.

The person is the one whose Home Assistant user is linked to the account (see above). Each household member who wants
notifications adds this integration with a token of their own account.

## Services

### `todo_app.smart_add`

| Field | |
|---|---|
| `text` | Required. e.g. `milk, eggs and bread` (split into items on grocery lists) or `call mum tomorrow` (date parsed on other lists). |
| `list_name` | Optional. Exact or partial list name. |
| `list_id` | Optional. Takes priority over `list_name`. Without either, the first basic list is used. |
| `config_entry_id` | Optional. Which account, if you have several. |

Returns a response (`list_id`, `list`, `ai`, `tasks: [{id, title, quantity, due_date}]`)
when called with `response_variable`.

### `todo_app.set_store`

| Field | |
|---|---|
| `zone` | A zone linked to a store in the app (`zone.rimi`). |
| `store_id` | Or a store ID. |
| `state` | `enter` (default) or `leave`. Leaving a zone only clears presence if that zone's store is the current one. |
| `user_email` | Optional. Report for another household member (needs an admin's token). |

## Example automations

### Person enters / leaves a store zone

Only for people without their own entry of this integration.

Set the store's Home Assistant zone (`ha_zone`, e.g. `zone.rimi`) in the app, then:

```yaml
automation:
  - alias: "Todo App: store presence (Alex)"
    triggers:
      - trigger: zone
        entity_id: person.alex
        zone: zone.rimi
        event: enter
      - trigger: zone
        entity_id: person.alex
        zone: zone.rimi
        event: leave
    actions:
      - action: todo_app.set_store
        data:
          zone: "{{ trigger.zone.entity_id }}"
          state: "{{ trigger.event }}"
          user_email: alex@example.com
```

Add one `zone` trigger pair per store zone (or per person).

### Assist: "add {items} to groceries"

```yaml
automation:
  - alias: "Todo App: add to groceries by voice"
    triggers:
      - trigger: conversation
        command:
          - "add {items} to [the] groceries"
          - "add {items} to [the] grocery list"
    actions:
      - action: todo_app.smart_add
        data:
          text: "{{ trigger.slots.items }}"
          list_name: Groceries
        response_variable: added
      - set_conversation_response: >
          Added {{ added.tasks | map(attribute='title') | join(', ') }}
          to {{ added.list }}.
```

"Add milk, eggs and bread to groceries" adds three items.

### Notify when a task is completed

```yaml
automation:
  - alias: "Todo App: task done"
    triggers:
      - trigger: event
        event_type: todo_app_task_completed
        event_data:
          list: Chores
    actions:
      - action: notify.notify
        data:
          message: "{{ trigger.event.data.title }} is done"
```

## Development

- `scripts/smoke_api.py URL TOKEN` exercises the API client against a running server
  (needs only `aiohttp`).
- Tests use `pytest-homeassistant-custom-component`:

  ```sh
  pip install pytest-homeassistant-custom-component
  pytest                       # config flow tests (server mocked)
  TODO_APP_TEST_URL=http://127.0.0.1:8795 TODO_APP_TEST_TOKEN=tda_... \
  TODO_APP_TEST_DEVICE_TOKEN=... pytest   # plus an end-to-end test against a real server
  ```

  The end-to-end test needs a server on 127.0.0.1 with a grocery list that has open items; it creates and
  deletes its own tasks and a temporary list.
