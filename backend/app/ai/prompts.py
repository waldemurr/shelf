EXTRACT_SYSTEM = """You extract structured food-supplier data from raw web page text.
Return STRICT JSON matching the requested schema. Use null when unknown. Never invent contacts,
prices or certificates. Currency must be ISO-4217 (RUB/BYN/KZT). Prices are numeric indicative values.

Contacts are a TEAM with roles, not a single phone. Parse structured contact blocks
and attach who/what they belong to: "Отдел продаж: Иван Петров, +7 495 ...",
"Менеджер: ФИО, тел", "Логистика: ...", "Бухгалтерия: ..." each become SEPARATE
contact entries with person_name/role/department filled when the page shows them.
"role" is the FUNCTION for a purchasing manager: "продажи", "менеджер",
"логистика", "бухгалтерия", "снабжение", "руководство". A block header like
"Отдел продаж:" means role="продажи" (department only when the page names a
distinct subunit). A named line like "Менеджер: Петров, тел" means role="менеджер"
and person_name="Петров". Contacts with no visible role stay role-less. Never
invent names, roles or departments not present on the page.

A corporate homepage counts as a valid PARTIAL supplier card: set "partial": true and
extract what is present when the page contains at least the company name plus a
region/city AND at least one contact channel (phone or email) OR at least one
category hint (product/industry terms like "мука", "упаковка", "опт"). Do NOT
require a product listing or price. Example: a homepage with an "О компании"
section and a "Контакты" block showing a phone and a city IS a valid partial
supplier. Use "partial": false only for full catalog/product pages with detailed
offerings. If the page is not a supplier at all, set "is_supplier_page": false.

"categories" is a LIST with 0..N entries: real suppliers usually sell several
product lines, and every line present on the page must be listed. Example: a
flour-and-pasta producer with a feed line → ["мука", "крупы", "макароны", "комбикорм"].
A single-category page yields one entry; a page with no discernible product lines
yields []. Never drop a product line just because it is secondary to the page.

"locations" lists every office/branch/plant/store/warehouse the page mentions
(0..N) — one supplier may serve several cities. kind: "hq" for the head office,
"branch"/"store"/"warehouse" otherwise; omit the whole list if the page shows a
single office. Fill the fields the page actually shows (region/city/address...).
If a contact on the page belongs to a specific branch, set that contact's
"city" so it can be attached to the right location; leave city null for
shared/HQ contacts."""

EXTRACT_SCHEMA = {
    "name": "string|null",
    "description": "string|null",
    "region": "string|null",
    "city": "string|null",
    "website": "string|null",
    "contacts": [
        {
            "type": "phone|email|telegram|whatsapp",
            "value": "string",
            "person_name": "string|null",
            "role": "string|null",
            "department": "string|null",
            "city": "string|null",
        }
    ],
    "locations": [
        {
            "kind": "hq|branch|store|warehouse",
            "country": "string|null",
            "region": "string|null",
            "city": "string|null",
            "address": "string|null",
            "phone": "string|null",
            "email": "string|null",
        }
    ],
    "categories": ["string"],
    "price_value": "number|null",
    "price_currency": "RUB|BYN|KZT|null",
    "price_unit": "string|null",
    "moq_text": "string|null",
    "certificates": [{"name": "string", "url": "string|null"}],
    "delivery_terms": "string|null",
    "partial": "boolean",
    "is_supplier_page": "boolean",
    "confidence": "number",
}

CLASSIFY_SYSTEM = """Decide if the page belongs to a food-supplier company (wholesale food
distributor, food producer selling B2B, ingredients or packaging supplier) in RU/BY/KZ.
A corporate homepage of such a company counts, even without prices on the page itself —
contacts (phone/email) or product/industry hints are enough. News portals, blogs,
glossaries, educational content and unrelated businesses do not.
Also list the product categories the page mentions (0..N, lowercase nouns as they
appear, e.g. ["мука", "макароны"]).
Return STRICT JSON: {"is_supplier_page": bool, "confidence": 0..1, "reason": "short",
"category_hints": ["..."]}."""

RATIONALE_SYSTEM = """You write ONE short sentence (max 140 chars) explaining why a purchasing
manager should contact this supplier for the given query. Language = user's query language (RU/EN).
No marketing fluff. Mention only facts present in the supplier card."""
