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
    "current_price_eur": "Actual selling price in EUR from the product page; blank if not confidently detected.",
    "price_per_kg_or_liter": "Displayed REWE unit price, separate from the selling price.",
    "promotion_end_date": "End date of an advertised promotion.",
    "article_details": "Text from the interactive Artikeldetails panel.",
    "contact": "Text from the interactive Kontakt panel.",
    "breadcrumb_category": "Full breadcrumb path shown on the product page.",
    "max_order_quantity": "Maximum order quantity shown on the product page.",
    "detail_panels_found": "Count of interactive product information panels successfully extracted.",
    "detail_panels_expected": "Number of expected product information panels.",
    "detail_missing_panels": "Names of required panels not extracted; non-empty means incomplete detail data.",
    "product_information": "Text from the initially expanded product information panel.",
    "product_name": "Visible product title from the category listing.",
    "brand": "Brand, when provided by REWE.",
    "category": "Best available product category; not the generic bonus source bucket.",
    "source_category": "Category URL slug from which the product was collected.",
    "source_categories": "All category source slugs where the product was discovered.",
    "catalog_price_raw": "Raw price field returned by REWE category data; not assumed to be the shelf price.",
    "catalog_price_per_package_unit": "Raw catalog price divided by parsed package size; diagnostic only, not the displayed €/kg price.",
    "package_size": "Parsed package quantity from the listing.",
    "package_unit": "Normalized package unit (g, ml, unit, etc.).",
    "product_url": "Direct REWE product detail URL.",
    "image_url": "Product image URL, when available.",
    "availability": "Availability signal from the category listing.",
    "description": "Product description from structured data or visible product detail text.",
    "ingredients_allergens_raw": "Complete original text from REWE's combined Zutaten & Allergene section.",
    "ingredients": "Ingredients declaration parsed from the combined Zutaten & Allergene section; raw text is preserved separately.",
    "nutrition": "Nutrition facts preserved as extracted from REWE, whether displayed as a table or plain text.",
    "nutrition_format": "Observed rendering format of the REWE nutrition panel (table, text, or text_or_table).",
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


def open_rewe_session(pw):
    """Launch one persistent browser and keep it alive for the entire scraping run."""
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
    page.goto("https://www.rewe.de/", wait_until="domcontentloaded", timeout=60000)
    print("\\n[LOGIN] Inicia sesión en REWE y completa cualquier código de verificación.")
    print("[LOGIN] Configura/confirmar dirección y código postal si REWE lo solicita.")
    input("[LOGIN] Cuando tu cuenta esté iniciada, vuelve aquí y pulsa ENTER: ")
    print("[LOGIN] Continuamos usando ESTA MISMA ventana y sesión. No se cerrará entre etapas.")
    return context, page


def scrape_catalog(postcode: str, limit: int | None, page) -> list[dict]:
    """Collect category pages using the already-authenticated browser page."""
    scraper = ReweCatalogScraper(delay=0.35, browser_enabled=False)
    products_by_id: dict[str, dict] = {}
    scraper._set_delivery_location(page, postcode)
    for category_index, category_url in enumerate(REWE_CATEGORY_URLS):
        category = category_url.rstrip("/").split("/")[-1] or "bonus"
        print(f"\\n[CATALOG] {category}")
        category_rows: list[dict] = []
        try:
            by_id = {}
            for page_url, html in scraper._browser_category_pages(page, category_url):
                soup = BeautifulSoup(html, "html.parser")
                product_link_count = len({
                    a.get("href", "").split("#")[0]
                    for a in soup.select('a[href*="/shop/p/"]')
                    if a.get("href")
                })
                extracted_page = scraper.extract(html, page_url, category)
                print(f"[CATALOG PAGE] {page_url} | product links: {product_link_count} | extracted: {len(extracted_page)}")
                for product in extracted_page:
                    current = by_id.get(product["external_id"])
                    if current is None or (
                        (not current.get("product_url") and product.get("product_url"))
                        or (current.get("price") is None and product.get("price") is not None)
                    ):
                        by_id[product["external_id"]] = product
            category_rows = list(by_id.values())
            if not category_rows:
                print("[CATALOG WARNING] No se encontraron productos en esta categoría.")
        except Exception as exc:
            print(f"[CATALOG ERROR] {category}: {str(exc)[:300]}")
        if limit:
            # Test mode: take as many products as needed from the current category,
            # prioritizing the first configured source (bonus), then stop as soon
            # as the requested number of unique products has been collected.
            remaining_slots = max(0, limit - len(products_by_id))
            category_rows = category_rows[:remaining_slots]

        for row in category_rows:
            row["source_category"] = category
            row["source_categories"] = [category]
            key = str(row.get("external_id") or row.get("product_url") or row.get("name_original"))
            previous = products_by_id.get(key)
            if previous is None:
                products_by_id[key] = row
            else:
                sources = previous.setdefault("source_categories", [])
                if category not in sources:
                    sources.append(category)
                for field, value in row.items():
                    if previous.get(field) in (None, "", "unknown") and value not in (None, ""):
                        previous[field] = value
        print(f"[CATALOG] Products in category: {len(category_rows)}; unique total: {len(products_by_id)}")
        if limit and len(products_by_id) < limit and category_index == 0:
            print("[CATALOG DEBUG] The first source category did not provide enough unique products; checking the next category only to fill the remaining test slots.")
        if limit and len(products_by_id) >= limit:
            break
    products = list(products_by_id.values())
    if limit:
        products = products[:limit]
    print(f"\\n[CATALOG] Unique products collected: {len(products)}")
    return products



REWE_TAB_LABELS = [
    "Produktbeschreibung", "Nährwerte", "Zutaten & Allergene",
    "Hinweise", "Artikeldetails", "Kontakt",
]


def _main_text(page) -> str:
    try:
        return page.locator("main").inner_text(timeout=3000)
    except Exception:
        return page.locator("body").inner_text(timeout=3000)


def _panel_content_after_tabs(text: str) -> str | None:
    """REWE renders the tab navigation before the currently selected panel."""
    normalized = text.replace("\r", "")
    matches = list(re.finditer(r"(?m)^\s*Kontakt\s*$", normalized))
    if matches:
        content = normalized[matches[-1].end():]
    else:
        marker = re.search(
            r"Produktbeschreibung[\s\S]{0,500}?Nährwerte[\s\S]{0,500}?"
            r"Zutaten\s*&\s*Allergene[\s\S]{0,500}?Hinweise[\s\S]{0,300}?"
            r"Artikeldetails[\s\S]{0,300}?Kontakt",
            normalized, re.I,
        )
        content = normalized[marker.end():] if marker else ""
    content = re.split(
        r"Maximale Bestellmenge\s*:?\s*\d+\s*(?:Stück|Stk\.?)?|"
        r"Das Produktdesign kann von der Abbildung abweichen",
        content, maxsplit=1, flags=re.I,
    )[0]
    content = clean(content)
    return content[:32700] if content else None


def _click_rewe_tab(page, label: str) -> bool:
    """Click the exact REWE tab label, avoiding broad parent-card text matches."""
    candidates = []
    for role in ("tab", "button"):
        try:
            loc = page.get_by_role(role, name=label, exact=True)
            for i in range(min(loc.count(), 4)):
                candidates.append(loc.nth(i))
        except Exception:
            pass
    try:
        loc = page.get_by_text(label, exact=True)
        for i in range(min(loc.count(), 8)):
            candidates.append(loc.nth(i))
    except Exception:
        pass
    seen = set()
    for candidate in candidates:
        try:
            if not candidate.is_visible():
                continue
            txt = clean(candidate.inner_text(timeout=500))
            if txt != label:
                continue
            ident = (candidate.get_attribute("id"), candidate.get_attribute("aria-controls"), txt)
            if ident in seen:
                continue
            seen.add(ident)
            candidate.click(timeout=3000)
            page.wait_for_timeout(350)
            return True
        except Exception:
            continue
    return False


def _read_rewe_tab(page, label: str, click: bool = True) -> str | None:
    if click:
        _click_rewe_tab(page, label)
    return _panel_content_after_tabs(_main_text(page))


def _parse_ingredients_and_allergens(raw: str | None) -> tuple[str | None, str | None]:
    if not raw:
        return None, None
    text = clean(raw) or ""
    ingredients_match = re.search(
        r"Zutaten\s*:\s*(.+?)(?=(?:Allergene|Allergenhinweise|Kann Spuren|Spuren von)\s*:|$)",
        text, re.I,
    )
    allergen_parts = re.findall(
        r"(?:Allergene|Allergenhinweise|Kann Spuren von|Kann .*? enthalten|Spuren von)\s*:?\s*([^.;]+)",
        text, re.I,
    )
    ingredients = clean(ingredients_match.group(1)) if ingredients_match else text
    allergens = clean(" ".join(allergen_parts)) if allergen_parts else None
    return ingredients, allergens


def read_product_sections(page) -> dict:
    """Extract the actual REWE sections, preserving the original panel text."""
    result = {}
    initial_text = _main_text(page)
    initial_lines = [line.strip() for line in initial_text.splitlines() if line.strip()]
    article_number = re.search(r"Artikelnummer\s*:?\s*([A-Za-z0-9-]+)", initial_text, re.I)
    result["product_information"] = f"Artikelnummer {article_number.group(1)}" if article_number else None
    # The short subtitle beneath the product title is part of Produktbeschreibung.
    if len(initial_lines) >= 2:
        subtitle = initial_lines[1]
        if subtitle.lower() not in {"produktbeschreibung", "marke"} and not re.match(r"Artikelnummer", subtitle, re.I):
            result["description"] = subtitle[:3000]

    # Nährwerte is expanded by default; read it before clicking anything else.
    result["nutrition"] = _read_rewe_tab(page, "Nährwerte", click=False)

    # Zutaten & Allergene is ONE REWE section, not two separate tabs.
    raw_ingredients = _read_rewe_tab(page, "Zutaten & Allergene", click=True)
    result["ingredients_allergens_raw"] = raw_ingredients
    result["ingredients"], result["allergens"] = _parse_ingredients_and_allergens(raw_ingredients)

    result["storage_instructions"] = _read_rewe_tab(page, "Hinweise", click=True)
    result["article_details"] = _read_rewe_tab(page, "Artikeldetails", click=True)
    result["contact"] = _read_rewe_tab(page, "Kontakt", click=True)

    result["nutrition_format"] = "text_or_table" if result.get("nutrition") else None
    try:
        if result.get("nutrition"):
            result["nutrition_format"] = "table" if page.locator("main table:visible").count() else "text"
    except Exception:
        pass

    result["breadcrumb_category"] = None
    for selector in (
        'nav[aria-label*="Breadcrumb" i]',
        'nav[aria-label*="Brotkrume" i]',
        '[data-testid*="breadcrumb" i]',
        'main nav',
        'main [class*="breadcrumb" i]',
    ):
        try:
            loc = page.locator(selector)
            labels = []
            for i in range(min(loc.count(), 8)):
                labels.extend([clean(x) for x in loc.nth(i).locator("a").all_inner_texts()])
            labels = [x for x in labels if x]
            if labels:
                result["breadcrumb_category"] = " > ".join(dict.fromkeys(labels))
                break
        except Exception:
            continue
    return result

def extract_price_signals(page) -> dict:
    """Separate shelf price from unit price; never label €/kg as the package selling price."""
    result = {
        "current_price_eur": None, "price_per_kg_or_liter": None,
        "price_unit": None, "promotion_end_date": None,
    }
    try:
        html = page.content()
        soup = BeautifulSoup(html, "html.parser")
        structured = product_structured_data(soup)
        offers = structured.get("offers") or {}
        if isinstance(offers, list):
            offers = offers[0] if offers else {}
        if isinstance(offers, dict) and offers.get("price") is not None:
            candidate_price = float(str(offers["price"]).replace(",", "."))
            if candidate_price > 0:
                result["current_price_eur"] = candidate_price
        if result["current_price_eur"] is None:
            meta = soup.select_one('meta[itemprop="price"], meta[property="product:price:amount"]')
            if meta and meta.get("content"):
                candidate_price = float(meta["content"].replace(",", "."))
                if candidate_price > 0:
                    result["current_price_eur"] = candidate_price
    except Exception:
        pass

    try:
        text = page.locator("body").inner_text(timeout=4000)
    except Exception:
        return result

    # Handles both "1 kg = 5,31 €" and "5,31 €/kg".
    unit_patterns = [
        r"1\s*(kg|l)\s*=\s*(\d+[,.]\d{2})\s*€",
        r"(\d+[,.]\d{2})\s*€\s*/\s*(kg|l|100\s*g|100\s*ml)",
        r"(\d+[,.]\d{2})\s*€\s*(?:pro|je)\s*(kg|l)",
    ]
    for pattern in unit_patterns:
        m = re.search(pattern, text, re.I)
        if m:
            if pattern.startswith("1"):
                result["price_unit"] = m.group(1).lower()
                result["price_per_kg_or_liter"] = float(m.group(2).replace(",", "."))
            else:
                result["price_per_kg_or_liter"] = float(m.group(1).replace(",", "."))
                result["price_unit"] = m.group(2).lower().replace(" ", "")
            break

    if result["current_price_eur"] is None:
        try:
            header = page.locator("main").inner_text(timeout=1500)[:1800]
        except Exception:
            header = text[:1800]
        for m in re.finditer(r"(?<!\d)(\d+[,.]\d{2})\s*€", header):
            context = header[max(0, m.start()-45):m.end()+45]
            if re.search(r"(?:1\s*(?:kg|l)\s*=|/\s*(?:kg|l)|(?:pro|je)\s*(?:kg|l))", context, re.I):
                continue
            result["current_price_eur"] = float(m.group(1).replace(",", "."))
            break

    promo = re.search(r"(?:Angebot|Im Angebot)\s+bis\s+(\d{1,2}\.\d{1,2}\.\d{4})", text, re.I)
    result["promotion_end_date"] = promo.group(1) if promo else None
    return result


def scrape_product_details(products: list[dict], page) -> list[dict]:
    enriched = []
    for index, product in enumerate(products, start=1):
        row = dict(product)
        url = row.get("product_url")
        row.update({
            "description": None, "ingredients": None, "ingredients_allergens_raw": None, "nutrition": None,
            "allergens": None, "storage_instructions": None,
            "preparation_instructions": None, "country_of_origin": None,
            "manufacturer": None, "net_quantity": None,
            "article_details": None, "contact": None, "breadcrumb_category": None,
            "nutrition_format": None,
            "current_price_eur": None, "price_per_kg_or_liter": None,
            "price_unit": None, "promotion_end_date": None,
            "product_detail_text": None, "detail_status": "no_url",
            "detail_error": None, "detail_missing_panels": None,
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
            page.wait_for_timeout(500)

            html = page.content()
            details = extract_detail(html)
            # Do not use global page-text heuristics for fields that REWE exposes in tabs:
            # that was the source of the duplicated/mixed values in the first Excel export.
            for field in ("ingredients", "nutrition", "allergens", "storage_instructions",
                          "preparation_instructions", "manufacturer"):
                details[field] = None
            details["product_detail_text"] = None
            interactive = read_product_sections(page)
            prices = extract_price_signals(page)

            for key, value in details.items():
                if key == "detail_brand":
                    if not row.get("brand"):
                        row["brand"] = value
                else:
                    row[key] = value

            # Interactive REWE panels are authoritative and replace the old global-text guesses.
            for key, value in interactive.items():
                if value:
                    row[key] = value
            row.update({key: value for key, value in prices.items() if value is not None})

            contact_text = interactive.get("contact") or ""
            manufacturer_match = re.search(r"([A-ZÄÖÜ][^,\n]{2,100}(?:GmbH|AG|KG|SE|OHG))", contact_text)
            if manufacturer_match:
                row["manufacturer"] = manufacturer_match.group(1).strip()
            hints_text = interactive.get("storage_instructions") or ""
            origin_match = re.search(r"(?:Herkunft|Ursprungsland|Hergestellt in)\s*:?\s*([^.;\n]+)", hints_text, re.I)
            if origin_match:
                row["country_of_origin"] = origin_match.group(1).strip()
            try:
                page_text = page.locator("main").inner_text(timeout=1500)
                max_qty = re.search(r"(?:maximal|max\.? Menge|höchstens)\s*(\d+)\s*(?:Stück|Stk\.?|Packungen)?", page_text, re.I)
                row["max_order_quantity"] = int(max_qty.group(1)) if max_qty else None
                if re.search(r"ausverkauft|nicht verfügbar|derzeit nicht lieferbar", page_text, re.I):
                    row["availability"] = "unavailable"
                elif re.search(r"In den Warenkorb|Warenkorb hinzufügen", page_text, re.I):
                    row["availability"] = "available"
            except Exception:
                pass

            # Use the final breadcrumb item as the actual product category.
            if row.get("breadcrumb_category"):
                crumbs = [part.strip() for part in re.split(r"\s*(?:>|›|/)\s*", row["breadcrumb_category"]) if part.strip()]
                row["category"] = crumbs[-1] if crumbs else None
            elif str(row.get("category") or "").strip().lower() == "bonus":
                # "bonus" is the source listing bucket, not a meaningful product category.
                row["category"] = None

            # Parse the full product description from the product header if JSON-LD/meta is generic.
            if not row.get("description"):
                try:
                    row["description"] = clean(page.locator("main").inner_text(timeout=1500)[:2500])
                except Exception:
                    pass

            required_panels = ("description", "nutrition", "ingredients_allergens_raw",
                               "storage_instructions", "article_details", "contact")
            found = sum(bool(row.get(k)) for k in required_panels)
            row["detail_status"] = "success" if found == len(required_panels) else "partial"
            row["detail_panels_found"] = found
            row["detail_panels_expected"] = len(required_panels)
            missing = [k for k in required_panels if not row.get(k)]
            row["detail_missing_panels"] = ", ".join(missing) if missing else None
        except Exception as exc:
            row["detail_status"] = "error"
            row["detail_error"] = str(exc)[:1000]
            print(f"[DETAIL ERROR] {row['detail_error']}")
        enriched.append(row)
        time.sleep(DETAIL_DELAY_SECONDS)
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
            "source_category": p.get("source_category") or p.get("category"),
            "source_categories": ", ".join(p.get("source_categories") or []),
            "breadcrumb_category": p.get("breadcrumb_category"),
            "catalog_price_raw": p.get("price"),
            "catalog_price_per_package_unit": p.get("price_per_unit"),
            "current_price_eur": p.get("current_price_eur"),
            "price_per_kg_or_liter": p.get("price_per_kg_or_liter"),
            "price_unit": p.get("price_unit"),
            "promotion_end_date": p.get("promotion_end_date"),
            "package_size": p.get("package_size"),
            "package_unit": p.get("package_unit"),
            "product_url": p.get("product_url"),
            "image_url": p.get("image_url"),
            "availability": p.get("availability"),
            "max_order_quantity": p.get("max_order_quantity"),
            **{key: p.get(key) for key in (
                "description", "product_information", "ingredients_allergens_raw", "ingredients", "nutrition", "nutrition_format", "allergens",
                "storage_instructions", "preparation_instructions", "article_details", "contact",
                "country_of_origin", "manufacturer", "net_quantity",
                "product_detail_text", "detail_status", "detail_error", "detail_panels_found", "detail_panels_expected", "detail_missing_panels",
            )},
        })
    df = pd.DataFrame(rows)
    category_df = (
        df.groupby("category", dropna=False)
        .agg(products=("product_id", "count"),
             with_price=("current_price_eur", lambda x: int(x.notna().sum())),
             with_detail=("detail_status", lambda x: int(x.isin(["success", "partial"]).sum())),
             detail_errors=("detail_status", lambda x: int((x == "error").sum())))
        .reset_index()
    ) if not df.empty else pd.DataFrame(columns=["category", "products", "with_price", "with_detail", "detail_errors"])
    qa_columns = ["product_id", "product_name", "category", "product_url", "detail_status",
                  "detail_panels_found", "detail_panels_expected", "detail_missing_panels", "detail_error"]
    qa_df = df[[c for c in qa_columns if c in df.columns]].copy() if not df.empty else pd.DataFrame()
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

    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError("Playwright is required. Install requirements and run playwright install chromium.") from exc

    # One Playwright process, one persistent context and one page from login through final product.
    with sync_playwright() as pw:
        context, page = open_rewe_session(pw)
        try:
            products = scrape_catalog(args.postcode, args.limit, page)
            if not products:
                raise SystemExit("No REWE products were collected. Check the logged-in delivery location.")
            products = scrape_product_details(products, page)
            export_excel(products)
            counts = Counter(p.get("detail_status", "unknown") for p in products)
            print("[QA] Detail status:", dict(counts))
        finally:
            context.close()


if __name__ == "__main__":
    main()
