# Onboarding a customer onto a real phone line

[日本語](DEPLOY.md) | **English**

Tsunagi is single-tenant: one deployment holds one company's settings, FAQ,
hours, and call history. To onboard a new customer, stand up a new isolated
instance for them rather than adding them into an existing one. There is no
code to write per customer — this is an ops checklist.

## 1. Provision a phone number

Buy an inbound number for this customer from Twilio (050 IP number or a
local JP number, per their preference). Do this per customer, not from a
pre-stocked pool — Twilio provisions numbers on demand in seconds via the
Console or API, and an idle pool just accrues monthly rental for nothing.

## 2. Stand up the instance

```
mkdir customer-x && cd customer-x
git clone <this repo> .
cp .env.example .env          # fill in ORCAROUTER_API_KEY, TWILIO_ACCOUNT_SID,
                               # TWILIO_AUTH_TOKEN, PUBLIC_BASE_URL, budget caps
mkdir -p data
touch data/tsunagi.db data/closed.wav   # pre-create — Docker turns a missing
                               # bind-mount target into a directory otherwise
mkdir -p data/announcements
HOST_PORT=8001 docker compose up -d     # pick a free host port per customer
```

`ledger.init_db()` creates the schema automatically on first boot — no
migration step needed.

Put the instance behind HTTPS (a reverse proxy — Caddy/nginx/your PaaS's
TLS termination — since Twilio requires an HTTPS webhook URL in production)
and make sure `PUBLIC_BASE_URL` in `.env` matches that public HTTPS origin
exactly, since telephony.py signs/builds URLs against it.

## 3. Configure the customer's business info

Everything here is the existing Settings page — no new code:
- `/settings` → company name, service area, labeled phone/address contacts
- Business hours (per-weekday) + irregular holiday overrides
- FAQ entries
- Pre-listen / closing announcement phrases (generate their audio from the
  Settings page once text is finalized)
- Regenerate `closed.wav` (Settings → audio regenerate action) after hours
  are set, so the outside-hours message actually reflects them

## 4. Point the number at this instance

In the Twilio Console, set this number's "A call comes in" webhook to
`https://<this-instance-host>/voice/incoming` (HTTP POST).

## 5. Connect the customer's real line

Recommended: the customer forwards their existing business number to the
new Twilio number on no-answer/busy (not a full port). Reversible in one
setting on their end if anything needs rolling back — consistent with this
product's "never acts irreversibly" principle applied to the rollout itself.

## 6. Before calling it live

- Place a real test call end-to-end: greeting plays, a turn round-trips,
  ending the call (or business hours closing) triggers the goodbye and a
  briefing shows up on `/operator`.
- Create at least one account at `https://<this-instance-host>/register`
  before handing the URL to the customer — `/operator`, `/settings`, call
  history, and the simulator all redirect to `/login`/401 without a valid
  session (app/auth.py). Each staff member can have their own account
  (username + password, no roles/permissions — every account has identical
  access).
  **Accepted tradeoff, not an oversight**: `/register` is open to anyone
  who finds the URL, with no invite step — once this instance is public,
  anyone who finds it can create their own account and see caller PII / edit
  settings. Fine for a low-key pilot; revisit before wider rollout.
  Known accepted gap: `/pages/operator.html`/`/pages/settings.html`/
  `/pages/calls.html`/`/pages/simulate.html`/`/pages/stats.html` are still
  fetchable at their raw paths via the static file mount — that leaks page
  markup only, since every API call those pages make still 401s without a
  valid session.
- Sanity-check real end-to-end per-turn latency against Twilio's ~15s
  webhook budget (app/telephony.py's hold/poll loop absorbs some of this,
  capped at `MAX_POLL_ATTEMPTS` — see its module docstring).

## Adding another customer later

Repeat from step 1 with a new directory, a new `.env`, a new `HOST_PORT`,
and a new Twilio number. Each instance is fully independent — no shared
database, no shared settings, no code changes.
