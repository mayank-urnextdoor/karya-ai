# Contributing

Thanks for helping. karya handles real customers' messages, so the bar is: small,
tested changes that keep the safety model intact.

## Setup

```bash
python -m venv .venv && . .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
```

## Before opening a pull request

```bash
ruff check .
ruff format --check .
mypy                 # strict, on src/karya
pytest --cov
karya simulate --pack clinic --script english    # demos must still replay
```

All tests must run offline: use `ScriptedProvider`, `FakeClock` and the in-memory
connectors/stores. Never add a test that needs an API key or the network.

## Guidelines

- **Contracts**: anything documented in `ARCHITECTURE.md` is public. Changing it needs a
  note in the PR description and an update to that file.
- **Safety model**: do not add a path that sends messages or moves money without going
  through `ToolGate` and `OutboundGateway`. New tools must declare an honest `risk`.
- **Packs**: follow `PACK_AUTHORING.md`; include English and Hinglish demos.
- **Database**: schema or query changes follow the checklist in [`DB_ARCHITECTURE.md`](DB_ARCHITECTURE.md) and update that file.
- **Privacy**: never log raw phone numbers, emails or message bodies at INFO or above;
  use ids. Never commit `.env`, databases or real customer data. Sample data must be
  obviously fictional.
- **Commits**: conventional style (`feat:`, `fix:`, `docs:`, `test:`, `chore:`), one logical
  change per commit.

## Reporting security issues

Please do not open a public issue for vulnerabilities (for example a way to bypass the
approval gate or read another customer's data). Contact the maintainer privately via
GitHub first.
