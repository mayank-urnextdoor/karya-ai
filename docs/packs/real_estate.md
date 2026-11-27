# real_estate pack

A WhatsApp desk for a small brokerage handling rentals and resale flats: it qualifies
leads, shares matching listings with the RERA disclosures registered projects need, books
site visits, reminds visitors, and follows up with quiet leads who agreed to updates.

Pack name: `real_estate` (pack names are `[a-z0-9_]`, so the catalogue's `real-estate`
becomes `real_estate`). Code: [`src/karya/packs/real_estate`](../../src/karya/packs/real_estate).

```bash
karya init --pack real_estate
karya simulate --pack real_estate --script english
karya simulate --pack real_estate --script hinglish
```

## Workflows

| Workflow | Trigger | Tools | Approval |
| --- | --- | --- | --- |
| `real_estate.enquiry` | message (default route; "flat", "rent", "2bhk", "budget", "kiraye", "chahiye", "loan", ...) | `save_property_lead` (write), `match_property_listings` (read), `escalate_to_owner` | escalations wait for the broker |
| `real_estate.site_visits` | message ("visit", "dekhne", "dikhao", "cancel", ...; priority over enquiry) | `find_site_visit_slots`, `book_site_visit`, `list_my_site_visits`, `cancel_site_visit`, `match_property_listings`, `escalate_to_owner` | escalations wait for the broker |
| `real_estate.visit_reminders` | schedule `0 19 * * *` | `send_message` | **pre-approved**: a fixed utility reminder about a visit the customer booked |
| `real_estate.nurture` | schedule `0 11 * * *` | `send_message`, `record_lead_nudge` (write) | the broker approves **every** follow-up |

### Nurture rules

A lead gets a follow-up only if all of these hold: `follow_up_consent` is `yes` (set only
when the customer clearly agreed), the lead is not `closed`, the contact has not opted out,
there is no upcoming visit for that number, there was no contact (inbound message, lead
update or previous follow-up) for `policies.nurture_after_days` days, fewer than
`policies.nurture_max` follow-ups were proposed, and there is an available listing that
matches the lead and was not shared in an earlier follow-up. The job is idempotent per lead
and follow-up number (`nurture:<lead_id>:<n>` in the KV store), so a re-run proposes
nothing new. Approved messages that fall in quiet hours are queued until the window ends.

## Data

Google Sheets tabs (the in-memory fake is seeded from `data/*.csv`):

| Tab | Columns |
| --- | --- |
| `listings` | `listing_id, title, deal (rent/sale), locality, city, bhk, price_inr, deposit_inr, area_sqft, furnishing, available_from, status (available/on_hold/closed), project, rera_number, listed_on` |
| `leads` | `lead_id, phone, name, deal, budget_max_inr, localities (a|b), bhk, timeline, status (new/qualified/visit_booked/cold/closed), language, follow_up_consent, consent_at, channel, created_at, last_contact_at, nudges_sent, last_nudged_at` |
| `visits` | `visit_id, listing_id, date, time, visitor_name, phone, status, booked_at` |

Site visits are events on one calendar (one agent cannot be at two visits at once).
Property owners' phone numbers are deliberately **not** in any tab the agent reads; keep
them in a separate, restricted sheet.

Profile keys: `services.visit_minutes`, `services.rera_authority`,
`services.rera_website`, `services.agent_rera_number`, `policies.max_upcoming_visits`,
`policies.nurture_after_days`, `policies.nurture_max`. See `karya.yaml`.

## Safety

- **RERA disclosures.** Section 11(2) of the RERA Act requires ads for registered projects
  to show the project registration number and the regulator's website. `match_property_listings`
  returns a ready `ad_text` per listing that includes both (from `rera_number` and
  `services.rera_website`), plus the agent's own registration line; the persona tells the
  model to quote it verbatim, and the nurture job builds its text from the same function.
  Rentals and resale flats outside registered projects have no project number. State
  regulators add their own rules (QR codes, placement), so check your state's orders.
- **No advice.** Legal title, documentation, home-loan eligibility, tax and
  "investment returns" questions are escalated to the broker, never answered.
- **No price promises.** Only listed prices are quoted; rent, price, deposit and brokerage
  negotiation, and requests for the property owner's number, are escalated.
- **Ownership.** `list_my_site_visits` and `cancel_site_visit` only touch the caller's own visits;
  a missing visit id and someone else's visit id return the same error. `save_property_lead` only
  writes the caller's own row (keyed on their number; there is no lead-id input).

## Language

Replies follow the customer's latest message (persona rule). Proactive messages (visit
reminders, follow-ups) are written from English, Hinglish and Hindi templates and pick the
language with the core rule: the owner's explicit choice for the contact
(`karya.language.set_language_preference`), else the language detected from the contact's
own latest messages (the engine records it on every inbound message), else the lead's
`language` column, else the profile's first language. See `karya.language` and
ARCHITECTURE.md.

## Running with other packs

Tool names are pack-specific (no generic names such as `order_status` or
`find_free_slots`), so this pack loads next to others in one engine. `setup` adds its own
tabs to an in-memory sheets store that another pack already registered (any load order),
and leaves a real (non in-memory) store alone. Keyword routing across packs scores
keywords by specificity (multi-word and rarer keywords count more; stop-words such as
"where" or "kya" barely count), so "where is my order" no longer lands in the clinic's
FAQ; see ARCHITECTURE.md. Multi-pack engines are supported mainly for testing: a
deployment normally runs one business. The core has one `calendar` store
per engine, so site visits share it with any other pack that books on the calendar.

## Demos

- **English**: a buyer is qualified and gets one listing with its MahaRERA line; a title
  and home-loan question goes to the broker, who rewrites the reply; a Saturday visit is
  booked and the buyer agrees to updates; the 11:00 nurture job proposes a Hinglish
  follow-up to an older Hinglish-speaking lead, approved at 21:40 and held by quiet hours
  until 09:00; the day-before reminder goes out at 19:00.
- **Hinglish**: a renter gets two Kothrud rentals; a rent-negotiation and owner-number
  request is escalated and rejected by the broker; a Sunday visit is booked; the reminder
  goes out in Hinglish; after "band karo" the next nurture run leaves the renter out.

Tests: [`tests/test_pack_real_estate.py`](../../tests/test_pack_real_estate.py).
