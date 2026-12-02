# ERPNext Connector

A Frappe/ERPNext custom app that provides **modular integration** capabilities:

- **Magento 2** — bidirectional sync of products, orders, inventory, images, and status
- **ERPNext Site Sync** — push products from this ERPNext instance to one or more remote ERPNext sites

Each integration module can be independently enabled or disabled from **Connector Settings**.

## What Gets Synced

### Magento Integration

| Data | Direction | Trigger |
|------|-----------|---------|
| Products (name, price, description, status, weight) | ERPNext → Magento | Real-time on Item save + hourly catch-up |
| Product disables | ERPNext → Magento | Real-time on Item save; leftovers re-checked every 30 minutes |
| Product deletes | ERPNext → Magento | Real-time on Item trash (ERPNext is source of truth) |
| Inventory (available qty in the chosen warehouses) | ERPNext → Magento | Changed items every 15 minutes |
| Base product image URL | Magento → ERPNext (`item_image`) | Every 30 minutes |
| Orders (new + updated) | Magento → ERPNext (Draft SO) | Every 10 minutes |
| Customers + Shipping Addresses | Magento → ERPNext | During order sync |
| Order status + comments (SO / DN / SI submit and cancel) | ERPNext → Magento | Real-time on submit/cancel |
| Order status changes (complete/cancel) | Magento → ERPNext | Every 10 minutes |

### ERPNext Site Sync

| Data | Direction | Trigger |
|------|-----------|---------|
| Products (item_code, name, description, group, price, UOM, weight) | Local ERPNext → Remote ERPNext | Real-time on Item save + hourly catch-up |

> **Note:** ERPNext site sync currently supports push only. Pull from remote sites can be added in a future release.

Every ERPNext → Magento change above goes through the **Magento Sync Queue**, so nothing is lost while Magento is down. See [Sync queue](#sync-queue).

---

## Installation / update

### 1. Get the app (first-time)

```bash
cd /path/to/frappe-bench

# From a local path:
bench get-app connector /path/to/magento_connector

# Or from git (once published):
bench get-app connector https://github.com/yourorg/connector
```

### 2. Install on your site (first-time)

```bash
bench --site <your-site> install-app connector
bench --site <your-site> migrate
bench --site <your-site> clear-cache
bench restart
```

### Update only this app (already installed)

`bench update` refreshes **all** apps. To update **only** `connector`:

```bash
cd /path/to/frappe-bench

# 1) Pull latest code for this app only
cd apps/connector
git pull
cd ../..

# 2) Reinstall Python package for this app (picks up new modules)
bench setup requirements connector
# or: ./env/bin/pip install -e apps/connector --quiet

# 3) Run patches / schema for this site
bench --site <your-site> migrate

# 4) Clear cache and reload processes
bench --site <your-site> clear-cache
bench restart
```

If the bench uses a specific branch:

```bash
cd apps/connector
git fetch origin
git checkout <branch>
git pull origin <branch>
cd ../..
```

Notes:

- `migrate` alone does **not** download new commits — you must `git pull` inside `apps/connector` first.
- Skip `bench setup requirements` if you only changed Python inside the app and did not change dependencies.
- Hard-refresh the browser (Ctrl+Shift+R) after updates if desk pages look stale.

### Automatic versioning

Every `git push` / remote sync bumps the patch version (`connector/__init__.py` and `setup.py`) and commits `chore: bump version to X.Y.Z`.

After cloning, enable the git hook and one-step push alias once:

```bash
python scripts/install_git_hooks.py
```

That sets `core.hooksPath=.githooks` and `alias.push` so a single `git push` bumps then publishes with a normal success exit code.

Skip a bump when needed: `SKIP_VERSION_BUMP=1 git push`.

### Frappe `pypika` / `gunicorn` pins

`bench update` installs this app with `uv`, which requires the same git-URL pins Frappe uses. Those pins are kept in `pyproject.toml` and `requirements.txt`.

**On the ERPNext bench** (after Frappe has been pulled, or when `bench update` failed with conflicting `pypika` URLs):

```bash
cd /home/frappe/frappe-bench/apps/connector
python scripts/prep_bench_update.py
cd /home/frappe/frappe-bench
bench setup requirements
# or: bench update
```

That reads `apps/frappe/pyproject.toml`, rewrites the pins, commits, and pushes to GitHub (version bump included). The bench user needs `git push` access to origin.

Day to day you don't need to run anything: the GitHub Actions workflow `.github/workflows/check-frappe-pins.yml` syncs the pins daily from Frappe `version-16` and commits them to this repo. (The old opt-in `sync_frappe_pins_to_github` scheduler job that pushed to GitHub from the ERPNext server has been removed; the `sync_frappe_pins_to_github` site-config key no longer does anything.)

### 3. Magento side setup (one-time, only if using Magento integration)
1. In Magento Admin → **System → Extensions → Integrations**
2. Click **Add New Integration**
3. Give it a name (e.g. "ERPNext Connector")
4. Under **API**, grant permissions for: **Catalog**, **Inventory**, **Sales**, **Customers**
5. Click **Save** then **Activate**
6. Copy the **Access Token**

For Magento **2.4.4+**, run this command on your Magento server to allow integration tokens as bearer:
```bash
bin/magento config:set oauth/consumer/enable_integration_as_bearer 1
bin/magento cache:flush
```

---

## Configuration

### Connector Settings (master switches)

Go to **Connector Settings** in the desk search bar:
- **Enable Magento Integration** — check to activate all Magento sync features
- **Enable ERPNext Site Sync** — check to activate product sync to remote ERPNext sites

### Magento Settings

1. Go to **Magento Settings**
2. Fill in:
   - **Magento Store URL** — e.g. `https://mystore.com`
   - **Integration Access Token** — paste from Magento Integrations
   - **ERPNext Price List** — select which price list to push to Magento
   - **Enable Sync** — check to activate
3. Click **Actions → Test Connection** to verify
4. Click **Actions → Sync All Products Now** for initial bulk push
5. Click **Actions → Sync Orders Now** to pull existing orders

### Remote ERPNext Sites

1. Go to **Remote ERPNext Site** list
2. Click **+ Add Remote ERPNext Site**
3. Fill in:
   - **Site Name** — a friendly label (e.g. "Production ERP")
   - **Site URL** — e.g. `https://erp.example.com`
   - **API Key** and **API Secret** — from the remote site's user API Access settings
   - **Enable Sync** — check to activate sync to this site
   - **Price List** — optional, to use a specific price list for product prices
4. Click **Test Connection** to verify

---

## Usage

### Products (Magento)
- Create/update Items in ERPNext normally
- Check **Sync to Magento** on the Item form (defaults to checked)
- The item is automatically pushed to Magento on save
- Use the **Magento → Push to Magento** button for manual push
- Deleting an Item in ERPNext deletes (or disables) it in Magento and clears the map
- Disabling an Item skips all further sync and removes the Magento product
- Catch-up runs **hourly** and queues every Pending / Failed / unsynced / edited item that is not already waiting in the queue
- Open **Connector** in the desk sidebar for **Magento Product Map**, settings, and sync logs

### Products (ERPNext Sites)
- Check **Sync to ERPNext Sites** on the Item form
- The item is automatically pushed to all enabled remote sites on save
- Use the **ERPNext Sync → Push to ERPNext Sites** button for manual push
- Monitor sync status in the **Remote Site Product Map** list

### Inventory
- Update stock via ERPNext Stock Entry, Purchase Receipt, etc. as normal
- Every 15 minutes, items whose available quantity changed are queued; the quantity is read again when the change is sent, so Magento always gets the current figure

### Orders
- New Magento orders appear in ERPNext as **Draft Sales Orders** every 10 minutes
- Review and submit them manually in ERPNext
- Submitting the Sales Order notifies Magento the order is "processing"
- Cancelling the Sales Order cancels it in Magento
- Delivery Notes and Sales Invoices add comments to the Magento order history
- An order Magento already completed, closed or cancelled is never moved back to "processing"; it only gets the comment

### Images
- Manage product images and categories in Magento Admin
- The base product image URL is automatically synced back to ERPNext every 30 minutes

---

## Sync queue

Every change the connector sends to Magento (products, prices, stock, attribute values, order updates, product removals) is written to the **Magento Sync Queue** first and sent from there. Open it from the **Connector** workspace, or **Magento Settings → Products → Open Sync Queue**.

A change leaves the queue only when Magento has accepted it, when it no longer applies (for example the Item was deleted), or when someone discards it.

### What the states mean

| State | Meaning | What happens next |
|---|---|---|
| **Queued** | Waiting to be sent | Sent within a few minutes |
| **Retrying** | Magento could not be reached | Sent automatically as soon as Magento answers again |
| **On Hold** | Magento was unreachable for longer than the automatic retry window | Waits until someone presses **Sync now** |
| **Needs Attention** | Magento answered and refused the change three times (for example a bad attribute value) | Fix the cause, then **Retry** — or **Discard** |

Only one row is kept per item for products, stock and attributes: saving an item five times during an outage leaves one change in the queue, carrying the latest data. Order updates are all kept and sent in the order they happened.

### While Magento is down

- The connector notices on the first failed send and stops sending. It then checks Magento with one small request after 5, 10, 20 and 40 minutes, then every hour.
- **Magento Settings** shows a notice such as "Magento unreachable since 14:05."
- Changes keep being retried automatically for the **Automatic retry window (hours)** set in **Magento Settings → Sync Queue** (default **24**).
- After that they go **On Hold**. System Managers get one desk notification. Press **Sync now** (queue list or Magento Settings) once Magento is back.

### Buttons

- **Sync now** — checks Magento first. If it still does not answer, nothing changes and you are told why. Otherwise every Retrying, On Hold and Needs Attention change is sent again.
- **Retry** (select rows) — send those rows again.
- **Discard** (select rows) — remove them. An order update is then gone for good. A product, stock or attribute change comes back at the next catch-up if the item still differs from Magento.

All three are System Manager only.

### Resync failed changes from the Sync Log

For changes that failed before the queue existed (or any failure you want to send again): open **Magento Sync Log**, filter **Status = Failed**, tick the logs, then **Actions → Resync**. Each change is rebuilt from the current ERPNext data and added to the queue; a summary shows how many were queued and why any were skipped.

| Failed log | What Resync queues |
|---|---|
| Product Push / Disable in Magento | The push or disable for that Item |
| Remove from Magento | The removal, using the Magento product id in the log (dropped if the Item is active and synced again) |
| Inventory Push (one item) | A stock push with the current quantity |
| Attribute Map | The attribute value sync |
| Status Sync | The updates for that Sales Order and its Delivery Notes and Sales Invoices; anything already in Magento's order history is skipped |
| Order Pull, Image Sync, Customer Sync and other incoming syncs | Nothing — they are not sent to Magento by the queue |

An order is only moved to "processing" if Magento still shows it as new or pending; any other order (on hold, pending payment, complete, ...) only gets the comment.

### Deploying this version

1. `bench --site <site> migrate` — creates the Magento Sync Queue doctype and the new Magento Settings fields.
2. `bench restart` — loads the new 5-minute queue worker schedule.
3. On the first hourly catch-up, every product that is Pending or Failed in the Magento Product Map gets a queue row, including items that stopped retrying under the old 10-attempt limit.

---

## Monitoring

- **Connector** workspace (desk sidebar) — Magento Product Map, Magento Settings, Magento Sync Queue, sync logs
- **Magento Sync Queue** — every change still waiting for Magento, with its state and last error
- **Magento Sync Log** — operation history (Success logs omit bulky payloads by default)
- **Sync Log Cleanup** (Magento Settings) — retention defaults: Success 7 days, all statuses 30 days; daily job at 02:30; **Maintenance → Clean Sync Logs Now**
- **Remote Site Product Map** — per-item per-site sync status and last sync time
- **Magento Product Map** — per-item Magento sync status (filter by Pending / Failed / Synced)
- **Scheduled Job Log** — Frappe's built-in scheduler log
- **Error Log** — Frappe's error log for unhandled exceptions

---

## File Structure

```
connector/
├── setup.py
├── pyproject.toml
├── requirements.txt
├── connector/
│   ├── hooks.py                    ← doc_events + scheduler_events
│   ├── tasks.py                    ← scheduler entry points
│   ├── connector/
│   │   └── doctype/
│   │       ├── connector_settings/ ← enable/disable integration modules
│   │       ├── magento_settings/   ← Magento credentials + config
│   │       ├── magento_sync_log/   ← audit log for all sync ops
│   │       ├── magento_sync_queue/ ← changes waiting to be sent to Magento
│   │       ├── magento_product_map/ ← item ↔ Magento product ID
│   │       ├── magento_order_map/  ← Magento order ↔ Sales Order
│   │       ├── remote_erpnext_site/ ← remote ERPNext site credentials
│   │       └── remote_site_product_map/ ← item ↔ remote site mapping
│   ├── api/
│   │   ├── magento_client.py       ← Magento 2 HTTP client
│   │   └── erpnext_client.py       ← Remote ERPNext HTTP client
│   ├── sync/
│   │   ├── sync_queue.py           ← queue rows, outage state, hold rule
│   │   ├── queue_worker.py         ← sends queue rows, outage vs refusal
│   │   ├── queue_actions.py        ← Sync now / Retry / Discard
│   │   ├── product_sync.py         ← ERPNext → Magento products
│   │   ├── inventory_sync.py       ← ERPNext → Magento stock
│   │   ├── order_sync.py           ← Magento → ERPNext orders
│   │   ├── customer_sync.py        ← Magento → ERPNext customers
│   │   ├── image_sync.py           ← Magento → ERPNext images
│   │   ├── status_sync.py          ← ERPNext ↔ Magento order status
│   │   └── erpnext_product_sync.py ← ERPNext → Remote ERPNext items
│   ├── fixtures/
│   │   └── custom_field.json       ← injected fields on Item, SO, Customer
│   └── public/js/
│       ├── magento_settings.js
│       └── item.js
```

---

## Running Tests

```bash
bench run-tests --app connector
```

The unit tests mock Frappe, so they also run without a bench:

```bash
python -m pytest connector/tests -q
```

---

## Troubleshooting

| Problem | Solution |
|---------|---------|
| "Connection failed" on Magento Test Connection | Check URL has no trailing slash, verify access token |
| Products not appearing in Magento | Check Item has "Sync to Magento" checked; check Magento Sync Log for errors |
| Orders not importing | Verify sync is enabled; check Last Order Sync Time in settings; check Magento Sync Log |
| Wrong prices pushed | Verify the correct Price List is selected in Magento Settings and item prices exist for that list |
| Images not syncing | Ensure images are uploaded in Magento first; check the item is in Magento Product Map |
| Magento 2.4.4 token error | Run `bin/magento config:set oauth/consumer/enable_integration_as_bearer 1` |
| Remote ERPNext connection failed | Verify Site URL, API Key, and API Secret; ensure the remote user has Item read/write permissions |
| Items not syncing to remote sites | Check "Sync to ERPNext Sites" on the Item; check Connector Settings has ERPNext sync enabled; check Remote Site Product Map for errors |
