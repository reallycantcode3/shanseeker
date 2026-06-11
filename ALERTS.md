# Discord live alerts setup

Push live signals from Mimir to a Discord channel. Friends or you-on-your-phone
get an instant ping when something fires, and lifecycle transitions (invalidated,
approaching target, hit target, stopped out) get pinged separately.

## What gets pushed

| Event | Channel(s) | Trigger |
|---|---|---|
| Setup fire (any setup_type, any conf) | **firehose** | `log_pushed_alert` succeeds in the collector |
| Setup fire — PROVEN-edge only | **proven** | Same fire, AND `edge_gate.grade == 'PROVEN'` |
| MEGA / grenade flow alert | **firehose** | `journal_alert` succeeds for mega/grenade tier |
| Intraday displacement: triggered | **firehose** + maybe **proven** | Spot tags the 50% level of a 15m/1h displacement |
| Intraday displacement: approaching | **firehose** | Spot within 0.3% of the 50% |
| Lifecycle: invalidated / hit_target / approaching_target / stopped_out | **firehose** | Per-cycle state transition |

The **proven** channel is friend-safe (low volume, only edge-graded signals).
The **firehose** is for you (every fire + lifecycle transitions). When you mark
an alert "entered" in the UI, **invalidation pings for that alert get `@here` priority**.

## Setup (~5 min)

### 1. Create a Discord server (or use an existing one)

If you don't already have one — Discord → "+" icon → Create My Own → For me
and my friends. Add your trader friends.

### 2. Create channels

Recommended:
- `#mimir-signals` — share with friends (will receive PROVEN-only fires)
- `#mimir-firehose` — your private channel (everything + lifecycle pings).
  Make it private (Edit Channel → Permissions → @everyone: View Channel = ✗).

### 3. Create webhooks

For each channel: right-click → Edit Channel → Integrations → Create Webhook.
Copy the webhook URL. It looks like:
```
https://discord.com/api/webhooks/123456789/abc...xyz
```

### 4. Drop the URLs in `.env`

Edit your `.env` file in the project root:
```bash
DISCORD_WEBHOOK_FIREHOSE=https://discord.com/api/webhooks/...
DISCORD_WEBHOOK_PROVEN=https://discord.com/api/webhooks/...
```

Either is optional — if you only set firehose, the proven channel is silently
skipped. If neither is set, the notifier is a no-op (no errors).

### 5. Verify it works

```
python -c "from lib.notifier import test_webhooks; print(test_webhooks())"
```

You should see `{'firehose': True, 'proven': True}` and a "👋 Mimir notifier
test" message in each channel.

### 6. Restart the collector + flow_stream

```
python shanseeker.py
python flow_stream.py
```

Discord pings start flowing as soon as the next setup fires.

## What the messages look like

### Setup fire
```
▲ NVDA pin_magnet [PROVEN ✓]
Direction: Bullish · Confidence: 100 · Horizon: 0dte
Entry (spot): $226.15 · Target strike: $230.00 · Edge: PROVEN · n=59 · 64% wr
Why: Pin magnet to +GEX wall · Dealer bias bullish · Flow agrees
Mimir · not financial advice · forward-tracked
```

### Lifecycle transition (you're in the trade)
```
🛑 🚨 IN-TRADE — NVDA pin_magnet → INVALIDATED
@here heads-up — thesis broke on a position you marked as entered
From: active · To: invalidated · Direction: Bullish
Entry (spot): $226.15 · Target: $230.00 · Spot now: $224.20 · Your fill: $226.00
adverse excursion 0.86% — pin thesis broken
Mimir lifecycle · you're in this trade
```

### MEGA flow
```
💥 MEGA: META $620 CALL
4DTE · $3,568,407 premium · GEX opposes
▲ CALL flow · institutional
```

## Tuning

- **Too noisy?** Comment out `DISCORD_WEBHOOK_FIREHOSE` and you'll only get
  PROVEN-grade fires. Flow + lifecycle transitions stop until you re-enable.
- **In-memory dedup window:** `DEDUP_TTL_SEC = 300` in `lib/notifier.py` —
  the same setup/flow within 5 min won't repeat-ping.
- **Approaching-target threshold:** `APPROACHING_TARGET_PCT = 0.75` in
  `lib/alert_lifecycle.py` — fire when 75% of entry→target covered.

## Marking your position (the UI bit)

On the `/alerts-log` page, each pending alert has three action buttons:
- **✅** I entered this trade (prompts for fill price)
- **💰** Took T1 (partial close)
- **🏁** Closed the position (prompts for exit price)

Once you click **✅**, future Discord pings about that alert are prefixed
`🚨 IN-TRADE` with an `@here` ping on invalidation/stop. The lifecycle
ping is the answer to "I'm in the trade, when does the system think the
thesis just broke?"
