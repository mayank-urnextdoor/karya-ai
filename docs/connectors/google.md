# Google Sheets and Google Calendar stores

`karya.connectors.google.GoogleSheetsStore` and `GoogleCalendarStore` implement the same
`SheetsStore` and `CalendarStore` protocols as the in-memory stores, so packs work
unchanged. Install the extra:

```bash
pip install "karya[google]"   # google-api-python-client + google-auth
```

> **Testing status.** The real `google-api-python-client` code path runs in tests against
> an offline HTTP emulation of the Sheets v4 values API and the Calendar v3 events and
> freeBusy APIs. The same contract tests run against the in-memory stores, and free-slot
> results are checked to be identical. Nothing has been run against a live Google project,
> so service-account authentication and real quota behaviour are **untested**.

## 1. Create a service account

1. In the [Google Cloud console](https://console.cloud.google.com/) create or pick a
   project.
2. Enable the **Google Sheets API** and the **Google Calendar API**
   (*APIs & Services > Library*).
3. *IAM & Admin > Service accounts > Create service account*. It needs no project roles.
4. Open the account, go to *Keys > Add key > Create new key > JSON*, and store the file
   somewhere private (not in the repo).

Note the service account's email, e.g. `karya-bot@my-project.iam.gserviceaccount.com`.

## 2. Share the sheet and the calendar with it

A service account can only see what is shared with it:

- **Sheet**: open the spreadsheet, click *Share*, add the service account email as an
  **Editor**. The spreadsheet ID is the long part of the URL:
  `https://docs.google.com/spreadsheets/d/<SPREADSHEET_ID>/edit`.
- **Calendar**: in Google Calendar open the calendar's *Settings and sharing > Share with
  specific people*, add the service account email with **Make changes to events**. The
  calendar ID is under *Integrate calendar* (e.g. `abc123@group.calendar.google.com`; for
  a personal calendar it is the owner's address).

## 3. Configure karya

| variable | notes |
| --- | --- |
| `GOOGLE_APPLICATION_CREDENTIALS` | path to the JSON key file, or |
| `KARYA_GOOGLE_SERVICE_ACCOUNT_JSON` | the key JSON itself (for platforms with secret env vars only) |
| `KARYA_GOOGLE_SPREADSHEET_ID` | optional; overrides `spreadsheet_id` |
| `KARYA_GOOGLE_CALENDAR_ID` | optional; overrides `calendar_id` |

```yaml
connectors:
  sheets:
    provider: google                      # default: memory
    spreadsheet_id: "1AbC...xyz"
  calendar:
    provider: google                      # default: memory
    calendar_id: "abc123@group.calendar.google.com"
```

The IDs are not secrets and may live in `karya.yaml`; the key must not. Real stores are
registered before pack `setup` runs, so packs keep them instead of creating in-memory
ones.

## Sheets behaviour

- Each **tab** is a sheet name (the clinic pack uses `appointments`). **Row 1 is the
  header row**; columns are matched by header text, so their order does not matter.
- `Row.index` is the 0-based data row: index `0` is sheet row 2. Indices stay stable as
  long as nobody **deletes, inserts or sorts rows** in the sheet. Hide rows or add a
  status column instead. Blank rows count as rows.
- `append_row` appends after the last row (`INSERT_ROWS`), `update_row` writes **only the
  changed cells**, so an edit someone makes by hand in another column is not overwritten.
- All writes use `valueInputOption=RAW`: customer text such as `=HYPERLINK(...)` is stored
  as text and never run as a formula.
- Reads use the formatted values (what you see in the sheet), as strings. Unknown columns
  raise `KeyError`, and an out-of-range row raises `IndexError`, the same as the
  in-memory store.

## Calendar behaviour

- `title` is the event summary and `description` is the description. Attendee name,
  phone, email, `metadata` (as JSON) and karya's `completed` status are stored in the
  event's **private extended properties** (1024 characters each at most).
- Customers are **not invited** as attendees. Service accounts cannot send invitations
  without Workspace domain-wide delegation, and an invitation would expose the customer's
  email address. The calendar is the business's view.
- Cancelling sets the Google status to `cancelled`. Cancelled events are left out of
  `list_events` unless `include_cancelled=True`.
- `find_free_slots` asks the **free/busy API** for the local day and passes the busy
  intervals to `compute_free_slots`, so the slot rules (walk each opening window in
  `duration` steps, skip overlaps, honour `not_before`) are the same as for the in-memory
  store. Anything on the calendar that is marked *Busy*, including events created by hand,
  blocks a slot. Events marked *Free* do not.
- All-day events are read as starting at local midnight.

## Quotas and errors

Both APIs have per-minute quotas (Sheets: 60 read and 60 write requests per minute per
user per project by default). The stores retry HTTP 429, 5xx and 403
`rateLimitExceeded`/`userRateLimitExceeded` up to 5 times with exponential backoff
(1 s, 2 s, 4 s, ... up to 32 s, plus jitter). Permission errors (403 `forbidden`, usually
"not shared with the service account") and not-found errors are raised straight away.

Each `read_rows`/`find_rows` call reads the whole tab and `update_row` reads it once to
validate the row, which is fine for small-business sheets of a few thousand rows. There is
no caching.
