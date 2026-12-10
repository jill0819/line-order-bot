# Line order bot — agent instructions

## Project purpose

This repository is a two-phase LINE group-ordering bot exercise for the 50嵐 板橋雙十店 menu. The root-level contract and scoring tools are authoritative. Preserve the contract exactly; implement the bot behind it.

## Repository map

- `contract/`: stable v1.0 boundary types, bot API, webhook rules, examples, and model-call cache. Treat these files as read-only specifications unless the task explicitly changes the contract.
- `menu.json`: source of truth for item IDs, names/aliases, sizes, prices, sugar levels, ice levels, and toppings. Never hard-code a conflicting menu value.
- `check_contract.py`: interface/value validation for Phase 1 or Phase 2.
- `score.py`: official evaluator. Use it to measure behavior; do not modify it to improve a score.
- `phase1/`: Phase 1 development inputs and gold CSV.
- `phase2/`: Phase 2 chat logs, media, and gold outputs.
- `team-kit/`: starter/reference files intended to be copied into the eventual bot repository layout. `team-kit/bot.py` is only a stub; `team-kit/server.py` is the webhook adapter template. Do not mistake the stub for the finished implementation.
- `team-kit/tests/`: contract-test template intended for the eventual `tests/` directory.

If implementing the bot, keep the core entry points in a root-level `bot.py` and, when webhook integration is in scope, a root-level `server.py`; copy/adapt the templates rather than editing only the nested starter files. Keep the scoring tools and `contract/` importable from the repository root.

## Required bot contract

Phase 1 exposes:

```python
parse_order(text: str, user: str) -> OrderLine | None
```

Return `None` for non-orders or unknown drinks; never guess an item. Return a `contract.OrderLine` whose `item_id`, `size`, `sugar`, and `ice` use the exact values from `menu.json`. Compute `price` from the menu and quantity, not from model output.

Phase 2 exposes:

```python
new_state() -> object
handle(event: Event, state) -> tuple[object, list[Reply]]
export_table(state) -> list[OrderLine]
```

The evaluator sends events in time order, including events after `/結單`. `handle` must be idempotent by `Event.id` (LINE redelivery counts once), and `export_table` must exclude orders received after `/結單`. An unanswered clarification must remain an `OrderLine` with `status="待確認"`, unknown fields as `None`, and `price=None` when size is unknown—do not infer missing preferences.

Replies must have non-empty text and a valid `kind`: `confirm`, `clarify`, `summary`, or `other`. Use `clarify` for questions that complete/fix an order and `summary` for the `/結單` table. Preserve the `to_event` and recipient user for every reply.

## Architecture and boundaries

- Keep ordering/state logic in `bot.py` (or small core modules it imports); keep LINE HTTP/signature/download/reply behavior in `server.py` or adapter modules.
- Do not put LINE-specific transport logic into the core. `server.py` owns per-group state, converts LINE payloads to `contract.Event`, and sends `contract.Reply` values.
- For webhook work, follow `contract/webhook.md`: verify the raw-body HMAC signature, provide `POST /callback`, `GET /health`, and `GET /table?group=...`, and return HTTP 200 only after replies are sent. Keep handling under 10 seconds.
- Load secrets/configuration from `.env`/environment (`LINE_CHANNEL_SECRET`, `LINE_CHANNEL_ACCESS_TOKEN`, `PORT`, `WEBHOOK_URL`, `LINE_API_BASE`, `LINE_API_DATA_BASE`). Never commit secrets or hard-code them.
- If calling an LLM, ASR, or vision model, wrap every call with `contract.llm_cache.cached(...)` and use JSON-serializable, deterministic cache keys. Record new responses before relying on CI replay.
- Keep state in a structure that is easy to test. If persistence is added, document the decision in `ARCHITECTURE.md` and do not change the public contract.

## Testing and validation

Run commands from the repository root with UTF-8 enabled on Windows:

```text
python -X utf8 check_contract.py --bot bot.py
python -X utf8 check_contract.py --phase 2 --bot bot.py --cache replay
python -m pytest -q tests
python -X utf8 score.py --phase 2 --bot bot.py --cache replay
```

Use `--cache record` when intentionally recording missing model responses, review the generated `llm_cache.jsonl`, and commit it only when it is part of the project’s agreed deterministic test data. Use direct mode while developing core logic. For webhook changes, run the adapter in test mode and compare its result with direct mode:

```text
python -X utf8 server.py --test
python -X utf8 score.py --smoke
python -X utf8 score.py --phase 2 --mode webhook --cache replay
```

If the root-level implementation or `tests/` has not been created yet, treat the corresponding command as unavailable and do not invent alternate evaluator behavior; use the existing `team-kit/` files as the starting point.

## Change discipline

- Make the smallest change that satisfies the task. Preserve existing user changes and do not rewrite the gold data, menu, contract, or scorer to make tests pass.
- Add or update focused tests for behavior changes, especially duplicate event IDs, clarification state transitions, `/結單`, post-close messages, unknown items, price calculation, and media/cache fallbacks.
- Prefer deterministic local parsing/matching before model calls. A model may suggest text, but validation against `menu.json` and the contract must happen in code.
- Check imports and paths from the repository root after moving starter files. Keep dependency versions pinned in `requirements.txt`; keep heavyweight model packages out of CI dependencies unless tests import them at module load.
- Before reporting completion, run the narrowest relevant contract/tests, then the relevant scorer or smoke test, and report any command that could not run and why.

