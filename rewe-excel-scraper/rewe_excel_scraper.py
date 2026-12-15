from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pandas as pd
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
sys.path.insert(0, str(BACKEND))

from app.rewe.scraper import (  # noqa: E402
    REWE_CATEGORY_URLS,
    ReweCatalogScraper,
    _find_chrome_for_testing,
)

OUTPUT = Path(__file__).resolve().parent / "output" / "REWE_FULL_PRODUCT_CATALOG.xlsx"
BROWSER_PROFILE = Path(__file__).resolve().parent / ".browser_profile"
os.environ["REWE_BROWSER_PROFILE"] = str(BROWSER_PROFILE)
DETAIL_DELAY_SECONDS = 0.45

DATA_DICTIONARY = {
    "product_id": "REWE product identifier / SKU extracted from the product URL or structured data.",
    "product_name": "Visible product title from the category listing.",
    "brand": "Brand, when provided by REWE.",
    "category": "REWE category slug from the configured category URL.",
    "price_eur": "Current localized delivery price in EUR.",
    "price_per_unit": "Price divided by parsed package size where available; source value is retained as available.",
    "package_size": "Parsed package quantity from the listing.",
    "package_unit": "Normalized package unit (g, ml, unit, etc.).",
    "product_url": "Direct REWE product detail URL.",
    "image_url": "Product image URL, when available.",
    "availability": "Availability signal from the category listing.",
    "description": "Product description from structured data or visible product detail text.",
    "ingredients": "Full ingredients declaration when exposed on the product page.",
    "nutrition": "Nutrition facts / nutrition table text or structured values.",
    "allergens": "Allergen information when available.",
    "storage_instructions": "Storage and preservation instructions (Aufbewahrung/Lagerung).",
    "preparation_instructions": "Preparation or usage instructions (Zubereitung/Verwendung).",
    "country_of_origin": "Country or origin information.",
    "manufacturer": "Manufacturer, producer or distributor details.",
    "net_quantity": "Net quantity / package contents as shown on the detail page.",
    "product_detail_text": "Visible page text, retained as a fallback for product attributes not mapped to a dedicated field.",
    "detail_status": "success, partial, no_url, or error.",
    "detail_error": "Reason product-detail extraction failed, if applicable.",
}

FIELD_PATTERNS = {
    "ingredients": [r"Zutaten", r"Zutatenverzeichnis", r"Zusammensetzung"],
    "nutrition": [r"Nährwerte", r"Nährwertangaben", r"Durchschnittliche Nährwerte"],
    "allergens": [r"Allergene", r"Kann .* enthalten", r"Spuren von"],
    "storage_instructions": [r"Aufbewahrung", r"Lagerung", r"Aufbewahrungs.? und Verwendungshinweise"],
    "preparation_instructions": [r"Zubereitung", r"Verwendung", r"Verzehrempfehlung"],
    "country_of_origin": [r"Herkunft", r"Ursprungsland", r" Herkunftsland"],
    "manufacturer": [r"Hersteller", r"Inverkehrbringer", r"Vertrieb"],
    "net_quantity": [r"Nettofüllmenge", r"Füllmenge", r" Inhalt"],
}


def clean(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    value = re.sub(r"\s+", " ", str(value)).strip()
    return value or None


def walk_json(value: Any):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from walk_json(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk_json(child)


def product_structured_data(soup: BeautifulSoup) -> dict:
    candidates = []
    for script in soup.select('script[type="application/ld+json"]'):
        raw = script.string or script.get_text(" ", strip=True)
        if not raw:
            continue
        try:
            payload = json.loads(raw)
        except Exception:
            continue
        for node in walk_json(payload):
            node_type = node.get("@type", [])
            types = node_type if isinstance(node_type, list) else [node_type]
            if any(str(t).lower() == "product" for t in types):
                candidates.append(node)
    return candidates[0] if candidates else {}


def section_text(soup: BeautifulSoup, patterns: list[str]) -> str | None:
    """Find a visible label and capture its associated nearby content."""
    regex = re.compile("|".join(patterns), re.I)
    for node in soup.find_all(["dt", "th", "strong", "b", "h2", "h3", "h4", "span", "div", "p", "button"]):
        label = " ".join(node.stripped_strings)
        if not label or len(label) > 140 or not regex.search(label):
            continue
        # Definition-list and table structures are the most reliable.
        if node.name == "dt" and node.find_next_sibling("dd"):
            return clean(node.find_next_sibling("dd").get_text(" ", strip=True))
        if node.name == "th" and node.find_next_sibling("td"):
            return clean(node.find_next_sibling("td").get_text(" ", strip=True))
        parent = node.parent
        if parent:
            candidate = clean(parent.get_text(" ", strip=True))
            if candidate and candidate.lower() != label.lower() and len(candidate) > len(label):
                return candidate[:12000]
        sibling = node.find_next_sibling()
        if sibling:
            candidate = clean(sibling.get_text(" ", strip=True))
            if candidate:
                return candidate[:12000]
    # Fallback: capture text following the label in the page's visible text.
    text = soup.get_text("\n", strip=True)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    for i, line in enumerate(lines):
        if regex.search(line) and len(line) < 160:
            return clean(" ".join(lines[i:i + 8]))[:12000]
    return None


def extract_detail(html: str) -> dict:
    soup = BeautifulSoup(html, "html.parser")
    structured = product_structured_data(soup)
    body = soup.body or soup
    visible_text = clean(body.get_text(" ", strip=True)) or ""
    description = clean(structured.get("description"))
    if not description:
        meta = soup.select_one('meta[name="description"], meta[property="og:description"]')
        description = clean(meta.get("content")) if meta else None

    brand = structured.get("brand")
    if isinstance(brand, dict):
        brand = brand.get("name")

    nutrition = structured.get("nutrition")
    nutrition_text = clean(nutrition)
    if not nutrition_text:
        nutrition_text = section_text(soup, FIELD_PATTERNS["nutrition"])

    details = {
        "description": description,
        "ingredients": clean(structured.get("ingredients")) or section_text(soup, FIELD_PATTERNS["ingredients"]),
        "nutrition": nutrition_text,
        "allergens": section_text(soup, FIELD_PATTERNS["allergens"]),
        "storage_instructions": section_text(soup, FIELD_PATTERNS["storage_instructions"]),
        "preparation_instructions": section_text(soup, FIELD_PATTERNS["preparation_instructions"]),
        "country_of_origin": section_text(soup, FIELD_PATTERNS["country_of_origin"]),
        "manufacturer": clean(structured.get("manufacturer")) or section_text(soup, FIELD_PATTERNS["manufacturer"]),
        "net_quantity": clean(structured.get("weight")) or section_text(soup, FIELD_PATTERNS["net_quantity"]),
        "detail_brand": clean(brand),
        "product_detail_text": visible_text[:32700],
    }
    # Keep full ingredient/nutrition text within Excel's per-cell limit.
    for key in ("description", "ingredients", "nutrition", "allergens",
                "storage_instructions", "preparation_instructions",
                "country_of_origin", "manufacturer", "net_quantity"):
        if details.get(key):
            details[key] = details[key][:32700]
    return details


def login_before_scraping() -> None:
    """Open REWE once and wait for the user to finish login before any scraping."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError("Playwright is required. Install requirements and run playwright install chromium.") from exc

    with sync_playwright() as pw:
        executable = _find_chrome_for_testing(pw)
        if not executable:
            raise RuntimeError("Chrome for Testing was not found. Run: python3 -m playwright install chromium")
        BROWSER_PROFILE.mkdir(parents=True, exist_ok=True)
        context = pw.chromium.launch_persistent_context(
            user_data_dir=str(BROWSER_PROFILE),
            executable_path=executable,
            headless=False,
            locale="de-DE",
            args=["--no-first-run", "--no-default-browser-check", "--no-sandbox",
                  "--disable-dev-shm-usage", "--disable-gpu",
                  "--disable-blink-features=AutomationControlled",
                  "--password-store=basic", "--use-mock-keychain"],
        )
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto("https://www.rewe.de/", wait_until="domcontentloaded", timeout=60000)
            print("\\n[LOGIN] Primero inicia sesión en REWE en la ventana abierta.")
            print("[LOGIN] Completa el código de verificación y configura tu código postal/dirección.")
            print("[LOGIN] No se abrirán categorías ni productos hasta que confirmes aquí.")
            input("[LOGIN] Cuando veas tu cuenta iniciada, vuelve aquí y pulsa ENTER: ")
        finally:
            context.close()


def scrape_catalog(postcode: str, limit: int | None) -> list[dict]:
    scraper = ReweCatalogScraper(delay=0.35, browser_enabled=True)
    products_by_id: dict[str, dict] = {}
    for category_url in REWE_CATEGORY_URLS:
        category = category_url.rstrip("/").split("/")[-1] or "bonus"
        print(f"\n[CATALOG] {category}")
        category_rows: list[dict] = []

        def collect(product: dict, _postcode: str):
            category_rows.append(dict(product))
            return True

        report = scraper.run(collect, postcode, urls=[category_url])
        print(
            f"[CATALOG] status={report.get('status')} "
            f"pages={report.get('pages_processed')} products={len(category_rows)} "
            f"errors={report.get('errors', [])[:1]}"
        )
        for row in category_rows:
            key = str(row.get("external_id") or row.get("product_url") or row.get("name_original"))
            previous = products_by_id.get(key)
            if previous is None:
                products_by_id[key] = row
            else:
                # Preserve the richest row across category overlaps.
                for field, value in row.items():
                    if previous.get(field) in (None, "", "unknown") and value not in (None, ""):
                        previous[field] = value
        if limit and len(products_by_id) >= limit:
            break

    products = list(products_by_id.values())
    if limit:
        products = products[:limit]
    print(f"\n[CATALOG] Unique products collected: {len(products)}")
    return products


def scrape_product_details(products: list[dict]) -> list[dict]:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError("Playwright is required. Install requirements and run playwright install chromium.") from exc

    enriched = []
    with sync_playwright() as pw:
        context = None
        page = None
        try:
            executable = _find_chrome_for_testing(pw)
            if not executable:
                raise RuntimeError("Chrome for Testing was not found. Run: python3 -m playwright install chromium")
            BROWSER_PROFILE.mkdir(parents=True, exist_ok=True)
            context = pw.chromium.launch_persistent_context(
                user_data_dir=str(BROWSER_PROFILE),
                executable_path=executable,
                headless=False,
                locale="de-DE",
                args=["--no-first-run", "--no-default-browser-check", "--no-sandbox",
                      "--disable-dev-shm-usage", "--disable-gpu",
                      "--disable-blink-features=AutomationControlled",
                      "--password-store=basic", "--use-mock-keychain"],
            )
            page = context.pages[0] if context.pages else context.new_page()

            for index, product in enumerate(products, start=1):
                row = dict(product)
                url = row.get("product_url")
                row.update({
                    "description": None, "ingredients": None, "nutrition": None,
                    "allergens": None, "storage_instructions": None,
                    "preparation_instructions": None, "country_of_origin": None,
                    "manufacturer": None, "net_quantity": None,
                    "product_detail_text": None, "detail_status": "no_url",
                    "detail_error": None,
                })
                if not url:
                    enriched.append(row)
                    continue
                try:
                    print(f"[DETAIL {index}/{len(products)}] {row.get('name_original', '')[:65]}")
                    response = page.goto(url, wait_until="domcontentloaded", timeout=45000)
                    if response and response.status >= 400:
                        raise RuntimeError(f"HTTP {response.status}")
                    try:
                        page.wait_for_load_state("networkidle", timeout=5000)
                    except Exception:
                        pass
                    page.wait_for_timeout(400)
                    html = page.content()
                    details = extract_detail(html)
                    for key, value in details.items():
                        if key == "detail_brand":
                            if not row.get("brand"):
                                row["brand"] = value
                        else:
                            row[key] = value
                    found = sum(bool(row.get(k)) for k in (
                        "description", "ingredients", "nutrition", "allergens",
                        "storage_instructions", "preparation_instructions",
                        "country_of_origin", "manufacturer", "net_quantity",
                    ))
                    row["detail_status"] = "success" if found >= 2 else "partial"
                except Exception as exc:
                    row["detail_status"] = "error"
                    row["detail_error"] = str(exc)[:1000]
                    print(f"[DETAIL ERROR] {row['detail_error']}")
                enriched.append(row)
                time.sleep(DETAIL_DELAY_SECONDS)
        finally:
            if page:
                try:
                    page.close()
                except Exception:
                    pass
            if context:
                try:
                    context.close()
                except Exception:
                    pass
    return enriched


def export_excel(products: list[dict]) -> None:
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    rows = []
    for p in products:
        rows.append({
            "product_id": p.get("external_id"),
            "product_name": p.get("name_original"),
            "brand": p.get("brand"),
            "category": p.get("category"),
            "price_eur": p.get("price"),
            "price_per_unit": p.get("price_per_unit"),
            "package_size": p.get("package_size"),
            "package_unit": p.get("package_unit"),
            "product_url": p.get("product_url"),
            "image_url": p.get("image_url"),
            "availability": p.get("availability"),
            **{key: p.get(key) for key in (
                "description", "ingredients", "nutrition", "allergens",
                "storage_instructions", "preparation_instructions",
                "country_of_origin", "manufacturer", "net_quantity",
                "product_detail_text", "detail_status", "detail_error",
            )},
        })
    df = pd.DataFrame(rows)
    category_df = (
        df.groupby("category", dropna=False)
        .agg(products=("product_id", "count"),
             with_price=("price_eur", lambda x: int(x.notna().sum())),
             with_detail=("detail_status", lambda x: int(x.isin(["success", "partial"]).sum())),
             detail_errors=("detail_status", lambda x: int((x == "error").sum())))
        .reset_index()
    ) if not df.empty else pd.DataFrame(columns=["category", "products", "with_price", "with_detail", "detail_errors"])
    qa_df = df[["product_id", "product_name", "category", "product_url", "detail_status", "detail_error"]].copy() if not df.empty else pd.DataFrame()
    dictionary_df = pd.DataFrame(
        [{"column": key, "description": value} for key, value in DATA_DICTIONARY.items()]
    )

    with pd.ExcelWriter(OUTPUT, engine="openpyxl") as writer:
        df.to_excel(writer, sheet_name="All Products", index=False)
        category_df.to_excel(writer, sheet_name="Categories", index=False)
        qa_df.to_excel(writer, sheet_name="Scraping QA", index=False)
        dictionary_df.to_excel(writer, sheet_name="Data Dictionary", index=False)
        for ws in writer.book.worksheets:
            ws.freeze_panes = "A2"
            ws.auto_filter.ref = ws.dimensions
            for column_cells in ws.columns:
                values = [len(str(c.value)) for c in list(column_cells)[:150] if c.value is not None]
                width = min(max(max(values, default=12) + 2, 12), 48)
                ws.column_dimensions[column_cells[0].column_letter].width = width
    print(f"\n[EXCEL] Saved: {OUTPUT}")
    print(f"[EXCEL] Rows: {len(df)}")


def main():
    parser = argparse.ArgumentParser(description="Scrape the full REWE catalog and product detail pages into Excel.")
    parser.add_argument("--postcode", default="13353", help="REWE delivery postcode (default: 13353)")
    parser.add_argument("--limit", type=int, default=None, help="Limit products for a test run; omit for full catalog.")
    args = parser.parse_args()

    login_before_scraping()
    products = scrape_catalog(args.postcode, args.limit)
    if not products:
        raise SystemExit("No REWE products were collected. Check REWE delivery location / browser session.")
    products = scrape_product_details(products)
    export_excel(products)
    counts = Counter(p.get("detail_status", "unknown") for p in products)
    print("[QA] Detail status:", dict(counts))


if __name__ == "__main__":
    main()
