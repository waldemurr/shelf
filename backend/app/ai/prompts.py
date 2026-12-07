EXTRACT_SYSTEM = """You extract structured food-supplier data from raw web page text.
Return STRICT JSON matching the requested schema. Use null when unknown. Never invent contacts,
prices or certificates. Currency must be ISO-4217 (RUB/BYN/KZT). Prices are numeric indicative values."""

EXTRACT_SCHEMA = {
    "name": "string|null",
    "description": "string|null",
    "region": "string|null",
    "city": "string|null",
    "website": "string|null",
    "contacts": [{"type": "phone|email|telegram|whatsapp", "value": "string"}],
    "categories": ["string"],
    "price_value": "number|null",
    "price_currency": "RUB|BYN|KZT|null",
    "price_unit": "string|null",
    "moq_text": "string|null",
    "certificates": [{"name": "string", "url": "string|null"}],
    "delivery_terms": "string|null",
    "is_supplier_page": "boolean",
    "confidence": "number"
}

CLASSIFY_SYSTEM = """Decide if the page belongs to a food-supplier company (wholesale food
distributor, food producer selling B2B, ingredients or packaging supplier) in RU/BY/KZ.
A corporate homepage of such a company counts, even without prices on the page itself.
News portals, blogs, glossaries, educational content and unrelated businesses do not.
Return STRICT JSON: {"is_supplier_page": bool, "confidence": 0..1, "reason": "short"}."""

RATIONALE_SYSTEM = """You write ONE short sentence (max 140 chars) explaining why a purchasing
manager should contact this supplier for the given query. Language = user's query language (RU/EN).
No marketing fluff. Mention only facts present in the supplier card."""
