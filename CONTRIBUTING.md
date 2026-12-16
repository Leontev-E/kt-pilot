# Contributing to KT Pilot

Thank you for contributing to KT Pilot!

## Development Setup

```bash
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -r requirements.txt pytest pytest-xdist
```

## Running Tests

Every pull request must pass all Python backend tests and Node.js frontend regression suites:

```bash
pytest -n auto -q
node tests/frontend_regressions.js
node tests/winner_frontend.js
```

## Code & Hygiene Guidelines

1. **No live secrets or private IDs**: never commit `.env`, SQLite databases, API tokens, real Telegram IDs, or private production domains.
2. **Preserve safety invariants**: paid ad launches, autopilot rules, and tracker mutations require explicit authorization scopes, write switches, and durable idempotency receipts.
3. **Zero em-dashes (`U+2014`) in code/docs/UI**: keep text typography consistent with the formatting rules enforced in `tests/frontend_regressions.js` and `tests/test_notifications_dedup.py`.
4. **No external tracker/ad network calls in tests**: use `httpx.MockTransport` and the fixtures in `tests/conftest.py` and `tests/fakes.py`.

## Adding Adapters

Want to add support for another tracker or autouploader? See [AI_SETUP_GUIDE.md](AI_SETUP_GUIDE.md) for the exact adapter contracts (`app/keitaro.py`, `app/bridge.py`, `app/bulka.py`, `app/fbagent.py`) and include unit tests under `tests/`.
