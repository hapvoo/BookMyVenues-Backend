# HAPVOO email branding

All existing HTML emails inherit `templates/emails/_base.html`. The header uses
the official customer website wordmark, served as a PNG from
`https://hapvoo.com/assets/logo-full.png`, displayed at 184 × 48 on white.
This HTTPS asset returned 200 with `image/png` and matched the repository PNG
byte for byte during verification. `BRAND_LOGO_URL` can override it; blank or
invalid/non-HTTPS values fall back to the official asset.

The shared shell uses a light grey outer background, white body/header,
black text, neutral borders and the site's orange `#FD5001`. Table layouts,
inline critical styles, fixed image dimensions and an Outlook conditional
600px wrapper support email clients. Media queries enhance mobile spacing;
the content still fits at 320px with style blocks removed. Image alt text,
a visible HAPVOO/footer link and existing plain-text parts remain when
images are blocked. No remote fonts or JavaScript are required.

## Existing delivery paths

- OTP: `accounts/otp.py` → `render_otp_email` → `otp.html`.
- Customer/vendor bookings: `bookings/notifications.py` →
  `render_booking_email` → `booking_confirmed.html`.
- Customer tickets: `events/notifications.py` → `render_tickets_email` →
  `tickets_confirmed.html`; PDF generation and attachments are unchanged.
- Vendor ticket-sale notices and other text-only transport callers:
  `_send_email` adds `notification.html` while retaining the original subject
  and plain-text body.
- Promotions and service notices: `campaigns/content.py` → `campaign.html`,
  now inheriting the same shell. Preview/test markers, personalization,
  banners, galleries, tracking, unsubscribe links, preferences and consent
  rules are preserved.

There are no dedicated automatic registration, approval, refund or
cancellation email senders in the current repository. The existing service
campaigns cover booking, payment, account, announcement and policy topics.
The generic notification layout covers any existing text-only callers;
this change adds no new sending triggers or delivery dependencies.

Reusable partials `_details.html`, `_amount.html` and `_button.html` keep
details, totals and orange buttons consistent. Dynamic content remains
escaped by Django or by the existing campaign formatting code.

## Verification

From the backend (PowerShell):

```powershell
$env:DATABASE_URL='sqlite:///:memory:'
.venv/Scripts/python.exe manage.py test BookMyVenue.test_email_branding accounts.test_otp_delivery bookings.test_notifications campaigns.tests events.test_ticket_pdf --noinput
.venv/Scripts/python.exe scripts/preview_emails.py ../branding-verification/emails
```

From the customer frontend:

```powershell
npm.cmd test
npm.cmd run lint
npm.cmd run build
node scripts/verify_branding.mjs ../branding-verification
```

The browser checks real category components at 320/390/768/1440px and rendered
emails at 320/375/640/1440px, including style-block removal and blocked images.
The email previews include all current template types, every service topic,
banner/gallery variants and examples using the generic notification layout.
The browser fixture serves the identical local logo for deterministic tests;
the rendered source retains the real public HTTPS URL.

These are local rendering and mocked delivery tests, not live Gmail/Outlook
inbox tests. No real messages are sent.
