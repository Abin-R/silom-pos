# Instamator (Shopster) → silom-pos migration: decision sheet

Status: research done 2026-11-30. All decisions made (the tax-invoice PDF format arrived 2026-12-04, #23).

## Decisions log

| Date | IDs | Decision |
|---|---|---|
| 2026-11-30 | U1, C1, C2, C3, P8 (LINE fields) | LINE MyShop shuts down on migration day. No LINE MyShop support at all; the year bug is moot |
| 2026-11-30 | — | **Go-live (instamator fully stopped) is before 16 Dec 2026** |
| 2026-11-30 | U2 | Port `update_peak_token` to **shopify_django_app** |
| 2026-11-30 | U3 | Don't change any hard-coded secrets or config for now |
| 2026-11-30 | U4 | Moot: instamator stops entirely |
| 2026-11-30 | U5, C14 | KBank check stops; no migration |
| 2026-11-30 | C7 | **Keep the Seller Center CSV export** (it has unredacted customer phones; the TikTok Shop API doesn't). Re-point it to write CS orders in BravePOS |
| 2026-11-30 | O8 | Pending: owner is checking with accounting (per-order PEAK receipt vs daily consolidation) |
| 2026-11-30 | P3, P4 | Deferred: add-ons aren't built in BravePOS yet. Ask about variants and bundles again once they are |
| 2026-11-30 | B1, B2 | No port. SilomPOS branches move to BravePOS by 14 Dec; `/pay` stays on instamator as-is until then |
| 2026-11-30 | S1, S2, S3, P7, P9 | No catalog site. Migrate only `/locations`; everything else on the website is dropped |
| 2026-11-30 | C4, C5, C6 | Lazada stops as well, same as LINE MyShop |
| 2026-11-30 | O13 | No Google Calendar. Replace it with a list/view keyed on **delivery date and time** (not creation time) |
| 2026-11-30 | O11 | shopster.ai goes down entirely, so no compatible path. Replace the print device with the BravePOS print flow, printing slips the same lead time before the **delivery datetime** as today (48 h) |
| 2026-11-30 | C11, C12 | Drop: no order feedback or out-for-delivery messages |
| 2026-11-30 | O10 | Drop the Inter Express / Lalamove bulk exports |
| 2026-11-30 | C7 | The TikTok importer goes to **shopify_django_app** on `shopster-vm-new` (Chrome, chromedriver and cookies are already there). How it hands orders to BravePOS waits on the CS order schema, which isn't designed yet |
| 2026-11-30 | S1 | `/locations` moves to **shopify_django_app** as a copy of instamator's hard-coded template (`templates/instamator_app/customizations/locations-132.html`, view `customizations.py:26`). LINE OA already links `/locations` (not `/en/locations/`). Other rollingpinn.com paths are simply gone. Later it can be generated from BravePOS branches |
| 2026-11-30 | O16, O12 | Drop: no order-tracking page, and no slip QR status/photo flow |
| 2026-11-30 | — | Instamator stays up as a fallback after go-live; it is shut down later |
| 2026-11-30 | S1 | `/locations` stays on instamator for now and moves later, together with the rest of rollingpinn.com, once `/pay` is retired. No per-path routing needed |
| 2026-11-30 | O1 | **One `Order` model for every channel.** CS-only information (address, pin, delivery datetime, recipient, notes, tags, chat link, dispatch, CS status) goes in a separate model linked one-to-one to `Order` (link lives on the new model; `Order` table unchanged, POS orders have none) |
| 2026-11-30 | O1 | **An order exists as an `Order` only once paid**, like a POS sale. Before that it's a draft holding no stock, invisible to sales, reports, PEAK, the kitchen list and slips. No holds or expiry sweeper. On payment it becomes a normal `Order` (stock deducted, counted in sales) |
| 2026-11-30 | O7 | Payment methods kept: **Beam QR, Beam credit card, Transfer, Cash**; all others dropped (Lineman, Omise, PayPal, Voucher, old credit card, food-delivery app). Beam QR/card: placed when Beam confirms payment. **Transfer and cash: no verification, so treated as paid at once** (placed on save). 30-day mix: transfer 1,153 (incl. TikTok 876, corporate 113), Beam QR 982, cash 97 (really internal marketing/HR/compensation orders), Beam card 17 |
| 2026-11-30 | O1 | Stock isn't actively managed for CS orders, so take the simplest path that reuses existing code: placing goes through `create_order_from_items` (deducts like a till sale), cancelling uses the existing void (`return_bill_stock`), and editing items returns the old lines then deducts the new ones. No CS-specific stock logic |
| 2026-11-30 | O1, O7 | An edit that raises the price of a paid order keeps it placed and applies at once. The extra amount is tracked as an **outstanding balance** on the order, with a Beam top-up link; the kitchen doesn't wait for it |
| 2026-11-30 | O2 | Agreed: server-side pricing, free-form extra discount/charge with reason, unpaid drafts freely editable |
| 2026-11-30 | O3 | **Drop the Chatwoot sidebar embedding**; take-order is a normal backoffice page |
| 2026-11-30 | O4 | CS statuses: **Draft (unpaid), Placed, Fulfilled, Cancelled**. Dropped: Approved, Ongoing, Started/Finished Preparing, Customer Verified |
| 2026-11-30 | O15 | Keep the copyable TH/EN order summary for the chat |
| 2026-11-30 | O5 | **No regions, polygons or postcode lists.** Delivery fee = Lalamove quote for the pin + 12.5% markup. CS edits the fee by hand when it doesn't fit (e.g. outside Bangkok). Existing Lalamove credentials are used |
| 2026-11-30 | O5 | No automatic free delivery (the ฿2,500 rule goes; CS zeroes the fee by hand). **CS picks bike or car**; no automatic vehicle rules (weight, distance, car-only items) and no Google distance call |
| 2026-11-30 | O6 | Keep the Google address search with a draggable pin (the Lalamove quote needs the pin) |
| 2026-12-02 | P3 | **Variants become add-ons**: size (priced pick), flavour, colour and free extra flavours as add-on categories on the CS branch's products |
| 2026-12-02 | P4 | **Flatten bundles** into plain products (only 3 ordered in 60 days) |
| 2026-12-02 | O20 | Follow BravePOS loyalty (read-only CRM, one reward per bill, rewards priced on the bill), with two CS exceptions: **CS's extra discount does not block a reward**, and **points are earned on goods only** (total minus delivery fee) |
| 2026-12-02 | O1 | CS orders live under a **new BravePOS branch, e.g. "Biohouse CS team"**, which BravePOS also creates in the CRM |
| 2026-12-02 | Tags | **Replace the hard-coded tag behaviour** (forced source/cash, hidden fields, staff-discount dropdown). Tags stay as order labels because accounting needs them (see O8) |
| 2026-12-02 | O20 | **No CRM data migration**: past CS orders stay under CRM branch "BIO HOUSE" (source `api`); new ones go under the CS branch. CS orders are filed with CRM source **`online`**, not `retail` |
| 2026-12-02 | Tags | Staff 25% / QC-fail 50% become BravePOS discount presets. CS sets payment method, source and fields themselves. **Corporate/marketing budget display dropped** |
| 2026-12-02 | — | **Drop the Meta pixel** "Purchase" event from CS orders |
| 2026-12-02 | — | **Transfer QR**: the summary's PromptPay QR is generated by BravePOS (replaces `shopster.ai/qr-generate`) |
| 2026-12-02 | O9 | Driver/carrier list managed in the backoffice, one driver per order, plus a list to assign several orders at once |
| 2026-12-02 | O14 | Orders list ordered by delivery date and time, with search. **No bulk status changes at all** |
| 2026-12-02 | O17 | One login per agent; their Chatwoot email on their staff record (for C13) |
| 2026-12-02 | O18 | No reports at go-live; add them as ops asks |
| 2026-12-02 | O19, O21 | Drop discount codes, LINE Notify, order emails, Omise |
| 2026-12-02 | O22 | At go-live, copy paid but not-yet-delivered orders into BravePOS |
| 2026-12-02 | — | **Any CS agent can edit any CS order**; the BravePOS audit log records who changed what. No owner-only rule |
| 2026-12-02 | O11 | **A tablet with the till app signed in to the CS branch, plus an Epson printer** (same as the shops). It polls for CS orders due within 48 h of delivery and claims each before printing (the self-order pattern), reprinting edited or cancelled orders. Owner arranges the device |
| 2026-12-02 | P1, §3 | **BravePOS moves to a single central product table** (the developer drops per-branch product copies). BravePOS becomes the central product database instamator used to be. P1 (generating Shopster IDs) is moot |
| 2026-12-02 | P2 | Channel mapping on central products (Grab and TikTok item ID → product, with a component list for flattened Grab bundles), filled once from instamator's columns; the shopify Grab poller and the TikTok importer read it |
| 2026-12-02 | P5 | Port the CSV product import onto the central product table |
| 2026-12-02 | P6 | Copy the 60 live sale windows into BravePOS, then drop `sync_product_visibility` |
| 2026-12-02 | P8 | Drop the LINE MyShop / Lazada ids, cutoff days and lead time |
| 2026-12-02 | P10, P11, P12 | Drop `custom132_silom_pos_products`; close `/api/shopster/create-product/` once instamator stops calling it; keep the Shopster S3/CloudFront image bucket |
| 2026-12-02 | C8 | Port the TikTok cancel/refund webhook to shopify_django_app with the importer; it cancels the CS order in BravePOS; re-register the URL with TikTok |
| 2026-12-02 | C9 | Drop the LINE Gift Shop crons |
| 2026-12-02 | C10 | Move the company-brain SeaTalk bot webhook to shopify_django_app and repoint it in SeaTalk; drop the morning-summary buttons |
| 2026-12-02 | C13 | Move the agent daily report to shopify_django_app; its order half reads BravePOS CS orders (chat link + agent Chatwoot email) |
| 2026-12-02 | C15 | Drop `custom132_kitchen_time` (shopify `employee_report` covers it) |
| 2026-12-02 | C16 | **Drop the Lalamove webhook entirely**, wallet alerts included; unregister it |
| 2026-12-02 | C17 | Drop the disabled crons; don't apply the staged in-house-driver line |
| 2026-12-02 | B3 | Correction: only the **CS workflow** stops using the calendar (CS staff look things up in BravePOS). **Grab and Buzzbees calendar events stay as they are**, so their "create PEAK receipt" button, which goes through `shopster.ai/.../peak/create-receipt/`, must be repointed straight at shopify_django_app before shutdown |
| 2026-12-02 | B3 | **Replacement page sits behind the BravePOS backoffice login.** The calendar button opens a backoffice page that knows the logged-in staff member and calls shopify_django_app's `peak_create_receipt_view` for them. **Anyone with backoffice access may click** (same as anyone with Shopster access today); access is granted on request. Change the button base URL in `grab_merchant_order.py`, `buzzbee.py` and `void_peak_orders.py`. Lock shopify_django_app's endpoint so only the backoffice can call it. Events created before the switch keep the old shopster.ai link |
| 2026-12-02 | O8 | ~~Superseded below.~~ Correction from the owner: **normal** CS orders go into daily consolidation like any branch, but **special orders (e.g. marketing, corporate) are handled differently**. Per-category rules are being agreed |
| 2026-12-02 | O8 | BravePOS's per-order PEAK tax-invoice path (`tax_invoice_data` / `create_peak_receipt_for_order`) is unused, and the developer is removing it. A tax invoice is only a print format (`pos_tax_invoice` holds the buyer details) and the sale stays in the daily consolidation. **CS orders do the same, but BravePOS generates a PDF tax invoice**, since the customer isn't present. Owner will supply the PDF format |
| 2026-12-02 | O8 | **Drop the ENHYPEN freebie rule** (stickers/keychains on PEAK receipts); last given 14 Jul 2025 |
| 2026-12-02 | O8 | **Open, owner checking with the team:** (1a) revenue account split by channel vs one account; (1b) delivery fee / extra charges as separate lines; (1c) one payment account vs split by method; (2) TikTok orders consolidated with CS or kept separate; (3) Corporate tag = consolidated + PDF tax invoice?; (4) No Receipt / Advance Corporate kept out of PEAK, and where accounting books them; (5) Marketing / FREE / HR at 60% to expense accounts vs left out of PEAK; (6) precedence for orders with several tags |
| 2026-12-03 | P1, §3 | **Superseded: no central product table.** Products stay per branch; the **product name is the cross-branch key** (branch `feat/product-name-identity`, not yet merged: name unique per branch incl. Removed, case-insensitive; new products created at every branch; renames fan out; till product editing refused). Open: the Shopster ID is still required on product forms and still keys production, Grab stock sync, shared stock and sale windows. Asked owner: (a) make it optional and move those to name, or (b) keep it and have BravePOS generate it. P2/P5/P6 to be restated on names |
| 2026-12-03 | P1 | **(a): the Shopster ID becomes optional, and production, Grab stock sync, shared stock and sale windows move to the product name.** The name is the only cross-branch key |
| 2026-12-03 | P2 | Restated: each Grab/TikTok item ID maps to a **product name** (plus a component list for flattened bundles). Filled once from instamator's columns, using the Shopster ID (= instamator product ID) to translate. The rename fan-out must also update this mapping |
| 2026-12-03 | P5, P6 | The CSV import matches by name. The 60 sale windows are copied by name (they translate instamator id → name via the Shopster ID) |
| 2026-12-03 | P1 | **Built** on local branch `feat/name-everywhere` (commit 9980c59, on top of `feat/product-name-identity`; not pushed). Shopster ID optional in the backoffice; production keys on name (old `b:` lines read as names; renames move open requests); integrity check updated; 1,782 tests pass. Goes live after the developer's branch (Tuesday). **Grab stock sync still keys on Shopster ID until P2** moves the poller's mapping to names; until then a product without a Shopster ID isn't synced to Grab |
| 2026-12-03 | P1 | Owner had the old production test data deleted from the live DB: 1 request (BIO HOUSE, 22 Nov) and its 4 `b:` lines. Production tables now empty |
| 2026-12-03 | P2 | **Grab stock sync is future work, not part of this migration.** Step 1 is shutting instamator down. The Grab half of P2 (Grab item → product name, poller off instamator's columns, BravePOS Grab sync by name) moves to that future project; instamator's tables stay in the DB, so the poller keeps its existing mappings meanwhile. **The TikTok half stays in scope**: the TikTok importer (C7) needs TikTok item → BravePOS product name |
| 2026-12-03 | P13 | **Grab and TikTok *product* sync moves to BravePOS** (in scope). Today instamator's edit-product screen: TikTok = create as draft (images uploaded, title padded to 25 chars, fixed category 820368 and warehouse, one SKU per variant), store `tiktok_shop_id`, activate/deactivate on a toggle; Grab = create the item at ticked outlets through the merchant portal using the `home_grabtoken` session cookie (kept fresh by shopify `grab_token`), variants as separate items or modifiers, bundles as modifier groups, store `grab_<outlet>_id`. Create-only. The IDs it stores become the BravePOS channel mapping (P2) |
| 2026-12-03 | — | **shopify_django_app's Grab order sync stays unaffected.** Its only instamator dependencies are the PEAK token (U2) and the calendar PEAK button URL (B3); both must land before shutdown. No other instamator reads in `grab_merchant_order` / `grab_consolidation` |
| 2026-12-03 | P13 | **Create only** (no later price/name/menu updates; those stay manual on Grab/TikTok). **Proper syncing with error reporting**, unlike instamator, which hides failures such as wrongly sized images. Each push shows its result on the product (ok / failed with Grab's or TikTok's reason) and can be retried; image size/format is checked against each channel's rules before sending. **Tick on the BravePOS product form**: a Grab tick per branch linked to a Grab outlet (`grab_merchant_id`), creating the item at that outlet; one TikTok tick, creating the product once; ticking and saving is enough. **Add-on categories go to Grab as modifier groups** (same min/max picks and prices) |
| 2026-12-03 | — | **Buzzebees is retired** (months ago); no product push to it. LINE Gift Shop is also dropped |
| 2026-12-03 | Build | PRs opened (not merged): silom-pos #9 `feat/name-everywhere` (Shopster ID optional, production by name; base `feat/product-name-identity`); shopify #69 PEAK token refresh (U2; deploy = add 4-hourly cron + remove instamator's line together); shopify #70 company-brain SeaTalk webhook (C10; repoint the bot's callback to `/seatalk/brain/webhook/`); silom-pos #10 + shopify #71 calendar PEAK receipt page (B3; set `SHOPIFY_PEAK_RECEIPT_KEY` / `PEAK_RECEIPT_API_KEY`) |
| 2026-12-04 | O1 | Package 4 schema agreed: `CsOrder` (draft → placed via `create_order_from_items` at the CS branch, linked to the sale), statuses Draft/Placed/Fulfilled/Cancelled, delivery details + Lalamove fee, `CS000123` reference before payment, pickup at any branch (default BIO HOUSE). **Order sources and tags are fixed in code** (not editable); **drivers are editable in the backoffice** |
| 2026-12-04 | Build | Package 4 PR silom-pos #11 `feat/cs-orders` (base `feat/name-everywhere`): `CsOrder` + `Driver` models, rules in `bravepos/cs_orders.py`, `Branch.is_cs` tick, migration 0112; editing a paid order = void sale + ring a corrected one; 1802 tests pass |
| 2026-12-04 | Build | PR #11 amended: transfer slips are `CsSlip` photos (no file storage in BravePOS). Package 5a PR silom-pos #12 `feat/cs-take-order-api`: Lalamove quote (+ceil 12.5%), Beam links (draft full / top-up) + `cs_beam_sweep` cron, signed PromptPay QR `/cs/pay/<token>/qr.png`, TH/EN summary, customer/CRM lookup, JSON API under `/backoffice/cs/api/`. Env to set: `LALAMOVE_API_KEY/SECRET`, `GOOGLE_MAPS_BROWSER_KEY` |
| 2026-12-04 | Build | Package 5b PR silom-pos #13 `feat/cs-take-order-page`: take-order page at `/backoffice/cs/take-order` (sidebar "Customer orders"); CRM reward discount now computed server-side; delivery time read as Bangkok time. Walked through in headless Chrome |
| 2026-12-04 | Build | **Live smoke test** with instamator's real keys, local DB: Google Maps search + pin OK (Siam Paragon); Lalamove production quote OK (bike ฿72 → fee ฿81, car ฿128 → ฿144); Beam QR link created (฿239), card link created (฿248.33, card fee added) and the QR link switched off automatically; both disabled afterwards. Fixed on #13: a branch with no Beam keys returned a 500, now a message. **Cutover step: put store 132's Beam Merchant ID + API key on the "Biohouse CS team" branch (Branches → edit → Payment)**; branches own their Beam keys, the shop row is not used. Maps key works from localhost (no referrer lock seen); Google warns `places.Autocomplete` is closed to *new* customers, existing key still works |
| 2026-12-04 | O8 | **Accounting's answer received.** One PEAK receipt **per day per channel** for the CS branch, revenue account by source: Corporate 410105, IG 410108, LINE 410109, Marketing 410111, FB 410112, Shop 410113, TikTok 410114, HR 410118 (same as instamator's mapping; Grab 410106 already used by shopify, LMS/Line Gift/Lazada channels are gone). Delivery fee/extra charges: no change. Payments: Beam → new AR-Beam account (code pending); transfer → BSV003; TikTok → new marketplace AR account (code pending). No Receipt / Advance Corporate: not in PEAK, still in the sales report. Marketing, Compensation, HR: one receipt a day at 60%, paid by 510127 (Marketing, Compensation) / 530112 (HR). 90-day data: sources and tags agree (Marketing Dept = Marketing tag 322/324; Compensation = FREE 32/32; HR 2/2), so the rule keys on the **source**. Corporate: 274 No Receipt, 29 Advance, 17 regular. Follow-up questions sent (Compensation revenue account, cash account, delivery fee at 60%?, one 60% receipt or one per category, account codes, "Booth", corporate tax invoices) |
| 2026-12-04 | O8 | **Decided (accounting's follow-up answers).** Where accounting was silent, instamator's behaviour stays: cash → CSH001; delivery fee and extra charges on the channel's revenue account; Compensation revenue 410120; on 60% orders the delivery fee is at full price. **Marketing + Compensation: one combined receipt a day** at 60%, paid by 510127. **HR: one receipt a month** at 60%, paid by 530112. New accounts: **113115 AR-BEAM**, **113114 AR-TIKTOK**. **Retail branches: Beam payments → 113115 too** (other methods unchanged; separate PR, since it touches every branch's daily filing). Regular corporate orders go in the daily Corporate receipt, and the company gets a BravePOS PDF tax invoice (accounting confirmed; PDF format still to come from the owner) |
| 2026-12-04 | P13 | **Tested live** on unused Grab outlet 3-C36HR63DE3WBVT (owner's go-ahead): a **512 px photo is accepted**; Grab **refuses items without en + zh names** on that outlet too (not just 3-C7JECZBXGBADAA), so both are always sent (zh via Google Translate, else English); several writes answer 204. Owner: send the Chinese as instamator did (required by the internal portal API) |
| 2026-12-04 | O8 | **Tax-invoice PDF built** (silom-pos **#23** `feat/cs-tax-invoice`, base #21): the A4 layout from the owner's mockup; accounting required the **authorised signature**, drawn in the seller's "Payment Received By" block with the signer's name and date; uploaded in Shop settings (not in code); migration 0118 |
| 2026-12-04 | O22 | **Imported open orders are fully editable** (owner: "the whole point of this migration"). The first change to an imported order's bill, or a cancel, takes it over: voids its Shopster PEAK receipt and CRM order, then rings it up as a BravePOS sale (as Shopster did on edits). Delivery details/driver/notes leave Shopster's bill alone. PEAK refusing the void → nothing changes. Production check: 253 open orders → 147 receipt, 60 receipt + CRM, 16 CRM only, 30 nothing, 0 unknown. On #21 |
| 2026-12-04 | O22, cutover | **Open orders imported without a BravePOS sale** (owner): Shopster already receipted them at PEAK and gave CRM points. Built: silom-pos **#21** `feat/cutover-scripts` (base #20), `manage.py shopster_cutover {drivers,tiktok,orders,all} [--apply]` (dry run by default): 19 drivers; 185 TikTok SKU links (Shopster-only products created on sale at the CS branch, Removed elsewhere; 30 variants → product + add-ons); ~252 open orders as placed CS orders with `shopster_order_id`, products/price locked, slips already printed not reprinted, TikTok numbers kept. **P6 needs nothing**: BravePOS already has all 60 sale windows with the same dates. Reader SQL run read-only on production; migration 0117 |
| 2026-12-04 | C13 | **Built:** shopify **#73** `feat/agent-daily-report`: same report/group/Chatwoot queries; orders from `bravepos_csorder` (taken that day from a Chatwoot chat, placed/fulfilled), credited to the agent who took them via `Staff.chatwoot_email`. Note: it runs at 03:00 UTC = **10:00 Bangkok** (not 07:00); kept |
| 2026-12-04 | C7, cutover | **TikTok-only products imported as-is** (owner: keeps the orders accurate). The cutover script creates each instamator product sold on TikTok but missing from BravePOS **at the CS branch only** (not fanned out to tills), with its instamator name, price, category, photo, and **instamator id as Shopster ID** (so the Seller SKU `p_<id>` matches), plus a ChannelListing for its TikTok SKU; the 1 lb variant becomes product + "1lb" add-on. Afterwards they are **removed (archived), never deleted**, and only once TikTok stops selling them, or new orders for them are refused. Only open orders migrate (O22); asked owner whether "historical data" meant more |
| 2026-12-04 | C7, C8 | **Built.** silom-pos **#20** `feat/cs-tiktok-import` (base #19): `POST /api/cs/tiktok-orders` + `/cancel` (X-API-Key `CS_IMPORT_API_KEY`), TikTok order placed at TikTok's prices, Inter Express, day-after-next 07:00, no slip/pin; migration 0116. shopify **#72** `feat/tiktok-orders-to-bravepos`: `tiktok_shop_orders` cron (same Selenium export) + `/webhooks/tiktok-shop/`, `TikTokShopImport`. Findings: instamator's variant-first SKU match files 4 best sellers as test products (~105 units/60 d); its 06:00 analytics scrape has stored nothing since 18 May 2025 (not ported); 0 real import failures in 30 d (219 "errors" = cancelled before import). **Coverage: 4,238 of 4,793 TikTok units match a BravePOS product; 555 are TikTok-only promo products missing from BravePOS (POP POP Special Deal, Choco Gems Raspberry, Box of 4 Mousse, Best Combo, 1 lb variant…) — must be created before go-live** |
| 2026-12-04 | P5 | **Dropped.** "The CSV import" was a one-off, untracked script on the server (`import_product_sheet.py`, 21 Oct) a developer ran once to update existing products from a spreadsheet; no staff-facing feature. BravePOS's bulk edit / bulk add pages cover routine needs |
| 2026-12-04 | P13 | **TikTok tested live** (owner's go-ahead): #19's `push_tiktok` created draft 1738925525101479880 (DRAFT, category 820368, ฿999, 1 photo, title padded); works as written. Draft left in Seller Center |
| 2026-12-04 | Build | P13 PR silom-pos **#19** `feat/channel-product-push` (base #18): Sales channels tab (Grab tick per Grab-linked branch, one TikTok tick), `push_channel_listings` cron, failures with the channel's reason + Retry, photo pre-check; `ChannelListing` (migration 0115) is also the TikTok SKU → product mapping. Env: `TIKTOKSHOP_*`, `GOOGLE_TRANSLATE_API_KEY`. Test items left on outlet 3-C36HR63DE3WBVT to delete |
| 2026-12-04 | Build | Package 8 PR silom-pos **#18** `feat/cs-kitchen-slips` (base #17): `GET /api/cs-slips/pending` for the till signed in to the CS branch (claim = marks printed); due = placed order within 48 h, REPRINT after an edit or "Print slip again", CANCELLED after a printed order is cancelled; kitchen slip layout + poller in the app (packer printer if set). Needs a `tsc` run and a real test print on the tablet before release |
| 2026-12-04 | Build | Package 7 PR silom-pos **#17** `feat/cs-loyalty-logins` (base #16): CS sales filed to the CRM after commit (goods only, source `online`, one reward, minimum on products), reward re-checked with the CRM before payment (place transfer/cash, make Beam link) with terms taken from the CRM, voids reverse the CRM order; Beam link only for a placeable draft; Staff role `cs` (backoffice Customer orders only) + `Staff.chatwoot_email` (migration 0114); CsOrder/Driver in the audit log. Deploy: link the CS branch's `crm_branch_id` and add it to `CRM_BRANCHES`; one Users account per agent |
| 2026-12-04 | Build | PEAK PRs: silom-pos **#15** `feat/cs-peak-by-channel` (base #14): CS branch files one receipt per day per channel, Marketing+Compensation daily at 60% → 510127, HR monthly at 60% → 530112, No Receipt/Advance Corporate not filed, payments split (Beam 113115, transfer BSV003, cash CSH001, TikTok 113114), delivery fee / extra charge under instamator's PEAK products P01783 / P01045; `ConsolidatedReceipt.channel` (migration 0113). silom-pos **#16** `feat/peak-beam-receivable` (base #15): retail branches' Beam payments (any "Beam …" method) → 113115, other methods unchanged; ~฿5.7M of 60 days' ~฿7M retail takings is Beam |
| 2026-12-04 | Build | Package 6 PR silom-pos #14 `feat/cs-orders-list` (base #13): orders list at `/backoffice/cs/orders` by delivery time, grouped by day, status tabs, delivery/pickup + driver filters, search across all dates, no bulk status changes; tick orders → give a driver; drivers page at `/backoffice/cs/drivers`. Editing a placed order now re-rings the sale only when the bill changes (time/address/driver/notes keep the bill and don't flag PEAK). 1861 tests pass |
| 2026-12-03 | — | Found: shopify_django_app's `get_delivery_quote` view and three Formaloo order pages call instamator's `/get-delivery-quote/`. **Dead**: 0 calls in 14 days of shopify nginx logs, so not ported |
| 2026-12-02 | S4 | Leave it; no rate limit (migrating soon) |
Scope: store 132 (The Rolling Pinn). No other instamator store has had an order in 90 days.

Evidence came from code reading of both repos plus shopify_django_app and chatwoot, 14 days of nginx logs
(16–30 Nov), the live crontabs on `main-shopster` and `shopster-vm-new`, cron log tails, and
bounded read-only queries against production (run inside a READ ONLY transaction).
The raw per-area findings were kept outside the repo: products, orders, crons_marketplace, crons_ops,
endpoints, storefront_and_deps.

Legend for **Rec** (recommendation): **Port** = rebuild in our stack · **Move** = lift the code
mostly as-is into shopify_django_app · **Drop** = don't migrate · **Ask** = needs your input first.
Effort is in dev-days for one developer.

---

## 0. Headline

* "Only product CRUD and order CRUD" understates it. Instamator also does the following:
  * runs the branch PromptPay tool `/pay` (**17.3k payments / ฿5.97M in 30 days, 18 branches**)
  * feeds the kitchen print device
  * serves the rollingpinn.com website and the Meta catalog feed
  * rotates the PEAK token that **BravePOS and shopify_django_app both depend on**
  * imports LINE MyShop, Lazada and TikTok orders. TikTok (~31/day) comes in through a Selenium
    scraper that runs from a **second instamator checkout on `shopster-vm-new`** (the shopify_django_app
    server), so instamator runs on two servers
* The storefront takes **zero** orders. Every web order is keyed in by CS through take-order, which
  runs inside the Chatwoot sidebar.
* Rough total: **25–45 dev-days**, about 5–9 weeks for one developer, done in phases (§9). It is not a
  one-day cutover. Most of it is the CS order model and backoffice (§2).

## 1. Urgent, whatever the shutdown date

| ID | Item | Why now | Effort |
|---|---|---|---|
| U1 **Decided: moot (LINE MyShop shuts down)** | **LINE jobs hard-code `year = 2026`** | From ~16 Dec, January delivery dates parse as Jan 2026. The LINE MyShop importer would then auto-cancel non-Bangkok orders ("delivery in the past") and save Bangkok orders a year early. Fix in instamator now; it's a one-line patch per command | 0.5 |
| U2 **Decided: port to shopify_django_app** | **Port `update_peak_token`** | Verified working: one row (store 132), refreshed every 00:00/12:00 UTC (60 times in 30 days). `bravepos/peak.py` and shopify_django_app `home/utils.py` read `instamator_app_clientpeaktoken`. A stale token is never bypassed, so once it expires tax invoices, `consolidate_daily` and about 12 shopify commands fail. Port: a small command that writes the same row, plus failure alerting and a `PEAK_PASSWORD` env var | 1 |
| U3 **Decided: leave as is for now** | Rotate secrets hard-coded in instamator source | The branch `/pay` PIN, Beam webhook HMAC key, LINE MyShop API key and webhook secret, LINE Gift token (valid to 2035), Google Maps/Translate key and BioTime admin login are all in git. Rotate them as they move and put them in env vars | with each port |
| U4 **Decided: moot** | Close instamator `/signup/` | Junk public stores 1254/1255 were created on 24 and 29 Nov | 0.1 |
| U5 **Decided: KBank stops** | Local uncommitted `kbank.py` edit | It is a November PEAK-receipt backfill, not a kbank fix. Don't deploy it. Check whether some November CS orders are missing PEAK receipts | — |

## 2. Order management → silom-pos backoffice (CS team, Biohouse)

Usage over 60 days: ~70 orders/day (peaks 120–150). About 45/day are keyed by CS, and 25% of those
are edited later. 16–20 agents use it monthly. Sources: LINE 1,790 · TikTok 1,500 · Shop 319 ·
Corporate 200 · Marketing 189 · IG 120. BravePOS `Order` is a finished till sale, so it can't hold
these orders.

| ID | Feature | Evidence | Rec | How | Effort |
|---|---|---|---|---|---|
| O1 **Decided: see log** | **CS order model** (future-dated, unpaid, editable delivery/pickup) | Core | Port | New model (or SelfOrder-style draft promoted to a sale). Fields: customer, address and pin, delivery datetime, recipient and gift message, customer note, internal note, tags, source plus chat URL, branch shipped-from, dispatch, status, edited/printed flags. Additive migration only | 3–4 |
| O2 **Decided: agree** | Take-order screen (create/edit) | ~370 POST/day | Port | Backoffice page. **Price on the server** with `price_cart`/discount_rules; instamator trusts browser totals, so don't copy that. Free-form extra discount or charge with a reason (1,919 / 610 uses) | 3–4 |
| O3 **Decided: drop embedding** | Embed in the Chatwoot sidebar (iframe) | Take-order runs there today; the chat URL becomes the order source | Port | Allow `frame-ancestors chat.rollingpinn.com` and SameSite=None cookies on that view only | 0.5–1 |
| O4 **Decided: Draft/Placed/Fulfilled/Cancelled** | Statuses | Only Placed, Approved, Fulfilled, Cancelled and Draft are used | Port the 5 | Drop the 3 unused ones | incl. |
| O5 **Decided: Lalamove quote +12.5%, CS edits** | Delivery fee engine (**corrected: +12.5% markup on the Lalamove quote, not −12.5%; Bangkok is quote-only, see §2a**) | Regions/polygons, Lalamove quote, ฿250 manual rates, free over ฿2,500, car/bike rules | Ask | Port the rules server-side. Lalamove is used only for quotes (auto-booking off, 0 in 60 days); quote on demand, not on every cart change | 2–3 |
| O6 **Decided: keep address search + pin** | Google Maps address picker | Every delivery order | Port | New Maps key held in env | 0.5–1 |
| O7 **Decided: Beam QR/card, transfer, cash** | Payment: Beam links (1,044 paid in 30 days, 90 re-links after edits), transfer plus slip (266), cash | Core | Port | Reuse `gateways.py` Beam links and status. Slip upload goes on the order | 1–2 |
| O8 **Decided (2026-12-04, accounting): daily receipt per channel; see log** | **PEAK receipts per CS order** (92%; tags "Advance Corporate" and "No Receipt Corporate" opt out) vs BravePOS daily consolidation | Policy clash | **Ask** | Which rule applies to the CS channel? If per order, adapt `peak.py` | 1–2 |
| O9 **Decided: driver list** | Dispatch: driver/carrier per order (86% of orders; Inter Express 1,590), driver status, POD | Daily ops | Port | Carrier/driver field plus a bulk-assign list view | 2 |
| O10 **Decided: drop** | Inter Express xlsx export and Lalamove bulk CSV | Daily ops | Port | Confirm with ops; Route4me/FUZE look dead → drop | 1 |
| O11 **Decided: BravePOS print flow, delivery-time lead** | **Kitchen slip feed for the Android print device** (`/api/print-slip/`, polls every 70 s, ~77 orders/day) | Fails silently if missing | Ask | Its base URL is built into the Shopster APK. Either serve a compatible endpoint at the same path (proxy) or replace the device/app. Reuse the SelfOrder print-claim lease | 1–2 |
| O12 **Decided: drop** | Slip QR → status update and finished-product photo | 992 orders with photo | Port | Small mobile page in the backoffice | 1 |
| O13 **Decided: delivery-datetime list/view** | **Google Calendar sync** (97% of orders, colour-coded) | Probably the kitchen/dispatch schedule | **Ask** | Who reads it? Keep the sync, or replace it with a "by delivery date" kitchen view (`production_kitchen` is a precedent) | 1–2 |
| O14 **Decided: no bulk changes** | Orders list: delivery-date centred, search, filters, bulk status | Heavy | Port | Bulk actions must run the PEAK/CRM voids; instamator's skip them | 1–2 |
| O15 **Decided: keep** | Copyable TH/EN order summary for the chat | Used by agents | Port | | 0.5 |
| O16 **Decided: drop** | Customer `/track-order/<code>/` page | ~20/day; links already sent to customers | Port | Plus redirects from the old URLs (§6) | 1 |
| O17 **Decided: per-agent logins** | CS role and per-agent attribution (16 creators; one shared login picks from a hard-coded list) | | Port | `Staff` role "cs", one login per agent, Chatwoot email on Staff | 0.5–1 |
| O18 **Decided: none at go-live** | Reports and dashboard on the orders page (sales, quantity, delivery per driver) | | Ask | Port the 1–2 reports ops actually read | 1–2 |
| O19 **Decided: drop** | Discount codes | **0 uses in 365 days** | Drop | | — |
| O20 **Decided: see log (BravePOS loyalty, CS exceptions)** | Loyalty points, credits and tiers on CS orders (**corrected: CRM points *earning* is active, 1,278 CS orders posted in 60 days; only in-instamator points/credits/tiers and CRM reward redemption are ~0**) | 0 uses | Drop (or reuse bravepos loyalty later) | | — |
| O21 **Decided: drop** | LINE Notify to store, order emails, Omise refunds | LINE Notify was shut down in 2025; 0 emails; Omise unused | Drop | | — |
| O22 **Decided: import open orders** | Open and future orders at cutover | | Port | One-off import of not-yet-delivered orders, or run both systems until they drain | 1 |

## 2b. What changed in silom-pos between 30 Nov and 2 Dec (30 commits) and how it affects this sheet

- **Add-ons are built and on at every branch** (`AddOn`, `AddOnCategory`, migration 0109).
  - Per-branch priced extras (name, Thai name, cost, price), grouped into categories with min/max picks and linked to products.
  - Each pick is a child order line; no stock movement; slips print "+ add-on".
  - Sync-to-branches carries them.
  - This unblocks P3/P4 (deferred "until add-ons exist").
  - Instamator usage over 60 days: 35 products sold as size/flavour/colour combinations (462 lines). Combinations are Size (priced, e.g. 1lb / 1.5lb 2-tier / 2lb), Flavor 1, Colour.
  - Extras are free "Flavor 2/3" picks (~130 units). No quantity options were used.
  - All of it fits add-on categories: one required pick for size, flavour and colour; size picks priced as a delta.
  - Bundles: only 3 ordered in 60 days.
  - Per-order charges CS types today (die-cut photo ~53 orders; foam box + dry ice ~115) could also be add-ons or product lines rather than free-text charges.
- **CRM loyalty reworked** (cb27b30, bb6cd54, 3eecb61, f09886b):
  - The till only *reads* the CRM: unknown phones are "not a member" and nothing is filed. This now matches instamator, which never auto-registered.
  - Rewards are priced on the bill: fixed ฿ off, or percent off capped at max; a free-item reward goes out as a free item.
  - **One reward per bill.** Instamator allowed one fixed plus one percent.
  - **A reward and any shop discount, including a hand-typed line discount, are mutually exclusive.** CS types an extra discount on ~21% of orders.
  - The minimum is checked on the bill before the discount (`amount_before_discount` sent).
  - Points are earned on what was paid. Instamator earns on total **minus shipping**.
  - Source is still `retail`.
  - Rollout is the `CRM_BRANCHES` env list; the per-branch tick is gone.
  - BravePOS now creates/renames the CRM's branches itself. BIO HOUSE needs linking to the CRM branch instamator files CS orders under (instamator uses one fixed `CRM_BRANCH_ID`), so customers' history stays in one place.
- **Branch register from shopify** (e40e1f6, 2247bb3).
  - Open/close dates drive "Branch active" nightly; floor/zone/manager/POS history.
  - Instamator's `/pay` now lists its branches from this register (instamator e5f65a6b), a new instamator → BravePOS read that dies with `/pay`.
  - A future dynamic `/locations` could read active branches from here.
- **Free-item promotions per unit bought** (a6b0adf). BravePOS discount presets could carry the Staff Only 25% / QC-fail 50% discounts instead of tag logic.
- Grab outlet field hidden on the branch form (no effect on P2). No new code reads instamator tables.

### 2a. Take-order as built today (read from code and measured, 2026-11-30)

Sources: `templates/instamator_app/take-order.html`, `assets/scripts/take-order.js`,
`views.py` `take_order` (11357), `insta_notification` (12466), `revert_inventory_profile` (10282),
`view_order` (10421), `forms.py` `OrderForm`. Usage figures are store 132 CS-keyed orders over the last
60 days (2,642; TikTok excluded), from read-only queries.

**Customer block**
| Field / rule | Behaviour | Usage |
|---|---|---|
| Phone (required unless source = Shop) | International-format validation. On change: looks up the instamator profile (name, gender, past delivery addresses as suggestions) and the CRM member (spend, points, birthday, available rewards with Apply) | all |
| Name, gender | Name prefilled from profile | all |
| Customer type (individual / corporate), PEAK billing name, registered address/country/province/city/district/postcode, tax ID | Tax ID (13 digits) looks up an existing PEAK contact and locks the fields. Shown only with the PEAK permission | corporate 173, tax ID 3 |
| Tags (multi) | Drive behaviour by hard-coded id (below) | see tags |
| Order source (required) + source name + chat URL | Chat URL required for LINE / FB / IG. Sources editable inline (add, hide, reorder) | LINE 1,781 · Shop 317 · Corporate 194 · Marketing 187 · IG 121 · Compensation 20 · FB 20 · HR 1; source name 2,381, URL 2,469 |
| Customer notes / internal notes | free text | 2,269 / 51 |

**Tags (hard-coded ids)**: 1 VIP (0), 2 FREE (20), 3 Corporate (18), 4 Marketing (194), 5 HR Department (1),
6 Staff Only (9), 7 Owner (0), 8 Advance Corporate (14), 9 No Receipt Corporate (166).
- Each tag forces its order source and hides the picker: 2→Compensation, 3/8/9→Corporate Order,
  4→Marketing Department, 5→HR Department, 6→Shop, 7→Owner.
- Marketing (4): forces cash, hides payment, promo, tax ID and PEAK name; the slip upload is relabelled "Proof".
- HR (5): cash, required benefit reason, no delivery, no PEAK, no charges or source fields.
- Staff Only (6): staff discount dropdown (25% staff / 50% QC fail), no delivery or delivery time.
- 3/8/9 show the month's corporate budget and 4 the marketing budget (฿300k each), for display only.
- Owner (7) orders: only staff login 1001 may see the tag or edit them.

**Fulfilment**
| Field / rule | Behaviour | Usage |
|---|---|---|
| Delivery? | Delivery always ships from the master location (Biohouse); otherwise pick a pickup location | delivery 2,086 · pickup 556 (552 at Biohouse) |
| Recipient ("delivery contact") name + phone | optional | 204 |
| Address + LOCATE → Google geocode + draggable pin; postcode captured | Pin required for delivery | all deliveries |
| Region | First region by priority whose postcode list or polygon contains the pin; none = "Location not supported". Hard-coded override: mooncake-only carts in region 118 use region 2427 | 15 regions |
| Fee: Bangkok (`bkk`, 1,746 orders) | Live Lalamove quote (server-side `/get-delivery-quote/`) **+12.5% markup** (ceil), free if order ≥ ฿2,500 | 84% of deliveries |
| Fee: nearbkk + provinces (~250 orders) | CS picks manual ฿250 ("Inter Express" / "Temperature Controlled Delivery") or the quote +12.5% | |
| Fee: outsidebkk (93) | Manual ฿250 only | |
| Free-shipping exceptions | Discount code 423 and products 36719–36724 never get free shipping (hard-coded) | |
| Vehicle | Car if any item is car-only, cart weight ≥ 11.2 kg, or distance > 40 km (or the item's own car-cutoff distance); else bike | |
| Shipping fee field | Plain number input; CS can override the computed fee | 0 on 309 deliveries |
| Delivery date/time | Datetime picker (default 10:00); confirm if in the past; shown to the customer as a 1-hour window; hidden for Shop and Staff Only | |
| Express delivery | ETA-based | **0** → drop |

**Items**: product grid with category filter and search; variants, add-ons and bundles (deferred, P3/P4).
Per-item message/note/file fields: **0 uses** → drop.

**Price** (computed only in the browser; the server saves whatever is posted)
- Subtotal; product promo price; bulk-quantity tiers; discount code (0 uses); tier/points/credits (0 uses).
- CRM rewards: fixed + percentage, one of each, min order and max cap (3 orders, ฿704).
- **Additional discount + reason** (559): packing-room sale items, shop discount, staff group, shipping.
- **Additional charge + reason** (602): foam box + dry ice, die-cut photo.
- VAT: store is "price includes VAT".
- Beam card processing fee 3.8907% grossed up (24 orders).

**Payment**: method (transfer, cash, Beam QR, Beam card on 132); payment account (Corporate Bank Transfer /
Corporate PromptPay); slip upload required for transfer. Store 132: if an edit raises a transfer order's
total, a slip for the difference must be attached first (25 orders have >1 slip). Beam links are
created or topped up automatically when the summary is copied; switching QR↔card or lowering the total
replaces them.

**Save**: "Save Draft" skips validation. "Place Order" asks "Really confirm?" and turns Draft into Placed.
Both copy the summary to the clipboard. An edit by a different agent needs the cross-staff permission.
Changing the total, source or PEAK fields reissues PEAK. Changing customer, address, time, items or
location flags the order "edited" and reprints its slip. Edited orders: 570 (22%).

**Copied summary (TH/EN)**: order no., delivery window, address or store address, name/tel, tax ID,
recipient, items, comments, costs (hidden for Marketing), then the payment part: Beam link, or slip link,
or a PromptPay QR link (`shopster.ai/qr-generate/...`) / bank account. Also a tracking link (dropped,
O16) and a fixed "24 h edit cut-off" footer.

**On place/edit (server side effects)**
- Profile create/link by phone; instamator inventory deduct or revert.
- **CRM order post for loyalty points earning** (1,278 orders in 60 days), void + repost on edit or cancel.
- Google Calendar event (dropped, O13).
- PEAK (O8, pending accounting):
  - One receipt per order, revenue account picked by order source.
  - Tags 8/9: no receipt.
  - Tags 1/2/4/5/7: booked at 60% to an expense account (520325 / 530112 / 510127).
  - Payment code CSH001 for cash, else BSV003.
  - Hard-coded ENHYPEN freebies (stickers, keychains) added.
- Emails and LINE Notify (dead).
- **Meta Conversions API "Purchase" event** (pixel configured for 132).

**Dispatch (view-order)**: driver/carrier per order. 60 days: Manual Delivery 622, Navee Car 252,
TRP Service 238, Itthikorn Bike 198, Lalamove Bulk 196, Petch Bike 162, Pud Car 158, EAK CAR 103,
Inter Express 90, Chang Bike 50. Driver 67 (Temp-controlled) forces 08:00 delivery. Driver status / POD
are dropped (C12 / O12).

## 3. Products / catalog

Today every BravePOS product barcode is an instamator product id. Instamator pushes new products once
to BIO HOUSE through an **unauthenticated** `/api/shopster/create-product/`. That push is create-only,
with no Thai name and no category, so the two catalogs have probably drifted.

| ID | Feature | Evidence | Rec | How | Effort |
|---|---|---|---|---|---|
| P1 **Decided: name is the key, Shopster ID optional** | **Product id / barcode source** after shutdown | Every barcode is an instamator id | Port | BravePOS-owned id scheme that can't collide with the existing numeric ids | 0.5 |
| P2 **Split: TikTok now, Grab deferred** | **Grab item → barcode mapping** | shopify `grab_stock_sync` reads `grab_<outlet>_id` columns on instamator product, bundle and variant tables, which only instamator edits write | Port | Mapping table in BravePOS (or `home_`), seeded from the instamator columns | 1–2 |
| P3 **Decided: add-ons** | **Variants** (Size/Flavour) | 119 products have 824 active combinations, but in 60 days only **26 variant products** were ordered (462 of 6,393 lines, 7%). Another 128 lines use multi/extra/quantity options (add-ons) | **Ask** | Recommended: flatten only the 26 actively sold products into one product per combination, and turn add-on options into add-on line items. Retire the rest. Building real variants in BravePOS is 5+ days | 1–2 / 5+ |
| P4 **Decided: flatten** | **Bundles** | 38 bundles (11 visible), but only **3 distinct bundles ordered in 60 days** (13 lines). Grab bundle mapping still matters for P2 | **Ask** | Recommended: flatten the 3 into products and keep a component list just for Grab stock mapping | 1 |
| P5 **Dropped (2026-12-04)** | Bulk CSV import (`import_product_sheet`, used Oct 2026 to clean up the catalog) | Active | Port | Match by barcode | 1 |
| P6 **Decided: copy windows, drop cron** | Launch/discontinue dates (`sync_product_visibility`) | **60 product windows**, all live or upcoming; 0 bundle windows | Drop the cron | BravePOS `ProductSaleWindow`/`apply_sale_windows` already covers it. Migrate the 60 windows | 0.5 |
| P7 **Decided: drop** | Storefront-only fields (descriptions, gallery, SEO, collections, reviews, tags, weight, lead time/cutoff) | Storefront only | Depends on S1 | | — |
| P8 **Decided: drop** | Marketplace ids: `line_shop_id` (226 products), `tiktok_shop_id` (154), `lazada_id` (57), plus `cutoff_days`/`has_lead` | Read by the LINE inventory crons and the TikTok/Lazada importers | Port | Fields on the product or a mapping table. Only 113 of the 402 visible products have a `bravepos_id`, which confirms the catalogs drifted | 0.5–1 |
| P9 **Decided: drop** | Meta catalog feed `/feed-data/132` (hourly) | Catalog ads | Ask | Serve the feed from BravePOS data at a new URL and update Commerce Manager. Drop `/feed-data/190` (dead store) | 1 |
| P10 **Decided: drop** | `custom132_silom_pos_products` | Barcode checker for the old third-party Silom POS; token expired 13 Nov | Drop | | — |
| P11 **Decided: close** | Close `/api/shopster/create-product/` | No auth | Port (remove) | After P1 | 0.1 |
| P12 **Decided: keep bucket** | Images on Shopster S3/CloudFront | 342 BravePOS products use them | **Keep** the bucket | Never delete it; optionally re-host later | — |

## 4. Channels and cron jobs

| ID | Job / channel | Activity | Rec | Notes | Effort |
|---|---|---|---|---|---|
| C1 **Decided: drop (LINE MyShop shuts down)** | `custom132_line_shop_inventory` (rolls LINE MyShop delivery dates 16–20 days ahead, moves slot stock, marks shipped) | Essential; without it LINE runs out of dates | Move | To shopify_django_app (shared DB). Re-point product fields (P8). Fix U1 | 1–2 |
| C2 **Decided: drop** | `custom132_line_shop_stock` (SeaTalk alerts, 08:30 summary) | Live | Move | Its "Show all" button needs the SeaTalk webhook (C10) | 0.5 |
| C3 **Decided: drop** | `custom132_line_shop_order` + `/line-shop-notification/` | **10 orders in 30 days** (6 in the last 7), no backlog; crashes after save on a time-slot label | **Ask** | Port onto the O1 model (repoint the webhook in LINE OA), or key these orders by hand | 1–2 |
| C4 **Decided: drop (Lazada stops)** | `custom132_lazada_order` + `/lazada-notification/` | **5 orders in 30 days**, no backlog; webhook has no signature check; 52× 500 on 27 Nov | **Ask** | Same choice as C3 | 1–2 |
| C5 **Decided: drop** | `lazada_token` | Verified working: refreshed daily at 19:00 UTC since the re-auth (29 times in 30 days). shopify_django_app's hourly `lazada_token` refreshes a *different* app (Chatwoot) | Move with C4/C6 | Add failure alerting | 0.5 |
| C6 **Decided: drop** | `lazada_order_reviews` (every 15 min; feeds shopify `/reviews/`) | **2 reviews stored in 30 days** (last 21 Nov) | Move or drop | Run daily if kept | 0.5 |
| C7 **Decided: keep CSV export, write to BravePOS** | **TikTok order import**: `custom132_tiktok_shop_order` every 5 min, run by cron on **`shopster-vm-new`** from a second instamator checkout at the same commit | **939 orders in 30 days (~31/day, peaks of 62)**. It's a Selenium scraper: it logs into TikTok Seller Center with saved cookies, downloads the "to ship" CSV and creates instamator Orders. Occasional "CSV not found" crashes | Port | Must write to O1 after cutover. Recommended: replace the scraper with the TikTok Shop Open API order endpoints (shopify_django_app already has a `TikTokShopClient` and OAuth token), not port Selenium. Turning this off is part of shutdown on the second server too | 2–3 |
| C8 **Decided: port with C7** | `/tiktok-shop-notification/` (~285/day; cancels/refunds) | Mostly no-ops | Port with C7 | Re-register in TikTok Partner Center | incl. |
| C9 **Decided: drop** | LINE Gift Shop ×3 (order/inventory/stock) | Idle; last order 30 Sep | Drop | Unless the channel is coming back | — |
| C10 **Decided: move brain bot** | `/seatalk-notification/` (company-brain bot, summary buttons) | ~48/day | Move | shopify_django_app already answers `event_verification` | 0.5 |
| C11 **Decided: drop** | `custom132_order_feedback` | Mostly broken: Freshchat 401 aborts the run, and two windows of hours are never covered | **Ask** | Rebuild on the Chatwoot API with a sent flag on the O1 model, or drop | 1 |
| C12 **Decided: drop** | `custom132_order_tracking` (out-for-delivery message) | 11 requests in 7 days (8 chat orders, 0 LINE, 0 Lalamove bulk). Fed only by instamator driver-status updates; chat sends failing | Ask | Port with O9 driver status (on PICKED_UP), or drop | 1 |
| C13 **Decided: move** | `custom132_agent_daily_report` (07:00 SeaTalk) | New (Nov), clean. It covers ~28–38 chat-agent orders a day | Move | To shopify_django_app (has the Chatwoot DB alias and SeaTalk mentions). Re-point the order half to O1 | 1 |
| C14 **Decided: drop** | `kbank` | Slip verification dead since July; ~3 "no QR" alerts a day | Drop | Unless someone acts on those alerts; then fold a "slip missing" flag into O7 | — |
| C15 **Decided: drop** | `custom132_kitchen_time` (BioTime → `instamator_app_kitchentime`) | Working (558 rows in 30 days, last 29 Nov), but no code reads the table, and shopify `employee_report` (all departments) is scheduled daily at 08:00 UTC on shopster-vm-new | Drop | Unless someone reads the table in Django admin | — |
| C16 **Decided: drop entirely** | `/lalamove-notification/` (wallet plus delivery status) | ~38/day | Ask | Needed only if O5 or O12 use Lalamove delivery; else unregister | 0.5 |
| C17 **Decided: drop** | Disabled crons (in-house driver, grab ride summary, delivery, message, pinging) | Dead; the in-house driver job needs LINE Notify | Drop | Do **not** apply `~/crontab.staged_active` | — |

## 5. Branch payment `/pay` (not CS orders)

| ID | Item | Evidence | Rec | How | Effort |
|---|---|---|---|---|---|
| B1 **Decided: no port; stays until branches move (≤14 Dec)** | `rollingpinn.com/pay/` PIN-gated PromptPay QR for branches **still on third-party SilomPOS** | 17.3k paid / ฿5.97M in 30 days, ~38 devices; branch list from shopify `home_branchmaster`/`home_branchpos` | **Ask** | (a) Move those branches onto BravePOS, which already has Beam, so `/pay` dies. (b) Port `/pay` to shopify_django_app or silom-pos with polling and per-branch PINs, keeping the same URL via nginx/Cloudflare so devices don't re-bookmark | 2–4 |
| B2 **Decided: no port** | `/beam-notification/` webhook (~740/day) | It sets the paid flag for `/pay` and CS-order Beam links | Port with B1/O7 | Re-register in Beam Lighthouse, or switch to polling as BravePOS does | 0.5 |
| B3 **Decided: repoint buttons to shopify_django_app** | PEAK "create receipt" buttons in Grab/Buzzb calendar events link to `shopster.ai/.../peak/create-receipt/` | 84 in 14 days | Port | Point them straight at the shopify-app endpoint | 0.5 |

## 6. Website rollingpinn.com

| ID | Item | Evidence | Rec | How | Effort |
|---|---|---|---|---|---|
| S1 **Decided: only /locations** | **Brand website / catalog** (no orders) | ~270 visits/day from Google; IG, Facebook, ChatGPT referrals; LINE OA links `/en/locations/` | **Ask** | Options: (a) a light catalog site from BravePOS data, (b) Shopify or another site builder, (c) a static holding page. Keep `/locations`, privacy, terms and support, plus the sitemap | 2–10 |
| S2 **Decided: /locations only** | Redirects | `/th/product/<slug>/`, `/track-order/`, `/qr-generate/` links are already out there | Port | Cloudflare 301s to the new pages, so SEO and customer links survive | 0.5 |
| S3 **Decided: drop** | LINE / Google social login | Zero real callbacks in 14 days (all bots) | Drop | Remove the callback URLs from the LINE channel and Google OAuth | 0.1 |
| S4 **Decided: leave** | Product-page crawl bursts take down `/pay` and print-slip (2,008 × 502 on 20–28 Nov) | Same uwsgi pool | Note | Until shutdown, consider a Cloudflare rate limit on `/th/product/*` | 0.2 |

## 7. Dead endpoints: unregister or ignore

* **Reggu** `/reggu-notification/`: the handler was removed 1 Sep and Reggu still posts daily. Unregister in Reggu.
* `/lms-order-staff-association/`, `/check-discount-code/` (empty calls), `/get-delivery-quote/` (go away with O2/O5).
* Grab, Omise, Formaloo, FUZE, Freshchat, Fresh Express, LINE notification, Azure, mobile/DRF `/api/*`: no real traffic.
* PEAK `/peak-notification/<id>/`: the callback URL is set per receipt, so nothing to re-register.

## 8. Shared DB and infra after shutdown

* **Keep every `instamator_app_*` table** (shopify CRM, reviews and brain read some of them). Never run instamator migrations from another app.
* shopify_django_app `brain.py` reads the "online" channel from `instamator_app_order`, so it will show ฿0 for new periods. Re-point it to O1.
* `auth_user` stays shared. Instamator FKs remain, so deleting users from shopify admin may fail.
* Run `clearsessions` once after shutdown (39.7k bot sessions), then schedule it.
* **Keep the shopster.ai domain:** the igbot mailbox `social@shopster.ai` uses it.
* **Two servers run instamator code:** `main-shopster` (web, 14 crons) and `shopster-vm-new` (the TikTok
  scraper cron, from `~/instamator`). Shutdown means stopping both. shopify_django_app's ~45 crons on
  `shopster-vm-new` don't duplicate any instamator job. Some of them do read instamator tables (C6
  reviews, `formaloo`, `brain.py`); re-point those as part of phase 3.
* Store 15 `therollingpinn2`: the owner logged in today, last order Mar 2025. Who uses it?

## 9. Proposed order of work

Each phase switches off its instamator piece. Instamator goes down only when its nginx log shows
nothing but scanners.

| Phase | Contents | Effort |
|---|---|---|
| 0: now | U1–U4, C14/C15/C17/P10 drops, Reggu unregister | 2 |
| 1: catalog ownership | P1, P2, P3/P4 (flatten), P5, P6, P8, P11 | 3–6 |
| 2: CS orders in the backoffice | O1–O18, O22, B3 | 15–22 |
| 3: channels onto the new model | C1–C8, C10–C13, C16, brain re-point | 6–10 |
| 4: branch payment | B1, B2 (or the SilomPOS → BravePOS branch rollout) | 2–4 |
| 5: website and shutdown | S1–S3, P9, §8 cleanup, stop uwsgi/cron | 2–10 |

## 10. Questions only you can answer

1. **TikTok orders (C7):** OK to replace the Selenium scraper with the TikTok Shop API?
2. **PEAK for CS orders (O8):** a receipt per order, as today, or daily consolidation?
3. **Variants and bundles (P3/P4):** OK to flatten into plain products?
4. **`/pay` (B1):** move the SilomPOS branches to BravePOS, or port `/pay`?
5. **Website (S1):** which option?
6. **LINE MyShop and Lazada importers (C3/C4):** port, or key in by hand (~1 order/day combined)?
7. **Google Calendar (O13):** who reads it? Keep the sync, or replace it with a kitchen view?
8. **Print device (O11):** can the Shopster APK be rebuilt or replaced, or must we serve the old path?
9. **Feedback and tracking messages (C11/C12):** worth rebuilding on Chatwoot?
10. **Inter Express / Lalamove bulk exports (O10):** confirm the exact formats ops uses daily.
