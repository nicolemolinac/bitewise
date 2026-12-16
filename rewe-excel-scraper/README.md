# REWE Full Catalog → Excel Scraper

Standalone REWE export utility that reuses Bitewise's proven 17-category REWE catalog scraper and its HTTP → Playwright delivery fallback. It does not start the Bitewise app or write to its database.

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

Optional postcode and test limit:

```bash
python3 rewe_excel_scraper.py --postcode 13353 --limit 25
```

Use `--limit` only for a test. Omit it for the complete catalog.

## Browser / delivery session

The catalog scraper uses REWE Delivery / Lieferservice and the same browser fallback as Bitewise. If REWE requires consent or postcode selection, complete it in the visible Chrome for Testing window. The default postcode is 13353 (Wedding); change it with `--postcode` if needed.

The product-detail phase uses the same visible Playwright-controlled Chrome session that you authenticate in at startup. Before extracting text, it expands visible product-page controls such as **Mehr anzeigen**, **Mehr lesen** and **Weiterlesen** (without following navigation links). It then visits each product URL sequentially, opens the recognized REWE information panels (including Produktbeschreibung, Nährwerte, Zutaten & Allergene, Inhaltsstoffe, Hinweise, Artikeldetails, Kontakt, Nachhaltigkeit and safety/warning panels) and stores each panel separately. Known variants of the warning-panel heading are mapped to the same raw warning field. Long-form product copy is retained in description_long and product_description_raw; the short text below the product title is retained separately in description / product_subtitle. It never adds products to a basket or checks out.

## Notes

- Previously, Bitewise's catalog export contained approximately 11,969 products across 17 configured categories. The live count may change.
- Product detail fields are extracted from structured data and the individual interactive panels on the product page. Missing fields remain blank; they are not guessed.
- The actual selling price, displayed unit price (€/kg or €/l) and promotion end date are separate columns. The category is taken from the product-page breadcrumb when available.
- A test run with `--limit 25` is recommended before the full catalog.
- A failed product page does not remove that product from the workbook.
- Be considerate of REWE's service: requests are sequential and delayed. The scraper is intended for personal research/export, not high-frequency crawling.
