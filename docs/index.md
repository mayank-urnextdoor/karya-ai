# karya documentation

Start with the [README](../README.md): what karya is, a real demo run, and how to install it.

## Core

- [ARCHITECTURE.md](../ARCHITECTURE.md): the stable contracts for events, the business
  profile and `karya.yaml`, tools and risk levels, approvals, the agent runtime and LLM
  providers, routing, packs, storage, connectors, compliance, the scheduler and the engine.
- [PACK_AUTHORING.md](../PACK_AUTHORING.md): writing a pack, with a checklist and the demo
  script format.
- [CONTRIBUTING.md](../CONTRIBUTING.md): development setup and checks.

## Owner dashboard

- [dashboard.md](dashboard.md): how to run it, every page and route, and its security design.

## Packs

| Pack | Guide |
| --- | --- |
| `clinic` (reference pack) | [source](../src/karya/packs/clinic) |
| `restaurant` | [packs/restaurant.md](packs/restaurant.md) |
| `salon` | [packs/salon.md](packs/salon.md) |
| `real_estate` | [packs/real_estate.md](packs/real_estate.md) |
| `retail` | [packs/retail.md](packs/retail.md) |
| `coaching` | [packs/coaching.md](packs/coaching.md) |
| `ca_firm` | [packs/ca_firm.md](packs/ca_firm.md) |
| `logistics` | [packs/logistics.md](packs/logistics.md) |

- [BUSINESS_CATALOG.md](BUSINESS_CATALOG.md): 37 business types. For each one it lists the
  workflows worth automating and the actions that should wait for the owner, with
  regulatory notes. The built-in pack specs follow the table.

## Connectors

- [connectors/whatsapp.md](connectors/whatsapp.md): Meta WhatsApp Cloud API setup,
  webhooks, the 24-hour window and templates, opt-in, retries.
- [connectors/email.md](connectors/email.md): IMAP and SMTP setup, inbound filtering,
  reply threading, limitations.
- [connectors/google.md](connectors/google.md): service account setup for Google Sheets and
  Google Calendar, store behaviour, quotas.

All three are tested offline only; each guide states exactly how.
