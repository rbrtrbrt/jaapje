# B1 — Access & Auth Recon

> Historical June evidence. See the [authenticated October follow-up](edition-reading-2026-10.md#login-and-state-persistence): credentials in the main checkout's `.env` worked through the normal browser login and saved-state restoration. The current Python helper's independent direct-credential login failed with those valid credentials; do not infer that its form POST is correct from this older browser recon.

**Provider**: NRC.nl
**Date**: 2026-06-22
**Recon session**: `AGENT_BROWSER_SESSION=nrc-recon` (state saved to `auth-state.json`, gitignored)

## Paywall model

NRC operates a **freemium/paywall** model. Content is split between free and subscriber-gated.

- **Paywall provider**: Zephr. The site calls `POST https://www.nrc.nl/paywall-api/api/zephr` on every article load to determine access.
- **Subscription-state signal**: the Parsely analytics ping carries a `subscription_type` field that flips on auth:
  - Logged-out: `subscription_type: "niet_abonnee"`
  - Logged-in (this account): `subscription_type: "abonnee_digitaal_papier_deeltijd"`
- **Subscriber-gated content**: full article bodies. Evidence — the Starmer article (`/nieuws/2026/06/22/keir-starmer-stapt-op-…-a4919912`) returned **35 paragraphs** of body text when authenticated; the paywall container is present in the DOM but unlocked. Logged-out users see truncated bodies + a paywall overlay.

## Login system

**CAS (Central Authentication Service) SSO** hosted at `login.nrc.nl`.

### Login flow (observed requests)

| # | Request | Purpose |
|---|---|---|
| 1 | `GET https://www.nrc.nl/login/?return_to=/` | Entry; redirects to CAS proxy |
| 2 | `GET https://login.nrc.nl/v2/login/proxy?service=https://www.nrc.nl/login/` | CAS proxy redirect |
| 3 | `GET https://login.nrc.nl/login?service=https://www.nrc.nl/login/` | CAS login form (200) |
| 4 | `POST https://login.nrc.nl/login` (form: email + password) | Credential submit |
| 5 | `GET https://www.nrc.nl/login/?ticket=ST-189258-d99su3xqHPGdGBP6k6mwGF6fESo-rs1` | CAS Service Ticket exchange → sets session cookie |

The Service Ticket (`ST-…`) is single-use; it is exchanged for the persistent session cookie (below) and not replayable.

### Form fields (login page `login.nrc.nl/login`)

- Email: `textbox "E‑mailadres"`
- Password: `textbox "Wachtwoord"`
- Submit: `button "Inloggen"`

### Alternate login methods (not used by this binding)

- **Google OAuth**: link "Inloggen met Google"
- **Regional newspaper SSO** (federated CAS): Leeuwarder Courant, Noordhollands Dagblad, IJmuider Courant, De Gooi- en Eemlander, Dagblad van het Noorden, De Limburger, Haarlems Dagblad, Leidsch Dagblad, Friesch Dagblad.

## Credential plumbing

Credentials come from the environment at runtime — **never baked into the binding** (per spike rule #4, Credential hygiene).

- `NRC_USERNAME` — account email
- `NRC_PASSWORD` — account password

Source: `.env` (gitignored). The Provider Module (step F) reads these via `os.environ`; the Binding Spec (step E1) names the env vars only.

> **Recon note**: during this recon the password had to be re-filled because `agent-browser fill --stdin` silently no-op'd — the value must be passed as an explicit argument (or via the auth vault) to `fill`. Flagged for the module's login helper.

## Session persistence

**Session cookie**: `nrcnl_session_id`

| Property | Value |
|---|---|
| Domain | `www.nrc.nl` |
| HttpOnly | `true` |
| Secure | (set on https) |
| Expiry | ~31 days (`1784799421` vs `1782121022` at capture) |
| Session-scoped | `false` (persistent) |

This single cookie carries subscriber identity. No CAS ticket cookie remains on `www.nrc.nl` after the exchange — the ticket is consumed. The ~31-day expiry means a login is durable; the module can reuse a cached `nrcnl_session_id` and only re-authenticate on 401/paywall-deny.

**Persistence verified**: the cookie is non-session (`session: false`) and survives browser restart. State saved to `providers/nrc/recon/auth-state.json` (cookies + localStorage) for reuse across later recon steps (B2–B7).

## Anti-bot / challenge posture

No Cloudflare bot challenge, no CAPTCHA observed on the login form or article pages during this recon. The login form is a plain CAS form POST. This informs the transport-ladder choice (step E2): plain HTTP / curl_cffi is likely sufficient; no remote browser needed for the runtime module.

## Confidence

**High.** Auth mechanism, session cookie, and paywall boundary all confirmed by observed requests and a successful authenticated article read. One caveat: the account is a `deeltijd` (part-time) subscriber — full-access behaviour for other subscription tiers is not verified here, but the `subscription_type` signal is the authoritative access determinant via Zephr.

## Evidence artifacts

- `evidence-home-logged-out.png` — logged-out homepage screenshot
- `evidence-login-page.png` — CAS login form
- `evidence-home-logged-in.png` — post-login homepage
- `auth-state.json` — saved session (gitignored, recon-only)
- Network log excerpts cited inline above
