# retail pack

A WhatsApp counter for a neighbourhood grocery or general store with home delivery: order
status, prices and availability from the stock sheet, returns and refunds that always go
to the owner, a daily low-stock alert for the owner, and back-in-stock messages for
customers who asked for them.

Code: [`src/karya/packs/retail`](../../src/karya/packs/retail).

```bash
karya init --pack retail
karya simulate --pack retail --script english
karya simulate --pack retail --script hinglish
```

## Workflows

| Workflow | Trigger | Tools | Approval |
| --- | --- | --- | --- |
| `retail.orders` | message (default route; "order", "status", "delivery", "kab", "aayega", "price", "kitne", "hai kya", ...) | `retail_order_status`, `list_my_retail_orders`, `check_shop_items` (read), `notify_when_back_in_stock` (write), `escalate_to_owner` | escalations wait for the owner |
| `retail.returns` | message ("return", "refund", "damaged", "leak", "wapas", "kharab", ...; priority over orders) | `list_my_retail_orders`, `retail_return_eligibility` (read), `request_retail_refund` (**money**), `escalate_to_owner` | every refund waits for the owner; the run resumes after the decision so the customer hears the outcome |
| `retail.low_stock` | schedule `0 9 * * *` | `notify_owner_low_stock` (write, owner only) | none (goes only to the owner) |
| `retail.back_in_stock` | event `stock.restocked` `{sku, qty}` | `restock_shop_item`, `close_stock_waitlist_entry` (write), `send_message` | the owner approves **every** customer message |

Push the restock event from your stock app or with `POST /events`:

```json
{"type": "stock.restocked", "raw": {"sku": "S003", "qty": 25}}
```

### Idempotency

- Low stock: one alert per low-stock *episode*. `low:<sku>` is set in the KV store when
  the owner is alerted and cleared once the item is above its reorder level again, so a
  second run the same day (or the next day) does not repeat the alert.
- Back in stock: one proposal per waitlist sign-up (`back_in_stock:<sku>:<phone>:<consent_at>`),
  and the row moves from `waiting` to `offered` (or `opted_out`), so a repeated event
  proposes nothing new.

## Data

Google Sheets tabs (the in-memory fake is seeded from `data/*.csv`):

| Tab | Columns |
| --- | --- |
| `stock` | `sku, item, aliases (a|b|c, local names), category, unit, price_inr, qty, reorder_level` |
| `orders` | `order_id, phone, customer_name, items, total_inr, payment, status, eta, placed_at, delivered_at, refund_status, refund_amount_inr, refund_reason` |
| `waitlist` | `sku, phone, name, language, channel, consent_at, status (waiting/offered/opted_out)` |

Profile keys: `policies.return_window_days` (default 2), `policies.returns`,
`policies.refund_timeline`. See `karya.yaml`.

## Safety

- **Ownership.** `retail_order_status`, `retail_return_eligibility` and `request_retail_refund` compare the
  order's `phone` with the number the customer is writing from. "Not your order" and "no
  such order" return the same error, so order ids cannot be probed.
- **Refunds are `money`.** `request_retail_refund` can never be pre-approved (the core refuses an
  `auto_approve` on a money tool). When the owner approves, the tool re-checks ownership,
  the return window, that no refund exists yet, and that the (possibly edited) amount does
  not exceed the order total. The tool records the refund in the sheet; the owner pays it.
- **Prices.** Only prices from `check_shop_items` are quoted; no discounts, coupons or
  "WhatsApp prices". Stock quantities are never shown to customers (only in stock or not).
- **Consent for back-in-stock messages.** Only people who asked to be told about that item
  are messaged, once, and only after the owner approves; opted-out contacts are skipped
  before the owner is asked. Quiet hours hold approved messages until the window ends.
  The text avoids false urgency (CCPA dark-pattern guidelines, 2023).

## Language

Replies follow the customer's latest message (persona rule). Back-in-stock messages come
from English, Hinglish and Hindi templates. The language is recorded on the waitlist row when the customer signs up and resolved with
the core rule: the owner's explicit choice for the contact
(`karya.language.set_language_preference`), else the language detected from the contact's
own latest messages (the engine records it on every inbound message), else the waitlist
row's `language`, else the profile's first language. See `karya.language` and
ARCHITECTURE.md.

## Scope versus the catalogue

The v1 catalogue spec for `retail` lists order intake and monthly credit (udhaar)
reminders. This first version covers order status, price/availability, returns and
refunds, low-stock alerts and back-in-stock messages; order intake (new orders are
confirmed by staff) and credit reminders are left for a follow-up.

## Running with other packs

Tool names are pack-specific (no generic names such as `order_status` or
`find_free_slots`), so this pack loads next to others in one engine. `setup` adds its own
tabs to an in-memory sheets store that another pack already registered (any load order),
and leaves a real (non in-memory) store alone. Keyword routing across packs scores
keywords by specificity (multi-word and rarer keywords count more; stop-words such as
"where" or "kya" barely count), so "where is my order" no longer lands in the clinic's
FAQ; see ARCHITECTURE.md. Multi-pack engines are supported mainly for testing: a
deployment normally runs one business. The restaurant pack keeps its takeaway orders in a
separate `takeaway_orders` tab, so the two packs never share an `orders` tab.

## Demos

- **English**: order status; rice is out of stock so the customer joins the waitlist; a
  spoiled-paneer refund waits for the owner, is approved, and the agent tells her; the
  09:00 low-stock alert; rice is restocked at 21:30, the owner approves at 21:40 and the
  message is held by quiet hours until 09:00, when the low-stock job runs again without
  repeating its alert.
- **Hinglish**: order status; asking about someone else's order gets the same answer as a
  missing order; ghee waitlist; a leaking-oil refund is rejected (the owner offers a free
  replacement) and the agent passes that on in Hinglish; after "band karo", the ghee
  restock messages only the other waiting customer, in Hinglish.

Tests: [`tests/test_pack_retail.py`](../../tests/test_pack_retail.py).
