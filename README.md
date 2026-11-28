# Indian E-commerce Price Tracker

A FastAPI price tracker using SQLite for local development and PostgreSQL for deployment. Each account owns its tracked products and notification destination. The app records per-listing history, checks accepted listings every 12 hours while the app process is running, and plots each marketplace's price history in its own color.

When an accepted INR listing becomes the cheapest accepted offer and its price is at least ₹50 lower than its own previous recorded price, the app creates a price-drop alert with both prices. If a target price is set, it also alerts when the product reaches that threshold. Each user selects email, Telegram, or WhatsApp and supplies the corresponding destination. Alerts remain visible in the dashboard if delivery is disabled or fails.

Retailer pages do not consistently expose prices to automated requests. The tracker can use SerpApi's Google Shopping results API as an optional fallback for supported marketplaces other than Meesho and Myntra. It only accepts a result from the expected marketplace whose title scores at least 90% against the tracked product name; otherwise it leaves the price unavailable rather than guessing. Meesho and Myntra do not use this third-party fallback. If their pages block access and no official feed is configured, automatic refresh cannot update those listings.

Google Shopping search can surface product results from multiple stores, but results are not automatically attached as confirmed matches. Users select a tracked product and submit a candidate URL. Title similarity is recorded for reference but does not block a candidate; candidates remain pending until the user confirms or rejects them. Conflicting brand, model, or specifications are still rejected.

## Run on Windows

```powershell
py -m pip install -r backend/requirements.txt
py -m playwright install chromium
py -m uvicorn app.main:app --app-dir backend --reload
```

Open http://127.0.0.1:8000

API documentation: http://127.0.0.1:8000/docs

## Deploy with Docker and a free PostgreSQL database

The project includes a [Dockerfile](./Dockerfile) and accepts a hosted PostgreSQL connection string through `DATABASE_URL`. Neon currently lists a permanent Free plan with 1 GB storage per project and compute that scales to zero after inactivity; check its [current plan details](https://neon.com/pricing) before relying on it for a live service.

1. Create a free PostgreSQL project with [Neon](https://neon.com/). Copy its connection string; keep it private.
2. Deploy this folder as a Docker application on a host that supports containers. The host should build from the project root and provide these environment variables:
   - `APP_ENV=production`
   - `DATABASE_URL` set to the Neon connection string
   - `SESSION_SECRET` set to a long, stable random value
   - `SESSION_COOKIE_SECURE=true`
3. The included container installs Chromium for Amazon's browser-rendered price extraction and starts Uvicorn on the host-provided `PORT`. Run one application instance/worker because the 12-hour scheduler runs inside that process.
4. Configure the [browser extension](./browser-extension/) with your deployed site's HTTPS address using the **Tracker website address** field, then save it.

The ZIP intentionally omits `price_tracker.db`, so the deployment starts with a new database; local account and product records are not migrated. Neon Free may pause its database when idle, and free application hosts may also sleep. A sleeping/stopped app cannot run its in-process 12-hour checks. Meesho/Myntra still need an official retailer/affiliate feed for reliable automatic updates; deployment alone does not bypass their 403 responses.

To build the image locally:

```powershell
docker build -t indian-price-tracker .
```

Supported URLs include Flipkart, Amazon India (including `amzn.in` short links), Myntra, Meesho, Croma, and official Apple, Samsung, OnePlus, Xiaomi, Dell, HP, Lenovo, Sony, ASUS, realme, and Motorola stores. Short links are followed to their final destination. Google Shopping and official-store search links help users find candidate offers; the user adds a listing URL and confirms the product match before tracking it. Marketplace access restrictions are not bypassed; HTTP failures and missing product metadata are reported instead of saving placeholder listings.

## Accounts and notification setup

Register or log in from the dashboard. New passwords must be 8-128 characters and include uppercase and lowercase letters, a number, and a special character. Set the preferred channel and its required destination under **Account and notifications**: email requires an email address, Telegram requires a numeric chat ID, and WhatsApp requires a phone number with country code (for example, `+919876543210`).

1. Copy `backend/.env.example` to `backend/.env`.
2. Set `SESSION_SECRET` to a long random value. In production, set `APP_ENV=production` and `SESSION_COOKIE_SECURE=true`; the app refuses to start without these secure session settings.
3. Configure providers as needed:
   - **Optional Google Shopping fallback for stores other than Meesho/Myntra:** `SERPAPI_API_KEY`. This is a third-party service; do not configure it if you want to use only retailer/affiliate data.
   - **Email:** `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, and `SMTP_FROM_EMAIL`.
   - **Telegram:** `TELEGRAM_BOT_TOKEN`; users enter their own chat ID in account settings.
   - **WhatsApp:** Twilio account credentials and an authorized WhatsApp sender. Provider approval/sandbox rules apply.
4. Restart the app. The dashboard shows which price lookup options are configured.

Keep provider credentials in `backend/.env`; it is ignored by Git. Never paste secrets into the app's public product fields or commit them.

For Amazon pages, the app first reads standard page markup, then renders the public product page in Chromium and reads the visible price from the main buy box (`#corePriceDisplay_desktop_feature_div .a-price-whole`). It does not sign in or bypass CAPTCHA/access controls. If the browser-rendered page still has no price and `SERPAPI_API_KEY` is configured, the app searches India-localized Google Shopping results for a high-confidence result from that same marketplace. Accepted automatic checks run every 12 hours while the app process is running. Amazon browser rendering requires Chromium, installed by the Windows command above or included in the Docker image.

## Capture Meesho and Myntra pages

Some Meesho and Myntra pages deny server-side requests even when they are visible in a normal browser. To import a currently visible product page without a retailer API:

1. In Chrome, open `chrome://extensions`; in Edge, open `edge://extensions`.
2. Enable **Developer mode**, choose **Load unpacked**, and select the `browser-extension` folder.
3. Open the product page on Meesho or Myntra, click the **Price Tracker Capture** extension, and choose **Capture this product**.
4. Sign in to the tracker if needed, select the tracked product, and add the captured listing. Title similarity does not block it; conflicting brand, model, or specifications are still rejected. After deploying, first set the extension's **Tracker website address** to the hosted HTTPS URL.

The extension reads visible page content only after the user clicks it. It does not read cookies, call retailer APIs, or bypass access challenges. A browser capture seeds the listing with the price visible at capture time; automatic 12-hour refresh still depends on the retailer allowing the backend to access that page. If the backend continues to receive 403, later automatic refreshes will fail and require a permitted price source.

## Current supported workflow

- Register/log in and save a per-user notification channel/contact.
- Submit a product URL; product title and available structured attributes are extracted, then a page price or a high-confidence Google Shopping price is recorded when available.
- The product image is taken from the first product page when available, including retailer image metadata and Amazon's main product image.
- Repeated product URLs and duplicate product groups are consolidated per account on startup and when a URL is submitted. A link from a new marketplace is attached to the existing product for confirmation instead of creating another product card; adding a second link from a marketplace already attached to that product is rejected. Title similarity does not automatically reject candidates; conflicting extracted brand, model, or specifications are still rejected.
- Displays actual saved listing prices and price-change history.
- Shows compact image-and-name product cards that open a detail view with prices by platform; the multi-store trend graph is optional.
- Shows previous recorded prices from a button on each marketplace listing. The graph overlays every listing with history using its platform color, connects timestamped observations, and labels date and INR price axes; unconfirmed and rejected links use dashed lines and are labeled.
- Stores a price-history point only when the observed price changes, retaining even ₹1 changes while collapsing consecutive identical readings.
- Marks existing history points by their source; new tracking runs collect prices automatically.
- Provides a manual **Refresh** action and automatic 12-hour refreshes for accepted listings.
- Plots accepted listings in a shared multi-color price chart.
- Links to searches on the supported marketplaces, Google Shopping, and official stores. Store domains appended to a product title are removed from search terms. Select the same product, paste its product URL into the tracker, then confirm or reject the candidate.
- Displays compact marketplace link labels and lets you delete one listing or a whole tracked product; deletion also removes its price history and alerts.
- Shows the source of each latest price observation and no chart until a real price observation exists.

Run the backend tests with:

```powershell
$env:PYTHONPATH = "backend"
py -m unittest discover -s backend/tests
```
