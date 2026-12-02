# salon pack

Front desk for a salon, barbershop or spa: bookings with a stylist and service-length
slots, day-before reminders, opt-in rebooking nudges and review requests after a visit.
Built-in pack: `karya init --pack salon`.

```bash
karya simulate --pack salon --script english
karya simulate --pack salon --script hinglish
```

## Workflows

| workflow | trigger | tools | approval |
| --- | --- | --- | --- |
| `salon.booking` (default) | message (`haircut`, `spa`, `book`, `baal`, `kitne`, ...) | `find_salon_slots`, `book_salon_appointment`, `list_my_salon_bookings`, `cancel_salon_booking`, `escalate_to_owner` | escalations need the owner |
| `salon.reminders` | daily 18:00 | `send_message` | **pre-approved**: a reminder of a booking the customer made is transactional; opt-out, quiet hours and rate limits still apply; once per booking and start time |
| `salon.rebooking` | daily 11:00 | `send_message` | every nudge waits for the owner (promotional); only `promo_opt_in = yes` customers whose last service is older than its `rebook_weeks`; skips opted-out customers and anyone with an upcoming booking; once per customer per last visit |
| `salon.review_request` | event `visit.completed` with `raw.appointment_id` | `complete_salon_visit`, `send_message` | owner approves each request (can be relaxed in `karya.yaml`); once per visit |

## Data

- **Calendar**: one event per appointment (`metadata.kind = "salon"`, `stylist`,
  `service`, `language`). One calendar serves every chair; free time is computed per
  stylist with `compute_free_slots` and the service duration (15-minute steps).
- **Sheets** tab `customers`: `phone, name, language, promo_opt_in, consent_at,
  consent_source, last_visit, last_service, last_stylist`. Bookings add a row (never
  opting anyone in); completed visits update the last visit.
- **Profile**: `services.menu` (name, minutes, price, `rebook_weeks`),
  `services.stylists` (services, `off_days`), `services.booking`,
  `services.rebooking.max_per_run`, `services.review_link`.

## Safety

- No skin, scalp, hair-loss, allergy or medical advice: the persona escalates with a
  draft that gives no advice (both demos show this). For a reaction happening now it
  points to medical help / 112 first.
- No fees, refunds, package balances or offers are handled by the agent; they go to the
  owner. The pack has no `money` tools.
- Customers can only list and cancel their own bookings; "not yours" == "missing".
  `complete_salon_visit` is only on the event workflow and refuses customer contexts.

## Language

Reminders, nudges and review requests use the customer's language with the core rule in
`karya.language`: the owner's explicit choice, else what the customer writes, else the
stored `language` (booking metadata or the `customers` row), else the profile's first
language. A customer stored as Hinglish gets a Hinglish nudge
even before they have written anything; a customer who writes in Hinglish gets Hinglish
even if the sheet says English.
