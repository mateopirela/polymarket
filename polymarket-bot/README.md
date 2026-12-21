# polymarket-bot

Places its own buy orders at 2 cents on Polymarket, then puts whatever fills up for sale at 98 cents. The idea comes from the wallet `0xb9c83c0c351242edfae496a23f3072682cbe1c32` (dawn65-48). It trades NFL half and quarter lines and soccer goals+assists props, within 36 hours of kickoff. It does not follow that wallet's trades.

Status: 38 offline tests pass and the dry run works. No real order has been sent yet, so live order placement is untested.

## Setup

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r requirements.txt
cp .env.example .env
.venv/bin/python -m pytest -q
.venv/bin/python bot.py --once
```

The last command is a dry run and sends nothing. Real orders need `--live` and `CONFIRM_LIVE=yes` in `.env`. The bot refuses to start where Polymarket blocks trading.

To stop new bids, create a file named `STOP` in this folder. The bot cancels its bids and keeps selling what it holds.

## Rules to keep when changing the code

- Write an order to `ledger.json` before sending it. Its full cost counts as spent until the exchange shows the order ended.
- `MAX_TOTAL_LOSS_USD` never resets by itself. Unsold shares count as zero.
- If a call to the exchange fails, try to cancel the bids.
- Cancel only orders this bot placed.
- Every bid expires by kickoff.
- Keep the location check.
- Never commit `.env` or `ledger.json`.

## Known limits

- In a check on 2026-12-21, 95 of 158 matching markets already had a bid above 2 cents. Those get filled first.
- Fees are not counted in the limits.
- Winning shares held to the end are not redeemed automatically.
