# HAPVOO location, discovery, event fees and Events UI

Implemented and verified on 13 December 2026. Changes are prepared for the existing feature branches listed below. No deployment was performed, and existing application database records were left unchanged.

- Customer/vendor: `feature/premium-booking-page`
- Super Admin: `feature/superadmin-updates`
- Backend: `feature/backend-local-updates`

## Implemented behavior

- Browser geolocation is attempted once, without blocking the catalogue or forcing a location dialog. Permission denial, unsupported GPS and timeouts keep the all-India catalogue available. Google-backed place naming, manual changes, shared state, persistence and protection against delayed automatic responses are retained.
- With no selected location, the homepage and categories request every eligible page across all registered districts. The former first-50-venues cap no longer hides categories or districts. Featured priority and catalogue ordering apply without distance.
- Selected locations apply 50 km to venues and all five venue categories, and 100 km to Top Events and Events. Coordinates determine eligibility across district boundaries. Distances are ordered nearest first; full-precision Haversine calculations determine radius boundaries. Listings refresh on location changes, tab return and once per visible minute.
- Removed customer sort/radius controls, their styles, and wider-radius actions. Subcategory filters remain.
- Added Event Convenience Fees to Super Admin Platform Settings and the event editor. Values are whole rupees per admitted person. Blank/null inherits the existing effective global fee; explicit zero is supported. Only authenticated Super Admin writes can set it, and vendor writes discard the protected fields.
- Checkout uses admissions multiplied by the event rate through the existing server pricing path. Razorpay, confirmations, invoice records, ticket PDFs, reports and refunds retain frozen order amounts. Regular venue fees are unchanged.
- `/events` uses the existing customer header, category navigation and footer, with Events highlighted and brought into view on mobile. Removed its oversized logo, back button and visible breadcrumb. Details and booking routes remain separate. Canonical URLs, indexability, structured data and server-rendered paginated cards are preserved.

## Verification

| Check | Result |
| --- | --- |
| Full Django regression suite | 1,733 tests: 1,729 passed, 4 skipped because SQLite lacks PostgreSQL row locking |
| Customer/vendor unit tests | 306 passed |
| Super Admin unit tests | 174 passed |
| New discovery/admin browser scenarios | Passed all five scenario groups at desktop and mobile widths |
| Existing booking/vendor browser regression | Passed date selection, pricing, package duration, Back navigation, offerings, event discovery and vendor ticket editing |
| Events server-rendered SEO | `/events` and `/events?page=2` passed card rendering, canonical, indexability, shared header and breadcrumb-schema checks |
| Customer production build | Passed client and SSR builds |
| Super Admin production build | Passed |
| Customer lint | 0 errors; one existing React Fast Refresh warning in VenueDraftContext.jsx |
| Django system check and migration drift | Passed; no missing generated migrations |

Browser scenarios include actual Chromium location permission granted/denied, Google place fixtures, no forced picker, all 61 fixture venues beyond pagination, all categories, 50/100 km rules, nearest ordering, manual changes, reload persistence, fee zero/fallback, failed-save retry, event-editor saving and mobile width. Separate unit tests cover unsupported location services and manual/clear actions winning over delayed GPS.

Fee integration tests verify distinct 15/25/40/0/fallback rates, mixed ticket admissions, a family ticket admitting four people at 25 rupees producing a 100-rupee fee, vendor/customer denial, quote changes, gateway paise, confirmation, invoice snapshots, PDF generation, financial report amounts and refunds after rates change.

Local workspace logs and screenshots are in `location-verification/` (generated artifacts are not included in the source commits), including `backend-full-regression.log`, `customer-tests-final.log`, `admin-tests-current.log`, `discovery-browser.log`, `booking-browser-regression.log`, `discovery-seo.log`, both `*-build-final.log` files and `discovery-ui/`.

## Actual coordinate verification

Read-only public API audit found 23 venue rows and two event rows, all carrying coordinates. Every pin matched its saved map source. Radius queries using a registered venue's own coordinates returned five venues inside 50 km and one event inside 100 km, ordered nearest first. No coordinates were hardcoded into application behavior. See `location-verification/public-coordinate-audit.json` and `public-coordinate-snapshots.json`.

The separate workspace SQLite audit found no venues and one older local fixture event without a pin. It has existing pending migrations as listed in `location-verification/coordinate-audit.json`. Missing pins are never replaced with guessed city coordinates. Live provider billing and real Razorpay charges were not exercised; location/provider and payment transports were controlled in regression tests.

## Required database migration

New migration: `BookMyVenues-Backend-push/events/migrations/0013_event_convenience_fee.py`, depending on `events.0012_eventorder_ticket_address`.

It adds nullable `Event.convenience_fee`. Existing events inherit the global rate. No historical booking/order amounts are rewritten.

Before running the updated backend against an application database, run from `BookMyVenues-Backend-push`:

```powershell
python manage.py migrate
```

The workspace database also needs the pre-existing `events.0009` through `events.0012` and `venues.0012` migrations. The same command applies these dependencies. Migration execution was verified against isolated test databases; it was not applied to the existing workspace database or a production database.

## Modified files

### BookMyVenue-frontend-main

- `scripts/verify_requested_fixes.mjs` (modified)
- `src/constants/location.js` (modified)
- `src/features/events/EventsGrid.jsx` (modified)
- `src/features/events/EventsPage.jsx` (modified)
- `src/features/events/discovery.js` (modified)
- `src/features/events/discovery.test.js` (modified)
- `src/features/events/useEventDiscovery.js` (modified)
- `src/features/events/useEvents.js` (modified)
- `src/features/home/components/CategoryNav.jsx` (modified)
- `src/features/home/components/HomeSections.jsx` (modified)
- `src/features/home/useHome.js` (modified)
- `src/features/location/ComingSoon.jsx` (modified)
- `src/features/location/DistanceControls.jsx` (removed)
- `src/features/location/location.css` (modified)
- `src/features/location/locationDisplay.test.js` (modified)
- `src/features/location/locationStore.js` (modified)
- `src/features/location/locationStore.test.js` (modified)
- `src/features/location/nearby.js` (modified)
- `src/features/location/nearby.test.js` (modified)
- `src/features/location/useCustomerLocation.js` (modified)
- `src/features/search/searchMatches.js` (modified)
- `src/features/search/useCustomerSearch.js` (modified)
- `src/services/catalogApi.js` (modified)
- `scripts/verify_discovery_rules.mjs` (new)
- `scripts/verify_discovery_seo.mjs` (new)
- `src/features/home/useCustomerHeader.js` (new)
- `src/features/location/automaticLocation.js` (new)
- `src/features/location/automaticLocation.test.js` (new)
- `src/services/catalogPages.js` (new)
- `src/services/catalogPages.test.js` (new)

### BookMyVenue-SuperAdmin-main

- `src/features/events/EventFormModal.jsx` (modified)
- `src/features/events/eventForm.js` (modified)
- `src/features/events/eventForm.test.js` (modified)
- `src/features/settings/SettingsPage.jsx` (modified)
- `src/features/settings/EventConvenienceFees.jsx` (new)

### BookMyVenues-Backend-push

- `adminpanel/formatters.py` (modified)
- `events/admin_views.py` (modified)
- `events/models.py` (modified)
- `events/pricing.py` (modified)
- `events/vendor_views.py` (modified)
- `events/writes.py` (modified)
- `venues/geo.py` (modified)
- `events/migrations/0013_event_convenience_fee.py` (new)
- `events/test_convenience_fees.py` (new)
- `events/test_discovery_rules.py` (new)

45 source/test files across the three repositories, plus this report and generated verification artifacts.
