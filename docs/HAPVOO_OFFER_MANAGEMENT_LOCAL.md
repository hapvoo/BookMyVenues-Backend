# HAPVOO offer management — local implementation and verification

## Implementation

The implementation extends the existing React customer/vendor and Super Admin applications, Django/DRF booking applications, and employee ticket workspace. Existing listing registration, ticket type IDs, ticket sort positions, slot holds, Razorpay order/verification, QR tickets, and reporting services are reused.

- Vendors can register and manage offers on their own listings. The new managed catalogue allows one enabled vendor-funded offer per listing. Administrators can manage all listings and approve different ticket-category selling prices.
- Offer types include configurable Buy X Get Y, percentage, quantity slabs, and temporary selling prices. Existing flat-amount coupon compatibility remains available. Configuration includes category/service scope, coupons, automatic application, start/end dates and times, redemption and discounted-unit caps, per-user caps, repeatability, descriptions, terms, and activation.
- Administrators can set custom ticket positions using drag-and-drop and up/down controls, or select price ascending/descending. The chosen mode and existing ticket sort positions are stored; ticket IDs and inventory relationships are preserved.
- Published offers, current selling prices, savings and free quantities are available on the customer booking flow. Quote and payment creation share backend calculation code.
- Events and admission-based resort packages support quantity discounts and free admissions. Exclusive hourly sports/venue rates support percentage and temporary selling prices. Other offerings use the applicable pricing unit (for example, membership plan or surprise package).
- Offer allocations track the party funding each discount, reserved/used redemptions, discounted units and free units. The management dashboard includes audit metadata, lifecycle state, usage and discount impact.

## Business rules and calculation

1. The quantity selector represents all requested tickets. Buy 2 Get 1 with three tickets issues two paid and one free; six tickets can receive two free in repeatable mode. A cross-category offer requires selecting the eligible paid and free category quantities. Free tickets consume stock and retain their category's normal admission count and QR workflow.
2. Slab ranges cannot overlap. The matching range determines the discount on the eligible subtotal. Open-ended ranges are supported. Percentage values are configurable whole numbers from 1 through 100. Amounts use the existing whole-rupee monetary representation and Decimal half-even rounding.
3. The original price is the real current normal ticket/service rate. The seller can configure that rate through the existing listing/ticket editor and choose a lower offer selling price. Expiry and stock limits automatically revert applicable units to their ordinary rate. The reference price is derived server-side.
4. Coupons are case-insensitive, with unique enabled codes within a catalogue. A non-automatic offer requires its code. Offers must be enabled, within their validity period (IST), eligible for the selected service, and within their remaining limits.
5. Higher Super Admin priority takes precedence. At equal priority, eligible slashed pricing wins over promotional discounts; among the same type of candidate, greater actual savings wins, followed by a stable UUID tie-break. Each distinct ticket category can have its own selling-price offer.
6. One promotion may accompany Early Bird pricing only with explicit administrator approval on all applied selling-price offers. The promotion is calculated on the reduced subtotal. Two promotional offers cannot stack. A vendor cannot grant stacking approval, and changing the substantive parameters of an approved price invalidates that approval.
7. HAPVOO funds administrator-created discounts; the vendor funds vendor-created discounts. Editing the creator's offer preserves its original funding. For example, a ₹500 ticket with a vendor-funded ₹100 Early Bird discount and a HAPVOO-funded 10% promotion on ₹400 has ₹140 savings, ₹360 ticket subtotal, ₹100 vendor funding and ₹40 HAPVOO funding, before existing applicable fees/taxes. The immutable per-order allocations preserve this split.
8. A valid gateway order retains its authorized snapshot during the permitted payment window. Hold expiry, cancellation and failure release usage according to existing booking states. Late captures are checked against the allowed window, current inventory and capacity for a safe acceptance/refund decision. Price and selected-offer expectation checks prevent checkout from silently charging a changed quote.
9. Legacy listing discounts and the existing platform-wide banner/coupon management remain compatible. The existing platform-wide promotions retain their exclusive settlement/checkout behavior. The new advanced catalogue is listing-specific. The legacy raw percent/flat replacement interface retains its historical multiple-coupon configuration semantics for backward compatibility, with at most one applied legacy coupon per booking.

## Database changes

| Migration | Dependency | Change |
| --- | --- | --- |
| `events/0015_event_offers_ticket_order.py` | events 0014 | Adds Event.offers (empty list), Event.ticket_order (custom by default) and EventOrder.offer (empty snapshot). |
| `venues/0013_listing_managed_offers.py` | venues 0012 | Adds nullable Listing.managed_offers. Null retains existing legacy behavior. No existing catalogue has to be rewritten. |
| `bookings/0025_offer_allocations.py` | bookings 0024 and events 0015 | Creates OfferAllocation with indexed offer UUID, positive discount/unit fields, funding, nullable order FKs, a constraint requiring exactly one order FK, and unique offer/order pairs. |

All changes are additive. Existing ticket sort positions are reused. Existing historical orders fall back to their existing monetary records. No destructive data migration or production migration was run. Both SQLite and PostgreSQL test databases applied the migration graph successfully, and Django reported no pending model changes.

## API changes

| Method and route | Behavior |
| --- | --- |
| GET `/api/vendors/me/offer-targets` | Own eligible event/listing catalogues, editable target choices, usage, version. |
| GET/PATCH `/api/vendors/me/offer-targets/{kind}/{uuid}` | Own target detail and atomic update of vendor entries. |
| GET `/api/admin/offer-targets` | All eligible event/listing catalogues, owner and audit information. |
| GET/PATCH `/api/admin/offer-targets/{kind}/{uuid}` | Administrator detail and atomic update including priority/stacking. |
| Existing event registration/admin event create and edit | Accept optional offers; administrator can set ticketOrder and ticket positions through the existing ticket array. |
| Existing venue draft/publication and admin listing edit | Accept managed offer configuration and retain canonical server-issued IDs across registration edits. |
| Existing public event detail, venue detail and offerings | Add applicable public offer and selling-price information. Event ticket arrays follow the saved order. |
| POST `/api/events/quote`, `/api/bookings/quote`, `/api/offerings/quote` | Accept applicable coupon/offer selection; return backend pricing, discount, paid/free quantities and offer applications where relevant. |
| POST `/api/events/payments/order`, `/api/payments/order`, `/api/offerings/order` | Validate the selected quote, reprice and reserve within the existing payment workflow. Existing verify/webhook endpoints remain in use. |

Kind is `event` or `listing`. On PATCH send the current returned version plus the caller's editable catalogue, for example:

```json
{
  "version": "<version returned by GET>",
  "offers": [
    {
      "type": "bogo",
      "title": "Buy 2 Get 1",
      "buy": 2,
      "free": 1,
      "repeatable": true,
      "enabled": true,
      "automatic": true,
      "redemptionLimit": 100
    }
  ]
}
```

Server-generated IDs must be retained on edits. Omitted existing editable entries are archived. PATCH returns the canonical target, including the new version. A stale version returns 409. Offer fields include ticketKey, freeTicketKey, serviceKey, code, percent, ranges (min/max/percent), sellingPrice, startsOn/expiresOn, startsAt/expiresAt, ticketLimit, perUserLimit, maxFree, minAmount, maxDiscount, priority and allowStacking, depending on offer type. A price rule requires a valid pricing target. Ticket order values are custom, price_asc and price_desc.

Order creation supports quote expectation fields including expectedOfferId, expectedOfferIds, expectedDiscountAmount and event expectedFreeTickets; amounts and all discounts are computed by the server. Omitting the new optional fields preserves older client compatibility. The response's offer snapshot can include applications, applicationIds, platformDiscount and vendorDiscount.

## Permissions, payment, inventory and compatibility

- Existing vendor JWT and administrator session permissions scope every management request. Vendors cannot edit administrator-funded offers or other owners' records. Server-issued identities, actor metadata and funding are protected from submitted data.
- JSON management updates validate all eligible target keys, numeric bounds, date ranges, coupon uniqueness, overlapping slabs and the editable offer set. Stale catalogue edits are rejected. Public offer information omits private actor/management data and coupon secrets.
- Authoritative quotes, transactional revalidation, existing ticket/slot inventory checks and locking of the shared event/listing (including sibling courts) protect last-use limits and prevent overselling. External gateway creation occurs outside the long-lived transaction; the server rechecks before reservation. An obsolete unpaid gateway order is never returned as a valid checkout.
- Snapshots and constrained offer allocations are persisted with reservations, and existing gateway verification/webhook and QR behavior is reused. Failed/expired holds do not permanently consume usage. Free passes have individual valid ticket records.
- Existing fee/tax/commission calculation and venue payout flow are retained. HAPVOO-funded amounts are included as platform subsidy in venue vendor settlements; event net revenue and funding are visible in reporting. Employee cash sales use authoritative event pricing and distinguish free issued tickets.

## Local setup and migration

Use the existing dependencies in each repository. Install missing dependencies locally using backend `requirements.txt` and each application's lockfile. No environment file was changed during this implementation.

The following PowerShell example deliberately overrides the database in process memory, uses a new SQLite file in the backend folder, and uses the existing test settings to disable provider delivery. Run it from `BookMyVenues-Backend-push`. It requires a working Python environment with the project's dependencies.

```powershell
@'
from pathlib import Path
from django.conf import Settings, settings
import django
from django.core.management import call_command

config = Settings("BookMyVenue.settings_test")
config.DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": str(Path.cwd() / "offer-local.sqlite3"),
    }
}
settings.configure(default_settings=config)
django.setup()
call_command("migrate", interactive=False)
call_command("check")
'@ | python -
```

For the isolated local backend server, replace the two call_command lines with `call_command("runserver", "127.0.0.1:8000", use_reloader=False)` after migration. Add local-only users/test listings using the project's normal development fixtures or local administration. In each React repository, run `npm.cmd run dev` and use an existing local development API configuration pointing at that server. Confirm the endpoint before submitting writes. Developer test settings intentionally disable real payment and message delivery.

Do not run a bare migration command against an unverified database connection. PostgreSQL concurrency checks should use a fresh disposable local database/cluster with a distinct port, database and test database name.

## Verification and actual test results

| Suite | Actual result |
| --- | --- |
| Full backend regression run, isolated in-memory SQLite | 1,776 tests executed, 1,770 passed, 6 PostgreSQL-specific skipped, 0 failures. |
| Final affected backend regression after scoped pricing/identity/revalidation changes | 420 executed, 416 passed, 4 PostgreSQL-specific skipped, 0 failures (162.645 s). |
| PostgreSQL isolated targeted and broader regression before final scoped changes | 21/21 and 82/82 passed. |
| Final real PostgreSQL feature and race regression | 22/22 passed (25.362 s), including concurrent seat/slot and cross-date/cross-court last-redemption checks. |
| Customer/vendor frontend test suite | 325 passed. |
| Super Admin frontend test suite | 181 passed. |
| Three React production-mode local Vite builds | All passed. Admin build emitted the existing large-chunk warning. |
| Targeted customer/vendor ESLint check | Passed. |
| Headless Chrome browser fixtures | Admin and vendor management saves, desktop/mobile widths, and mobile customer ticket ordering, free quantity and stacked quote passed. API/checkout responses were local mocks. |
| Migration drift and Django system checks | Passed on final SQLite and PostgreSQL runs. |
| Git whitespace checks | Passed in all four repositories. |

Employee repository has no separate npm test script. Its build passed and the backend employee suite exercised QR and admission behavior, including free passes.

To reproduce backend regression in memory, use the isolated Python block above, set NAME to `:memory:` and replace the final two commands with:

```python
call_command("test", verbosity=1, interactive=False)
```

Final affected regression command inside that same isolated settings block:

```python
call_command(
    "test",
    "events", "bookings.test_razorpay_checkout", "bookings.test_slot_holds",
    "bookings.test_managed_offers", "offerings", "employees",
    "venues.test_business.BlockTests", "venues.tests.OfferReplacementTests",
    "venues.tests.RepublishCacheInvalidationTests", "reports.test_vendor_reports",
    verbosity=1, interactive=False,
)
call_command("makemigrations", check=True, dry_run=True)
```

For the final PostgreSQL run, the in-process DATABASES override used a fresh loopback PostgreSQL cluster on port 55483 and its own test database, with the same disabled-provider settings. The test labels were:

```text
events.test_offers
bookings.test_managed_offers
events.tests.ConcurrentBookingRaceTests
bookings.test_slot_holds.SimultaneousHoldTests
```

In both customer/vendor and Super Admin repositories, run `npm.cmd test` (the existing Node test script). In each of the three React repositories, run `npm.cmd exec -- vite build --outDir .offer-build` for the local build used for verification. The customer's changed files also passed targeted ESLint. Browser fixtures used the locally served builds with all API requests intercepted. Live Razorpay transactions and production data were excluded from verification.

## Manual acceptance checklist

- Register an event and a venue as a vendor with an offer, publish through the existing approval process, then edit/disable the offer from the vendor dashboard. Verify usage and preview.
- As a different vendor, attempt to retrieve/edit the target; reject the request. As Super Admin, create an independently funded offer, inspect the actor and financial impact, and disable or edit it.
- On an event, test 1+1, 2+1, 2+2, repeated/non-repeated quantities, a free-category selection, a cap, an expired coupon and slab boundaries. Verify free quantities and inventory during a competing booking.
- Set ordinary and Early Bird prices, verify the original and displayed savings, exhaust the discounted-unit cap, and disable/expire it. Approve stacking and compare the separate funding amounts. Verify stale quote rejection following a price or offer change.
- Reorder multiple ticket categories using drag/drop and up/down, switch ascending/descending, save and refresh on desktop and mobile. Verify booking order and unchanged ticket IDs and inventory.
- On an hourly court, test percentage and hourly selling price, and verify quantity deals are refused. On an admission package test free guest capacity; test applicable membership/surprise selling prices.
- In a staging environment with authorized test gateway credentials, complete success, cancellation, failure, expiry, duplicate callback and late-capture scenarios using the existing payment integrations. Compare amount, refund and immutable history.
- Scan paid and free tickets from the employee gate, repeat a scan, validate group pass admission numbers, generate PDF, process applicable cash sale, and inspect daily/weekly reports and settlement totals.

## Remaining limitations and release prerequisites

- A new managed vendor offer is restricted to one enabled offer per listing. The existing legacy multi-coupon configuration interface and existing platform-wide banner coupons remain for compatibility. New platform-wide advanced Buy X Get Y/quantity/slashed campaigns across many listings are outside the implemented catalogue; the administrator can configure these individually on any listing.
- Zero-payable customer checkout is blocked before requesting an invalid gateway order. A staff-approved or dedicated zero-payment public confirmation policy would be needed for a future fully-free customer booking flow. Free units within a positive-payable booking do receive tickets and QR codes.
- The existing weekly payout engine is for venue Booking records. EventOrder discounts and split funding are recorded and included in event earnings/reporting; automated event-organizer payout is a separate existing settlement concern. Confirm operational handling of HAPVOO-funded event subsidies before a production rollout.
- Discount percentages and amounts retain existing whole-number currency conventions. The reference price is validated against the existing ordinary price, rather than accepted as an independent client-supplied amount.
- The browser run verifies layouts and UI/API contract with fixtures. Actual staged Razorpay payment, refund, external notifications, device camera and physical gate operation remain manual acceptance checks.
- Apply the three additive migrations against the intended environment only following review, backup and staging checks. Coordinate the backend and three frontend releases and verify old-client compatibility. During local implementation and verification, no production migration, environment modification, Git commit, push, pull request or deployment was performed. The subsequent source-control handover is to the existing feature branches, following the project owner's authorization.
- The disposable PostgreSQL server was stopped. Automatic command policy blocked deletion of the generated local .offer-pg-test and three .offer-build folders. They contain disposable test/build artifacts and should be excluded from any source review or future commit.

## Source file manifest

### Backend — modified

```text
BookMyVenue/urls.py
adminpanel/formatters.py
adminpanel/homepage.py
adminpanel/payouts.py
adminpanel/venue_edit.py
bookings/models.py
bookings/payments.py
bookings/slots.py
bookings/vendor_views.py
bookings/views.py
employees/admin_views.py
employees/operations.py
employees/tests.py
events/admin_views.py
events/customer_views.py
events/models.py
events/notifications.py
events/payments.py
events/pricing.py
events/public_views.py
events/tickets.py
events/vendor_views.py
events/writes.py
offerings/checkout.py
offerings/views.py
reports/common.py
reports/sheets.py
reports/vendor_reports.py
venues/models.py
venues/public_views.py
venues/seo_catalog.py
venues/views.py
```

### Backend — new

```text
bookings/migrations/0025_offer_allocations.py
bookings/offer_allocations.py
bookings/offer_management.py
bookings/offer_rules.py
bookings/test_managed_offers.py
events/migrations/0015_event_offers_ticket_order.py
events/offers.py
events/test_offers.py
venues/managed_offers.py
venues/migrations/0013_listing_managed_offers.py
docs/HAPVOO_OFFER_MANAGEMENT_LOCAL.md
```

### Customer/vendor frontend — modified

```text
src/features/book/BookingFlow.jsx
src/features/book/useBook.js
src/features/events/EventBookingPage.jsx
src/features/events/EventDetailPage.jsx
src/features/events/format.js
src/features/events/useEventBooking.js
src/features/offerings/OfferingCheckout.jsx
src/features/offerings/OfferingsSection.jsx
src/features/offerings/useOfferingCheckout.js
src/features/vendor/VendorPage.jsx
src/features/vendor/components/SideNav.jsx
src/features/vendor/components/VendorDashboard.jsx
src/features/vendor/registration/EventRegistrationSteps.jsx
src/features/vendor/useVendor.js
src/features/vendor/vendorEventForm.js
src/features/venue-detail/VenueDetailPage.jsx
src/features/venue-registration/steps/DetailsStep.jsx
src/features/venue-registration/steps/details/OffersPanel.jsx
src/routes/paths.js
src/services/vendorApi.js
src/utils/bookingMeta.js
src/utils/offers.js
```

### Customer/vendor frontend — new

```text
src/features/offerings/OfferPrice.jsx
src/features/vendor/OfferManagement.jsx
src/features/vendor/registration/EventOffers.jsx
src/utils/offerConfig.js
src/utils/offerConfig.test.js
```

### Super Admin — modified

```text
src/App.jsx
src/components/layout/AdminLayout.jsx
src/features/employees/EmployeesPage.jsx
src/features/events/EventFormModal.jsx
src/features/events/eventForm.js
src/features/payouts/PayoutsPage.jsx
src/features/venue-registration/steps/DetailsStep.jsx
src/features/venue-registration/steps/details/OffersPanel.jsx
src/services/adminApi.js
src/services/listingCompose.js
src/utils/revenue.js
```

### Super Admin — new

```text
src/features/events/EventOffers.jsx
src/features/events/OfferManagement.jsx
src/utils/offerConfig.js
```

### Employee — modified

```text
src/EventWorkspace.jsx
```
