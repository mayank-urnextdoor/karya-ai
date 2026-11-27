# `logistics` pack

A WhatsApp desk for small courier operators, franchisees and local delivery businesses:
shipment tracking, failed-delivery rescheduling, a morning route digest for riders, and
proof-of-delivery (POD) photo collection.

```bash
karya init --pack logistics --dir my-courier
karya simulate --pack logistics --script english
karya simulate --pack logistics --script hinglish
```

The sample profile (`src/karya/packs/logistics/karya.yaml`) is a fictional operator,
"SwiftLane Couriers (Sample)" in Indore. Every phone number is a fake `+9190000005xx`.

## Workflows

| Workflow | Trigger | Tools | Approval |
| --- | --- | --- | --- |
| `logistics.tracking` | message (default route; `track`, `awb`, `parcel`, `kahan hai`, `kab aayega`, `damaged`, `refund`, ...) | `track_shipment` (read), `escalate_to_owner` | Escalations wait for the owner. Claims, refunds, disputes and restricted-item questions always escalate. |
| `logistics.reschedule` | message (`reschedule`, `redeliver`, `slot`, `dobara`, `deliver kar do`, `kal bhejo`, ...) | `logistics_delivery_slots` (read), `logistics_reschedule_delivery` (write), `escalate_to_owner` | Rescheduling writes the business's own sheet and tells the owner. A customer disputing the attempt is escalated, never argued with. |
| `logistics.delivery_exception` | event `delivery.failed` `{awb, reason}` | `logistics_mark_delivery_failed` (write), `send_message` | Pre-approved: a fixed, neutral redelivery request. It never repeats the rider's note or blames the customer. The owner gets the rider's note. |
| `logistics.driver_digest` | schedule `0 8 * * *` | `send_message` | Pre-approved: goes to staff, with fixed content (AWB, area, slot; no customer phone numbers). |
| `logistics.proof_of_delivery` | event `shipment.delivered` `{awb}` | `logistics_mark_delivered` (write), `send_message` | Pre-approved: a fixed POD request to the assigned rider. |
| `logistics.pod_upload` | message `POD <AWB>` with a photo | `logistics_record_pod` (write) | No send tool. The handler replies to the rider. |

Deterministic handlers never let the model write the text of a pre-approved message. To
review each redelivery request before it goes out, add this to `karya.yaml`:

```yaml
workflows:
  logistics.delivery_exception: {always_require: [send_message]}
```

### Safety and idempotency

- **Ownership.** `track_shipment` only answers when the contact's phone is the shipment's
  sender or receiver phone. `logistics_reschedule_delivery` only answers the receiver. A missing
  AWB and someone else's AWB get the same error. Results never include the other party's
  phone number.
- **POD.** `logistics_record_pod` accepts a photo only from the rider assigned to that AWB. The
  stored reference comes from the message attachment (URL or filename), not from model
  input. Riders who are not assigned, missing photos and non-image files are refused with
  a reply in the rider's language.
- **Idempotency.** Each job records what it sent in the pack's KV store:
  - redelivery requests: `exception:<awb>:<attempt>`; a re-sent failure event does not
    count as a new attempt;
  - rider digests: `digest:<rider>:<date>`;
  - POD requests: `pod_request:<awb>`.
- **Stale digests.** The scheduler merges missed runs into one. If that catch-up run
  happens after `services.digest_send_until`, riders get nothing and the owner is told
  instead, so nobody receives a "good morning" route in the evening.
- **Compliance.**
  - Proactive messages respect opt-out and quiet hours. The sample's quiet hours are
    21:00-08:00, so a failure reported at 21:15 reaches the customer at 08:00.
  - If the receiver has opted out, the handler skips the message and asks the owner to
    call them.

### Language

Redelivery requests, rider digests, POD requests and POD replies are written in English,
Hindi (Devanagari) or Hinglish. The language is chosen in this order:

1. the contact's own recent messages;
2. the language cached when a pack tool last ran in a conversation with them;
3. the `language` column of their sheet row;
4. English.

See `src/karya/packs/logistics/language.py`. The core has no per-contact language hook,
so the pack stores and detects the language itself.

## Sheets

| Tab | Columns |
| --- | --- |
| `shipments` | awb, sender_name, sender_phone, receiver_name, receiver_phone, origin, destination, address_area, status, last_update, expected_delivery, rider_id, attempts, delivery_date, delivery_slot, pod_ref, language |
| `riders` | rider_id, name, phone, area, language |
| `pod` | awb, rider_id, received_at, photo_ref, caption |

`status` is one of `booked`, `in_transit`, `out_for_delivery`, `delivery_failed`,
`rescheduled` or `delivered`. Sample CSVs are in `src/karya/packs/logistics/data/`.

Setup registers an in-memory sheets store if none is registered yet. If the shared
in-memory store already exists, setup adds only the tabs that are missing, so this pack
can run alongside other packs.

## Profile keys

| Key | Meaning |
| --- | --- |
| `services.delivery_slots` | Redelivery slots, e.g. `["10:00-13:00", "14:00-17:00", "17:00-20:00"]` |
| `services.max_reschedule_days` | How many days ahead a receiver can book (default 5) |
| `services.digest_send_until` | `HH:MM`. A digest run after this time is not sent to riders (default `11:00`) |
| `hours` | Delivery days: a day with no window has no deliveries |
| `policies.restricted_items` | List the assistant repeats. If an item may be on it, the owner decides |
| `policies.claims`, `policies.reschedule` | Policy text the assistant quotes |
| `policies.eway_bill` | Reminder text only. The operator or the sender generates e-way bills |

## Regulatory notes

These follow the business catalogue:

- Loss and damage claims, refunds, and rate quotes to new business customers always go
  to the owner.
- Under rule 138 of the CGST Rules, consignments above the threshold need an e-way bill.
  The assistant can remind people about this, but it never generates one.
- The assistant does not accept items that may be restricted. It repeats the operator's
  list and hands the question over.
