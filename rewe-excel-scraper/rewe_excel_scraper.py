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
    "category": "Product category from the final breadcrumb item when available.",
    "catalog_price_raw": "Raw price field returned by REWE category data; not assumed to be the shelf price.",
    "catalog_price_per_package_unit": "Raw catalog price divided by parsed package size; diagnostic only, not the displayed €/kg price.",
    "package_size": "Parsed package quantity from the listing.",
    "package_unit": "Normalized package unit (g, ml, unit, etc.).",
    "product_url": "Direct REWE product detail URL.",
    "image_url": "Product image URL, when available.",
    "availability": "Availability signal from the category listing.",
    "description": "Product description from structured data or visible product detail text.",
    "ingredients": "Full ingredients declaration when exposed on the product page.",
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
    for category_url in REWE_CATEGORY_URLS:
        category = category_url.rstrip("/").split("/")[-1] or "bonus"
        print(f"\\n[CATALOG] {category}")
        category_rows: list[dict] = []
        try:
            by_id = {}
            for page_url, html in scraper._browser_category_pages(page, category_url):
                for product in scraper.extract(html, page_url, category):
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
        for row in category_rows:
            key = str(row.get("external_id") or row.get("product_url") or row.get("name_original"))
            previous = products_by_id.get(key)
            if previous is None:
                products_by_id[key] = row
            else:
                for field, value in row.items():
                    if previous.get(field) in (None, "", "unknown") and value not in (None, ""):
                        previous[field] = value
        print(f"[CATALOG] Products in category: {len(category_rows)}; unique total: {len(products_by_id)}")
        if limit and len(products_by_id) >= limit:
            break
    products = list(products_by_id.values())
    if limit:
        products = products[:limit]
    print(f"\\n[CATALOG] Unique products collected: {len(products)}")
    return products



SECTION_LABELS = {
    "nutrition": [r"^Nährwerte$"],
    "ingredients": [r"^Zutaten$"],
    "allergens": [r"^Allergene$"],
    "storage_instructions": [r"^Hinweise$", r"^Aufbewahrung$"],
    "article_details": [r"^Artikeldetails$"],
    "contact": [r"^Kontakt$"],
}


def _panel_text_for_trigger(trigger, page) -> str | None:
    """Read only a panel explicitly associated with this trigger; never a nearby unrelated tab."""
    try:
        value = trigger.evaluate("""el => {
            const visible = n => !!(n && n.getClientRects().length &&
                getComputedStyle(n).visibility !== 'hidden' &&
                getComputedStyle(n).display !== 'none');
            const read = n => visible(n) && n.innerText ? n.innerText.trim() : '';
            const control = el.closest('[role="tab"],button,[aria-expanded],summary,[role="button"]') || el;
            const controls = control.getAttribute('aria-controls') || el.getAttribute('aria-controls');
            if (controls) {
                const panel = document.getElementById(controls);
                const text = read(panel);
                if (text) return text;
            }
            const id = control.id || el.id;
            if (id) {
                const panel = document.querySelector(
                    '[aria-labelledby="' + CSS.escape(id) + '"],[data-labelledby="' + CSS.escape(id) + '"]'
                );
                const text = read(panel);
                if (text) return text;
            }
            const details = control.closest('details') || el.closest('details');
            if (details && details.open) {
                const summary = details.querySelector('summary');
                const body = Array.from(details.children).filter(n => n !== summary).map(n => read(n)).filter(Boolean).join(' ');
                if (body) return body;
            }
            // Some REWE accordions use a button followed by its panel as siblings.
            for (const candidate of [control.nextElementSibling, el.nextElementSibling]) {
                const text = read(candidate);
                if (text && candidate !== control && !candidate.contains(control)) return text;
            }
            // Inspect only the trigger's immediate parent, not arbitrary ancestors.
            const parent = control.parentElement;
            if (parent) {
                const siblings = Array.from(parent.children).filter(n => n !== control);
                for (const sibling of siblings) {
                    const panel = sibling.matches('[role="tabpanel"],[data-state="open"],[aria-hidden="false"]')
                        ? sibling : sibling.querySelector('[role="tabpanel"],[data-state="open"],[aria-hidden="false"]');
                    const text = read(panel);
                    if (text) return text;
                }
            }
            return '';
        }""")
        value = clean(value)
        return value[:32700] if value else None
    except Exception:
        return None


def _trigger_is_open(trigger) -> bool:
    try:
        expanded = (trigger.get_attribute("aria-expanded") or "").lower()
        selected = (trigger.get_attribute("aria-selected") or "").lower()
        state = (trigger.get_attribute("data-state") or "").lower()
        cls = (trigger.get_attribute("class") or "").lower()
        return expanded == "true" or selected == "true" or state == "open" or any(
            token in cls.split() for token in ("active", "selected", "is-active")
        )
    except Exception:
        return False


def click_and_read_section(page, patterns: list[str]) -> str | None:
    """Read an already-open tab first; only click closed triggers, then read their own panel."""
    selectors = ['[role="tab"]', '[role="button"]', 'button', 'a', 'summary', '[aria-expanded]']
    candidates = []
    for pattern in patterns:
        regex = re.compile(pattern, re.I)
        for selector in selectors:
            try:
                loc = page.locator(selector).filter(has_text=regex)
                for i in range(min(loc.count(), 8)):
                    candidates.append(loc.nth(i))
            except Exception:
                pass
        try:
            loc = page.get_by_text(regex, exact=True)
            for i in range(min(loc.count(), 8)):
                candidates.append(loc.nth(i))
        except Exception:
            pass

    # De-duplicate locators by their rendered text and prioritize the currently open one.
    seen = set()
    unique = []
    for trigger in candidates:
        try:
            if not trigger.is_visible():
                continue
            label = clean(trigger.inner_text(timeout=500)) or ""
            if not label or len(label) > 120 or not any(re.search(p, label, re.I) for p in patterns):
                continue
            key = (label.lower(), trigger.get_attribute("id"), trigger.get_attribute("aria-controls"))
            if key not in seen:
                seen.add(key)
                unique.append((trigger, label))
        except Exception:
            continue

    for trigger, label in sorted(unique, key=lambda item: not _trigger_is_open(item[0])):
        # Critical: the first panel may be expanded without aria-expanded/selected.
        # Detect its visible associated content before clicking, or the click may close it.
        value = _panel_text_for_trigger(trigger, page)
        if value and value.lower() != label.lower():
            return value
        if not _trigger_is_open(trigger):
            try:
                trigger.click(timeout=2500)
                page.wait_for_timeout(250)
            except Exception:
                continue
            value = _panel_text_for_trigger(trigger, page)
            if value and value.lower() != label.lower():
                return value
    return None


def read_product_sections(page) -> dict:
    """Read REWE's product tabs, starting with the default-open nutrition panel."""
    result = {}

    # REWE normally opens Nährwerte by default. Capture it FIRST and do not click
    # an already-expanded tab, because that would collapse the panel before reading.
    result["nutrition"] = click_and_read_section(page, [r"^Nährwerte$", r"^Nährwertangaben$"])

    result["product_information"] = click_and_read_section(
        page, [r"^Produktinformationen$", r"^Produktinformation$", r"^Produktdetails$",
               r"^Produktbeschreibung$", r"^Produkt$"]
    )
    result["allergens"] = click_and_read_section(page, [r"^Allergene$", r"^Allergenhinweise$"])
    result["ingredients"] = click_and_read_section(page, [r"^Zutaten$"])
    result["storage_instructions"] = click_and_read_section(
        page, [r"^Hinweise$", r"^Aufbewahrung$", r"^Aufbewahrungshinweise$"]
    )
    result["article_details"] = click_and_read_section(page, [r"^Artikeldetails$"])
    result["contact"] = click_and_read_section(page, [r"^Kontakt$"])

    if not result.get("ingredients") or not result.get("allergens"):
        click_and_read_section(page, [r"^Zutaten\s*&\s*Allergene$", r"^Zutaten und Allergene$"])
        if not result.get("ingredients"):
            result["ingredients"] = click_and_read_section(page, [r"^Zutaten$"])
        if not result.get("allergens"):
            result["allergens"] = click_and_read_section(page, [r"^Allergene$", r"^Allergenhinweise$"])

    hints_text = result.get("storage_instructions") or ""
    prep = re.search(
        r"(?:Zubereitung|Verwendung|Anwendung)\s*:?\s*(.+?)(?=(?:Aufbewahrung|Lagerung|Herkunft|Information)\s*:|$)",
        hints_text, re.I
    )
    result["preparation_instructions"] = clean(prep.group(1)) if prep else None

    info = result.get("product_information") or ""
    if info:
        if not result.get("ingredients"):
            m = re.search(r"Zutaten\s*:?\s*(.+?)(?=(?:Allergene|Nährwerte|Hinweise|Artikeldetails|Kontakt)\s*:|$)", info, re.I)
            result["ingredients"] = clean(m.group(1)) if m else None
        if not result.get("allergens"):
            m = re.search(r"(?:Allergene|Allergenhinweise)\s*:?\s*(.+?)(?=(?:Zutaten|Nährwerte|Hinweise|Artikeldetails|Kontakt)\s*:|$)", info, re.I)
            result["allergens"] = clean(m.group(1)) if m else None

    # inner_text() preserves values whether REWE renders nutrition as an HTML table or plain text.
    result["nutrition_format"] = "text_or_table" if result.get("nutrition") else None
    try:
        nutrition_trigger = page.get_by_text(re.compile(r"^Nährwerte$", re.I), exact=True).first
        if nutrition_trigger.count():
            controls = nutrition_trigger.get_attribute("aria-controls")
            if controls:
                panel = page.locator("#" + controls)
                if panel.count():
                    result["nutrition_format"] = "table" if panel.locator("table").count() else "text"
    except Exception:
        pass

    result["breadcrumb_category"] = None
    breadcrumb_selectors = [
        'nav[aria-label*="Breadcrumb" i] a',
        'nav[aria-label*="Brotkrume" i] a',
        '[data-testid*="breadcrumb" i] a',
        'main nav a[href*="/shop/c/"]',
        'main [class*="breadcrumb" i] a',
    ]
    for selector in breadcrumb_selectors:
        try:
            loc = page.locator(selector)
            labels = [clean(loc.nth(i).inner_text(timeout=400)) for i in range(min(loc.count(), 12))]
            labels = [x for x in labels if x]
            if labels:
                result["breadcrumb_category"] = " > ".join(labels)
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
            "description": None, "ingredients": None, "nutrition": None,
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

            required_panels = ("nutrition", "ingredients", "allergens",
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
                "description", "product_information", "ingredients", "nutrition", "nutrition_format", "allergens",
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
