from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import sqlite3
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
    ReweCatalogScraper,
    _find_chrome_for_testing,
)

# Initial full-catalog sources supplied by the user. The REWE master listing
# (/shop/productList) is intentionally excluded from this first extraction.
CATEGORY_LABELS = {
    "obst-gemuese": "Obst & Gemüse",
    "fleisch-wurst-fisch": "Fleisch, Wurst & Fisch",
    "kaese-eier-molkerei": "Käse, Eier & Molkerei",
    "tiefkuehlkost": "Tiefkühlkost",
    "backwaren-cerealien-aufstriche": "Backwaren, Cerealien & Aufstriche",
    "kochen-backen": "Kochen & Backen",
    "oele-sossen-gewuerze": "Öle, Soßen & Gewürze",
    "fertiggerichte-konserven": "Fertiggerichte & Konserven",
    "suesses-salziges": "Süßes & Salziges",
    "kaffee-tee-kakao": "Kaffee, Tee & Kakao",
    "getraenke-genussmittel": "Getränke & Genussmittel",
    "drogerie-gesundheit": "Drogerie & Gesundheit",
    "baby-kind": "Baby & Kind",
    "tierbedarf": "Tierbedarf",
    "kueche-haushalt": "Küche & Haushalt",
    "haus-freizeit": "Haus & Freizeit",
}

REWE_CATEGORY_URLS = [
    "https://www.rewe.de/shop/c/obst-gemuese/",
    "https://www.rewe.de/shop/c/fleisch-wurst-fisch/",
    "https://www.rewe.de/shop/c/kaese-eier-molkerei/",
    "https://www.rewe.de/shop/c/tiefkuehlkost/",
    "https://www.rewe.de/shop/c/backwaren-cerealien-aufstriche/",
    "https://www.rewe.de/shop/c/kochen-backen/",
    "https://www.rewe.de/shop/c/oele-sossen-gewuerze/",
    "https://www.rewe.de/shop/c/fertiggerichte-konserven/",
    "https://www.rewe.de/shop/c/suesses-salziges/",
    "https://www.rewe.de/shop/c/kaffee-tee-kakao/",
    "https://www.rewe.de/shop/c/getraenke-genussmittel/",
    "https://www.rewe.de/shop/c/drogerie-gesundheit/",
    "https://www.rewe.de/shop/c/baby-kind/",
    "https://www.rewe.de/shop/c/tierbedarf/",
    "https://www.rewe.de/shop/c/kueche-haushalt/",
    "https://www.rewe.de/shop/c/haus-freizeit/",
]

OUTPUT = Path(__file__).resolve().parent / "output" / "REWE_FULL_PRODUCT_CATALOG.xlsx"
PROGRESS_DB = Path(__file__).resolve().parent / "output" / "REWE_FULL_PRODUCT_CATALOG_progress.sqlite3"
BROWSER_PROFILE = Path(__file__).resolve().parent / ".browser_profile_clean"
DETAIL_WORKERS_DEFAULT = 10
os.environ["REWE_BROWSER_PROFILE"] = str(BROWSER_PROFILE)
DETAIL_DELAY_SECONDS = 0.45

DATA_DICTIONARY = {
    "product_id": "REWE product identifier / SKU extracted from the product URL or structured data.",
    "current_price_eur": "Actual selling price in EUR from the product page; blank if unavailable. Zero is never a valid fallback.",
    "price_per_kg_or_liter": "Displayed REWE unit price, separate from the selling price.",
    "promotion_end_date": "End date of an advertised promotion.",
    "article_details": "Original content from the Artikeldetails section, including product attributes.",
    "contact": "Original contact name and address from the Kontakt section.",
    "breadcrumb_category": "Most specific breadcrumb category shown on the product page.",
    "category_path": "Complete product breadcrumb hierarchy, excluding Shop Startseite.",
    "product_subtitle": "Short descriptive subtitle displayed directly below the product title.",
    "max_order_quantity": "Maximum order quantity shown on the product page.",
    "detail_panels_found": "Number of product information panels successfully captured.",
    "detail_panels_expected": "Number of product information panels detected or opened on the page.",
    "detail_missing_panels": "Sections present on the page but not successfully read; absent sections are not errors.",
    "sustainability": "Original content from the Nachhaltigkeit section, when present.",
    "warnings_raw": "Original safety and warning text shown on the product page, when present.",
    "drained_weight": "Drained weight (Abtropfgewicht), when declared separately from net quantity.",
    "product_information": "REWE article number shown in Produktbeschreibung.",
    "product_name": "Visible product title from the category listing.",
    "brand": "Brand, when provided by REWE.",
    "category": "Top-level REWE category assigned from the category URL where the product was discovered.",
    "source_category": "Category URL slug from which the product was collected.",
    "source_categories": "All category source slugs where the product was discovered.",
    "catalog_price_raw": "Raw listing price signal; may be the unit price and must not be interpreted as package selling price without validation.",
    "catalog_price_per_package_unit": "Reserved field; left blank unless REWE explicitly supplies a package price distinct from €/kg or €/l.",
    "package_size": "Parsed package quantity from the listing.",
    "package_unit": "Normalized package unit (g, ml, unit, etc.).",
    "product_url": "Direct REWE product detail URL.",
    "image_url": "Product image URL, when available.",
    "availability": "Availability signal from the category listing.",
    "description": "Short visible product subtitle from the REWE product page.",
    "description_long": "Long-form product description and marketing copy from Produktbeschreibung.",
    "product_description_raw": "Raw Produktbeschreibung section, including the REWE article number.",
    "all_panels_raw": "JSON object with the original title and extracted text of every product information panel found on the page.",
    "inhaltsstoffe_raw": "Original content from the separate Inhaltsstoffe panel, when present.",
    "nutrition_raw": "Original rendered Nährwerte section text.",
    "hints_raw": "Original Hinweise section, including storage and preparation instructions.",
    "ingredients_allergens_raw": "Complete original text from REWE's combined Zutaten & Allergene section.",
    "ingredients": "Ingredients declaration parsed from the combined Zutaten & Allergene section; raw text is preserved separately.",
    "nutrition": "Nutrition facts preserved as extracted from REWE, whether displayed as a table or plain text.",
    "nutrition_format": "Observed rendering format of the REWE nutrition panel (table, text, or text_or_table).",
    "allergens": "Declared EU allergen categories and REWE precautionary trace statements; original source text is preserved separately.",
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

def _is_generic_rewe_description(value: str | None) -> bool:
    """Reject site-wide SEO copy that is not a product-specific description."""
    text = clean(value)
    if not text:
        return True
    generic_patterns = (
        r"im Online-Supermarkt",
        r"Jetzt bei REWE bestellen",
        r"Lieferung zum Wunschtermin",
        r"\b7\s*[-–]\s*22\s*Uhr\b",
        r"Gratis-Lieferung für Neukunden",
        r"Frische garantiert",
    )
    return any(re.search(pattern, text, re.I) for pattern in generic_patterns)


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
    if _is_generic_rewe_description(description):
        description = None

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
    """Collect all category pages; in test mode sample across categories."""
    scraper = ReweCatalogScraper(delay=0.35, browser_enabled=False)
    products_by_id: dict[str, dict] = {}
    scraper._set_delivery_location(page, postcode)

    total_categories = len(REWE_CATEGORY_URLS)
    print(f"[CATALOG] Configured category sources: {total_categories}")

    for category_index, category_url in enumerate(REWE_CATEGORY_URLS):
        category = category_url.rstrip("/").split("/")[-1]
        print(f"\\n[CATALOG] {category}")

        # Distribute a 20-product test across the category sources rather than
        # taking the first 20 products from the first category.
        category_target = None
        if limit:
            remaining_categories = max(1, total_categories - category_index)
            remaining_slots = max(0, limit - len(products_by_id))
            category_target = max(1, (remaining_slots + remaining_categories - 1) // remaining_categories)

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

                # In test mode, only collect enough products from this category
                # to meet its allocated share. Full mode still traverses every page.
                if category_target and len(by_id) >= category_target:
                    break

            category_rows = list(by_id.values())
            if not category_rows:
                print("[CATALOG WARNING] No se encontraron productos en esta categoría.")
        except Exception as exc:
            print(f"[CATALOG ERROR] {category}: {str(exc)[:300]}")
            category_rows = []

        if category_target:
            category_rows = category_rows[:category_target]

        for row in category_rows:
            row["source_category"] = category
            row["source_categories"] = [category]
            row["category"] = CATEGORY_LABELS.get(category, category.replace("-", " ").title())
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

        print(f"[CATALOG] Selected from category: {len(category_rows)}; unique total: {len(products_by_id)}")
        if limit and len(products_by_id) >= limit:
            break

    products = list(products_by_id.values())
    if limit:
        products = products[:limit]
    print(f"\\n[CATALOG] Unique products collected: {len(products)}")
    return products


# Keep only product data that is useful for the Excel analysis.
# Descriptions, contact details, sustainability and warnings are intentionally skipped
# to reduce page interactions and total scraping time.
REWE_TAB_LABELS = ["Nährwerte", "Zutaten & Allergene", "Inhaltsstoffe", "Hinweise"]


def _strip_global_footer(value: str | None) -> str | None:
    """Remove REWE site-wide footer/navigation accidentally rendered inside main."""
    text = clean(value)
    if not text:
        return None
    for marker in (r"\bHilfe\s*&\s*Sonstiges\b",
                   r"\bDas\s+Unternehmen\s+Karriere\s+Ausbildung\b",
                   r"\bREWE\s+To\s+Go\b",
                   r"\bDatenschutz\s+Impressum\b"):
        match = re.search(marker, text, re.I)
        if match:
            text = text[:match.start()].strip()
    return clean(text)


def _main_text(page) -> str:
    """Return product main content, excluding global navigation and footer."""
    try:
        value = page.locator("main").inner_text(timeout=5000)
    except Exception:
        value = page.locator("body").inner_text(timeout=5000)
    return _strip_global_footer(value) or ""


def _expand_rewe_show_more(page, max_clicks: int = 12) -> int:
    """Expand product-page text hidden behind REWE's 'Mehr anzeigen' controls."""
    labels = re.compile(
        r"\b(?:mehr\s*(?:anzeigen|lesen)|weiterlesen|show\s*more|read\s*more)\b",
        re.I,
    )
    expanded = 0
    selectors = ("main button", 'main [role="button"]', "main summary")
    for _ in range(max_clicks):
        clicked = False
        for selector in selectors:
            try:
                controls = page.locator(selector)
                count = min(controls.count(), 30)
            except Exception:
                continue
            for index in range(count):
                control = controls.nth(index)
                try:
                    if not control.is_visible():
                        continue
                    label = clean(control.inner_text(timeout=500))
                    label = label or clean(control.get_attribute("aria-label"))
                    if not label or not labels.search(label):
                        continue
                    safe = control.evaluate(
                        """el => !el.closest('a[href]') &&
                        (el.matches('button,[role="button"],summary') ||
                         !!el.closest('button,[role="button"],summary'))"""
                    )
                    if not safe:
                        continue
                    control.click(timeout=2000)
                    page.wait_for_timeout(150)
                    expanded += 1
                    clicked = True
                    break
                except Exception:
                    continue
            if clicked:
                break
        if not clicked:
            break
    return expanded


def _line_index(lines: list[str], pattern: str, start: int = 0) -> int:
    regex = re.compile(pattern, re.I)
    for index in range(max(0, start), len(lines)):
        if regex.fullmatch(lines[index].strip()):
            return index
    return -1


REWE_TAB_ALIASES = {
    "Gefahren- / Warnhinweise": (
        "Gefahren- / Warnhinweise",
        "Gefahren-/Warnhinweise",
        "Gefahren- und Warnhinweise",
        "Gefahrenhinweise",
        "Warnhinweise",
        "Sicherheitshinweise",
    ),
}


def _canonical_rewe_tab_label(value: str) -> str | None:
    normalized = re.sub(r"\s+", " ", value).strip().rstrip(":").casefold()
    for label in REWE_TAB_LABELS:
        aliases = REWE_TAB_ALIASES.get(label, (label,))
        if any(normalized == re.sub(r"\s+", " ", alias).casefold() for alias in aliases):
            return label
    return None


def _extract_heading_sections(text: str | None) -> dict[str, str | None]:
    """Split visible main-page text by exact REWE section headings."""
    lines = [clean(line) for line in (text or "").splitlines()]
    lines = [line for line in lines if line]
    sections = {}
    for index, line in enumerate(lines):
        label = _canonical_rewe_tab_label(line)
        if not label:
            continue
        end = index + 1
        while end < len(lines):
            if _canonical_rewe_tab_label(lines[end]):
                break
            end += 1
        sections[label] = _strip_global_footer(" ".join(lines[index + 1:end]))
    return sections


def _is_placeholder(value: str | None) -> bool:
    if not value:
        return True
    return (clean(value) or "").strip().casefold() in {"/", "//", "/ /", "ready", "bereit", "n/a", "k. a."}


def _parse_ingredients_and_allergens(raw: str | None) -> tuple[str | None, str | None]:
    """Preserve ingredients while extracting declared allergens and precautionary traces."""
    if not raw:
        return None, None
    text = clean(raw) or ""
    text = re.sub(r"^Zutaten\s*:\s*", "", text, flags=re.I)
    text = re.sub(r"\b\d+\s*g\s+[^.]{0,180}\bsind hergestellt aus\b[^.]*\.?", "", text, flags=re.I)

    allergen_parts: list[str] = []
    explicit = re.search(r"\bAllergene\s*:\s*(.*?)(?=\s+Zutaten\s*:|$)", text, re.I)
    if explicit:
        allergen_parts.append(clean(explicit.group(1)) or "")
        text = text[:explicit.start()] + " " + text[explicit.end():]
        text = re.sub(r"^\s*Zutaten\s*:\s*", "", text, flags=re.I)

    precaution = re.search(
        r"\bKann\s+(?:Spuren\s+von\s+|enthalten\s*:?)?(.+?)(?=\)\s*\.?|\.?\s*$)",
        text, re.I
    )
    if precaution:
        phrase = clean(precaution.group(0))
        if phrase:
            allergen_parts.append(phrase.rstrip("). "))
        # The precautionary statement terminates the ingredient declaration; discard any trailing packaging footnotes.
        text = text[:precaution.start()].rstrip(" (")

    # REWE emphasizes allergens in uppercase inside the ingredients declaration.
    # Map only known EU allergen families; do not treat every uppercase ingredient as an allergen.
    tokens = re.findall(r"[A-ZÄÖÜ][A-ZÄÖÜ0-9ÄÖÜß-]{2,}", text)
    rules = [
        ("Glutenhaltiges Getreide", ("WEIZEN", "ROGGEN", "GERSTE", "HAFER", "DINKEL", "KAMUT", "GLUTEN")),
        ("Krebstiere", ("KREBSTIER",)),
        ("Eier", ("HÜHNEREI", "TROCKENEI", "EIGELB", "EIWEISS", "EIER")),
        ("Fisch", ("FISCH", "THUNFISCH", "SEELACHS")),
        ("Erdnüsse", ("ERDNUSS",)),
        ("Soja", ("SOJA",)),
        ("Milch", ("MILCH", "MOLKE", "LACTOSE", "KASEIN")),
        ("Schalenfrüchte", ("MANDEL", "HASELNUSS", "WALNUSS", "CASHEW", "PECAN", "PARANUSS", "PISTAZIE", "MACADAMIA")),
        ("Sellerie", ("SELLERIE",)),
        ("Senf", ("SENF",)),
        ("Sesam", ("SESAM",)),
        ("Schwefeldioxid und Sulfite", ("SCHWEFELDIOXID", "SULFIT")),
        ("Lupinen", ("LUPINE",)),
        ("Weichtiere", ("WEICHTIER", "MUSCHEL", "TINTENFISCH")),
    ]
    detected = []
    upper_tokens = [token.upper() for token in tokens]
    for category, aliases in rules:
        if any(alias in token for alias in aliases for token in upper_tokens):
            detected.append(category)

    allergens = clean("; ".join(dict.fromkeys([*detected, *[x for x in allergen_parts if x]]))) or None
    ingredients = clean(text)
    return ingredients, allergens


def _extract_manufacturer(contact_text: str | None) -> str | None:
    if not contact_text:
        return None
    match = re.search(
        r"(?:Kontaktname|Abfüller)\s*:\s*(.*?)(?=\s+(?:Kontaktadresse|Abfüller-Adresse)\s*:|$)",
        contact_text, re.I
    )
    if not match:
        match = re.search(r"([A-ZÄÖÜ][^,\n]{2,120}?(?:GmbH|mbH|AG|KG|KGaA|SE|OHG))", contact_text)
    if not match:
        return None
    value = clean(match.group(1)) or ""
    value = re.sub(r"\s*&\s*$", "", value).strip(" ;,")
    return value or None


def _extract_country_of_origin(article_text: str | None, hints_text: str | None = None) -> str | None:
    # Origin is an article-detail attribute. Hints may contain unrelated storage
    # instructions, so never append them to the origin source.
    source = article_text or ""
    match = re.search(
        r"(?:Ort der Erzeugung|Ursprungsland|Ursprung|Herkunft|Hergestellt in)\s*:?\s*(.+?)(?=\s+(?:Marke|Eigenschaften|Öko Kontrollstelle|Serviervorschlag|Fischfanggebiet|Fangmethode|Sorte|Alkoholgehalt|Aufbewahrung|Verwendung|Kontakt)\b|[.;]|$)",
        source, re.I
    )
    if not match:
        return None
    value = clean(match.group(1)) or ""
    if "EU-/Nicht-EU-Landwirtschaft".casefold() not in value.casefold():
        value = re.sub(r"\s+Landwirtschaft$", "", value, flags=re.I)
    return value or None


def _click_rewe_section(page, label: str):
    """Open one REWE information tab/accordion and return its visible panel text."""
    aliases = REWE_TAB_ALIASES.get(label, (label,))
    pattern = re.compile(r"^(?:" + "|".join(re.escape(x) for x in aliases) + r")$", re.I)
    candidates = []
    # Only interactive tabs/buttons are allowed here. Never click links:
    # product pages contain navigation links (e.g. Neuheiten/productList) that
    # can unexpectedly take the scraper away from the product detail page.
    for role in ("tab", "button"):
        try:
            candidates.append(page.get_by_role(role, name=pattern).first)
        except Exception:
            pass
    try:
        candidates.append(page.get_by_text(pattern, exact=True).first)
    except Exception:
        pass

    for locator in candidates:
        try:
            if not locator.count() or not locator.is_visible():
                continue
            # A text locator may resolve to a span inside an anchor. Reject it,
            # and accept only a real button/tab (or a child contained by one).
            safe_target = locator.evaluate("""el => {
                if (el.closest('a[href]')) return false;
                return !!el.closest('button,[role=' + '"' + 'tab' + '"' + ']') ||
                       el.matches('button,[role=' + '"' + 'tab' + '"' + ']');
            }""")
            if not safe_target:
                continue
            controls_id = locator.get_attribute("aria-controls")
            locator.click(timeout=2500)
            page.wait_for_timeout(120)

            if controls_id:
                try:
                    controlled = page.locator(f'[id="{controls_id}"]')
                    if controlled.count() and controlled.is_visible():
                        value = clean(controlled.inner_text(timeout=1500))
                        if value:
                            return value, True
                except Exception:
                    pass

            # Do not read an arbitrary visible tabpanel: it may belong to another
            # section. If REWE has no aria-controls, read the updated main headings.
            return None, True
        except Exception:
            continue
    return None, False


def _section_after_heading(text: str, heading_pattern: str) -> str | None:
    lines = [re.sub(r"\s+", " ", x).strip() for x in (text or "").splitlines() if x.strip()]
    rx = re.compile(heading_pattern, re.I)
    for i, line in enumerate(lines):
        if rx.fullmatch(line.rstrip(":")) or rx.match(line):
            return clean(" ".join(lines[i + 1:])) or None
    return clean(text)


def _panel_content_is_valid(label: str, value: str | None) -> bool:
    if not value or len(value.strip()) < 4:
        return False
    if label == "Produktbeschreibung":
        return not _is_placeholder(re.sub(r"^Artikelnummer\s*:?\s*[A-Za-z0-9-]+\s*", "", value, flags=re.I))
    checks = {
        "Produktbeschreibung": r"Artikelnummer|Beschreibung|hergestellt|Produkt",
        "Nährwerte": r"Nährwerte|Energie|kJ|kcal|Fett|Kohlenhydrate|Eiweiß|Salz",
        "Zutaten & Allergene": r"Zutaten|Kann Spuren|Allergene|enthalten",
        "Hinweise": r"Aufbewahrung|Lagerung|Zubereitung|Verwendung|Information",
        "Artikeldetails": r"Marke|Eigenschaften|Packungsgröße|Sorte|Haltungsform|Ursprung",
        "Kontakt": r"Kontaktname|Kontaktadresse|Abfüller|Abfüller-Adresse|GmbH|mbH|AG|KG|Postfach",
        "Inhaltsstoffe": r"Inhaltsstoffe|Tenside|Bleichmittel|Enzyme|anionische|nichtionische",
        "Nachhaltigkeit": r"Nachhaltigkeit|Siegel|Recycling|Verpackung|Umwelt",
        "Gefahren- / Warnhinweise": r"Gefahren|Warnhinweis|Achtung|Gefahr|Sicherheitshinweis|reizt die Augen|allergische Reaktion",
    }
    pattern = checks.get(label)
    return bool(pattern and re.search(pattern, value, re.I))


def _parse_panel_texts(panel_texts: dict[str, str | None], page, initial_main_text: str | None = None) -> dict:
    initial_main_text = initial_main_text or _main_text(page)
    visible_sections = _extract_heading_sections(initial_main_text)
    # Sanitize each source independently before mapping it to a column.
    clean_panels = {}
    for label in REWE_TAB_LABELS:
        candidate = _strip_global_footer(panel_texts.get(label) or visible_sections.get(label))
        if candidate and _panel_content_is_valid(label, candidate):
            clean_panels[label] = candidate

    description_panel = clean_panels.get("Produktbeschreibung", "")
    nutrition_panel = clean_panels.get("Nährwerte", "")
    ingredients_panel = clean_panels.get("Zutaten & Allergene", "")
    inhaltsstoffe_panel = clean_panels.get("Inhaltsstoffe", "")
    all_panels = clean_panels
    hints_panel = clean_panels.get("Hinweise", "")
    article_panel = clean_panels.get("Artikeldetails", "")
    contact_panel = clean_panels.get("Kontakt", "")
    sustainability_panel = clean_panels.get("Nachhaltigkeit", "")
    warnings_panel = clean_panels.get("Gefahren- / Warnhinweise", "")

    # Keep the entire description after the article number, including multi-line copy and bullets.
    description_text = clean(description_panel) or ""
    description_text = re.sub(r"^Artikelnummer\s*:?[ \u00a0]*[A-Za-z0-9-]+\s*", "", description_text, flags=re.I)
    description_long = clean(description_text) if not _is_placeholder(description_text) else None

    ingredient_text = _section_after_heading(ingredients_panel, r"Zutaten\s*:") or ingredients_panel
    ingredient_text = re.sub(r"^Zutaten\s*:\s*", "", ingredient_text, flags=re.I)
    ingredients, allergens = _parse_ingredients_and_allergens(ingredient_text)
    if _is_placeholder(ingredients):
        ingredients = None

    storage = None
    preparation = None
    for line in [x.strip() for x in hints_panel.splitlines() if x.strip()]:
        if re.match(r"Aufbewahrungshinweise\s*:?", line, re.I):
            candidate = re.sub(r"^Aufbewahrungshinweise\s*:?\s*", "", line, flags=re.I)
            storage = candidate if not _is_placeholder(candidate) else storage
        elif re.match(r"Zubereitungsanweisung\s*:?", line, re.I):
            candidate = re.sub(r"^Zubereitungsanweisung\s*:?\s*", "", line, flags=re.I)
            preparation = candidate if not _is_placeholder(candidate) else preparation
    if not storage and re.search(r"Aufbewahrungshinweise\s*:", hints_panel, re.I):
        candidate = clean(re.split(r"Aufbewahrungshinweise\s*:", hints_panel, maxsplit=1, flags=re.I)[1].split("Zubereitungsanweisung", 1)[0])
        storage = None if _is_placeholder(candidate) else candidate
    if not preparation and re.search(r"Zubereitungsanweisung\s*:", hints_panel, re.I):
        candidate = clean(re.split(r"Zubereitungsanweisung\s*:", hints_panel, maxsplit=1, flags=re.I)[1])
        preparation = None if _is_placeholder(candidate) else candidate

    brand_match = re.search(r"Marke\s*:\s*([^\n]+)", article_panel, re.I)
    manufacturer = _extract_manufacturer(contact_panel)
    country_of_origin = _extract_country_of_origin(article_panel, hints_panel)
    net_match = re.search(r"(?:Nettofüllmenge|Füllmenge)\s*:?\s*([0-9]+(?:[.,][0-9]+)?\s*(?:g|kg|ml|l|Stück))", article_panel, re.I)
    drained_match = re.search(r"Abtropfgewicht\s*:?\s*([0-9]+(?:[.,][0-9]+)?\s*(?:g|kg|ml|l))", article_panel, re.I)

    present_labels = [label for label in REWE_TAB_LABELS if label in clean_panels]
    return {
        "description": None,
        "description_long": description_long,
        "product_description_raw": clean(description_panel) or None,
        "nutrition": clean(nutrition_panel),
        "nutrition_raw": clean(nutrition_panel),
        "ingredients_allergens_raw": clean(ingredients_panel),
        "inhaltsstoffe_raw": clean(inhaltsstoffe_panel),
        "all_panels_raw": json.dumps(all_panels, ensure_ascii=False) if all_panels else None,
        "ingredients": ingredients,
        "allergens": allergens,
        "hints_raw": clean(hints_panel),
        "storage_instructions": storage,
        "preparation_instructions": preparation,
        "article_details": clean(article_panel),
        "contact": clean(contact_panel),
        "sustainability": clean(sustainability_panel),
        "warnings_raw": clean(warnings_panel),
        "net_quantity": clean(net_match.group(1)) if net_match else None,
        "drained_weight": clean(drained_match.group(1)) if drained_match else None,
        "brand_from_detail": clean(brand_match.group(1)) if brand_match else None,
        "manufacturer": manufacturer,
        "country_of_origin": country_of_origin,
        "detail_panels_found": len(present_labels),
        "detail_panels_expected": len(present_labels),
        "detail_missing_panels": None,
        "product_detail_text": clean(initial_main_text) or None,
        "nutrition_format": "table" if _visible_nutrition_table(page) else "text",
    }


def _visible_nutrition_table(page) -> bool:
    try:
        return bool(page.locator("main table:visible").count())
    except Exception:
        return False


def read_product_sections(page) -> dict:
    """Open and read each recognized REWE information panel individually."""
    panel_texts = {}
    product_url_before = page.url
    expanded_count = _expand_rewe_show_more(page)
    if expanded_count:
        print(f"[DETAIL] Expanded {expanded_count} REWE description/text block(s).")
    initial_main_text = _main_text(page)
    initial_sections = _extract_heading_sections(initial_main_text)
    expected_labels = set(initial_sections)
    for label in REWE_TAB_LABELS:
        # REWE often renders the section controls as collapsed tabs/accordions;
        # their headings are therefore absent from main.inner_text() until opened.
        # Always probe the safe button/tab locator instead of treating a missing
        # visible heading as proof that the panel does not exist.
        initial_value = initial_sections.get(label)
        if label == "Produktbeschreibung" and initial_value and _panel_content_is_valid(label, initial_value):
            panel_texts[label] = initial_value
            continue
        value, opened = _click_rewe_section(page, label)
        if opened:
            expected_labels.add(label)
            _expand_rewe_show_more(page)
        if not value:
            updated_sections = _extract_heading_sections(_main_text(page))
            value = updated_sections.get(label) or initial_value
        value = _strip_global_footer(value)
        if value and not _panel_content_is_valid(label, value):
            value = None
        # A panel interaction must never navigate away from the product page.
        if page.url != product_url_before:
            print(f"[NAVIGATION GUARD] Unexpected URL after {label}: {page.url} — returning to product")
            page.goto(product_url_before, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(300)
            value = None
        if value:
            # If a click returned the whole main page, isolate the active panel by its heading.
            # Excel supports up to 32,767 characters per cell; keep as much
            # original panel text as possible without exceeding that limit.
            if len(value) > 32700:
                value = value[:32700]
            panel_texts[label] = value
        else:
            panel_texts[label] = None

    # Capture the actual active panel after each click when the page exposes it.
    result = _parse_panel_texts(panel_texts, page, initial_main_text)
    try:
        parsed_panels = json.loads(result.get("all_panels_raw") or "{}")
    except (TypeError, ValueError):
        parsed_panels = {}
    result["detail_panels_found"] = len(parsed_panels)
    result["detail_panels_expected"] = len(expected_labels)
    missing_labels = sorted(expected_labels - set(parsed_panels))
    result["detail_missing_panels"] = "; ".join(missing_labels) or None

    try:
        h1 = page.locator("h1").first
        if h1.count():
            result["product_title"] = clean(h1.inner_text(timeout=1500))
    except Exception:
        result["product_title"] = None

    # The short descriptor is outside the six information panels, directly below H1.
    main_text = _main_text(page)
    lines = [clean(x) for x in main_text.splitlines() if clean(x)]
    if result.get("product_title") and result["product_title"] in lines:
        title_index = lines.index(result["product_title"])
        for candidate in lines[title_index + 1:title_index + 6]:
            if candidate and not re.search(r"^(?:Marke\s*:|Konkreter Preis|Standort wählen|Artikelnummer)", candidate, re.I) and not re.search(r"im Online-Supermarkt|Lieferung zum Wunschtermin|Jetzt bei REWE bestellen|7\s*-\s*22\s*Uhr", candidate, re.I):
                result["product_subtitle"] = candidate[:3000]
                result["description"] = candidate[:3000]
                break

    article_number = re.search(r"Artikelnummer\s*:?\s*([A-Za-z0-9-]+)", main_text, re.I)
    result["product_information"] = f"Artikelnummer {article_number.group(1)}" if article_number else None

    # Breadcrumbs may be outside <main>; collect links for actual category pages.
    try:
        crumbs = []
        for anchor in page.locator('a[href*="/shop/"]').all():
            href = (anchor.get_attribute("href") or "").lower()
            label = clean(anchor.inner_text(timeout=500))
            if not label or "/shop/p/" in href:
                continue
            if "/shop/c/" in href or "/shop/category/" in href:
                if label not in crumbs and label.lower() not in {"shop startseite", "startseite"}:
                    crumbs.append(label)
        if not crumbs:
            for selector in ('nav[aria-label*="breadcrumb" i] a', '[aria-label*="breadcrumb" i] a', '[data-testid*="breadcrumb" i] a'):
                for anchor in page.locator(selector).all():
                    label = clean(anchor.inner_text(timeout=500))
                    if label and label.lower() not in {"shop startseite", "startseite"} and label not in crumbs:
                        crumbs.append(label)
        if crumbs:
            result["category_path"] = " > ".join(crumbs)
            result["breadcrumb_category"] = crumbs[-1]
    except Exception:
        pass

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


def scrape_product_details(products: list[dict], page, start_index: int = 1, total: int | None = None, delay: bool = True, already_navigated: bool = False) -> list[dict]:
    enriched = []
    total = total or len(products)
    for index, product in enumerate(products, start=start_index):
        row = dict(product)
        url = row.get("product_url")
        row.update({
            "description": None, "product_subtitle": None, "description_long": None, "product_description_raw": None, "all_panels_raw": None, "inhaltsstoffe_raw": None, "ingredients": None, "ingredients_allergens_raw": None, "nutrition": None, "nutrition_raw": None, "hints_raw": None,
            "allergens": None, "storage_instructions": None,
            "preparation_instructions": None, "country_of_origin": None,
            "manufacturer": None, "net_quantity": None,
            "article_details": None, "contact": None, "breadcrumb_category": None, "category_path": None,
            "nutrition_format": None,
            "current_price_eur": None, "price_per_kg_or_liter": None,
            "price_unit": None, "promotion_end_date": None,
            "product_detail_text": None, "sustainability": None, "warnings_raw": None, "drained_weight": None,
            "detail_status": "no_url", "detail_error": None, "detail_missing_panels": None,
            "detail_panels_found": 0, "detail_panels_expected": 0,
        })
        if not url:
            enriched.append(row)
            continue
        try:
            print(f"[DETAIL {index}/{total}] {row.get('name_original', '')[:65]}")
            if already_navigated:
                # The main thread has already started this tab's navigation.
                # Wait for the DOM here while other tabs have been loading.
                page.wait_for_load_state("domcontentloaded", timeout=45000)
            else:
                response = page.goto(url, wait_until="domcontentloaded", timeout=45000)
                if response and response.status >= 400:
                    raise RuntimeError(f"HTTP {response.status}")
            # Do not wait for networkidle: REWE pages may keep analytics/network
            # requests open. DOM content is enough for the product panels below.
            page.wait_for_timeout(200)

            html = page.content()
            details = extract_detail(html)
            # Do not use global page-text heuristics for fields that REWE exposes in tabs:
            # that was the source of the duplicated/mixed values in the first Excel export.
            for field in ("ingredients", "nutrition", "allergens", "storage_instructions",
                          "preparation_instructions", "manufacturer", "net_quantity", "country_of_origin"):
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
                if key == "brand_from_detail":
                    if value and not row.get("brand"):
                        row["brand"] = value
                elif value is not None:
                    row[key] = value
            if interactive.get("ingredients_allergens_raw"):
                row["ingredients"], row["allergens"] = _parse_ingredients_and_allergens(interactive["ingredients_allergens_raw"])
            for field in ("ingredients", "allergens", "storage_instructions", "preparation_instructions"):
                if _is_placeholder(row.get(field)):
                    row[field] = None
            # Exclude REWE's global footer from the fallback page-text field.
            if row.get("product_detail_text"):
                row["product_detail_text"] = re.split(
                    r"Das Produktdesign kann von der Abbildung abweichen\.|Dein REWE Newsletter|Angebote im Markt",
                    row["product_detail_text"], maxsplit=1, flags=re.I
                )[0].strip() or None
            # A generic REWE SEO snippet or brand label is not a product subtitle.
            description_value = clean(row.get("description"))
            brand_value = clean(row.get("brand"))
            if _is_generic_rewe_description(description_value) or (
                description_value and brand_value and
                description_value.casefold() == brand_value.casefold()
            ):
                row["description"] = None
                row["product_subtitle"] = None
            # The listing already provides package size; reuse it for net quantity.
            if not row.get("net_quantity") and row.get("package_size") is not None and row.get("package_unit"):
                row["net_quantity"] = f"{row['package_size']} {row['package_unit']}"
            row.update({key: value for key, value in prices.items() if value is not None})
            if row.get("current_price_eur") is not None and float(row["current_price_eur"]) <= 0:
                row["current_price_eur"] = None

            contact_text = interactive.get("contact") or ""
            manufacturer = _extract_manufacturer(contact_text)
            if manufacturer:
                row["manufacturer"] = manufacturer
            article_text = interactive.get("article_details") or ""
            hints_text = interactive.get("hints_raw") or ""
            country_of_origin = _extract_country_of_origin(article_text, hints_text)
            if country_of_origin:
                row["country_of_origin"] = country_of_origin
            try:
                page_text = page.locator("main").inner_text(timeout=1500)
                max_qty = re.search(r"(?:Maximale Bestellmenge|maximal|max\.? Menge|höchstens)\s*:?\s*(\d+)\s*(?:Stück|Stk\.?|Packungen)?", page_text, re.I)
                row["max_order_quantity"] = int(max_qty.group(1)) if max_qty else None
                if re.search(r"ausverkauft|nicht verfügbar|derzeit nicht lieferbar", page_text, re.I):
                    row["availability"] = "unavailable"
                elif re.search(r"In den Warenkorb|Warenkorb hinzufügen", page_text, re.I):
                    row["availability"] = "available"
            except Exception:
                pass

            if interactive.get("product_title"):
                row["name_original"] = interactive["product_title"]
            else:
                # Remove the listing's repeated pack size and appended unit-price text.
                listing_name = str(row.get("name_original") or "")
                listing_name = re.sub(r"\s*\([^)]*1\s*(?:kg|l)\s*=.*$", "", listing_name, flags=re.I)
                listing_name = re.sub(r"\s+\d+(?:[.,]\d+)?\s*(?:g|kg|ml|l)\s*$", "", listing_name, flags=re.I)
                row["name_original"] = listing_name.strip() or row.get("name_original")
            # Keep the top-level category assigned from the source category URL.
            # Product-page breadcrumbs remain available separately for later refinement.
            row["category"] = CATEGORY_LABELS.get(
                str(row.get("source_category") or ""),
                row.get("category"),
            )

            # REWE publishes a different set of panels for each product.
            # Do not mark a product as successful when no panel control/content was detected.
            expected_panels = int(row.get("detail_panels_expected") or 0)
            found_panels = int(row.get("detail_panels_found") or 0)
            if expected_panels == 0 or found_panels < expected_panels:
                row["detail_status"] = "partial"
                if expected_panels == 0:
                    row["detail_error"] = "No REWE product information panels were detected or opened."
            else:
                row["detail_status"] = "success"
        except Exception as exc:
            row["detail_status"] = "error"
            row["detail_error"] = str(exc)[:1000]
            print(f"[DETAIL ERROR] {row['detail_error']}")
        enriched.append(row)
        if delay and DETAIL_DELAY_SECONDS:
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
            "category_path": p.get("category_path"),
            "catalog_price_raw": p.get("price"),
            "catalog_price_per_package_unit": None,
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
                "description", "product_subtitle", "description_long", "product_description_raw", "all_panels_raw", "inhaltsstoffe_raw", "product_information", "ingredients_allergens_raw", "ingredients", "nutrition", "nutrition_raw", "hints_raw", "nutrition_format", "allergens",
                "storage_instructions", "preparation_instructions", "article_details", "contact", "sustainability", "warnings_raw", "drained_weight",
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


def _progress_connection():
    PROGRESS_DB.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(PROGRESS_DB, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS products (
            product_key TEXT PRIMARY KEY,
            catalog_json TEXT NOT NULL,
            detail_json TEXT,
            status TEXT NOT NULL DEFAULT 'pending',
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS metadata (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
    """)
    conn.commit()
    return conn


def _meta_get(conn, key):
    row = conn.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def _meta_set(conn, key, value):
    conn.execute(
        "INSERT INTO metadata(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)),
    )
    conn.commit()


def _product_key(product):
    return str(product.get("external_id") or product.get("product_url") or product.get("name_original") or "").strip()


def _save_catalog(conn, products):
    for product in products:
        key = _product_key(product)
        if not key:
            continue
        conn.execute(
            """INSERT INTO products(product_key,catalog_json,status)
               VALUES(?,?, 'pending')
               ON CONFLICT(product_key) DO UPDATE SET
                 catalog_json=excluded.catalog_json
               WHERE products.detail_json IS NULL""",
            (key, json.dumps(product, ensure_ascii=False)),
        )
    conn.commit()
    _meta_set(conn, "catalog_complete", "true")
    _meta_set(conn, "catalog_count", len(products))


def _load_products(conn):
    rows = conn.execute(
        "SELECT catalog_json, detail_json FROM products ORDER BY rowid"
    ).fetchall()
    result = []
    for catalog_json, detail_json in rows:
        try:
            result.append(json.loads(detail_json or catalog_json))
        except (TypeError, ValueError):
            continue
    return result


def _save_detail(conn, product):
    key = _product_key(product)
    if not key:
        return
    status = str(product.get("detail_status") or "error")
    conn.execute(
        """UPDATE products
           SET detail_json=?, status=?, updated_at=CURRENT_TIMESTAMP
           WHERE product_key=?""",
        (json.dumps(product, ensure_ascii=False), status, key),
    )
    conn.commit()


def _pending_products(conn):
    rows = conn.execute(
        """SELECT product_key, catalog_json FROM products
           WHERE status NOT IN ('success','partial','no_url')
           ORDER BY rowid"""
    ).fetchall()
    pending = []
    for key, raw in rows:
        try:
            pending.append(json.loads(raw))
        except (TypeError, ValueError):
            continue
    return pending


def main():
    parser = argparse.ArgumentParser(description="Scrape the full REWE catalog with SQLite resume and multiple tabs in one Chrome session.")
    parser.add_argument("--postcode", default="13353", help="REWE delivery postcode (default: 13353)")
    parser.add_argument("--limit", type=int, default=None, help="Limit products for a test run; omit for full catalog.")
    parser.add_argument("--workers", type=int, default=DETAIL_WORKERS_DEFAULT, help="Number of reusable product tabs in the same Chrome session (1-10; default: 10).")
    parser.add_argument("--max-details", type=int, default=None, help="Process at most this many pending details; useful for a small safe test.")
    parser.add_argument("--login-only", action="store_true", help="Open REWE, allow manual login, then exit without scraping.")
    parser.add_argument("--reset-progress", action="store_true", help="Delete the existing progress database and start a fresh run.")
    args = parser.parse_args()
    args.workers = max(1, min(10, args.workers))

    if args.reset_progress and PROGRESS_DB.exists():
        PROGRESS_DB.unlink()
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(PROGRESS_DB) + suffix)
            if sidecar.exists():
                sidecar.unlink()

    conn = _progress_connection()
    print(f"[PROGRESS] SQLite: {PROGRESS_DB}")
    print(f"[WORKERS] Parallel detail workers: {args.workers}")

    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        conn.close()
        raise RuntimeError("Playwright is required. Install requirements and run playwright install chromium.") from exc

    with sync_playwright() as pw:
        context, page = open_rewe_session(pw)
        try:
            if args.login_only:
                print("[LOGIN ONLY] Login test finished. No catalog or product scraping was started.")
                return
            if _meta_get(conn, "catalog_complete") == "true":
                products = _load_products(conn)
                print(f"[RESUME] Loaded {len(products)} catalog products from SQLite; skipping catalog collection.")
            else:
                products = scrape_catalog(args.postcode, args.limit, page)
                if not products:
                    raise SystemExit("No REWE products were collected. Check the logged-in delivery location.")
                _save_catalog(conn, products)
                print(f"[PROGRESS] Saved {len(products)} catalog products to SQLite.")

            pending = _pending_products(conn)
            if args.max_details is not None:
                pending = pending[:max(0, args.max_details)]
                print(f"[TEST] Detail limit enabled: processing at most {len(pending)} products.")
            completed_before = len(products) - len(_pending_products(conn))
            print(f"[RESUME] Already complete: {completed_before} | Pending: {len(pending)}")
            print(f"[TABS] Using {args.workers} tabs in ONE visible Chrome session.")

            if pending:
                # Playwright's synchronous API must stay on its owning thread.
                # We therefore open one shared-session page per worker, start each
                # navigation to the commit point, then extract each loaded page.
                # Network loading overlaps across tabs without cloning cookies or
                # launching separate/headless browsers.
                # Keep the original page as a permanent anchor so the authenticated
                # browser session stays open. Product work happens in separate,
                # reusable tabs that remain open between batches.
                detail_pages = [context.new_page() for _ in range(args.workers)]
                print(f"[TABS] Permanent anchor kept open; {len(detail_pages)} reusable work tabs created.")
                for detail_page in detail_pages:
                    detail_page.set_default_navigation_timeout(45000)

                # Use Chromium DevTools Page.navigate to dispatch navigation commands
                # without waiting for each tab to reach the commit point. This keeps
                # the synchronous Playwright API on its owning thread while allowing
                # the browser to load the batch of product pages concurrently.
                cdp_sessions = [context.new_cdp_session(p) for p in detail_pages]

                completed_now = 0
                for batch_start in range(0, len(pending), len(detail_pages)):
                    batch = pending[batch_start:batch_start + len(detail_pages)]
                    batch_states = []
                    response_handlers = []

                    # Dispatch every navigation first; do not wait for one tab before
                    # starting the next. Capture the main-document HTTP response per tab.
                    for offset, product in enumerate(batch):
                        detail_page = detail_pages[offset]
                        url = product.get("product_url")
                        if not url:
                            batch_states.append((product, detail_page, None, "no_url"))
                            continue
                        main_responses = []

                        def capture_main_response(response, target_page=detail_page, target_url=url, bucket=main_responses):
                            try:
                                if response.request.is_navigation_request() and response.frame == target_page.main_frame:
                                    bucket.append(response)
                            except Exception:
                                pass

                        detail_page.on("response", capture_main_response)
                        response_handlers.append((detail_page, capture_main_response))
                        try:
                            nav_result = cdp_sessions[offset].send("Page.navigate", {"url": url})
                            if nav_result.get("errorText"):
                                raise RuntimeError(nav_result["errorText"])
                            batch_states.append((product, detail_page, main_responses, None))
                            print(f"[TAB {offset + 1}/{len(detail_pages)}] Navigation dispatched: {product.get('name_original', '')[:55]}")
                        except Exception as exc:
                            batch_states.append((product, detail_page, main_responses, str(exc)[:1000]))

                    # Only after all navigations have been dispatched, wait for the
                    # pages to reach DOMContentLoaded and collect their HTTP statuses.
                    ready_states = []
                    for product, detail_page, main_responses, nav_error in batch_states:
                        status = None
                        if not nav_error and product.get("product_url"):
                            try:
                                target_path = urlsplit(product["product_url"]).path.rstrip("/")
                                detail_page.wait_for_url(
                                    lambda current_url: urlsplit(current_url).path.rstrip("/") == target_path,
                                    wait_until="domcontentloaded",
                                    timeout=45000,
                                )
                                if main_responses:
                                    status = main_responses[-1].status
                            except Exception as exc:
                                nav_error = str(exc)[:1000]
                        ready_states.append((product, detail_page, status, nav_error))

                    for detail_page, handler in response_handlers:
                        try:
                            detail_page.remove_listener("response", handler)
                        except Exception:
                            pass

                    # Extract data from each loaded tab and persist each result.
                    for offset, (product, detail_page, status, nav_error) in enumerate(ready_states):
                        index = completed_before + completed_now + 1
                        if nav_error:
                            result = dict(product)
                            result["detail_status"] = "error"
                            result["detail_error"] = nav_error
                        elif status is not None and status >= 400:
                            result = dict(product)
                            result["detail_status"] = "error"
                            result["detail_error"] = f"HTTP {status}"
                            print(f"[DETAIL ERROR] {result.get('name_original', '')[:65]}: HTTP {status}")
                        elif not product.get("product_url"):
                            result = scrape_product_details([product], detail_page, start_index=index, total=len(products), delay=False)[0]
                        else:
                            result = scrape_product_details(
                                [product], detail_page, start_index=index, total=len(products),
                                delay=False, already_navigated=True
                            )[0]

                        _save_detail(conn, result)
                        completed_now += 1
                        if completed_now % 25 == 0 or completed_now == len(pending):
                            done_total = completed_before + completed_now
                            print(f"[PROGRESS] {done_total}/{len(products)} details saved to SQLite.")
                        if completed_now % 100 == 0:
                            export_excel(_load_products(conn))

                # Close work tabs only after all pending products are processed.
                # The original anchor page remains open until the browser context closes.
                for detail_page in detail_pages:
                    try:
                        detail_page.close()
                    except Exception:
                        pass
            else:
                print("[PROGRESS] No pending product details.")

            final_products = _load_products(conn)
            export_excel(final_products)
            counts = Counter(p.get("detail_status", "unknown") for p in final_products)
            print("[QA] Detail status:", dict(counts))
            print(f"[DONE] Products in progress database: {len(final_products)}")
        finally:
            context.close()
    conn.close()

if __name__ == "__main__":
    main()
