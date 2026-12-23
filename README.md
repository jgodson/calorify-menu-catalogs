# Calorify server

A small self-hosted food log. Tell your AI agent what you ate, and see your day on a web page. The server keeps the log, looks foods up and does the maths. It has no AI in it: any agent that speaks MCP can use it.

- **MCP** at `/mcp`: search foods, look up barcodes, log, correct, undo, record weight, set targets, read history.
- **Web page** at `/`: today, trends and your foods, on a phone or computer.
- **Food lookup**: your own foods first, then restaurant menus, common whole foods and Open Food Facts.
- **Restaurant menus** at `/menus`: also served as catalogues the Calorify iPhone app can subscribe to.

> **Personal use.** This repository contains code only. Menu data and your log stay on your own server and are never committed here. Run it on your home network or behind a VPN.

## Connecting an agent

Point the agent at `https://your-server/mcp` with the API token as a bearer token. For Hermes, in `config.yaml`:

```yaml
mcp_servers:
  calorify:
    url: https://your-server/mcp
    headers:
      Authorization: Bearer ${CALORIFY_API_TOKEN}
```

The server tells the agent how to use its tools, so no extra prompt is needed. Reading a photo of a label needs a model that accepts images.

## Restaurant menus

| Restaurant | How it updates |
| --- | --- |
| Tim Hortons (Canada) | Automatically, weekly by default, from the public data timhortons.ca loads its menu from (about 30 requests per refresh, 0.5 s apart). Includes every size, French names, and Regular / Double Double / Double Cream coffee orders. |
| McDonald's (Canada) | Upload a HAR captured from the nutrition calculator (steps below). Only the nutrition responses are kept; cookies and the rest of the HAR are discarded. |
| Dairy Queen (Canada) | Upload the nutrition page saved from your browser (steps below). |
| Subway (Canada) | Upload Subway's Canada nutrition information PDF (steps below). Each 6-inch sub also gets a footlong with doubled values, as the PDF instructs. Calcium and iron are only published as % DV, so they're left out. |

McDonald's and Dairy Queen block automated requests, and this project never tries to get past bot protection, so those two (and Subway's PDF) are refreshed by hand when their menus change.

## Running it

Requires Python 3.11+. Reading Subway's PDF also needs `pdftotext` from poppler (`brew install poppler`, `apk add poppler-utils`, or `apt install poppler-utils`); the container image includes it.

```sh
API_TOKEN=$(openssl rand -hex 32) UPLOAD_TOKEN=$(openssl rand -hex 32) python -m calorify_server serve
```

Open `http://localhost:8080/` and sign in with the API token. Menu status and uploads are at `/menus`. Catalogues are served at `/catalogs/<id>.catalog.json`.

| Variable | Default | Purpose |
| --- | --- | --- |
| `API_TOKEN` | unset | Required for the food log: the web page, the JSON API and MCP. They are off when unset. |
| `TIMEZONE` | `UTC` | Decides when a day starts, for example `America/Toronto`. |
| `UPLOAD_TOKEN` | unset | Required to upload files or trigger refreshes. Uploads are disabled when unset. |
| `READ_TOKEN` | unset | Optional. When set, catalogue URLs need `?token=<READ_TOKEN>`. |
| `DATA_DIR` | `./data` | Where the food log (`foodlog.db`), catalogues, uploaded inputs, and status are stored. Keep it on persistent storage. |
| `PORT` | `8080` | Listen port. |
| `REFRESH_INTERVAL_HOURS` | `168` | How often automatic sources are re-downloaded. Failed refreshes retry after 6 hours. |
| `PUBLIC_BASE_URL` | from request | Base URL shown on the status page. |

Keep tokens in your secret store; never put them in this repository.

Catalogues are served with strong ETags, so Calorify's automatic updates cost a tiny `304 Not Modified` when nothing changed.

### Container

```sh
podman build -t calorify-server .
podman run -p 8080:8080 -v calorify-data:/data -e API_TOKEN=... -e UPLOAD_TOKEN=... -e TIMEZONE=America/Toronto calorify-server
```

The image runs as a non-root user and works with a read-only root filesystem (mount `/data` and a writable `/tmp`).

### Kubernetes

`k8s/` contains a Deployment, Service, Ingress, and PersistentVolumeClaim with `{{PLACEHOLDER}}` values in the style used by kube-manager "manifests" applications (`APP_NAME`, `NAMESPACE`, `IMAGE`, `HOSTNAME`, `SECRET_NAME`, `CONFIGMAP_NAME`, `REGISTRY_SECRET_NAME`). Replace them by hand for other tooling, set the storage class and ingress class for your cluster, and provide `API_TOKEN` (and optionally `UPLOAD_TOKEN` and `READ_TOKEN`) through a Secret. `TIMEZONE` is optional and comes from a ConfigMap (the deploy target's environment variables in kube-manager).

### Backups

`foodlog.db` is the only file that can't be rebuilt. Copy it safely while the server runs with:

```sh
python -c "import sqlite3; sqlite3.connect('/data/foodlog.db').backup(sqlite3.connect('/data/foodlog-backup.db'))"
```

## Updating McDonald's, Dairy Queen, and Subway

Menus change a few times a year. Item ids stay the same between updates, so meals already logged in Calorify stay linked, and logged meals always keep the nutrition they were logged with.

### McDonald's

1. In Chrome, open the [McDonald's Canada nutrition calculator](https://www.mcdonalds.com/ca/en-ca/about-our-food/nutrition-calculator.html).
2. Open developer tools (⌥⌘I on Mac), select the **Network** tab, and type `itemList` in the filter box.
3. Click each menu category once (Breakfast, Beef, Chicken, Sandwiches & Wraps, Snacks & Sides, Desserts & Shakes, Beverages, McCafé, McValue Snacks). One `itemList` request appears per category.
4. Click the download arrow (**Export HAR**).
5. On the server's `/menus` page, enter your upload token and choose the HAR under McDonald's. The page shows the food count (about 186 in October 2026; a much smaller number usually means a category was missed).
6. Delete the HAR from your computer.

Drinks appear once at the calculator's default size with their volume, so log other sizes by mL.

### Dairy Queen

1. Open [dairyqueen.com/en-ca/nutrition/food-treats](https://www.dairyqueen.com/en-ca/nutrition/food-treats/) and wait for the tables to load.
2. Use **File → Save Page As** (HTML).
3. On the server's `/menus` page, enter your upload token and choose the saved page under Dairy Queen. Rows DQ publishes with missing values are skipped and listed (about 324 foods in October 2026).

### Subway

1. On [Subway Canada](https://www.subway.com/en-CA), open **Menu → Nutrition** and download the Canada nutrition information PDF.
2. On the server's `/menus` page, enter your upload token and choose the PDF under Subway. Only the text of its tables is stored (about 190 foods in October 2026, including footlongs). Rows that don't have every column are skipped and listed.

You can also upload from a terminal:

```sh
curl -X POST -H "Authorization: Bearer $UPLOAD_TOKEN" --data-binary @mcdonalds.har \
  https://your-server/api/sources/mcdonalds/upload
```

Uploaded inputs are stored so that converter improvements are applied automatically the next time the server starts.

## Building a catalogue without the server

```sh
python -m calorify_server build tim-hortons
python -m calorify_server build mcdonalds --input mcdonalds.har
python -m calorify_server build dairy-queen --input "Food & Treats Nutrition.html"
python -m calorify_server build subway --input CAN_Nutrition_ENG.pdf
```

Files are written to `out/` (gitignored) and can be imported in Calorify with **Settings → Food Catalogues → Import file**.

## Development

```sh
python -m unittest discover -s tests -t .
```

Tests use small made-up fixtures. Each restaurant lives in its own module in `calorify_server/` and registers in `sources.py`; the output format is documented in [docs/food-catalog-format.md](docs/food-catalog-format.md).

## Data sources

- Packaged foods: [Open Food Facts](https://world.openfoodfacts.org), under the Open Database License. Online searches and barcodes are sent there; your log isn't.
- Whole foods: Canadian Nutrient File, Health Canada, 2026. Contains information licensed under the [Open Government Licence - Canada](https://open.canada.ca/en/open-government-licence-canada).

## License

MIT
