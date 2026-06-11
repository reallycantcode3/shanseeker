# Publishing Mimir — Friend-Shareable Public Dashboard

Read-only public views are live at:
- `/public`        — landing
- `/public/today`  — PROVEN-edge setups firing now (curated)
- `/public/edge`   — full signal scoreboard
- `/public/swing`  — swing picks + coiling-at-displacement watch list
- `/public/about`  — what it is, what it isn't, the disclaimer

Internal routes (paper trading, alerts log, AI tools, swing scan triggers,
raw GEX maps, ticker drill-downs) are **deliberately not exposed** — only the
five `/public/*` endpoints are public-friendly.

## Quick start — share with friends in 5 minutes

### 1. Install Cloudflare Tunnel (one-time)

**Windows (winget):**
```powershell
winget install --id Cloudflare.cloudflared
```

**Or download directly:** https://github.com/cloudflare/cloudflared/releases
(grab `cloudflared-windows-amd64.exe`, rename to `cloudflared.exe`, put on PATH)

### 2. Start the app (in one terminal)
```
cd "C:\Users\Shan\Desktop\Claude Projects\ShanSeeker"
python web/app.py
```
App listens on http://127.0.0.1:5001.

### 3. Start the tunnel (in another terminal)
```
cloudflared tunnel --url http://127.0.0.1:5001
```
You'll get output like:
```
2026-06-02T22:00:00Z INF +--------------------------------------------------------------------------------------------+
2026-06-02T22:00:00Z INF |  Your quick Tunnel has been created! Visit it at (it may take some time to be reachable):  |
2026-06-02T22:00:00Z INF |  https://xyz-abc-def.trycloudflare.com                                                     |
2026-06-02T22:00:00Z INF +--------------------------------------------------------------------------------------------+
```

### 4. Share the public link
Send your friends:
```
https://xyz-abc-def.trycloudflare.com/public
```
That's it. Free, no signup, real `https://`, works on phones.

> The tunnel runs as long as `cloudflared` runs. Kill it (Ctrl+C) to take the
> site offline instantly.

## Optional: stable URL with your own domain

`trycloudflare.com` URLs are ephemeral — they change every restart. For a
permanent URL (e.g. `mimir.yourdomain.com`):

1. Free Cloudflare account, add your domain
2. `cloudflared tunnel login`
3. `cloudflared tunnel create mimir`
4. Map a hostname:  `cloudflared tunnel route dns mimir mimir.yourdomain.com`
5. Run:  `cloudflared tunnel run mimir`

Cloudflare Tunnel docs: https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/get-started/

## What's exposed and what's hidden

**Public-safe (exposed):**
- ✅ Today's PROVEN setups + watchlist GEX context
- ✅ Full edge scoreboard (signal-type stats, no per-trade detail)
- ✅ Swing picks + coiling-at-displacement watch list
- ✅ About page with disclaimer

**Sensitive (hidden — `/public/*` routes do not link to these):**
- ❌ Paper trading account balance + open positions
- ❌ Raw alerts log with thesis text
- ❌ AI synthesis output (Claude calls)
- ❌ Lab / backtest internals
- ❌ Swing scan trigger buttons (read-only — nothing can be started by visitors)
- ❌ Ticker drill-downs (no `/ticker/<x>` exposed)
- ❌ All `/api/*` endpoints (not blocked, but not linked — anyone hitting them
       directly would get JSON; consider blocking via Cloudflare Access if this matters)

> **Security note:** Flask app has no built-in auth. The tunnel makes
> everything reachable, including internal pages, if someone guesses URLs.
> The `/public/*` namespace just provides a curated experience for friends
> using the obvious entry point. If you want to harden, add Cloudflare Access
> (free for up to 50 users) and gate non-`/public` routes behind email login.

## Disclaimer baked in

Every public page renders a yellow banner at the top:

> ⚠ Not financial advice. This is a personal research tool built by an
> individual trader. Signals are forward-tracked for honest edge measurement —
> they are not recommendations. Markets carry risk; you can lose money. Do
> your own due diligence. No trades are executed here. Paper-trading data only.

The footer reinforces "personal tool, shared for fun, no shilling."

## Permanent URL via Vercel (recommended for sharing)

The `trycloudflare.com` URL changes every restart. For a permanent shareable URL (e.g. `mimir-yourname.vercel.app`), the `vercel/` folder in this repo is a deploy-ready Vercel proxy project. See `vercel/README.md` for the full guide.

**TL;DR:**
1. Set up a **named** Cloudflare Tunnel pointing at a stable hostname (needs a domain — ~$10/yr)
2. Edit `vercel/vercel.json` — replace `REPLACE_WITH_TUNNEL_HOST` with that hostname
3. `cd vercel && npx vercel --prod`
4. Send friends `https://mimir-yourname.vercel.app`

When your home machine is offline, the Vercel landing page still serves — with a live status dot that turns red. Friends never see a broken site.

## Going offline

Just `Ctrl+C` the `cloudflared` process. The public URL stops resolving
immediately. Your local app keeps running for your own use.
