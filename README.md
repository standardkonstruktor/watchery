# Watchery

A free, cloud-only website change and product restock monitor. It runs in
GitHub Actions, so the PC does not need to be awake and no server or VPS has to
be paid for.

- **Engine:** [changedetection.io](https://changedetection.io/) `0.71.2`
- **Runner:** GitHub-hosted Ubuntu runners
- **Schedule:** every 30 minutes, 08:07–22:37, `Europe/Dublin`
- **Mobile notifications:** Discord and [ntfy](https://ntfy.sh/)
- **Cost:** $0 on a public repository with standard GitHub-hosted runners

## How it works

```text
GitHub Actions (scheduled)
  ├─ restore the previous changedetection.io datastore
  ├─ pause restored watches so startup cannot miss a change
  ├─ start the retailer stock adapters
  ├─ start changedetection.io
  ├─ synchronize config/watches.yml through the REST API
  ├─ attach Discord and ntfy destinations from GitHub Secrets
  ├─ force a check of every watch and wait for completion
  ├─ report changed watches and fetch errors
  ├─ remove credentials from the saved state
  └─ save the new datastore for the next run
```

The monitor is stateless from the runner's point of view: every run restores
its comparison history from the Actions cache. If the cache is unavailable,
the next successful check creates a fresh baseline instead of sending a false
"everything changed" alert.

## Current watches

`config/watches.yml` is the source of truth. There are twelve watches: nine
product restock watches and three text watches.

| Watch | Mode | Fetch | Purpose |
|---|---|---|---|
| [Nailland — Coming soon](https://nailland.hu/en/coming-soon) | Text diff | Browser | Notices changes to collection and restock announcements |
| [Ursinho a Galope — Grimm's rectangular bases](https://loja.ursinhoagalope.pt/product/bases-retagulares-natural-grimm-s) | Restock | Adapter | Alerts on an out-of-stock → in-stock transition |
| [Cristina Siopa — natural semi-circles](https://cristinasiopa.pt/en/collections/grimms/products/semi-circulos-naturais) | Restock | Adapter | Alerts on a restock |
| [Cristina Siopa — rainbow semi-circles](https://cristinasiopa.pt/en/collections/grimms/products/semi-circulos-arco-iris) | Restock | Adapter | Alerts on a restock |
| [Cristina Siopa — rainbow rectangular bases](https://cristinasiopa.pt/en/collections/grimms/products/bases-rectangulares-arco-iris) | Restock | Adapter | Alerts on a restock |
| [Waldorfshop — nature semi-circles](https://www.waldorfshop.eu/en/p/grimms-nature-semicircles_10001528) | Restock | HTTP | Alerts on a restock |
| [Mumuchu — rainbow semi-circles](https://www.mumuchu.com/set-11-piezas-de-madera-semicirculos-colores-grimm-s.html) | Restock | HTTP | Alerts on a restock |
| [Veobio — colored rainbow boards](https://www.veobio.es/products/tablones-de-colores-para-arco-iris-waldorf-grimms) | Restock | Adapter | Alerts on a restock |
| [Veobio — natural rainbow boards](https://www.veobio.es/products/tablones-de-madera-natural-para-arco-iris-waldorf-grimms) | Restock | Adapter | Alerts on a restock |
| [Veobio — rainbow semi-circles](https://www.veobio.es/products/semicirculos-arco-iris-waldorf) | Restock | Adapter | Alerts on a restock |
| [Bosque Feliz — Grimm's listing](https://www.bosquefeliz.pt/brand/grimm-s?order_by=price_desc) | Text diff | Adapter | Alerts when a new Grimm's product is in stock |
| [El Espacio de Mita — Grimm's category](https://elespaciodemita.es/categoria-producto/juguetes/grimms/?orderby=price-desc) | Text diff | Adapter | Alerts when a new Grimm's product is in stock |

Nailland blocks ordinary requests from GitHub-hosted runner IP addresses, so
its watch uses a Chrome service inside GitHub Actions and is restricted to the
page heading and article body. This avoids login forms, carts, menus, footer
content, and rotating Drupal values.

### Retailer adapter

Several shops are difficult to read directly from a runner. A small local
adapter, `scripts/stock_proxy.py`, runs on the runner host and is reached
through Docker's host gateway:

- **Shopkit** shops expose a public agent search feed but put their HTML brand
  pages behind a JavaScript challenge. The adapter reads the feed, adds a unique
  cache-busting token, and converts one product (Ursinho a Galope) or a whole
  brand search (Bosque Feliz) into a stable page.
- **Shopify** product pages can be rate limited for some addresses. The adapter
  reads the product's JSON-LD and retries through independent routes
  (cors.dev and Jina Reader with caching disabled) when the direct route fails.
- **WooCommerce** category pages are parsed from their product grid, because
  the store's JSON API is intermittently unavailable. Only the name, price,
  stock class, and link are kept.

Restock watches receive JSON-LD with the product's price and availability, so
changedetection.io's restock processor compares stock transitions normally,
including every later out-of-stock → in-stock transition. `link_to_open` keeps
the notification link on the original product page.

The two listing watches render only products that are currently in stock, with
no prices in the compared text, and use `filter_text_removed: false`. A product
selling out is therefore silent, and a newly available product produces a
notification. Price changes never notify: the restock watches set
`follow_price_changes: false`, and the listing text deliberately omits prices.

If the adapter's output format changes, a watch would otherwise see the format
change as a page change. Re-baseline the affected watches without notifying by
opening **Actions → Monitor watches → Run workflow** and entering their ids in
**Re-baseline these comma-separated watch ids without notifying** (for example
`bosquefeliz-grimms-brand,espaciodemita-grimms-category`).

A failing route is never treated as stock: the adapter returns an error instead
of inventing an availability value, and the run report and Discord/ntfy error
message identify the watch. The first check of any watch establishes a baseline
and does not notify.

### Timing and failures

Every adapter request runs under a **30-second budget** (`--budget-seconds`),
split across the fallback routes, with at most 12 seconds per upstream attempt.
When the budget is spent the adapter answers immediately with a timeout error,
so a slow shop is reported as a failed watch instead of a request that
changedetection.io has to abandon. changedetection.io's own request timeout is
raised from 45 to 90 seconds before the service starts, which gives the
fallback routes room to work.

Successful upstream answers are cached for five minutes, so the workflow's
health probe and the changedetection.io check share a single fetch of each shop
and the check is answered instantly.

The health probes use the same 35-second limit as the adapter budget and only
warn: one unavailable shop never stops the other watches from being checked.
When a watch does fail, the Discord and ntfy error message names the watch,
its URL, the error, the time of its last successful check, and links to the
failing GitHub Actions run.

## One-time GitHub setup

The repository is intended to be public so that standard hosted runners remain
free and unlimited. The watched URLs are therefore visible; notification
credentials remain encrypted GitHub Secrets.

### 1. Create the Discord webhook

1. In Discord, open **Server Settings → Integrations → Webhooks**.
2. Create a webhook in a private alerts channel.
3. Copy its complete URL. It looks like:

   ```text
   https://discord.com/api/webhooks/123456789012345678/AbCdEf...
   ```

Do not paste the webhook into `config/watches.yml` or a public issue.

### 2. Choose and subscribe to an ntfy topic

Install the ntfy Android app, choose **Add subscription → Enter topic**, and use
a long random topic. A topic acts as a password: anyone who knows it can read
and post to that channel.

One way to generate a suitable topic in PowerShell is:

```powershell
$rng = [Security.Cryptography.RandomNumberGenerator]::Create()
$bytes = New-Object byte[] 24
$rng.GetBytes($bytes)
$rng.Dispose()
$topic = "watchery-" + [System.BitConverter]::ToString($bytes).Replace("-", "").ToLower()
$topic
```

Subscribe to that exact topic in the Android app before continuing. Keep this
PowerShell session open so the `$topic` variable is available for the next step.

### 3. Add the two GitHub Actions secrets

Use **Repository → Settings → Secrets and variables → Actions → New repository
secret** twice:

| Secret name | Value |
|---|---|
| `DISCORD_WEBHOOK_URL` | The complete Discord webhook URL |
| `NTFY_TOPIC` | The random ntfy topic (not the full URL) |

If GitHub CLI is installed, set the Discord webhook interactively:

```powershell
gh secret set DISCORD_WEBHOOK_URL --repo standardkonstruktor/watchery
```

Paste the webhook when prompted. Then, in the same PowerShell session where
`$topic` was generated, store the ntfy topic and remove the variable:

```powershell
gh secret set NTFY_TOPIC --repo standardkonstruktor/watchery --body $topic
Remove-Variable topic
```

`--body $topic` passes the value through the variable, so PowerShell history
contains only `$topic`, not the secret itself. Never use `--body` with the
literal webhook or topic value.

## Run and test it

1. Open **Actions → Monitor watches → Run workflow**.
2. Enable **Send notification test through Discord and ntfy**.
3. Run it.
4. Confirm that one Discord message and one ntfy notification arrive.
5. Confirm the job summary shows every watch without errors.

The scheduled run starts automatically at the next `07` or `37` minute between
08:00 and 22:59 Dublin time. GitHub schedules are best-effort: a run can be
delayed under heavy load and is occasionally dropped, so this is a monitoring
service rather than a guaranteed real-time alarm.

## Add or change a watch

Edit `config/watches.yml`, commit it, and the next run synchronizes the file.
The synchronizer creates missing watches, updates existing ones by URL, and
removes watches that are no longer in the file.

### Text page

```yaml
watches:
  - id: example-news
    title: Example news page
    url: https://example.com/news
    mode: text
    fetch_backend: html_requests
    include_filters:
      - "main .article"
    ignore_text:
      - "Updated at .*"
```

### Product page

```yaml
  - id: example-product
    title: Example product
    url: https://example.com/product/widget
    mode: restock
    fetch_backend: html_requests
    restock:
      in_stock_processing: in_stock_only
      follow_price_changes: false
```

`in_stock_only` is intentional: an in-stock → out-of-stock change does not
send a restock alert, and a product that remains out of stock does not repeat
notifications. Set `follow_price_changes: true` only when price alerts are also
wanted.

### Size, colour, and other variants

For a product whose stock depends on a selected variant, use one watch per
variant URL when the shop provides variant-specific URLs. If the same page
reports aggregate stock for any variant, a normal restock watch is enough: it
alerts when any offered version becomes available.

For JavaScript-only variant selectors or cookie banners, switch to the browser
fetcher and add browser steps:

```yaml
    fetch_backend: html_webdriver
    browser_steps:
      - operation: click
        selector: "#size-medium"
      - operation: click
        selector: "#accept-cookies"
```

The workflow automatically starts the optional Chrome/Sockpuppetbrowser
container when any watch uses `html_webdriver` or browser steps. The current
Nailland watch uses it because the site blocks direct requests from GitHub's
runner IP addresses.

## Public-repository limitations

- The source code, workflow, watch URLs, and state artifacts are visible to
  people who can access the repository.
- Discord and ntfy credentials are injected only at runtime and are removed
  before the datastore is cached or uploaded.
- GitHub-hosted runner IP addresses can occasionally be blocked by a retailer.
- The retailer reader fallbacks receive the public watch URL, but never GitHub
  Secrets, notification credentials, or the saved comparison datastore.
- A heavily protected shop may need a browser fetch, a different URL, or a
  future proxy option.
- The GitHub Actions scheduler can delay or drop a run.

## Scheduled-workflow keepalive

GitHub automatically disables scheduled workflows in a public repository after
60 days without repository activity. `.github/workflows/keepalive.yml` commits
a timestamp every 15 days, keeping the repository active and preventing that
automatic disable. Dependabot also opens weekly dependency updates.

If the **Monitor watches** schedule is ever disabled, re-enable it under
**Actions → Monitor watches → Enable workflow** and check the keepalive job.

## State and recovery

- The primary state store is the GitHub Actions cache.
- A sanitized backup is uploaded as a 14-day workflow artifact after each run.
- Cache entries are immutable and keyed per run; the newest matching entry is
  restored.
- If both cache and artifact state are gone, the next run establishes a new
  baseline. It does not send a false change alert.
- To restore an artifact manually, download it, extract the `datastore`
  directory into `.watchery-state/datastore`, and run the workflow manually.

Credentials, the temporary API token, Flask session secret, and notification
queue files are removed before state is saved.

## Troubleshooting

### The workflow says a notification secret is missing

Add both repository secrets described above. Secrets are not inherited by
workflows triggered from a fork, but the schedule on the main repository uses
the repository's own secrets.

### Discord receives nothing

Confirm that the webhook still exists, that the complete webhook URL was used,
and that the Discord channel permits webhook messages. Re-run with **Send
notification test** enabled.

### ntfy receives nothing

Confirm that the Android app is subscribed to the exact topic, that the topic
was stored without `https://ntfy.sh/`, and that the ntfy server is reachable
from the GitHub runner.

### A watch reports an error

The run summary includes the HTTP/fetch error. Common causes are a temporary
site outage, an anti-bot response, or a selector that no longer exists. A
failed fetch does not replace the previous comparison baseline.

### The schedule did not run

Check **Actions** for delayed or disabled workflows, then verify the workflow
is enabled and that the keepalive workflow has been running.

## Repository layout

```text
.github/workflows/monitor.yml    Scheduled monitor and notification workflow
.github/workflows/keepalive.yml  15-day repository activity heartbeat
.github/workflows/ci.yml         Unit tests and Compose validation
config/watches.yml               Versioned watch definitions
compose.actions.yaml             changedetection.io service
compose.browser.yaml             Optional Chrome/Sockpuppetbrowser overlay
scripts/                         API synchronization, checks, stock adapter, reporting
tests/                           Unit tests for configuration and secret handling
```
