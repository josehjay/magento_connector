# Magento Sync Queue — design

Date: 1 December 2026
App: `magento_connector` (Frappe app `connector`)

## Intent

When Magento cannot be reached, changes made in ERPNext must not be lost. Every change the connector sends to Magento goes through one queue. The queue retries on its own for a set time. If Magento is still down after that, the changes stay in the queue and a person sends them with a button once Magento is back.

The owner asked for one queue for everything, visible in one place.

## How it works today

| Change | Trigger | When Magento is down |
|---|---|---|
| Product and price push | Item / Item Price hooks → background job → `_push_item_to_magento` | Map row set to Failed, `retry_count` + 1. Retried every 30 min with 5–60 min backoff, and hourly by the catch-up. Stops after 10 failures (about 7 hours) until the item is re-saved. |
| Product disable / removal | Item disabled or deleted → background job | One attempt. Disable is re-tried by a 30-minute cleanup job. Removal after delete is lost. |
| Stock | 15-minute job compares quantity with `last_pushed_qty` | Catches up on the next run, but tries every item against a dead server. |
| Attribute values | Item Attribute hook + hourly job | Catches up hourly. |
| Order updates | Sales Order / Delivery Note / Sales Invoice hooks → background job in `status_sync.py` | One attempt. A Failed row in Magento Sync Log. Never retried. Lost. |

`MagentoClient._request` retries three times within a few seconds. That covers a blip, not an outage.

## Goals

1. Every outbound change to Magento is a row in one queue until Magento has accepted it.
2. Rows are retried automatically for a window that defaults to 24 hours and is set in Magento Settings.
3. After the window, rows stay in the queue and are sent when a person presses "Sync now".
4. One list shows everything waiting, with its state and last error.
5. An outage does not use up a row's retries the way a rejection does.
6. While Magento is down, the connector sends one small check request per cycle, not one request per waiting row.

## Non-goals

- Changes coming from Magento into ERPNext (order push, image updates, order pull). These are not queued here.
- Remote ERPNext site sync (`erpnext_product_sync.py`).
- Buttons where a person waits for the answer: Test Connection, attribute mapping and creation, payment details lookup, Rebuild Product Maps, diagnostics. These keep calling Magento directly and show the error on screen.
- Changing what is sent to Magento. Payload building stays as it is. Magento calls change only where this document says so (error handling, repeat safety). No change to the Magento module.

## Anti-goals

- A change silently dropped. A row leaves the queue only when Magento accepted it, when the change no longer applies (for example the item was deleted), or when a person discarded it.
- Sending order updates out of order, or sending an old product state after a newer one.
- Sending the same order comment twice.
- A saved document slowed down or blocked because Magento is down.

## Approaches considered

**A. The queue runs everything (chosen).** One queue doctype, one worker, one set of retry rules. Existing push functions become the handlers the worker calls. The retry scheduling on Magento Product Map moves to the queue.
Trade-off: the largest change. The scheduling part of `product_sync.py` and its tests are rewritten.

**B. New queue for the lost changes, products mirrored into it.** Order updates and removals run from the queue. Product and stock keep their engine and write a row for display.
Trade-off: less change to product sync, but two retry engines, the 24-hour rule built twice, and "Sync now" driving both.

**C. One screen over separate mechanisms.** A small queue for order updates plus a page that lists pending products and stock next to it.
Trade-off: cheapest, but it only looks like one queue, and the screen can disagree with what happens.

The owner chose A, because B and C leave two sets of rules that drift apart.

## Decided with the owner

- One queue for every kind of outbound change, visible in one place.
- Automatic retry window: 24 hours by default, adjustable in Magento Settings.
- After the window the rows are kept, and a person syncs them when Magento is available.
- Approach A.
- A late order status update never changes the status of an order that Magento already completed, closed or cancelled. Comment only.

Everything below this line that is not in that list is the designer's call. Each is marked "(call)" where it matters.

## The queue

New doctype **Magento Sync Queue**, one row per pending change.

| Field | Purpose |
|---|---|
| Task type | Product Push, Product Disable, Product Remove, Stock Push, Attribute Values, Order Status, Order Comment, Order Cancel |
| Reference doctype / name | The ERPNext document the change belongs to. Stored as text, not a link, because a Product Remove row outlives its Item. |
| Replace key | Set for task types where a newer change replaces an older one. Empty for order tasks. Indexed. |
| Group key | For order tasks: the Magento order id. Rows with the same group key are sent oldest first. |
| Details | Small JSON with what the handler needs beyond the reference (comment text, SKU and Magento product id for a removal). Never a full product payload; the handler builds that from the live Item. |
| Status | See below |
| Attempts | Rejections counted against this row |
| First failed at / Last tried at / Next try at | Timing. "Next try at" is indexed. |
| Last error | Truncated like Sync Log errors |

### States

| State | Meaning | What happens next |
|---|---|---|
| Queued | New, or reset by a person | Sent on the next worker run |
| Retrying | Magento could not be reached | Sent automatically when Magento answers again, until the retry window ends |
| On Hold | The retry window ended while Magento was still down | Waits for "Sync now" |
| Needs Attention | Magento answered and refused the change | Waits for a person to fix the cause and retry, or discard |

A row that succeeds is deleted (call). Magento Sync Log already records each success, and deleting keeps the list to what is actually waiting. On Hold and Needs Attention rows are never deleted automatically.

### Newer replaces older

- Product Push, Product Disable, Stock Push and Attribute Values carry a replace key (for example `product:<item_code>`, `stock:<item_code>`, `attribute:<name>`). Adding a change when a row with that key exists resets the existing row to Queued with a fresh retry window. No second row is created.
- A Product Remove for an item deletes any waiting Product Push, Product Disable and Stock Push rows for that item. A Product Disable deletes a waiting Product Push and Stock Push.
- If a row is being sent at the moment a newer change arrives, the newer change must still be sent afterwards. The builder chooses how (for example a "changed while sending" flag checked before the row is deleted).
- Order Status, Order Comment and Order Cancel rows never replace each other. Each is kept and sent in creation order within its order. A later row for an order is not sent while an earlier row for the same order is still in the queue (call). This holds a cancel behind a rejected comment; the person clears it by retrying or discarding the earlier row.
- One exception (call): an Order Cancel for a Sales Order deletes a waiting Order Status row for that same Sales Order's submit. Sending "processing" (which can create a Magento invoice) and then cancelling is worse than cancelling alone.
- Only a real change resets a row. The scheduled jobs that find the same difference again on every run (stock every 15 minutes, hourly attribute job, 30-minute disabled cleanup, hourly product catch-up) leave an existing row untouched, whatever its state. Hooks and the Item form button are real changes.

### Outage or rejection

The worker sorts every failure into one of two kinds.

**Outage** — Magento is not answering properly, and retrying later is the fix:
- connection errors and timeouts (`MagentoAPIError` with no status code, or a `requests` error raised while fetching the admin token),
- HTTP 5xx, including 503 maintenance mode,
- HTTP 429 after the client's own retries,
- HTTP 401 and 403 (call). A bad or expired token blocks every row the same way an outage does, and fixing the token then pressing "Sync now" is the right recovery. The settings notice says "Magento refused the connector's credentials" in this case, not "unreachable".

**Rejection** — Magento answered and refused this change: any other 4xx, and any unexpected error inside a handler.

`MagentoAPIError` gains a way to tell the two apart, so the rule lives in one place.

A 403 or 5xx can also come from one resource only (a missing ACL on one endpoint, one product whose data makes Magento return 500). So an outage-type failure is confirmed before it is believed: the worker sends the check request at once.
- Check fails: it is a real outage (below).
- Check succeeds: Magento is up, so the failure belongs to that row. It is handled as a rejection and the worker carries on with the next row.

A missing Magento URL or token also raises `MagentoAPIError` without a status code. It is handled like an outage (all rows wait, nothing is counted), but the notice says "Magento connection is not configured".

On a confirmed outage:
- Magento is marked as down (time and reason stored where the settings screen and worker can read them).
- Every waiting row is shown as Retrying. Attempts is not increased on any row.
- The worker stops the run. It does not try the remaining rows.

On a rejection:
- Attempts increases. The row is retried after 5, then 20 minutes. On the third rejection it goes to Needs Attention (call).

### Secondary calls inside a handler

Several handlers make follow-up calls whose errors are swallowed today. A row may be deleted only when the whole change reached Magento (call):

- **All-store-views name and status update** after a product push (`update_product_global_scope`): a failure keeps the row. The map row is set to Synced and the Success log written only after it.
- **Variant link to its configurable product** (`_link_variant_to_configurable`): a failure keeps the row.
- **Removal fallback** in `remove_from_magento`: Success is logged and the map deleted only if the delete or the fallback disable actually worked.
- **Attribute options**: if any option fails, the row is kept. Options already created are skipped on the retry, as today.
- **Invoice step** (`ensure_invoice_for_processing`): stays best-effort, as today.

Callers that use these functions directly and expect today's non-raising behaviour (the attribute buttons, `_run_batch_disabled_cleanup`, the disable inside the push path) get a non-raising wrapper or are moved onto the queue.

### Retry timing

- While Magento is marked down, each worker run first sends one cheap read request (the builder picks one the Test Connection button already uses). If it fails, nothing else is sent. If it succeeds, the down mark is cleared and the queue drains.
- The check runs at 5, 10, 20, 40 and then every 60 minutes after the outage began (the same curve the product retry uses today).
- The retry window is measured per row, from the start of the outage or from the row's creation, whichever is later. This covers rows the worker never tried because it stopped at the first failure, and rows created during the outage. When a row passes the window it goes to On Hold. A row created after others went On Hold still gets its own full window. New setting **Automatic retry window (hours)** in Magento Settings, default 24, minimum 1.
- When rows first go On Hold in an outage, System Managers (the only role that may trigger syncs today) get one desk notification: "Magento has been unreachable for 24 hours. N changes are waiting. Open the Magento Sync Queue and press Sync now once Magento is back." (call)
- If Magento comes back after rows went On Hold, they are still not sent automatically. The owner asked for a person to do this. Rows still in Retrying are sent automatically.

## The worker

- A scheduled task runs every 5 minutes and starts one background job on the long queue, with a fixed job id so two never run together.
- Adding a row also starts the worker right after the transaction commits, so a change made while Magento is healthy reaches Magento as fast as it does today. This is skipped while Magento is marked down.
- The worker takes due rows (Queued, Retrying once Magento answers, or rejected rows whose next try time has passed) and calls the handler for each row's task type.
- Order of work (call): order rows first, so an order update never waits behind a bulk stock or product run; then rows created by hooks; then rows added by the scheduled jobs. Within each, oldest first, and product templates before their variants, as the catch-up does today.
- It works within a time budget below the job's hard timeout and leaves the rest for the next run, as `_run_batch_product_sync` does today.
- A row is never processed by two workers at once, and a row left "being sent" by a dead worker becomes eligible again after a timeout. The existing per-item push lock stays.
- Handlers check, before calling Magento, that the change still applies (sync enabled, item still exists and is still eligible, and so on). A row that no longer applies is deleted with a Skipped entry in the Sync Log.
- When Connector Settings or Magento Settings has sync switched off, the worker does nothing and rows stay as they are.

### Handlers

Handlers are the existing functions, changed so that they **raise** on failure instead of swallowing the error, and the worker decides what the failure means. Their success paths and Sync Log entries stay.

| Task type | Handler today |
|---|---|
| Product Push | `product_sync._push_item_to_magento` |
| Product Disable | `product_sync.disable_in_magento` |
| Product Remove | `product_sync.remove_from_magento` |
| Stock Push | the per-item body of `inventory_sync.sync_inventory`. Quantity is read at send time, so a waiting row always sends the current figure. |
| Attribute Values | `attribute_sync.sync_attribute_options` |
| Order Status | `status_sync._push_processing_comment` |
| Order Comment | `status_sync._push_order_comment` |
| Order Cancel | `status_sync.cancel_magento_order` |

### Order comments must not be posted twice

Today three things can duplicate a comment: `_request` repeats a POST after a timeout even if Magento saved it; `update_order_status` falls back to a second comment POST after any failure of the custom endpoint; and the Magento endpoint appends the comment on every call. The fix stays inside the connector (call):

- For order comment and status POSTs, the client does not repeat the request after a timeout or connection error. The error goes to the worker.
- `update_order_status` falls back to the plain comments endpoint only on HTTP 404 (module not deployed), not on other failures.
- When an order row is sent for the second or later time, the handler first reads the Magento order's history and skips the post if the comment text is already there. Comment texts carry the ERPNext document name, so they are unique. The first send does no extra read.

### Order rows and the live Magento order

- `cancel_magento_order` checks the answer from Magento. A `false` (order cannot be cancelled) is a rejection, not a success.
- An Order Status or Order Comment row is dropped as "no longer applies" if its ERPNext document has since been cancelled and the row is for the submit, or the reverse.
- Decided with the owner: before sending an Order Status row, the handler reads the Magento order. If it is already complete, closed or cancelled, it posts the comment only and leaves the status alone (no invoice step either). This applies to every Order Status send, not only rows that waited, because the same thing happens today when a Sales Invoice is submitted after the order was completed in Magento.

### Other handler notes

- Product Remove is also created when "Sync to Magento" is unticked, not only on delete. The row is dropped if the box is ticked again or the item exists again and is eligible before it is sent.
- An Item deleted while Magento Settings sync is off still gets a Product Remove row (as today, it is queued whenever the integration is on). It is sent when sync is switched back on.
- The Item form's "Push to Magento" button shows success even when the server reports failure (`public/js/item.js`). It is fixed to show the real result, and to say "queued, will be sent when Magento is back" on an outage.

## What changes in the existing code

- **Hooks** (`on_item_save`, `on_item_trash`, `on_item_price_change`, `on_item_attribute_save`, the six `status_sync` hooks) add a queue row in place of `frappe.enqueue`. The row is written in the same transaction as the document, so a rolled-back save leaves no row.
- **Stock job** (every 15 minutes) still works out which items changed, then adds Stock Push rows; it no longer calls Magento itself (call). This puts stock under the same outage handling. A daily full re-send creates one row per item for a short time; rows are added in bulk.
- **Hourly product catch-up** and the **"Sync All Products Now"** button add Product Push rows for items that need syncing and do not already have a row. An item whose row is On Hold or Needs Attention is not re-added unless the Item changed since that row last failed. The chunk, cursor and "full sync active" machinery in `product_sync.py` is removed, because the worker does the batching.
- **`retry_failed_product_sync`** (every 30 minutes) is removed. **`cleanup_disabled_products`** and the hourly attribute job add rows.
- **Magento Product Map** keeps `sync_status` (the stock job and Rebuild Product Maps read it) and the stock columns. `retry_count` and `last_failed_at` are no longer read or written and are hidden. `MAX_RETRIES` and `_backoff_minutes` go.
- **"Push to Magento" on the Item form** still runs at once and shows the result. If it fails because of an outage, it leaves a queue row.
- **Existing stuck items**: no data patch. On the first hourly catch-up after the update, every item whose map row is Pending or Failed, including those past the old 10-retry limit, gets a queue row.
- `is_full_product_sync_running` and the job-id checks in `tasks.py` and `diagnose_sync` are updated to look at the queue worker.

## What the person sees

**Magento Sync Queue list** (new, linked from the Connector workspace):
- Columns: task type, document, state (coloured), attempts, last error, next try, created.
- **Sync now** button: resets every Retrying, On Hold and Needs Attention row to Queued, clears the down mark, checks Magento, and starts the worker. If the check fails it says "Magento is still unreachable" and leaves the rows as they were.
- Bulk actions on selected rows: **Retry** and **Discard**.
- Discard deletes the row and writes a Skipped entry to the Sync Log. For an order update the change is then gone for good. For a product, stock or attribute row the discard lasts until the next catch-up finds the item still different from Magento (call); the confirm dialog says which applies.

**Magento Settings**:
- A notice at the top when something is waiting: "Magento unreachable since 14:05. 37 changes waiting." or "5 changes need attention.", with a link to the queue.
- The **Sync now** button.
- The **Automatic retry window (hours)** field.

Access follows the existing role checks in `connector/security/permissions.py`: System Manager, the role that may trigger syncs today, may use Sync now, Retry and Discard. Rows are created by the system only.

## Testing

Unit tests in `connector/tests/`, in the style of the existing ones, covering at least:
- outage vs rejection sorting for each error kind listed above;
- an outage stops the run, marks Magento down, and does not count against the row;
- the check request gates sending while Magento is down, and its schedule;
- a row passes the retry window and goes On Hold; a changed window setting is honoured;
- replace rules, including Remove over Push and a change arriving mid-send;
- order rows sent in order, and held behind an earlier row;
- Sync now, Retry and Discard, including Sync now while Magento is still down;
- each hook writes the expected row; a rolled-back save leaves none;
- catch-up seeding, including the "do not re-add an unchanged On Hold / Needs Attention item" rule;
- the existing product, stock, status and attribute tests updated for handlers that raise.

The owner tests against a live Magento.

## Left to the builder

- Field names, naming series and indexes of the doctype.
- How a row is claimed and how a stale claim is detected.
- Where the down mark lives (settings fields, cache, or both), provided the settings screen and the worker agree and it survives a cache flush.
- Which read request serves as the check.
- Batch size and time budget of the worker.
- Whether the queue logic sits in one module (`connector/sync/queue.py`) or is split.

## Addendum (2 Dec 2026): resync from the Magento Sync Log

Decided with the owner (replaces a short-lived "resync by days" button):

- In the **Magento Sync Log** list, the owner filters Failed logs, selects them, and uses **Actions → Resync**. Each selected failure is turned back into a queue row.
- The log only stores operation, document and Magento id, so each row is rebuilt from the document's current state:

| Failed log operation | Queued as |
|---|---|
| Product Push (Item) | Product Push for that Item |
| Disable in Magento (Item) | Product Disable |
| Remove from Magento (Item) | Product Remove with the logged Magento product id and the item code as SKU; dropped by the handler if the Item is active and synced again |
| Inventory Push (Item) | Stock Push (quantity read at send time) |
| Attribute Map (Item Attribute) | Attribute Values |
| Status Sync (Sales Order) | The order updates for that Sales Order and its submitted/cancelled Delivery Notes and Sales Invoices; the history check skips any already in Magento |
| anything else, Success/Skipped logs, logs without a document | skipped, with the reason shown |

- Stricter status rule for every Order Status send: the status moves to "processing" only when Magento still shows the order as new/pending (or already processing). Any other state — on hold, pending payment, payment review, custom states — gets the comment only.

Builder's calls: a Sales Order whose Magento status already mirrors the update is not re-queued for its own submit/cancel; documents with an order row already waiting are skipped; one Sales Order selected through several logs is queued once; the logs themselves are not changed.
