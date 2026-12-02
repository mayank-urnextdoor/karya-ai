# restaurant pack

Front desk for a dine-in restaurant that also does takeaway: table reservations, menu and
allergen questions, takeaway orders confirmed by the owner, owner-approved review replies
and a daily low-stock alert. Built-in pack: `karya init --pack restaurant`.

```bash
karya simulate --pack restaurant --script english
karya simulate --pack restaurant --script hinglish
```

## Workflows

| workflow | trigger | tools | approval |
| --- | --- | --- | --- |
| `restaurant.reservations` | message (`table`, `book`, `logon ke liye`, ...) | `find_tables`, `reserve_table`, `request_large_party_booking`, `list_my_reservations`, `cancel_reservation`, `escalate_to_owner` | `request_large_party_booking` always waits for the owner (parties above `max_party_auto`, private events); escalations need approval |
| `restaurant.orders` (default) | message (`menu`, `order`, `parcel`, `allergy`, `kitne ka`, ...) | `menu_lookup`, `place_takeaway_order`, `confirm_takeaway_order`, `my_takeaway_orders`, `apply_takeaway_discount`, `escalate_to_owner` | `confirm_takeaway_order` (send) is how the owner confirms an order; `apply_takeaway_discount` is `money` and can never be pre-approved |
| `restaurant.review_replies` | event `review.received` with `raw.review_id` | `fetch_guest_review`, `post_guest_review_reply` | every reply (send) waits for the owner, who can edit it |
| `restaurant.low_stock` | daily 09:30 | `inventory_low_stock`, `alert_owner_low_stock` | internal message to the owner only; once per day (`ctx.kv`) |

Both LLM message workflows set `resume_after_approval`, so after an owner decision the
agent can tell the guest (or reply `NO_REPLY` when the confirmation was already sent).

## Data

- **Calendar**: one event per reservation (`metadata.kind = "reservation"`,
  `metadata.party_size`). Capacity is counted in covers, so one calendar serves the room.
- **Sheets** tabs: `takeaway_orders`, `reviews` (rows are appended by a review connector or the
  owner; WhatsApp feedback rows carry the guest's phone), `inventory`
  (`item, unit, on_hand, reorder_level, supplier`). Samples are in `data/`.
- **Tab name `takeaway_orders`.** Earlier versions called this tab `orders`, the same name
  as the retail pack's order tab, which has different columns. If your restaurant
  spreadsheet still has an `orders` tab from an earlier version, rename it to
  `takeaway_orders` (the columns are unchanged).
- **Profile** (`karya.yaml`): `services.menu` (name, price, veg, category, allergens as
  written by the owner, `available`), `services.reservations`, `services.takeaway`,
  `policies.allergens`, `policies.offers`.

## Safety

- **Allergens**: `menu_lookup` returns the owner's allergen list with
  `"guarantee": "none"` and the `policies.allergens` text. The persona never calls a dish
  safe; allergy or medical-diet questions are escalated with a draft that makes no promise.
- **Prices** come from the profile menu inside the tool; the model cannot set a price.
  Discounts are capped by `takeaway.max_discount_pct` and always need the owner.
- **Ownership**: reservations and orders are matched on the sender's phone/email; "not
  yours" and "missing" return the same error. `fetch_guest_review` refuses customer
  contexts and is not on any customer workflow.
- **Order confirmations** (`confirm_takeaway_order`) go out when the owner approves, with
  `proactive="auto"`: if the customer has not written in the last hour (by default), the
  confirmation is treated as proactive and waits for quiet hours to end; an opted-out
  customer never receives it.
- **Proactive sends**: replies to WhatsApp feedback are proactive, so opt-out and quiet
  hours apply (the English demo shows a reply held overnight; the Hinglish demo shows one
  blocked after "band karo"). Public review replies are only marked `ready_to_post`.

## Language

Templated messages (the order confirmation) use the guest's language with the core rule:
the owner's explicit choice for the contact (`karya.language.set_language_preference`),
else the language detected from the contact's own latest messages (the engine records it
on every inbound message), else the `language` stored on the order row, else the profile's
first language. See `karya.language` and ARCHITECTURE.md.
