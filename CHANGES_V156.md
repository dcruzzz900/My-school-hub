# V156 - connectivity and low-bandwidth reliability

## Root causes
1. Page navigation gave up after 4 s: a slow page was treated as offline (dashboard/login shown) and a never-saved page could not load on 2G.
2. Online/offline was a single yes/no; a slow health check meant "Offline". No database signal.
3. No gzip on any response.
4. Every /static file was re-downloaded in the background on every page view.
5. Google Fonts stylesheet blocked first paint.
6. Sync sent the whole queue at once and had no write timeout.

## Changes
app.py (/api/health, gzip), service-worker.js, offline-core.js, offline-ui.js, offline.css, base.html, JS tests (+connectivity_states_test.js).
No database or dependency changes.

## Not done / limits
- No real 2G/3G/packet-loss or device testing; run Chrome DevTools throttling and an Android phone on staging.
- Internet reachability is inferred from the device and our server only.
- First visit to a never-saved page is still limited by the link.
- On a very weak link a saved copy (marked) may show while the fresh one downloads; reload to see it.
- No new pagination, image/payload reduction or query optimisation.

## V157 - page weight
- App icons and dashboard banner recompressed (about 480 KB to 115 KB). Parent list photos lazy-load.
- Not done: student list pagination (needs server-side search; would change offline search of the full list).
