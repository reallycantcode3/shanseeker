# Mimir on Vercel — friend-shareable proxy

This `vercel/` folder is a tiny Vercel project that gives you a permanent
URL (e.g. `mimir-shan.vercel.app`) which proxies the `/public/*` views from
your home machine. The collector + Flask app + database stay at home; Vercel
just wraps a clean URL around them.

## Architecture

```
  friends ──HTTPS──▶  mimir-shan.vercel.app  ──HTTPS──▶  tunnel  ──▶  home machine
                          (Vercel CDN)                  (Cloudflare)    (Flask :5001)
```

When your home machine is offline, Vercel still serves the landing page
(this `index.html`), with a live status dot that turns red. Friends see
"home machine offline" instead of a broken site.

---

## One-time setup (~15 min)

### 1. Set up a STABLE tunnel URL (one of two ways)

Vercel proxies to a fixed destination, so the tunnel URL needs to stay
the same across restarts. Two options:

**Option A — Free, no domain needed:** A Cloudflare named tunnel with a
`*.trycloudflare.com` hostname only works for QUICK tunnels (random URLs).
For a stable URL via Cloudflare's `*.cfargotunnel.com` you DO need a free
Cloudflare account and either a custom domain OR you can use the workaround
below.

**Option B — $10/yr domain (recommended):**

1. Buy any cheap domain (`mimir.dev`, `shan.trading`, whatever — Namecheap/Cloudflare/Porkbun all fine)
2. Add it to Cloudflare (free plan), let it manage DNS
3. Create a named tunnel:
   ```
   cloudflared tunnel login
   cloudflared tunnel create mimir
   cloudflared tunnel route dns mimir tunnel.yourdomain.com
   ```
4. Run it (one terminal on your home machine):
   ```
   cloudflared tunnel --url http://127.0.0.1:5001 run mimir
   ```
5. `tunnel.yourdomain.com` now always points to your machine when the
   tunnel is running.

> Full Cloudflare named-tunnel docs: https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/get-started/create-remote-tunnel/

### 2. Update `vercel.json` with your tunnel host

Open `vercel.json` and replace **all 3 occurrences** of `REPLACE_WITH_TUNNEL_HOST`
with your stable tunnel hostname (without `https://`):

```jsonc
"destination": "https://tunnel.yourdomain.com/public/:path*"
```

### 3. Deploy to Vercel

```
# from this vercel/ directory:
npx vercel --prod
```

First time it'll ask:
- Set up and deploy? **Yes**
- Scope? Pick your account
- Link to existing project? **No**
- Project name? **mimir** (or whatever)
- Directory? **./** (just hit enter)
- Override settings? **No**

You'll get a URL like `https://mimir-shan.vercel.app`. That's your shareable link.

### 4. Share with friends

Send them: `https://mimir-shan.vercel.app`

They land on the static page, click any card → the request gets proxied to
your tunnel → your home Flask serves the `/public/*` view → response comes
back through Vercel's CDN.

---

## Updating

- **Change the tunnel hostname?** Edit `vercel.json`, run `npx vercel --prod` again.
- **Change the landing page?** Edit `index.html`, run `npx vercel --prod` again.
- **No changes to internal Mimir?** Don't redeploy — Vercel keeps serving the same proxy config.

---

## Day-to-day workflow (your "publish for market hours" pattern)

```
# Pre-market on your home machine:
python shanseeker.py             # collector
python flow_stream.py            # flow stream
python web/app.py                # Flask
cloudflared tunnel run mimir     # tunnel (named, from Step 1)

# That's it. mimir-shan.vercel.app stays live as long as those run.
# Kill them after-hours to take the public site offline.
```

The Vercel landing-page's status dot will go green when the tunnel is up,
red when it's down. Friends always see something — never a broken site.

---

## What about Vercel's `vercel dev` / preview?

This project has no build step — it's static HTML + rewrites. You don't
need `vercel dev`. To preview locally, open `index.html` in a browser
(the rewrites won't work locally, but the layout will).

---

## Security note

The proxy forwards `/public/*` and `/api/public/*` only. Internal Mimir
routes (`/today`, `/edge`, `/paper`, etc.) on your tunnel are NOT proxied
by Vercel. They're still reachable directly via the tunnel hostname if
someone knows it though — if that matters, put Cloudflare Access in front
of the tunnel (free up to 50 users).
