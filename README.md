# Calorify server

A small self-hosted food log. Tell your AI agent what you ate, and see your day on a web page. The server keeps the log, looks foods up and does the maths. It has no AI in it: any agent that speaks MCP can use it.

- **MCP** at `/mcp`: search foods, look up barcodes, log, correct, undo, record weight, set targets, change the dashboard, read history.
- **Web page** at `/`: your dashboard, meals, trends, the day's receipt, saved foods, and light/dark/system themes, on a phone or computer.
- **Food lookup**: your own foods first, then restaurant menus, common whole foods and Open Food Facts.
- **Restaurant menus** under Settings: built on your server and synced automatically to connected Calorify iPhone apps.
- **Several people**: each has their own log, weight and targets. Saved foods and menus are shared.
- **Chat**: floating chat popup on every web page (plus a dedicated Chat tab in the iPhone app and Siri shortcuts) — send text or a nutrition-label photo and your own agent logs it, with photo previews kept across reloads and devices for 24 hours.
- **Phone sync** at `/api/sync`: the Calorify iPhone app *(coming soon to the App Store)* and this server stay in sync two ways for logged meals, weights, saved foods, restaurant catalogues, targets, dashboard layout and weight unit, plus optional Apple Health weight, nutrition and active energy sync.

> **Personal use.** This repository contains code only. Menu data and your log stay on your own server and are never committed here. Run it on your home network or behind a VPN.

## People and tokens

The first time it starts, the server prints a setup code in its log. Open the web page, enter the code and your name, and save the token it shows you in your password manager.

Then add people and devices under **Settings**. Give each agent, app and browser its own token, so one can be revoked without affecting the rest. A token is shown once and stored only as a hash. Tokens can't manage people or other tokens unless you allow it when creating them, so leave that off for agents and phones.

Locked out? Make a new managing token on the server, for example with `kubectl exec` or `podman exec`:

```sh
python -m calorify_server token Sam
```

## Connecting an agent

Create a token for the agent, then point it at `https://your-server/mcp` with that as a bearer token. For Hermes, in `config.yaml`:

```yaml
mcp_servers:
  calorify:
    url: https://your-server/mcp
    headers:
      Authorization: Bearer ${CALORIFY_API_TOKEN}
```

The server tells the agent how to use its tools, so no extra prompt is needed. A token opens one person's log, so an agent that serves two people needs one connection for each. Reading a photo of a label needs a model that accepts images.

## Chat

The web page (via the floating chat popup) and the iPhone app can pass messages and photos to your agent. This works with any agent that has an OpenAI-style chat API (`/v1/chat/completions`) and is connected to this server's MCP endpoint, as above. The server itself has no AI in it.

Under **Settings**, choose **Connect an agent** for a person, then enter:

- **Agent API URL:** your agent's OpenAI-compatible endpoint, such as `https://agent.example.com/v1`.
- **Agent API Key:** the API key for talking to your agent (optional if your agent doesn't require one).
- **Model:** populated automatically once the server can reach `/models`, or enter one manually.

Separately, configure your agent's MCP connection with a **Calorify device token** created for that person under **Settings**.

- Everyone with a token for that person can talk to the agent, so only give it tools you'd trust them all with. Food lookups and this server's tools are enough.
- The agent's key is stored in `calorify.db` so the server can use it, and is never shown again.
- Photos are kept for 24 hours (so previews load across reloads and devices) and messages for 30 days. Both are sent to your agent and the model it uses.

## Connecting the iPhone app

> **Coming soon:** The Calorify iPhone app is currently in personal daily use and planned for the App Store. In the meantime, the server's web UI works on both desktop and mobile browsers, and any MCP client can log directly to `/mcp`.

In Calorify, connect during initial setup or under **Settings → Your Server** with your server's address and a device token made for the phone. Sync goes both ways: logged meals, weights, saved foods, targets, dashboard layout and weight unit stay in sync across the phone, web page and agent, and restaurant menus built on the server sync to the app automatically. Only changes are sent, and the app catches up the next time it can reach the server.

If the same food was changed in both places, a deletion wins, and otherwise the newest edit does. Totals from Apple Health can be deleted here but not edited, because the phone would put them back. Apps that write nutrition to Apple Health appear as one total per app per day, so log each food in one place or it counts twice.

If the app adds exercise or Apple Health active energy to the calorie budget, those calories come along, so "calories left" is the same everywhere. That's switched on in the app, and only goes from the phone to the server.

## Your dashboard

Choose what Today shows with **Customize**, on the web page or in the app: any nutrient, in any order, as the one big Hero card, a Featured tile or a Compact row, each with an optional target. Trends shows a chart for each one, and the receipt lists them. The choice syncs, so the app, the web page and your agent all see the same dashboard. If it was changed in both places between syncs, the server's wins.

The web page saves it with `PUT /api/dashboard`, sending `{"metrics": [{"nutrient": "protein", "size": "hero"}, ...], "targets": {"protein": 120}}`. Targets are optional there and stay in their own place, so changing them never rewrites past days. Until someone chooses, the dashboard is the app's: Calories as the hero, Protein, Sodium and Fibre featured, and Carbs and Fat compact.

## Weight in kg or lb

Each person chooses under **Settings** on the web page or in the app, and the choice syncs the same way as the dashboard. Weights are always stored in kg, so switching never changes them. The web page saves it with `PUT /api/settings`, sending `{"weight_unit": "lb"}`, and your agent sees it as `weightUnit` in `get_day`.

## Restaurant menus

| Restaurant | How it updates |
| --- | --- |
| Tim Hortons (Canada) | Automatically, weekly by default, from the public data timhortons.ca loads its menu from (about 30 requests per refresh, 0.5 s apart). Includes every size, French names, and Regular / Double Double / Double Cream coffee orders. |
| A&W (Canada) | Automatically, weekly by default, from the public data aw.ca loads its menu from (about 210 requests per refresh, 0.5 s apart, so a few minutes). Includes every size and variant, such as lettuce-wrapped burgers, and French names (about 193 foods in December 2026). Calcium, iron and vitamins are only published as % DV, so they're left out. |
| McDonald's (Canada) | Upload a HAR captured from the nutrition calculator (steps below). Only the nutrition responses are kept; cookies and the rest of the HAR are discarded. |
| Dairy Queen (Canada) | Upload the nutrition page saved from your browser (steps below). |
| Subway (Canada) | Upload Subway's Canada nutrition information PDF (steps below). Each 6-inch sub also gets a footlong with doubled values, as the PDF instructs. Calcium and iron are only published as % DV, so they're left out. |

McDonald's and Dairy Queen block automated requests, and this project never tries to get past bot protection, so those two (and Subway's PDF) are refreshed by hand when their menus change.

## Running it

Requires Python 3.11+. Reading Subway's PDF also needs `pdftotext` from poppler (`brew install poppler`, `apk add poppler-utils`, or `apt install poppler-utils`); the container image includes it.

```sh
python -m calorify_server serve
```

Open `http://localhost:8080/` and enter the setup code from the log. Catalogues are served at `/catalogs/<id>.catalog.json`.

| Variable | Default | Purpose |
| --- | --- | --- |
| `TIMEZONE` | `UTC` | Decides when a day starts, for example `America/Toronto`. |
| `UPLOAD_TOKEN` | unset | Optional. Lets a script upload menus without a person's token. |
| `READ_TOKEN` | unset | Optional. When set, catalogue URLs need `?token=<READ_TOKEN>`. |
| `DATA_DIR` | `./data` | Where the food log (`calorify.db`), catalogues, uploaded inputs, and status are stored. Keep it on persistent storage. |
| `PORT` | `8080` | Listen port. |
| `REFRESH_INTERVAL_HOURS` | `168` | How often automatic sources are re-downloaded. Failed refreshes retry after 6 hours. |

Keep tokens in your secret store; never put them in this repository.

Catalogues are served with strong ETags, so Calorify's automatic updates cost a tiny `304 Not Modified` when nothing changed.

### Container / Docker Compose

Pure Python standard library — no `pip` dependencies to install.

```sh
docker build -t calorify-server .
docker run -d -p 8080:8080 -v calorify-data:/data -e TIMEZONE=America/Toronto --name calorify calorify-server
```

Or with Docker Compose:

```yaml
services:
  calorify:
    build: .
    ports:
      - "8080:8080"
    environment:
      TIMEZONE: America/Toronto
    volumes:
      - calorify-data:/data
    restart: unless-stopped

volumes:
  calorify-data:
```

(Works identically with `podman`.) The image runs as a non-root user and works with a read-only root filesystem (mount `/data` and a writable `/tmp`), and handles `SIGTERM`/`SIGINT` cleanly for fast restarts.

### Kubernetes

[`examples/kubernetes.yaml`](examples/kubernetes.yaml) is a plain, ready-to-edit manifest (PersistentVolumeClaim, Deployment, Service, and Ingress) for standard `kubectl apply` deployments. Build and push the image from the `Dockerfile`, update the image name, `TIMEZONE`, and Ingress host/class for your cluster, and apply it:

```sh
kubectl apply -f examples/kubernetes.yaml
```

*(Note: the separate `k8s/` folder contains templated manifests with `{{PLACEHOLDER}}` variables used by my own home-cluster deploy tool, `kube-manager`, to automate deploys from this repo — you don't need `kube-manager` to run Calorify.)*

### Backups

`calorify.db` is the only file that can't be rebuilt. Copy it safely while the server runs with:

```sh
python -c "import sqlite3; sqlite3.connect('/data/calorify.db').backup(sqlite3.connect('/data/calorify-backup.db'))"
```

## Updating McDonald's, Dairy Queen, and Subway

Menus change a few times a year. Item ids stay the same between updates, so meals already logged in Calorify stay linked, and logged meals always keep the nutrition they were logged with.

### McDonald's

1. In Chrome, open the [McDonald's Canada nutrition calculator](https://www.mcdonalds.com/ca/en-ca/about-our-food/nutrition-calculator.html).
2. Open developer tools (⌥⌘I on Mac), select the **Network** tab, and type `itemList` in the filter box.
3. Click each menu category once (Breakfast, Beef, Chicken, Sandwiches & Wraps, Snacks & Sides, Desserts & Shakes, Beverages, McCafé, McValue Snacks). One `itemList` request appears per category.
4. Click the download arrow (**Export HAR**).
5. Upload the HAR under **Settings → Restaurant menus**. The page shows the food count (about 186 in October 2026; a much smaller number usually means a category was missed).
6. Delete the HAR from your computer.

Drinks appear once at the calculator's default size with their volume, so log other sizes by mL.

### Dairy Queen

1. Open [dairyqueen.com/en-ca/nutrition/food-treats](https://www.dairyqueen.com/en-ca/nutrition/food-treats/) and wait for the tables to load.
2. Use **File → Save Page As** (HTML).
3. Upload the saved page under **Settings → Restaurant menus**. Rows DQ publishes with missing values are skipped and listed (about 324 foods in October 2026).

### Subway

1. On [Subway Canada](https://www.subway.com/en-CA), open **Menu → Nutrition** and download the Canada nutrition information PDF.
2. Upload the PDF under **Settings → Restaurant menus**. Only the text of its tables is stored (about 190 foods in October 2026, including footlongs). Rows that don't have every column are skipped and listed.

You can add several files at once. Each goes to the right restaurant by its type. You can also upload from a terminal, with `UPLOAD_TOKEN` or a person's token:

```sh
curl -X POST -H "Authorization: Bearer $UPLOAD_TOKEN" --data-binary @mcdonalds.har \
  https://your-server/api/sources/mcdonalds/upload
```

Uploaded inputs are stored so that converter improvements are applied automatically the next time the server starts.

## Building a catalogue without the server

```sh
python -m calorify_server build tim-hortons
python -m calorify_server build a-and-w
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
