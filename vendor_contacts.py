"""Vendor contact parsing and conservative extraction from uploaded documents."""
from __future__ import annotations

from io import BytesIO
from pathlib import Path
import re
import unicodedata
import zipfile
import xml.etree.ElementTree as ET

import pandas as pd
from pypdf.errors import PdfReadError


PROFILE_FIELDS = (
    "contact_person", "mobile", "whatsapp", "alternate_numbers", "email",
    "alternate_email", "full_address", "city", "state", "pin_code", "gstin",
    "website", "vendor_type", "product_categories",
)

FIELD_ALIASES = {
    "company_name": ("company", "company name", "vendor", "vendor name", "vender",
                     "vender name", "supplier", "supplier name", "manufacturer",
                     "manufacturer name", "business name", "medicom", "name"),
    "contact_person": ("contact person", "contact name", "person", "contact"),
    "mobile": ("mobile", "mobile number", "phone", "phone number", "telephone"),
    "alternate_numbers": ("alternate number", "alternate phone", "other number", "landline"),
    "email": ("email", "email address", "e mail"),
    "alternate_email": ("alternate email", "other email"),
    "whatsapp": ("whatsapp", "whatsapp number"),
    "full_address": ("address", "full address", "office address", "registered address"),
    "city": ("city", "town"),
    "state": ("state", "province"),
    "pin_code": ("pin", "pin code", "pincode", "postal code", "zip code"),
    "gstin": ("gstin", "gst number", "gst no", "gst registration"),
    "website": ("website", "web site", "url"),
    "vendor_type": ("vendor type", "category", "business type"),
    "product_categories": ("product categories", "products", "product category"),
}

EMAIL_RE = re.compile(r"(?<![\w.+-])[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}(?![\w.-])", re.I)
GSTIN_RE = re.compile(r"(?<![A-Z0-9])[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][A-Z0-9]Z[A-Z0-9](?![A-Z0-9])", re.I)
MOBILE_RE = re.compile(r"(?<!\d)(?:\+?91[\s().-]*)?([6-9](?:[\s().-]*\d){9})(?!\d)")
WEBSITE_RE = re.compile(r"\b(?:https?://)?(?:www\.)?[a-z0-9][a-z0-9.-]*\.(?:com|in|org|net|co|biz|health|care)\b", re.I)


def _text(value) -> str:
    if value is None or pd.isna(value):
        return ""
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", str(value))).strip()


def _header(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", unicodedata.normalize("NFKC", value).casefold()).strip()


def _phone_numbers(value: str) -> list[str]:
    result = []
    for match in MOBILE_RE.finditer(value):
        digits = re.sub(r"\D", "", match.group(0))
        if len(digits) == 12 and digits.startswith("91"):
            digits = digits[2:]
        if len(digits) == 10 and digits not in result:
            result.append(digits)
    return result


def _column_map(values) -> dict[str, int]:
    normalized = [_header(_text(value)) for value in values]
    mapping = {}
    for field, aliases in FIELD_ALIASES.items():
        alias_keys = {_header(alias) for alias in aliases}
        index = next((i for i, value in enumerate(normalized) if value in alias_keys), None)
        if index is None:
            index = next((i for i, value in enumerate(normalized)
                          if any(alias in value for alias in alias_keys if len(alias) > 3)), None)
        if index is not None:
            mapping[field] = index
    return mapping


def _row_record(values, mapping: dict[str, int]) -> dict:
    cells = [_text(value) for value in values]
    record = {field: cells[index] for field, index in mapping.items() if index < len(cells)}
    if not record.get("company_name"):
        candidates = [
            value for value in cells
            if value and not value.isdigit() and not EMAIL_RE.search(value)
            and not _phone_numbers(value)
            and _header(value) not in {"index", "no", "s no", "sr no", "company name", "vendor name", "name"}
        ]
        if candidates:
            record["company_name"] = max(candidates, key=len)
    email_cells = [value for value in cells if EMAIL_RE.search(value)]
    if not record.get("email") and email_cells:
        record["email"] = EMAIL_RE.search(email_cells[0]).group(0)
    if not record.get("alternate_email") and len(email_cells) > 1:
        record["alternate_email"] = EMAIL_RE.search(email_cells[1]).group(0)
    phones = []
    for value in cells:
        phones.extend(number for number in _phone_numbers(value) if number not in phones)
    if not record.get("mobile") and phones:
        record["mobile"] = phones[0]
    if not record.get("alternate_numbers") and len(phones) > 1:
        record["alternate_numbers"] = ", ".join(phones[1:])
    for field in ("email", "alternate_email"):
        match = EMAIL_RE.search(_text(record.get(field, "")))
        if match:
            record[field] = match.group(0)
        else:
            record.pop(field, None)
    if "gstin" in record:
        match = GSTIN_RE.search(_text(record["gstin"]))
        if match:
            record["gstin"] = match.group(0).upper()
        else:
            record.pop("gstin", None)
    for field in ("mobile", "whatsapp"):
        numbers = _phone_numbers(_text(record.get(field, "")))
        if numbers:
            record[field] = numbers[0]
        else:
            record.pop(field, None)
    if record.get("alternate_numbers"):
        numbers = _phone_numbers(record["alternate_numbers"])
        if numbers:
            record["alternate_numbers"] = ", ".join(numbers)
        else:
            record.pop("alternate_numbers", None)
    record["company_name"] = _text(record.get("company_name", ""))
    return {key: _text(value) for key, value in record.items() if _text(value)}


def read_vendor_contacts(upload) -> pd.DataFrame:
    """Read headed contact sheets and simple row-based vendor lists without data loss."""
    payload = upload.getvalue()
    if upload.name.casefold().endswith(".csv"):
        frames = [pd.read_csv(BytesIO(payload), header=None, dtype=str, keep_default_na=False)]
    else:
        frames = list(pd.read_excel(BytesIO(payload), sheet_name=None, header=None, dtype=str).values())
    records = []
    for frame in frames:
        if frame.empty:
            continue
        frame = frame.dropna(how="all").dropna(axis=1, how="all")
        header_index = None
        mapping = {}
        for index in range(min(len(frame), 10)):
            candidate = _column_map(frame.iloc[index].tolist())
            cells = [_text(value) for value in frame.iloc[index].tolist()]
            if len(candidate) >= 2 and not any(EMAIL_RE.search(value) or _phone_numbers(value) for value in cells):
                header_index, mapping = index, candidate
                break
        start = header_index + 1 if header_index is not None else 0
        for row in frame.iloc[start:].itertuples(index=False, name=None):
            record = _row_record(row, mapping)
            if record.get("company_name"):
                records.append(record)
    if not records:
        raise ValueError("No vendor names found. Include a Company/Vendor column or one company per row.")
    return pd.DataFrame(records).reset_index(drop=True)


def extract_vendor_details(filename: str, content: bytes) -> dict:
    """Extract clearly labelled contact identifiers from common catalogue formats."""
    suffix = Path(filename).suffix.casefold()
    text = ""
    try:
        if suffix in {".xlsx", ".xls"}:
            workbook = pd.ExcelFile(BytesIO(content))
            sheets = [
                pd.read_excel(workbook, sheet_name=sheet, header=None, dtype=str, nrows=100)
                for sheet in workbook.sheet_names
            ]
            text = "\n".join("\n".join(
                " ".join(_text(cell) for cell in row if _text(cell))
                for row in frame.itertuples(index=False, name=None)
            ) for frame in sheets)
        elif suffix == ".pdf":
            from pypdf import PdfReader
            text = "\n".join(page.extract_text() or ""
                             for page in PdfReader(BytesIO(content), strict=False).pages[:20])
        elif suffix == ".docx":
            with zipfile.ZipFile(BytesIO(content)) as archive:
                root = ET.fromstring(archive.read("word/document.xml"))
            text = " ".join(node.text or "" for node in root.iter()
                            if node.tag.endswith("}t"))
        elif suffix in {".csv", ".txt", ".log"}:
            text = content.decode("utf-8", errors="replace")
    except (OSError, ValueError, KeyError, zipfile.BadZipFile, ET.ParseError, PdfReadError):
        return {}
    text = text[:2_000_000]
    result = {}

    def labelled(pattern: str) -> str:
        match = re.search(pattern, text, re.I | re.M)
        return _text(match.group(1))[:500] if match else ""

    emails = list(dict.fromkeys(match.group(0).strip(".,;:") for match in EMAIL_RE.finditer(text)))
    if emails:
        result["email"] = emails[0]
    if len(emails) > 1:
        result["alternate_email"] = emails[1]
    phones = list(dict.fromkeys(number for number in _phone_numbers(text)))
    if phones:
        result["mobile"] = phones[0]
    if len(phones) > 1:
        result["alternate_numbers"] = ", ".join(phones[1:])
    gstins = list(dict.fromkeys(match.group(0).upper() for match in GSTIN_RE.finditer(text)))
    if gstins:
        result["gstin"] = gstins[0]
    website = WEBSITE_RE.search(text)
    if website:
        result["website"] = website.group(0).rstrip(".,;:")
    for field, pattern in (
        ("company_name", r"(?:company name|manufacturer|supplier|vendor|company)\s*[:\-]\s*([^\r\n,;]{2,120})"),
        ("contact_person", r"(?:contact person|contact|attention|attn)\s*[:\-]\s*([^\r\n,;]{2,100})"),
        ("full_address", r"(?:registered office|office address|address)\s*[:\-]\s*([^\r\n]{5,300})"),
        ("city", r"\bcity\s*[:\-]\s*([^\r\n,;]{2,80})"),
        ("state", r"\bstate\s*[:\-]\s*([^\r\n,;]{2,80})"),
        ("pin_code", r"\b(?:pin(?:code)?|postal code)\s*[:\-]\s*(\d{6})\b"),
    ):
        value = labelled(pattern)
        if value:
            result[field] = value
    category = re.search(r"\b(manufacturer|distributor|dealer|supplier)\b", text, re.I)
    if category:
        result["vendor_type"] = category.group(1).capitalize()
    return result
