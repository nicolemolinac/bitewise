# REWE Full Catalog → Excel Scraper

Standalone REWE export utility that reuses Bitewise's REWE catalog scraper. It does not start the Bitewise app or write to its database.

## Output

Creates `output/REWE_FULL_PRODUCT_CATALOG.xlsx` with:
- **All Products** — one row per unique product, catalog fields plus product-detail fields.
- **Categories** — counts by REWE category.
- **Scraping QA** — product-detail success/failure status and errors.
- **Data Dictionary** — field definitions.

## macOS setup

From the repository root:

```bash
cd rewe-excel-scraper
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python3 -m playwright install chromium
```

The script imports the existing catalog implementation from `../backend/app/rewe/scraper.py`, so keep the `backend` folder from this repository alongside this folder.

Run the full catalog and product-detail scrape:

```bash
python3 rewe_excel_scraper.py
```

Optional postcode, test limit and number of product tabs:

```bash
python3 rewe_excel_scraper.py --postcode 13353 --limit 25 --workers 5
```

The detail phase supports 1–15 tabs in one visible Chrome session. The default is 15. Each tab navigates to a different product using the same browser context, cookies, postcode and logged-in session. Navigation starts across the batch before extraction begins, allowing page loads to overlap without launching separate/headless browsers. If REWE starts throttling requests, reduce the number of tabs (for example, `--workers 5`).

Use `--limit` only for a test. Omit it for the complete catalog.

## Resume and progress

- The standalone scraper stores the full catalog and each completed product detail in `output/REWE_FULL_PRODUCT_CATALOG_progress.sqlite3`.
- Every product is committed to SQLite as soon as its detail extraction finishes. The Excel workbook is refreshed every 100 completed products and once again at the end.
- If the run is interrupted, run the same command again. It reuses the saved catalog, skips successful/partial products and retries products that previously failed.
- The SQLite progress database is local and should not be deleted until the full export is complete.
- To intentionally discard progress and start a completely new run, use `--reset-progress`. Do not use this flag to resume.

## Browser / delivery session

The catalog and detail phases use the same visible Chrome for Testing session. If REWE requires consent, login or postcode selection, complete it in that window. The default postcode is 13353 (Wedding); change it with `--postcode` if needed.

The detail phase creates up to 15 tabs inside that same Chrome context. It does not export cookies to a separate storage-state file and does not launch isolated headless worker browsers. To reduce unnecessary page interactions, the detail phase focuses on nutrition, ingredients/allergens, Inhaltsstoffe and usage/storage hints; product descriptions, contact details, sustainability and warnings are intentionally skipped. It never adds products to a basket or checks out.

## Notes

- Previously, Bitewise's catalog export contained approximately 11,969 products across 17 configured categories. The live count may change.
- Product detail fields are extracted from structured data and the individual interactive panels on the product page. Missing fields remain blank; they are not guessed.
- The actual selling price, displayed unit price (€/kg or €/l) and promotion end date are separate columns.
- A failed product page does not remove that product from the workbook.
- Parallelism is configurable because too many simultaneous REWE requests can trigger throttling or increase failures. Use a moderate number of tabs and avoid high-frequency crawling.
