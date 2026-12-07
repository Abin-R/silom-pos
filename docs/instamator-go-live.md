# Store 132: moving off instamator (Shopster) — go-live runbook

Who: **Abin** deploys; the **owner** coordinates CS, accounting and the CS tablet.
Why and what: `docs/instamator-migration.md` (decision IDs like O8, C7 below).
Server names: **main-shopster** runs instamator (web + most crons, UTC);
**shopster-vm-new** (`ssh therollingpinn-india`) runs shopify_django_app and
instamator's TikTok importer (UTC, Python 3.7).

The work is in these PRs (none merged yet):

| Repo | PRs | What |
|---|---|---|
| silom-pos | #9 → #11 → #12 → … → #21 → #23 (each based on the previous) | Shopster ID optional; CS orders end to end; PEAK by channel; Grab/TikTok product push; TikTok import; cutover script; A4 tax invoice |
| silom-pos | #10 | Calendar "create PEAK receipt" page |
| shopify_django_app | #69, #70, #71, #72, #73 | PEAK token refresh, SeaTalk brain webhook, calendar receipt link, TikTok importer, agent report |

Order of events: **A** (any time before) → **B** (deploy, dormant) → **C**
(setup in the backoffice) → **D** (cutover, one evening) → **E** (first days) →
**F** (later: instamator shutdown).

---

## A. Before deploy week

- [ ] Abin's `feat/product-name-identity` is live (planned Tuesday). Everything else builds on it.
- [ ] **Accounting** knows the date PEAK changes start (from the first night after go-live):
  CS sales filed **one receipt per channel per day** (Marketing + Compensation daily at 60%,
  HR monthly at 60%), and **every retail branch's Beam payments go to 113115** instead of BSV003
  (#16: about ฿5.7M of ฿7M retail takings per 60 days move account).
- [ ] Collect the secrets (from instamator's `.env` / settings and shopify's `.env`; never paste into chat):
  Lalamove key + secret, Google Maps browser key, Google Translate key, TikTok Shop app key / secret /
  shop id / shop cipher / refresh token, store 132's **Beam merchant ID + API key**.
- [ ] Generate two new random keys: `CS_IMPORT_API_KEY` (BravePOS ↔ shopify) and
  `SHOPIFY_PEAK_RECEIPT_KEY` (BravePOS → shopify; same value later as shopify's `PEAK_RECEIPT_API_KEY`).
- [ ] CS tablet: an Android tablet with the till app, and an Epson printer for the kitchen
  (the "packer" printer slot if the tablet also prints receipts).
- [ ] One BravePOS login per CS agent: name, sign-in, and their **Chatwoot email**.

## B. Deploy (dormant: nothing changes for CS yet)

### silom-pos (BravePOS)
- [ ] Merge in order #9, #11, #12, #13, #14, #15, #16, #17, #18, #19, #20, #21, #23 (and #10 on main).
- [ ] Migrations **0112 → 0118** (`python manage.py migrate`). All additive except 0117, which
  replaces a ChannelListing constraint.
- [ ] Environment:

  | Setting | Value |
  |---|---|
  | `LALAMOVE_API_KEY`, `LALAMOVE_API_SECRET` | instamator's Lalamove provider |
  | `GOOGLE_MAPS_BROWSER_KEY` | instamator's take-order key |
  | `GOOGLE_TRANSLATE_API_KEY` | Chinese names on Grab items (required by Grab) |
  | `TIKTOKSHOP_APP_KEY`, `_APP_SECRET`, `_SHOP_ID`, `_SHOP_CIPHER`, `_REFRESH_TOKEN` | as instamator / shopify |
  | `CS_IMPORT_API_KEY` | new key |
  | `SHOPIFY_PEAK_RECEIPT_KEY` | new key |

- [ ] Crons (BravePOS server):
  ```cron
  */2 * * * * … manage.py cs_beam_sweep           # Beam links paid with nobody on the page
  * * * * *   … manage.py push_channel_listings   # Grab / TikTok product creation
  ```
  The existing `consolidate_daily --issue` needs no change.
- [ ] Next app build / OTA includes #18 (CS kitchen slips).

### shopify_django_app (shopster-vm-new)
- [ ] Merge #69, #70, #71, #72, #73.
- [ ] `.env`: `BRAVEPOS_CS_IMPORT_KEY` = BravePOS `CS_IMPORT_API_KEY`. (`BRAVEPOS_BASE_URL`,
  `BRAVEPOS_BACKOFFICE_URL`, `TIKTOK_*` paths default to production values.)
- [ ] `python manage.py makemigrations home && python manage.py migrate` (adds `TikTokShopImport`).
- [ ] Do **not** add the TikTok and agent-report crons yet (step D).

### Can switch now, independent of go-live
- [ ] **PEAK token (U2, #69)** — together, same minute: add `0 */4 * * * … refresh_peak_token`
  on shopster-vm-new **and** comment out `update_peak_token` on main-shopster. Two refreshers
  retire each other's tokens.
- [ ] **SeaTalk brain bot (C10, #70)**: point the bot's event callback at
  `https://<shopify host>/seatalk/brain/webhook/`.
- [ ] **Calendar PEAK links (B3, #10 + #71)**: deploy both; new calendar events link to BravePOS.

## C. Backoffice setup (BravePOS)

- [ ] **Branches → Add branch** "Biohouse CS team", tick **CS team branch**.
- [ ] **Sync products** from BIO HOUSE to it (products, add-ons, the 60 sale windows come along).
- [ ] Its **Payment** tab: store 132's **Beam merchant ID + API key** (branches own their Beam keys;
  the shop row is not used).
- [ ] **CRM**: set its `crm_branch_id` (its CRM shop) and add it to `CRM_BRANCHES`, then restart.
  Until then CS sales earn no points and an order with a reward is refused.
- [ ] **Users**: one account per agent, role **Customer service**, with their **Chatwoot email**.
- [ ] **Shop settings → Tax invoice signature** (admin): upload the authorised signature and the name
  under it (e.g. "Accounting TRP"). Accounting requires it on CS orders' A4 tax invoices.
- [ ] **Owner gives Claude the signature image** so it can render a signed A4 sample for accounting's
  final sign-off (the earlier copy was in a temporary folder and is gone).
- [ ] **Ask accounting about POS ID / POS #** on the CS A4 invoice: they boxed POS ID in red without a
  note. CS invoices are issued by the head office, not a till, so POS ID would be blank — remove both
  lines, or keep them?
- [ ] CS tablet: till app signed in to **Biohouse CS team**, printer set and a test print done.
- [ ] Smoke test on the live site with a 1-baht item, then cancel it: take order → delivery with
  Maps + Lalamove quote → Beam QR link opens → transfer order with slip places → it appears in
  **Orders**, its kitchen slip prints on the tablet, edit it (REPRINT prints), cancel it (CANCELLED prints).

## D. Cutover evening

Pick a quiet evening; tell CS the minute they stop using instamator.

1. [ ] **CS stops taking orders in instamator.**
2. [ ] **Import from instamator** (BravePOS server):
   ```bash
   python manage.py shopster_cutover all            # dry run: read the report
   python manage.py shopster_cutover all --apply
   ```
   Brings the 19 drivers, the 185 TikTok SKU links (creating the TikTok-only deal products at the
   CS branch, Removed elsewhere), and the ~250 paid, undelivered orders. Imported orders keep
   instamator's billing until the first change to their bill, which voids instamator's PEAK receipt
   and CRM order and bills them in BravePOS. Slips instamator already printed don't print again.
   Safe to run again.
3. [ ] **TikTok orders (C7, C8, #72)** — together:
   - shopster-vm-new: comment out `custom132_tiktok_shop_order`; add
     `*/5 * * * * … manage.py tiktok_shop_orders` (DEPLOY.md has the full line);
   - run `python manage.py tiktok_shop_orders` once by hand and read its output;
   - TikTok Partner Center: order webhook → `https://<shopify host>/webhooks/tiktok-shop/`.
4. [ ] **Kitchen slips**: the CS tablet is on; unplug instamator's print device.
5. [ ] **CS starts taking orders in BravePOS** (Customer orders → Take order).
6. [ ] **Agent report (C13, #73)** — together: remove `custom132_agent_daily_report` from
   main-shopster; add `0 3 * * * … manage.py agent_daily_report` on shopster-vm-new (10:00 Bangkok,
   as before). Check with `--dry-run` the next morning.
7. [ ] **Turn off the remaining instamator jobs on main-shopster** (all decided dropped or moved):
   `custom132_line_shop_order`, `_line_shop_inventory`, `_line_shop_stock` (LINE MyShop closes, U1),
   `custom132_line_gift_shop_order`, `_inventory`, `_stock` (C9), `custom132_lazada_order`,
   `lazada_order_reviews`, `lazada_token` (C4–C6), `custom132_order_feedback` (C11),
   `custom132_order_tracking` (C12), `custom132_kitchen_time` (C15), `kbank` (C14),
   `sync_product_visibility` (P6: BravePOS has the dates). `update_peak_token` went in step B.
8. [ ] Unregister instamator's dead webhooks where the platforms allow it: LINE MyShop, Lazada,
   Lalamove (C16). **Keep** `/beam-notification/` and `/pay` (branch payments, B1/B2).

## E. First days

- [ ] Next morning: `consolidate_daily` log — the CS branch files one receipt per channel; retail
  branches show Beam on 113115. Accounting checks the first day in PEAK.
- [ ] SeaTalk orders group: any "#… not inserted" TikTok card means a product BravePOS can't match;
  fix it (create on TikTok from BravePOS, or same name at the CS branch), then
  `python manage.py tiktok_shop_orders --retry <order id>`.
- [ ] Agent report arrives at 10:00 with order counts.
- [ ] Beam: links paid by customers place their orders (`cs_beam_sweep` log).

**If CS must fall back for a day:** instamator is still up. CS can take new orders there again and
re-enable instamator's TikTok cron and webhook. Orders already in BravePOS stay there and are worked
there. No data is lost either way.

## F. Later: shutting instamator down

- [ ] When the SilomPOS branches have moved to BravePOS (by 14 Dec): `/pay` and `/beam-notification/`
  are no longer needed; `/locations` moves to shopify_django_app (S1).
- [ ] Stop instamator's web server and any remaining cron; keep its tables and the S3/CloudFront
  image bucket (P12: never delete it — 342+ BravePOS products use those photos).
- [ ] Set `PEAK_RECEIPT_API_KEY` in shopify (= BravePOS `SHOPIFY_PEAK_RECEIPT_KEY`) to close the
  receipt endpoint to anything but the backoffice (#71, step 3).
- [ ] Archive (never delete) the TikTok-only deal products once TikTok stops selling them.

All decisions are made: the A4 tax-invoice format (O8) was approved by accounting with the
authorised signature (#23).
