from __future__ import annotations

import hashlib
import hmac
import html
import importlib
import importlib.util
import json
import logging
import mimetypes
import os
import re
import unicodedata
from datetime import datetime
from io import BytesIO
from pathlib import Path
import time
from urllib.parse import quote_plus

import pandas as pd
import streamlit as st

import exports as exports_module
from import_service import import_documents
from drive_import import DiskUpload, download_drive_zip
import storage as storage_module
from vendor_core import (ALLOWED_EXTENSIONS, DOCUMENT_TYPES, build_checklist, dashboard_counts,
                         export_filename, filter_checklist, read_vendor_file, supporting_category)
from vendor_contacts import read_vendor_contacts

# Streamlit can retain imported modules during a hot reload. Refresh an older
# export or Store class once so the app starts without a manual restart.
if not hasattr(exports_module, "CATALOGUE_PRICE_COLUMN_OPTIONS"):
    exports_module = importlib.reload(exports_module)
catalogue_price_workbook_bytes = exports_module.catalogue_price_workbook_bytes
csv_bytes = exports_module.csv_bytes
workbook_bytes = exports_module.workbook_bytes

if not hasattr(storage_module.Store, "product_records"):
    storage_module = importlib.reload(storage_module)
Store = storage_module.Store

APP_DIR = Path(__file__).resolve().parent
st.set_page_config(page_title="Vendor Document Dashboard", page_icon="\U0001f4c2", layout="wide")
st.markdown("""
<style>
.stApp{background:linear-gradient(145deg,#eef3f4 0%,#f8fafb 48%,#edf1f2 100%);color:#172b3a}
.block-container{max-width:1460px;padding-top:1.5rem;padding-bottom:3rem}
h1{font-size:2.1rem!important;font-weight:750!important;letter-spacing:-.025em;color:#173b43}
h2,h3{letter-spacing:-.015em;color:#173b43}
[data-testid="stSidebar"]{background:#fdfefe;border-right:1px solid #dce5e7}
[data-testid="stMetric"]{background:rgba(255,255,255,.92);border:1px solid #dce5e7;border-radius:10px;padding:.85rem 1rem;box-shadow:0 4px 14px rgba(25,55,64,.05)}
[data-testid="stMetricValue"]{font-size:1.85rem;color:#173b43;font-weight:700}
[data-testid="stMetricLabel"]{color:#58717a;font-size:.82rem;font-weight:650}
[data-testid="stFileUploader"]{border:1px dashed #8caeb3;border-radius:10px;background:rgba(255,255,255,.86)}
[data-testid="stExpander"]{background:rgba(255,255,255,.78);border:1px solid #dce5e7;border-radius:8px}
.brand{display:flex;gap:12px;align-items:center;margin:.25rem 0 1.2rem}
.brand-icon{background:#166d76;color:white;border-radius:8px;padding:9px 10px;font-weight:750;box-shadow:0 4px 10px rgba(22,109,118,.2)}
.brand-name{font-size:1.05rem;font-weight:700;color:#173b43}.brand-sub{font-size:.78rem;color:#6b8087}
.summary-label{margin:.9rem 0 .45rem;color:#58717a;font-size:.78rem;font-weight:700;text-transform:uppercase;letter-spacing:.08em}
.type-label{margin:1.1rem 0 .45rem;color:#58717a;font-size:.78rem;font-weight:700;text-transform:uppercase;letter-spacing:.08em}
.table-scroll{max-height:470px;overflow:auto;border:1px solid #dee6ed;border-radius:10px;background:#fff}
.desk-table{border-collapse:collapse;min-width:100%;font-size:.88rem}
.desk-table th{position:sticky;top:0;background:#203e50;color:#fff;text-align:left;padding:12px;white-space:nowrap}
.desk-table td{padding:10px 12px;border-bottom:1px solid #eef1f4;white-space:nowrap}
.desk-table tbody tr:nth-child(even){background:#fafcfd}
.yes{background:#e2f3eb;color:#17613e;border-radius:5px;padding:3px 9px;font-weight:600}
.no{background:#fff0ec;color:#a04b34;border-radius:5px;padding:3px 9px}
.small-note{font-size:.85rem;color:#647789}
@media(max-width:720px){.block-container{padding:1rem}h1{font-size:1.65rem!important}[data-testid="stMetricValue"]{font-size:1.55rem}}
</style>
""", unsafe_allow_html=True)


def setting(name: str, default: str = "") -> str:
    try:
        return str(st.secrets.get(name, os.environ.get(name, default)))
    except (FileNotFoundError, st.errors.StreamlitSecretNotFoundError):
        return os.environ.get(name, default)


def authenticated() -> bool:
    password = setting("APP_PASSWORD")
    cloud_deployment = setting("CLOUD_DEPLOYMENT").strip().lower() in {"1", "true", "yes", "on"}
    if not password:
        if cloud_deployment:
            st.title("Vendor Document Dashboard")
            st.warning("Production setup is incomplete: APP_PASSWORD is required.")
            st.caption("Set APP_PASSWORD and DATABASE_URL as private environment variables on the server.")
            return False
        return True
    if st.session_state.get("authenticated"):
        return True
    st.title("Vendor Document Dashboard")
    with st.form("login"):
        typed = st.text_input("Team password", type="password")
        submit = st.form_submit_button("Open dashboard", type="primary")
    if submit:
        if time.time() < st.session_state.get("retry_after", 0):
            st.error("Please retry after the sign-in cooldown.")
        elif hmac.compare_digest(typed.encode(), password.encode()):
            st.session_state["authenticated"] = True
            st.rerun()
        else:
            st.session_state["retry_after"] = time.time() + 3
            st.error("Incorrect password.")
    return False


if not authenticated():
    st.stop()


@st.cache_resource
def open_store(data_dir: str, database_url: str, storage_schema: str = "product-records-v3") -> Store:
    return Store(Path(data_dir), database_url)


try:
    store = open_store(
        setting("VENDOR_DATA_DIR", str(APP_DIR / "vendor_data")),
        setting("DATABASE_URL"),
        "product-records-v3",
    )
except Exception as error:
    logging.getLogger(__name__).error("Storage initialization failed: %s", type(error).__name__)
    st.error("Storage could not be opened. Check the data folder or your private database settings. No documents were loaded.")
    st.stop()


@st.cache_data(show_spinner=False, ttl=30, max_entries=4)
def dashboard_snapshot(_store: Store, store_key: str, signature: tuple):
    """Cache large dashboard frames until the database revision changes."""
    return (
        _store.vendors(),
        _store.documents(),
        _store.upload_archives(),
        _store.aliases(),
        _store.review_queue(),
    )


def store_cache_key(store: Store) -> str:
    if store.cloud:
        return hashlib.sha256(store.database_url.encode("utf-8")).hexdigest()
    return str(store.db_path)


HAS_ARROW = importlib.util.find_spec("pyarrow") is not None


def show_table(frame: pd.DataFrame):
    if HAS_ARROW:
        return st.dataframe(frame, hide_index=True, width="stretch", height=min(460, max(150, 40+35*len(frame))))
    markup = frame.to_html(index=False, escape=True, classes="desk-table", border=0)
    markup = markup.replace(">Yes<", '><span class="yes">Yes</span><').replace(">No<", '><span class="no">No</span><')
    st.markdown('<div class="table-scroll">'+markup+'</div>', unsafe_allow_html=True)


@st.cache_data(show_spinner=False, max_entries=128)
def first_page_pdf(payload: bytes) -> bytes | None:
    """Create a small cached PDF containing only the first page for fast preview."""
    try:
        from pypdf import PdfReader, PdfWriter
        source = PdfReader(BytesIO(payload), strict=False)
        if not source.pages:
            return None
        output = BytesIO()
        writer = PdfWriter()
        writer.add_page(source.pages[0])
        writer.write(output)
        return output.getvalue()
    except Exception:
        return None


@st.cache_data(show_spinner=False, max_entries=64)
def document_bytes(_store: Store, document_id: int, file_hash: str) -> bytes | None:
    """Cache document reads across Streamlit reruns until the file hash changes."""
    return _store.read_bytes(document_id)


@st.cache_data(show_spinner=False, max_entries=32)
def first_sheet_excel_preview(payload: bytes) -> tuple[str, pd.DataFrame] | None:
    """Read a bounded, display-only preview from the first Excel worksheet."""
    try:
        workbook = pd.ExcelFile(BytesIO(payload))
        sheet_name = workbook.sheet_names[0]
        return sheet_name, pd.read_excel(workbook, sheet_name=sheet_name, nrows=100).iloc[:, :50]
    except Exception:
        return None


def show_document_preview(filename: str, payload: bytes):
    """Render a fast preview while keeping the original file available for download."""
    mime = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    suffix = Path(filename).suffix.lower()
    if suffix == ".pdf":
        preview = first_page_pdf(payload)
        if preview:
            st.caption("Fast preview: first page. Download the original file for the complete document.")
            st.pdf(preview)
        else:
            st.info("This PDF could not be reduced to a first-page preview. Download the original file to view it.")
    elif mime.startswith("image/"):
        st.image(payload, caption=filename, width="stretch")
    elif suffix in {".xlsx", ".xls"}:
        preview = first_sheet_excel_preview(payload)
        if preview is None:
            st.info("This Excel workbook could not be read for preview. Use Download file to open it.")
        else:
            sheet_name, rows = preview
            st.caption(f"Preview: {sheet_name} · first {len(rows)} data row(s), up to 50 columns. Download the original file for all sheets and rows.")
            st.dataframe(rows, hide_index=True, height=360)
    elif mime.startswith("text/") or suffix in {".csv", ".txt", ".log"}:
        try:
            st.code(payload.decode("utf-8", errors="replace"), language="text")
        except Exception:
            st.info("This text file could not be decoded for inline preview.")
    else:
        st.info("Inline preview is not available for this format. Use Download file to open it.")


VENDOR_AI_SUGGESTIONS = [
    "Find vendors for surgical gloves",
    "Compare prices for wheelchairs",
    "Show catalogue products from ABC Medical",
    "Which vendors have GST documents?",
    "Find the cheapest supplier for this product",
    "Search company information online",
]

VENDOR_AI_SYNONYMS = {
    "glove": ["glove", "gloves", "nitrile glove", "surgical glove", "examination glove", "hand protection"],
    "wheelchair": ["wheelchair", "wheelchairs", "mobility chair", "transport chair"],
    "bed": ["bed", "beds", "hospital bed", "medical bed"],
    "catalogue": ["catalogue", "catalog", "price list", "rate list", "product list"],
    "gst": ["gst", "goods and services tax", "gstin", "gst registration"],
    "contact": ["contact", "phone", "mobile", "email", "website", "address"],
    "price": ["price", "prices", "mrp", "dealer price", "rate", "cost"],
    "company": ["company", "vendor", "supplier", "manufacturer", "dealer"],
}


def vendor_ai_normalize(value: str) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).lower()
    text = text.replace("₹", "rs ").replace("€", "eur ").replace("$", "usd ")
    text = re.sub(r"[^a-z0-9\s]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def vendor_ai_tokens(value: str) -> list[str]:
    return [token for token in vendor_ai_normalize(value).split() if len(token) > 1]


def vendor_ai_terms(question: str) -> set[str]:
    terms = set(vendor_ai_tokens(question))
    lower = vendor_ai_normalize(question)
    for key, aliases in VENDOR_AI_SYNONYMS.items():
        if key in lower or any(alias in lower for alias in aliases):
            terms.update({key, *aliases})
    return {t for t in terms if t}


def vendor_ai_extract_text(filename: str, payload: bytes | None) -> str:
    if payload is None:
        return filename or ""
    suffix = Path(filename).suffix.lower()
    try:
        if suffix == ".pdf":
            from pypdf import PdfReader
            reader = PdfReader(BytesIO(payload), strict=False)
            text = "\n".join(page.extract_text() or "" for page in reader.pages[:3])
            return text[:8000]
        if suffix in {".csv", ".txt", ".log"}:
            return payload.decode("utf-8", errors="replace")[:8000]
        if suffix in {".xlsx", ".xls"}:
            df = pd.read_excel(BytesIO(payload), sheet_name=None, dtype=str)
            pages = []
            for sheet in df.values():
                pages.append(sheet.to_csv(index=False, header=False))
            return "\n".join(pages)[:8000]
        if suffix == ".docx":
            import zipfile
            with zipfile.ZipFile(BytesIO(payload)) as archive:
                if "word/document.xml" in archive.namelist():
                    xml = archive.read("word/document.xml")
                    text = re.sub(r"<[^>]+>", " ", xml.decode("utf-8", errors="replace"))
                    return re.sub(r"\s+", " ", text)[:8000]
    except Exception:
        pass
    return filename or ""


def vendor_ai_index(store) -> list[dict]:
    if hasattr(store, "search_index_signature"):
        signature = store.search_index_signature()
    else:
        vendors = store.vendors()
        documents = store.documents()
        products = store.product_records()
        signature = (
            len(vendors),
            len(documents),
            len(products),
            str(documents.uploaded_at.max()) if not documents.empty else "",
            str(products.extracted_at.max()) if not products.empty and "extracted_at" in products else "",
            "",
        )
    cached = st.session_state.get("vendor_ai_index_cache")
    if cached and cached.get("signature") == signature:
        return cached["index"]
    index = []
    vendors = store.vendors()
    profiles = store.vendor_profiles().set_index("company_key")
    for _, vendor in vendors.iterrows():
        company = str(vendor.get("company_name") or "").strip()
        if not company:
            continue
        profile = profiles.loc[vendor.company_key] if vendor.company_key in profiles.index else {}
        contact_details = " ".join(
            str(value) for field in ("contact_person", "mobile", "whatsapp", "email", "gstin", "city", "state")
            if (value := profile.get(field, "")) is not None and not pd.isna(value)
        )
        index.append({
            "title": company,
            "source": "Vendor master",
            "priority": 0,
            "score_hint": 30,
            "text": f"{company} vendor supplier company manufacturer dealer contact details {contact_details}",
            "vendor": company,
            "source_file": "Vendor master",
        })
    documents = store.documents()
    for _, doc in documents.iterrows():
        company = str(doc.get("company_name") or "").strip()
        filename = str(doc.get("filename") or "").strip()
        if not filename or not doc.get("available"):
            continue
        payload = store.read_bytes(int(doc["id"]))
        body = vendor_ai_extract_text(filename, payload)
        text = f"{company} {filename} {body} {' '.join(doc.get('types', []))}"
        if "catalog" in filename.lower() or "price" in filename.lower() or "rate" in filename.lower():
            priority = 3
        elif any(token in filename.lower() for token in ("gst", "pan", "aadhar", "company")):
            priority = 2
        else:
            priority = 1
        index.append({
            "title": company or filename,
            "source": "Uploaded documents",
            "priority": priority,
            "score_hint": 12,
            "text": text,
            "vendor": company or "Not found in available vendor data",
            "source_file": filename,
        })
    for _, record in store.product_records().iterrows():
        company = str(record.get("company_name") or "").strip()
        product = str(record.get("product_name") or "").strip()
        if len(product) > 180:
            continue
        price = record.get("price")
        price_text = f" price {price}" if pd.notna(price) else ""
        index.append({
            "title": f"{product} ({company})",
            "source": "Persisted catalogue/price records",
            "priority": 5 if record.get("record_type") == "price" else 4,
            "score_hint": 20,
            "text": (
                f"{company} {product} {record.get('sku', '')} {record.get('brand', '')} "
                f"{record.get('product_category', '')} {record.get('specification', '')} "
                f"{record.get('pack_size', '')} {record.get('unit', '')} "
                f"{record.get('description', '')}{price_text}"
            ),
            "vendor": company or "Not found in available vendor data",
            "product": product,
            "sku": str(record.get("sku") or ""),
            "brand": str(record.get("brand") or ""),
            "specification": str(record.get("specification") or ""),
            "pack_size": str(record.get("pack_size") or ""),
            "unit": str(record.get("unit") or ""),
            "gst": record.get("gst"),
            "source_file": str(record.get("source_file") or ""),
            "source_sheet": str(record.get("source_sheet") or ""),
            "source_page": str(record.get("source_page") or ""),
            "price": price,
        })
    for item in index:
        item["_normalized_text"] = vendor_ai_normalize(f"{item['title']} {item['text']}")
    st.session_state["vendor_ai_index_cache"] = {"signature": signature, "index": index}
    return index


def vendor_ai_search(store, question: str) -> list[dict]:
    """Return ranked results, reusing both the normalized index and exact query results."""
    if hasattr(store, "search_index_signature"):
        signature = store.search_index_signature()
    else:
        signature = None
    cache = st.session_state.setdefault("vendor_ai_result_cache", {})
    cache_key = (signature, vendor_ai_normalize(question))
    if cache_key in cache:
        return cache[cache_key]
    results = vendor_ai_rank(question, vendor_ai_index(store))
    cache[cache_key] = results
    # Keep session memory bounded while retaining the newest searches.
    if len(cache) > 32:
        del cache[next(iter(cache))]
    return results


def vendor_ai_rank(question: str, index: list[dict]) -> list[dict]:
    terms = vendor_ai_terms(question)
    question_text = vendor_ai_normalize(question)
    ranked = []
    for item in index:
        haystack = item.get("_normalized_text") or vendor_ai_normalize(f"{item['title']} {item['text']}")
        score = 0
        for term in terms:
            if term in haystack:
                score += 8 if " " in term else 4
        if question_text and question_text in haystack:
            score += 24
        if item["title"].lower() == question_text:
            score += 30
        if any(company in haystack for company in vendor_ai_tokens(question_text)[:3]):
            score += 12
        score += item["priority"] * 5 + item["score_hint"]
        if score > 0:
            ranked.append({**item, "score": score})
    ranked.sort(key=lambda row: (-row["score"], row["priority"], row["title"].lower()))
    unique = []
    seen = set()
    for item in ranked:
        key = (
            item.get("vendor", ""),
            item.get("product", item.get("title", "")),
            item.get("sku", ""),
            item.get("source_file", ""),
        )
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return unique[:6]


def _display_value(value, fallback: str = "Not found") -> str:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return fallback
    text = re.sub(r"\s+", " ", str(value)).strip()
    return text[:180] if text else fallback


def vendor_ai_format(question: str, results: list[dict]) -> str:
    if not results:
        return (
            "There is no matching vendor, document, catalogue, or price record in this dashboard yet. "
            "Upload vendor files first; then I can search the saved catalogue and price records. "
            "Use the Web search shortcut below for public company information."
        )
    lines = ["### Internal vendor results"]
    if any(item["source"] == "Persisted catalogue/price records" for item in results):
        if any(token in vendor_ai_normalize(question) for token in ("compare", "cheapest", "price", "prices", "cost", "rate")):
            lines = ["### Internal price comparison"]
    for i, item in enumerate(results[:5], 1):
        lines.extend([
            f"**{i}. {_display_value(item.get('product') or item.get('title'))}**",
            f"- **Vendor:** {_display_value(item.get('vendor'))}",
        ])
        if item["source"] == "Persisted catalogue/price records":
            lines.extend([
                f"- **Brand:** {_display_value(item.get('brand'))}",
                f"- **Model / code:** {_display_value(item.get('sku'))}",
                f"- **Specification:** {_display_value(item.get('specification'))}",
                f"- **Pack / unit:** {_display_value(item.get('pack_size') or item.get('unit'))}",
                f"- **Price:** {_display_value(item.get('price'))}",
                f"- **GST:** {_display_value(item.get('gst'))}",
                f"- **Source:** {_display_value(item.get('source_file'))}",
                f"- **Sheet / page:** {_display_value(item.get('source_sheet'))} / {_display_value(item.get('source_page'))}",
            ])
        else:
            lines.extend([
                f"- **Source:** {_display_value(item.get('source_file'))}",
                f"- **Details:** {_display_value(item.get('text'))}",
            ])
    lines.append(f"\n**Found:** {len(results[:5])} matching records  ")
    lines.append(f"**Vendors:** {len({item.get('vendor') for item in results[:5] if item.get('vendor')})}  ")
    lines.append(f"**Sources searched:** {len({item.get('source_file') for item in results[:5] if item.get('source_file')})}")
    if "contact" in vendor_ai_normalize(question) or "details" in vendor_ai_normalize(question):
        lines.append("Tip: review the vendor company records and any uploaded price lists or contact files for phone, email, address and website details.")
    return "\n".join(lines)


def vendor_ai_page():
    st.subheader("Vendor AI Assistant")
    st.caption("Search your vendor master data, uploaded documents, price lists and catalogues using natural-language questions.")
    if st.session_state.pop("vendor_ai_clear_query", False):
        st.session_state["vendor_ai_query"] = ""
    if store.vendors().empty and store.documents().empty and store.product_records().empty:
        st.info("This workspace has no saved vendor files yet. Upload a catalogue, price list, or vendor document before searching.")
        if st.button("Go to Upload documents", key="vendor_ai_upload"):
            go_to("Upload documents")
            st.rerun()
    suggestion_cols = st.columns(3)
    for idx, suggestion in enumerate(VENDOR_AI_SUGGESTIONS):
        with suggestion_cols[idx % 3]:
            if st.button(suggestion, key=f"vendor_ai_suggestion_{idx}", use_container_width=True):
                st.session_state["vendor_ai_run"] = suggestion

    if "vendor_ai_run" in st.session_state:
        candidate = st.session_state.pop("vendor_ai_run")
        if candidate:
            with st.spinner("Searching vendor records and product prices..."):
                results = vendor_ai_search(store, candidate)
            response = vendor_ai_format(candidate, results)
            _store_vendor_ai_search(candidate, response, results)
            st.session_state.pop("vendor_ai_query", None)

    query = st.text_input(
        "Search vendors, products, catalogues, prices, companies...",
        placeholder="Ask anything about vendors, products, prices or companies...",
        key="vendor_ai_query",
    )
    if st.button("Search dashboard", type="primary", use_container_width=True):
        if query.strip():
            with st.spinner("Searching vendor records and product prices..."):
                results = vendor_ai_search(store, query.strip())
            response = vendor_ai_format(query.strip(), results)
            _store_vendor_ai_search(query.strip(), response, results)
            st.session_state["vendor_ai_clear_query"] = True
            st.rerun()

    if not st.session_state.get("vendor_ai_conversation"):
        st.info("Ask a question to search the vendor database and uploaded documents. Results are weighted to keep vendor records first and uploaded catalogues next.")

    history = sorted(
        st.session_state.get("vendor_ai_search_history", []),
        key=lambda entry: entry["timestamp"],
        reverse=True,
    )
    if history:
        st.markdown("### Recent searches")
        for entry in history:
            with st.expander(f"{entry['timestamp']}  ·  {entry['query']}", expanded=entry is history[0]):
                st.caption(f"{entry['result_count']} matching result(s) · {entry['vendor_count']} vendor(s)")
                st.markdown(entry["response"])

    if st.session_state.get("vendor_ai_conversation"):
        last_question = ""
        for message in reversed(st.session_state["vendor_ai_conversation"]):
            if message["role"] == "user":
                last_question = message["content"]
                break
        if last_question:
            web_url = "https://www.google.com/search?q=" + quote_plus(last_question)
            st.link_button("Search the web for this company or product", web_url, use_container_width=True)


def _store_vendor_ai_search(query: str, response: str, results: list[dict]):
    """Persist the assistant result for this Streamlit session, newest first on display."""
    timestamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    entry = {
        "timestamp": timestamp,
        "query": query,
        "response": response,
        "result_count": len(results),
        "vendor_count": len({item.get("vendor") for item in results if item.get("vendor")}),
    }
    st.session_state.setdefault("vendor_ai_search_history", []).append(entry)
    st.session_state.setdefault("vendor_ai_conversation", [])
    st.session_state["vendor_ai_conversation"].extend([
        {"role": "user", "content": query, "timestamp": timestamp},
        {"role": "assistant", "content": response, "timestamp": timestamp},
    ])


def reset_filters():
    for key in list(st.session_state):
        if key in {"company_search", "status_filter", "company_selection", "last_row_selection"} or str(key).startswith(("export_", "zip_")):
            del st.session_state[key]
    # Clear the current dashboard view without deleting persisted vendor data.
    st.session_state["view_cleared"] = True
    st.session_state["notice"] = "Dashboard view cleared. Summary counters are 0; your saved companies and documents are still stored."


def show_saved_data():
    st.session_state["view_cleared"] = False
    st.session_state["notice"] = "Saved dashboard data is visible again."


def go_to(page_name: str):
    # Never mutate the radio widget key after it has been instantiated in the same run.
    st.session_state["pending_page"] = page_name


def switch_dashboard():
    st.session_state["pending_page"] = (
        "Catalogue & prices" if st.session_state.get("workspace_mode") == "Vendor" else "Companies & documents"
    )


def open_checklist():
    go_to("Companies & documents")
    st.session_state["view_cleared"] = False


def open_upload():
    go_to("Upload documents")
    st.session_state["view_cleared"] = False


def open_data_reset():
    go_to("Data & backups")
    st.session_state["reset_request"] = True


def refresh(message: str):
    dashboard_snapshot.clear()
    st.session_state["view_cleared"] = False
    st.session_state["notice"] = message
    for key in list(st.session_state):
        if str(key).startswith(("export_", "zip_", "backup_download")):
            del st.session_state[key]
    st.rerun()


def execute_delete_all_data():
    """Run the destructive reset as a widget callback, before the next Streamlit rerun."""
    acknowledged = bool(st.session_state.get("reset_acknowledged"))
    confirmation = str(st.session_state.get("reset_confirmation", "")).strip()
    if not acknowledged or confirmation != "RESET HISTORY":
        st.session_state["reset_error"] = "Tick the confirmation box and type RESET HISTORY exactly."
        return
    try:
        store.reset_data("RESET HISTORY")
        dashboard_snapshot.clear()
        status = store.reset_status()
        if not status.get("clean", False):
            raise RuntimeError("Some dashboard data is still present after reset.")
        st.session_state["view_cleared"] = False
        st.session_state["pending_page"] = "Companies & documents"
        st.session_state["reset_completed"] = True
        st.session_state["notice"] = "Delete All Data complete. Vendor profiles, companies, documents, history, backups and uploaded ZIP files are empty. All counters are 0."
        st.session_state.pop("reset_error", None)
        for key in list(st.session_state):
            if key in {"last_upload", "expected_count", "company_search", "company_selection", "status_filter", "uploaded_zip_selection"} or str(key).startswith(("export_", "zip_", "backup_download")):
                st.session_state.pop(key, None)
    except Exception as error:
        logging.getLogger(__name__).exception("Delete All Data failed")
        st.session_state["reset_error"] = str(error) if isinstance(error, (ValueError, RuntimeError, OSError)) else "Delete All Data failed. Close any open files and retry."


# A reset callback runs before the app reruns, so clear its widget state here before
# the reset widgets are instantiated again.
if st.session_state.pop("reset_completed", False):
    st.session_state.pop("reset_confirmation", None)
    st.session_state.pop("reset_acknowledged", None)


# Apply requested navigation before the sidebar widgets are instantiated.
pending_page = st.session_state.pop("pending_page", None)

vendors, documents, upload_archives, aliases, review_queue = dashboard_snapshot(
    store, store_cache_key(store), store.search_index_signature()
)
checklist = build_checklist(vendors, documents)
counts = dashboard_counts(vendors, documents)
view_cleared = bool(st.session_state.get("view_cleared", False))
display_counts = {k: 0 for k in counts} if view_cleared else counts

with st.sidebar:
    st.markdown('<div class="brand"><div class="brand-icon">VD</div><div><div class="brand-name">Vendor Workspace</div><div class="brand-sub">Documents, organised.</div></div></div>', unsafe_allow_html=True)
    workspace = st.segmented_control(
        "Dashboard",
        ["Organizer", "Vendor"],
        default="Vendor",
        key="workspace_mode",
        on_change=switch_dashboard,
        help="Both dashboards use the same saved files and data.",
    )
    if workspace == "Organizer":
        navigation = ["Organize companies", "Find products", "Import ZIP files", "Export & backups"]
        page_map = {
            "Organize companies": "Companies & documents",
            "Find products": "Catalogue & prices",
            "Import ZIP files": "Upload documents",
            "Export & backups": "Data & backups",
        }
        captions = [
            "Company and name-wise document folders",
            "Search one product instead of opening a full catalogue",
            "Import a ZIP and extract catalogues and prices",
            "Download Excel files and one-shot ZIP exports",
        ]
    else:
        navigation = ["Companies & documents", "Catalogue & prices", "Vendor contacts", "Upload documents", "Uploaded ZIPs", "Review files", "🤖 Vendor AI Assistant", "Data & backups"]
        page_map = {item: item for item in navigation}
        captions = [
            "Yes / No checklist + company downloads",
            "Extracted products and prices",
            "Vendor contact profiles, import and verification",
            "Add a new vendor batch",
            "Original ZIP uploads saved here",
            "Only files that need correction",
            "Natural-language vendor search and company answers",
            "Backup, restore or reset saved data",
        ]
    if pending_page:
        matching_label = next((label for label, target in page_map.items() if target == pending_page), None)
        if matching_label:
            st.session_state["page"] = matching_label
    elif st.session_state.get("page") not in navigation:
        st.session_state["page"] = navigation[0]
    page_label = st.radio(
        "Navigate",
        navigation,
        key="page",
        captions=captions,
    )
    page = page_map[page_label]
    st.divider()
    if store.cloud:
        st.success("Saved to cloud database")
        st.caption("Files and records are stored in PostgreSQL.")
    elif setting("CLOUD_DEPLOYMENT").strip().lower() in {"1", "true", "yes", "on"}:
        st.warning("Temporary cloud disk. Set DATABASE_URL for permanent uploads.")
    else:
        st.success("Saved on this computer")
        st.caption("Successful files are in vendor_data/files, temporary work uses vendor_data/temporary, and files that fail during processing are quarantined in vendor_data/failed_files.")
    st.caption("Vendor workspace · local records protected")
    if setting("APP_PASSWORD") and st.button("Sign out", width="stretch"):
        st.session_state.clear(); st.rerun()

header, upload_col, checklist_col, clear_col, reset_col = st.columns([4.0, 1.25, 1.4, 1.15, 1.35], vertical_alignment="center")
header.title("Organizer Dashboard" if workspace == "Organizer" else "Vendor Document Dashboard")
upload_col.button("Upload documents", key="open_upload", on_click=open_upload, width="stretch", help="Upload a company-folders ZIP or document files.")
checklist_col.button("Yes / No checklist", key="open_checklist", on_click=open_checklist, width="stretch", help="Open the company-wise document checklist and Excel export.")
if view_cleared:
    clear_col.button("Show saved data", key="show_saved_data", on_click=show_saved_data, width="stretch", help="Show the saved companies and documents again.")
else:
    clear_col.button("Clear search", key="reset_filters", on_click=reset_filters, width="stretch", help="Clear the dashboard view and show 0 summary counters without deleting saved data.")
reset_col.button("Reset all history", key="open_reset", on_click=open_data_reset, width="stretch", help="Delete ALL dashboard data, history, backups and uploaded ZIP files. The dashboard returns to 0 / 0 / 0 / 0.")
if notice := st.session_state.pop("notice", None):
    st.success(notice)

st.markdown('<div class="summary-label">Workspace overview</div>', unsafe_allow_html=True)
m1, m2, m3, m4 = st.columns(4)
m1.metric("Vendor headcount", f"{display_counts['companies']:,}", help="Unique companies across saved vendor records and assigned documents. Multiple files do not increase headcount.")
m2.metric("Stored documents", f"{display_counts['stored_files']:,}", help="Available document records. Identical bytes uploaded again for the same company do not increase this count.")
m3.metric(f"All {len(DOCUMENT_TYPES)} types available", f"{display_counts['complete_companies']:,}", help="Every checklist category has a classified file; this is not a validity/compliance score.")
m4.metric("Needs review", f"{display_counts['review_files']:,}", help="Unassigned, unclassified or unavailable document files.")
document_type_counts = {
    document_type: int(documents.loc[
        documents.available & documents.types.map(lambda types: document_type in types),
        "company_key",
    ].nunique())
    for document_type in DOCUMENT_TYPES
}
if view_cleared:
    document_type_counts = {document_type: 0 for document_type in DOCUMENT_TYPES}
st.markdown('<div class="type-label">Document coverage</div>', unsafe_allow_html=True)
for start in range(0, len(DOCUMENT_TYPES), 5):
    type_columns = st.columns(5)
    for column, document_type in zip(type_columns, DOCUMENT_TYPES[start:start + 5]):
        column.metric(
            document_type,
            f"{document_type_counts[document_type]:,}",
            help=f"Unique companies with at least one available {document_type} file. Multiple files for one company count once.",
        )
if view_cleared:
    st.info("Dashboard view is cleared, so the summary shows 0. Saved data is still stored. Click **Show saved data** to bring it back, or use **Reset all data** to actually delete the active records.")
else:
    st.caption("Headcount is unique companies. Document totals count files, and document-type cards count classified files.")

if page == "Upload documents":
    st.subheader("Upload vendor documents")
    st.write("Upload your company-folders ZIP here. The dashboard will detect companies, classify files, update the Yes / No checklist, and keep existing saved records. Exact repeats are skipped.")
    source_mode = st.radio("Import source", ["Google Drive ZIP (large files)", "Upload ZIP directly (large files)", "Local ZIP path (large files)", "Upload small files"], horizontal=True, key="import_source")
    drive_link = ""
    local_zip_path = ""
    uploads = []
    if source_mode == "Local ZIP path (large files)":
        local_zip_path = st.text_input("ZIP file path on this computer", placeholder=r"C:\Users\you\Downloads\vendors.zip")
        st.caption("For a large ZIP already on this computer, paste its full Windows path. The file is read directly from disk, so it does not use the browser upload limit.")
    elif source_mode == "Google Drive ZIP (large files)":
        drive_link = st.text_input("Google Drive ZIP link", placeholder="https://drive.google.com/file/d/.../view")
        st.caption("Downloads directly to the server in small chunks, then saves documents one at a time. The link must allow downloads without signing in. Keep the original ZIP in Drive; it will not be copied to Uploaded ZIPs. Transfer speed depends on Drive and your server. Keep this tab open during import.")
    else:
        if source_mode == "Upload ZIP directly (large files)":
            st.caption("Choose a ZIP directly from your computer. Browser uploads are supported up to 2 GB per file; for larger files, use Local ZIP path or Google Drive.")
        else:
            st.caption("For large ZIPs, use the direct upload, Local ZIP path or Google Drive options above.")
        uploads = st.file_uploader("Choose document ZIP or files", type=["zip"]+sorted(e.lstrip(".") for e in ALLOWED_EXTENSIONS), accept_multiple_files=True, key="document_uploads")
    with st.expander("Optional settings"):
        single_company = st.text_input("Company for loose files only", key="loose_company", help="Leave blank for company-folder ZIPs. This assigns every selected file to one company.")
        use_pdf = st.checkbox("Read PDF headings for unclear filenames", value=False, help="Optional local text extraction. No OCR or external service. Scans can still need review.")
        expected = st.number_input("Expected company count (0 = not specified)", min_value=0, value=0, step=1)
    if st.button("Save documents", key="save_documents", disabled=not (uploads or drive_link.strip() or local_zip_path.strip()), type="primary", width="stretch"):
        progress = st.empty()
        with st.spinner("Reading folders and saving documents..."):
            try:
                def show_progress(i, path):
                    if i == 1 or i % 10 == 0:
                        progress.caption(f"Saving file {i}: {path.rsplit('/', 1)[-1]}")
                if local_zip_path.strip():
                    local_path = Path(local_zip_path.strip().strip('"'))
                    if not local_path.is_file() or local_path.suffix.lower() != ".zip":
                        raise ValueError("Enter the full path to an existing .zip file on this computer.")
                    with local_path.open("rb") as local_file:
                        result = import_documents(store, [DiskUpload(local_file, local_path.name)], single_company, use_pdf, show_progress, retain_archive=False)
                elif drive_link.strip():
                    with download_drive_zip(drive_link, lambda n: progress.caption(f"Downloaded {n / 1024**2:,.0f} MB...")) as downloaded:
                        result = import_documents(store, [downloaded], single_company, use_pdf, show_progress, retain_archive=False)
                else:
                    result = import_documents(store, uploads, single_company, use_pdf, show_progress)
            except Exception as error:
                st.error(str(error) if isinstance(error, ValueError) else "Import interrupted. Check the Drive download permission, server disk space and connection, then retry. Previously saved documents remain available.")
                st.stop()
        progress.empty()
        st.session_state["last_upload"] = result.to_dict()
        st.session_state["expected_count"] = int(expected)
        refresh(f"Saved {result.saved_files} new documents. {result.duplicate_files} repeats skipped. {result.detected_companies} companies identified in this upload. Total vendor head count is now {result.total_companies}.")
    last = st.session_state.get("last_upload")
    if not last:
        last = next((e["details"] for e in store.history() if e["action"] == "Document upload"), None)
    if last:
        for note in last.get("notes", []):
            st.info(note)
        st.subheader("Last upload summary")
        summary = pd.DataFrame([{
            "Companies in upload": last["detected_companies"], "Total vendor head count": last.get("total_companies", len(vendors)),
            "Files processed": last["processed_files"], "New documents": last["saved_files"],
            "Repeated files": last["duplicate_files"], "Skipped / failed": len(last["issues"])}])
        show_table(summary)
        st.caption("Source: " + last["source"] + ". Vendor head count is cumulative and unique: existing vendors are counted once, and new vendor names from later ZIPs are added automatically.")
        expected_count = st.session_state.get("expected_count", 0)
        if expected_count and expected_count != last["detected_companies"]:
            st.warning(f"You expected {expected_count} companies; this upload identified {last['detected_companies']}. Check the company list below. Counts are not padded.")
        with st.expander(f"Show {last['detected_companies']} company names from this upload"):
            show_table(pd.DataFrame({"No.": range(1,len(last["company_names"])+1), "Company Name": last["company_names"]}))
        if last["issues"]:
            st.warning("Some files were skipped or could not be saved. Review these before treating the batch as complete.")
            show_table(pd.DataFrame(last["issues"]))
            failed = store.failed_files()
            if not failed.empty:
                st.caption("Files that reached processing but failed are retained separately for review.")
                show_table(failed)
    with st.expander("Optional: import a company list from Excel"):
        master = st.file_uploader("Company list", type=["xlsx", "csv"], key="vendor_master")
        st.caption("Use a Company Name or Vendor Name column. A Yes in this list is not evidence of an uploaded document.")
        if st.button("Save company list", disabled=master is None):
            try:
                count = store.upsert_vendors(read_vendor_file(master))
                refresh(f"Saved or matched {count} company names.")
            except Exception as error:
                st.error(str(error) if isinstance(error, ValueError) else "Company list could not be imported.")

elif page == "Companies & documents":
    if view_cleared:
        st.subheader("Dashboard view cleared")
        st.write("Search results and summary counters are hidden. Your saved data has not been deleted.")
        st.button("Show saved data", key="show_saved_data_main", on_click=show_saved_data, type="primary")
        st.stop()
    st.subheader("Find a company")
    col1, col2 = st.columns([3, 1])
    search = col1.text_input("Search company", placeholder="Type a company name...", key="company_search")
    status = col2.selectbox("Show", ["All companies", "Missing documents", "All types available", "Needs review"], key="status_filter")
    filtered = filter_checklist(checklist, search, status)
    scoped = documents[documents.company_key.isin(filtered.company_key)]
    st.caption(f"Showing {len(filtered)} of {len(checklist)} companies | {int(scoped.available.sum())} stored documents in these results")
    if filtered.empty:
        st.info("No company matches. Use Clear search to remove filters." if len(checklist) else "Start with Upload documents in the left menu. Your company folders will appear here.")
    else:
        st.markdown("### Yes / No document checklist")
        view = filtered.drop(columns=["company_key", "canonical_id"], errors="ignore").copy()
        view.insert(0, "No.", range(1, len(view) + 1))
        view["Completion"] = view["Completion"].map(lambda v: f"{v:.0%}")
        show_table(view)
        st.caption("Yes = a classified file is available for that company. No = no classified file was found in that category. Review files separately before treating a No as final.")
        checklist_dl1, checklist_dl2 = st.columns(2)
        visible_excel_name = export_filename(filtered.iloc[0]["Company Name"], "Checklist", "xlsx") if len(filtered) == 1 else "All_Vendors_Checklist.xlsx"
        visible_csv_name = export_filename(filtered.iloc[0]["Company Name"], "Checklist", "csv") if len(filtered) == 1 else "All_Vendors_Checklist.csv"
        checklist_dl1.download_button("Download visible checklist - Excel", workbook_bytes(filtered, scoped, True, aliases), visible_excel_name, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", width="stretch", key="visible_excel")
        checklist_dl2.download_button("Download visible checklist - CSV", csv_bytes(view), visible_csv_name, "text/csv", width="stretch", key="visible_csv")
        st.divider()
        st.markdown("### Company documents")
        options = filtered.company_key.tolist()
        mapping = dict(zip(filtered.company_key, filtered["Company Name"]))
        if st.session_state.get("company_selection") not in options:
            st.session_state["company_selection"] = options[0]
        selected = st.selectbox("Select company", options, format_func=mapping.get, key="company_selection")
        company = mapping[selected]
        company_docs = documents[documents.company_key == selected]
        company_checklist = checklist[checklist.company_key == selected]
        signature = hashlib.sha256((selected + repr(company_docs[["id","types_json","reviewed","available","file_hash"]].to_dict("records"))).encode()).hexdigest()
        with st.container(border=True):
            st.subheader(company)
            row = company_checklist.iloc[0]
            st.caption(f"{int(company_docs.available.sum())} documents saved | {row['Available']} of {len(DOCUMENT_TYPES)} document types available | {row['Needs review']} to review")
            x1,x2 = st.columns(2)
            x1.download_button("Download company Excel", workbook_bytes(company_checklist, company_docs, True, aliases),
                export_filename(company,"Checklist","xlsx"), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", width="stretch", key="company_excel")
            if x2.button("Prepare all company documents", disabled=company_docs.empty, width="stretch", key="prepare_company_zip"):
                with st.spinner("Preparing this company's files..."):
                    st.session_state["zip_company"] = (signature, store.company_zip(company, company_docs))
            value = st.session_state.get("zip_company")
            if value and value[0] == signature:
                st.download_button("Download " + company + " documents ZIP", value[1], export_filename(company,"Documents","zip"), "application/zip", type="primary", width="stretch", key="company_zip_download")
            st.caption("Excel and ZIP filenames include the selected company name. The ZIP includes its checklist and document folders.")
            for category in DOCUMENT_TYPES + ["Other documents"]:
                rows = company_docs[company_docs.types.map(lambda ts: category in ts if category in DOCUMENT_TYPES else not ts)]
                available = int(rows.available.sum())
                yes_no = "Yes" if available else "No"
                label = f"{category}  |  {yes_no}  |  {available} file(s)" if category in DOCUMENT_TYPES else f"Other documents  |  {available} file(s)"
                with st.expander(label):
                    if rows.empty:
                        st.caption("No file available in this category.")
                    for row_number, doc in enumerate(rows.itertuples(index=False)):
                        filename_col, preview_col = st.columns([8.5, 1.5], vertical_alignment="center")
                        filename_col.text(doc.filename)
                        detail = supporting_category(doc.filename) if not doc.types else doc.method
                        st.caption(f"{detail or 'Needs review'} | {doc.size_bytes / 1024:,.0f} KB")
                        payload = document_bytes(store, doc.id, doc.file_hash) if doc.available else None
                        if payload is not None:
                            preview_token = f"{category}_{doc.id}_{row_number}"
                            preview_key = f"preview_{preview_token}"
                            if preview_col.button("👁", key=preview_key, help="Preview this document before downloading."):
                                st.session_state["preview_document_id"] = preview_token
                            if st.session_state.get("preview_document_id") == preview_token:
                                with st.container(border=True):
                                    preview_title, close_preview = st.columns([5, 1])
                                    preview_title.markdown(f"**Preview: {doc.filename}**")
                                    if close_preview.button("Close", key=f"close_{preview_token}"):
                                        st.session_state.pop("preview_document_id", None)
                                        st.rerun()
                                    show_document_preview(doc.filename, payload)
                            st.download_button("Download file", payload, doc.filename,
                                mimetypes.guess_type(doc.filename)[0] or "application/octet-stream", key=f"file_{preview_token}")
                        else:
                            st.warning("Original bytes unavailable. Re-upload this file; it does not count as Yes.")
        with st.expander("Document coverage across these companies"):
            import plotly.graph_objects as go
            values=[int((filtered[t]=="Yes").sum()) for t in DOCUMENT_TYPES]
            fig=go.Figure(go.Bar(x=values,y=DOCUMENT_TYPES,orientation="h",text=values,textposition="outside",cliponaxis=False))
            fig.update_layout(title="Companies with each document type",height=355,margin=dict(l=20,r=45,t=55,b=35),showlegend=False)
            fig.update_xaxes(title=f"Companies (out of {len(filtered)})",range=[0,max(1,len(filtered)*1.12)],dtick=max(1,len(filtered)//8))
            fig.update_yaxes(autorange="reversed")
            st.plotly_chart(fig,width="stretch",config={"displayModeBar":False})

elif page == "Catalogue & prices":
    st.subheader("Catalogue and price records")
    st.caption("Upload catalogue or price files here to extract products, identify vendors, and sync vendor details into the shared contact list. Re-importing the same document is safe.")
    with st.form("catalogue_direct_upload", clear_on_submit=True):
        catalogue_uploads = st.file_uploader(
            "Upload catalogue or price sheets",
            type=["xlsx", "xls", "csv", "pdf", "docx", "txt"],
            accept_multiple_files=True,
            key="catalogue_direct_upload_files",
        )
        forced_company = st.text_input(
            "Company/vendor name (optional)",
            help="Use this only when every uploaded file belongs to the same vendor. Leave blank for automatic identification.",
            key="catalogue_direct_upload_company",
        )
        upload_catalogues = st.form_submit_button("Upload and integrate", type="primary")
    st.caption("Vendor names are matched despite capitalization or missing spaces. Uncertain matches remain in Vendor contacts for verification. Upload VENDER CONTACT LIST.xlsx there to sync contact details.")
    if upload_catalogues:
        if not catalogue_uploads:
            st.error("Choose at least one catalogue or price file to upload.")
        else:
            try:
                with st.spinner("Extracting catalogue rows and syncing vendor profiles..."):
                    result = import_documents(
                        store,
                        catalogue_uploads,
                        forced_company=forced_company,
                        retain_archive=False,
                    )
                st.session_state["catalogue_import_result"] = result.to_dict()
                refresh(
                    f"Catalogue upload complete: {result.saved_files} new files, "
                    f"{result.duplicate_files} repeats, {result.saved_product_records} new product records."
                )
            except Exception as error:
                st.error(str(error) if isinstance(error, ValueError) else "Catalogue upload failed. Previously saved records were retained.")
    latest_catalogue_import = st.session_state.get("catalogue_import_result")
    if latest_catalogue_import:
        st.markdown("#### Latest catalogue upload")
        st.dataframe(pd.DataFrame([{
            "Files processed": latest_catalogue_import["processed_files"],
            "New files": latest_catalogue_import["saved_files"],
            "Repeated files": latest_catalogue_import["duplicate_files"],
            "New product records": latest_catalogue_import["saved_product_records"],
            "Review files": latest_catalogue_import["review_files"],
            "Vendors detected": latest_catalogue_import["detected_companies"],
        }]), hide_index=True, width="stretch")
        if latest_catalogue_import["issues"]:
            st.warning("Some files need attention. Saved records have been retained.")
            show_table(pd.DataFrame(latest_catalogue_import["issues"]))
    export_signature = store.search_index_signature()
    prepared_export = st.session_state.get("catalogue_price_export")
    if st.button(
        "Export company-wise catalogue & prices — Excel",
        icon=":material/download:",
        key="prepare_company_wise_catalogue_price_export",
        help="Prepare an Excel workbook with one tab per company. Original files stay stored in their checklist folders and backups.",
    ):
        with st.spinner("Preparing the company-wise Excel workbook..."):
            export_records = store.product_records()
            if export_records.empty:
                st.warning("There are no catalogue or price records to export yet.")
            else:
                st.session_state["catalogue_price_export"] = (
                    export_signature,
                    catalogue_price_workbook_bytes(export_records),
                )
        prepared_export = st.session_state.get("catalogue_price_export")
    if prepared_export and prepared_export[0] == export_signature:
        st.download_button(
            "Download company-wise catalogue & prices — Excel",
            prepared_export[1],
            "Company_Wise_Catalogue_and_Prices.xlsx",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            help="Download the prepared company-wise workbook.",
            icon=":material/download:",
            key="company_wise_catalogue_price_export",
        )
        st.caption("The Excel file is ready. Downloading it does not change the checklist, stored documents, or backups.")
    else:
        st.caption("Prepare the Excel file only when you need it. This keeps the dashboard fast to open.")
    with st.form("catalogue_search_form", border=False):
        search = st.text_input(
            "Search products, SKUs, descriptions or vendors",
            key="product_search",
        )
        record_type = st.selectbox("Record type", ["All", "catalogue", "price"], key="product_record_type")
        st.form_submit_button("Apply catalogue filters", icon=":material/search:")
    record_kind = "" if record_type == "All" else record_type
    filter_key = (search.strip().casefold(), record_kind)
    if st.session_state.get("catalogue_page_filter") != filter_key:
        st.session_state["catalogue_page_filter"] = filter_key
        st.session_state["catalogue_page"] = 1
    total_records = store.product_record_count(search, record_kind)
    page_size = 200
    page_count = max(1, (total_records + page_size - 1) // page_size)
    st.session_state["catalogue_page"] = min(st.session_state.get("catalogue_page", 1), page_count)
    page_number = int(st.number_input(
        "Page", min_value=1, max_value=page_count, step=1, key="catalogue_page",
    ))
    offset = (page_number - 1) * page_size
    records = store.product_records(search, record_kind, limit=page_size, offset=offset)
    st.metric("Extracted records", f"{total_records:,}")
    if total_records:
        st.caption(
            f"Showing {offset + 1:,}–{offset + len(records):,} of {total_records:,} matching records. "
            "Search covers the full catalogue; use Excel export for all matching details."
        )
    if records.empty:
        st.info("No extracted catalogue or price rows match this search yet.")
    else:
        profile_frame = store.vendor_profiles().set_index("company_key")
        records["vendor_email"] = records.company_key.map(profile_frame.email).fillna("")
        records["vendor_mobile"] = records.company_key.map(profile_frame.mobile).fillna("")
        product_display_columns = [
            "company_name", "record_type", "product_name", "sku", "brand", "specification",
            "pack_size", "unit", "price", "mrp", "gst", "currency", "source_file",
            "source_sheet", "source_page", "extraction_confidence", "vendor_mobile",
            "vendor_email", "extracted_at",
        ]
        # Keep legacy product rows visible while a hot-reloaded Store/schema catches up.
        records = records.reindex(columns=list(dict.fromkeys([*records.columns, *product_display_columns])), fill_value="")
        display = records[product_display_columns].rename(columns={
            "company_name": "Vendor", "record_type": "Type", "product_name": "Product", "sku": "SKU",
            "brand": "Brand", "specification": "Specification", "pack_size": "Pack", "unit": "Unit",
            "price": "Price", "mrp": "MRP", "gst": "GST", "currency": "Currency", "source_file": "Source file",
            "source_sheet": "Sheet", "source_page": "Page", "extraction_confidence": "Confidence",
            "vendor_mobile": "Vendor mobile", "vendor_email": "Vendor email", "extracted_at": "Last price update",
        })
        show_table(display)
        record_labels = {
            int(row.id): f"{row.product_name} · {row.company_name} · {row.sku or 'No model'}"
            for row in records.itertuples(index=False)
        }
        selected_record_id = st.selectbox("Open product details", list(record_labels),
                                          format_func=record_labels.get, key="catalogue_product_detail")
        selected_record = records[records.id == selected_record_id].iloc[0]
        price_comparison = store.product_vendor_prices(str(selected_record.product_name))
        st.markdown(f"#### Vendor-wise prices: {selected_record.product_name}")
        if price_comparison.empty:
            st.caption("No vendor price comparison is available for this product yet.")
        else:
            show_table(price_comparison.rename(columns={
                "company_name": "Vendor", "sku": "Model / SKU", "price": "Price",
                "mrp": "MRP", "gst": "GST", "source_file": "Catalogue",
                "extracted_at": "Last Updated",
            }))
        selected_vendor = profile_frame.loc[selected_record.company_key] if selected_record.company_key in profile_frame.index else None
        st.markdown("#### Product and vendor details")
        details = {
            "Product": selected_record.product_name, "Model / SKU": selected_record.sku,
            "Vendor": selected_record.company_name, "Specification": selected_record.specification,
            "Category": selected_record.product_category, "Pack size": selected_record.pack_size,
            "Purchase price": selected_record.price, "MRP": selected_record.mrp,
            "GST": selected_record.gst, "Last updated": selected_record.extracted_at,
            "Catalogue": selected_record.source_file,
        }
        if selected_vendor is not None:
            details["Vendor contact"] = selected_vendor.get("contact_person", "")
            details["Mobile"] = selected_vendor.get("mobile", "")
            details["Email"] = selected_vendor.get("email", "")
        show_table(pd.DataFrame([details]))
        payload = document_bytes(store, int(selected_record.document_id), str(selected_record.document_hash))
        if payload is not None:
            st.download_button(
                "Download source catalogue / price document",
                payload, str(selected_record.source_file), key=f"download_product_document_{selected_record.id}",
            )

elif page == "Vendor contacts":
    st.subheader("Vendor contact list and profiles")
    st.caption("Vendor profiles are stored against the same company keys used by catalogue documents and product rows. Imports append missing details and place conflicting matches into verification.")
    metrics = store.vendor_dashboard_counts()
    metric_rows = [
        ("Total Vendors", "total_vendors"), ("Verified Vendors", "verified_vendors"),
        ("New Vendors", "new_vendors"), ("Vendors Without Contact Details", "vendors_without_contact"),
        ("Vendors Without Products", "vendors_without_products"), ("Duplicate Vendor Alerts", "duplicate_alerts"),
        ("Unmatched Catalogue Records", "unmatched_catalogue_records"),
    ]
    for offset in range(0, len(metric_rows), 4):
        metric_columns = st.columns(4)
        for column, (label, key) in zip(metric_columns, metric_rows[offset:offset + 4]):
            column.metric(label, f"{metrics[key]:,}")

    st.markdown("#### Import existing VENDER CONTACT LIST")
    contact_upload = st.file_uploader(
        "Choose VENDER CONTACT LIST.xlsx or a CSV contact list",
        type=["xlsx", "xls", "csv"],
        key="vendor_contact_import",
    )
    st.caption("Imported records are matched by GSTIN, email, mobile and normalized company name. Original workbook rows are not deleted or changed.")
    if st.button("Import and sync contact list", key="import_vendor_contacts", disabled=contact_upload is None, type="primary"):
        try:
            contact_frame = read_vendor_contacts(contact_upload)
            imported = store.import_vendor_contacts(contact_frame, contact_upload.name)
            refresh(
                f"Contact import complete: {imported['created']} new vendors, "
                f"{imported['updated']} matched profiles, {imported['review']} records awaiting verification."
            )
        except Exception as error:
            st.error(str(error) if isinstance(error, ValueError) else "Contact list could not be imported. Existing records were retained.")

    with st.expander("Add a vendor manually"):
        with st.form("create_vendor_profile"):
            new_company = st.text_input("Company Name", key="new_vendor_company")
            new_contact = st.text_input("Contact Person", key="new_vendor_contact")
            new_mobile = st.text_input("Mobile Number", key="new_vendor_mobile")
            new_email = st.text_input("Email Address", key="new_vendor_email")
            new_gstin = st.text_input("GSTIN", key="new_vendor_gstin")
            create_vendor = st.form_submit_button("Create and verify vendor")
        if create_vendor:
            if not new_company.strip():
                st.error("Enter a company name.")
            else:
                try:
                    store.sync_vendor_profile({
                        "company_name": new_company, "contact_person": new_contact,
                        "mobile": new_mobile, "email": new_email, "gstin": new_gstin,
                    }, "Manual vendor creation", verified=True)
                    refresh("Vendor profile created and linked to the shared vendor master.")
                except Exception as error:
                    st.error(str(error) if isinstance(error, ValueError) else "Vendor profile could not be created.")

    st.markdown("#### Vendor profiles")
    profiles = store.vendor_profiles()
    if profiles.empty:
        st.info("No vendor profiles yet. Import the contact workbook or upload a catalogue/price document.")
    else:
        show_columns = [
            "canonical_id", "company_name", "contact_person", "mobile", "whatsapp", "alternate_numbers",
            "email", "alternate_email", "full_address", "city", "state", "pin_code", "gstin", "website",
            "vendor_type", "product_categories", "product_count", "catalogue_count",
            "verification_status", "vendor_status", "profile_updated_at",
        ]
        show_table(profiles[show_columns].rename(columns={
            "canonical_id": "Vendor ID", "company_name": "Company Name", "contact_person": "Contact Person",
            "mobile": "Mobile", "whatsapp": "WhatsApp", "alternate_numbers": "Alternate Numbers",
            "email": "Email", "alternate_email": "Alternate Email", "full_address": "Full Address",
            "city": "City", "state": "State", "pin_code": "PIN Code", "gstin": "GSTIN",
            "website": "Website", "vendor_type": "Vendor Type", "product_categories": "Product Categories",
            "product_count": "Products", "catalogue_count": "Catalogues",
            "verification_status": "Verification", "vendor_status": "Status",
            "profile_updated_at": "Last Updated",
        }))
        st.download_button(
            "Download synced vendor contact list (CSV)",
            profiles[show_columns].to_csv(index=False).encode("utf-8-sig"),
            "VENDER_CONTACT_LIST_SYNCED.csv",
            "text/csv",
            key="download_vendor_contacts",
        )

        st.markdown("#### Review or verify a vendor profile")
        vendor_labels = dict(zip(profiles.company_key, profiles.company_name))
        selected_vendor = st.selectbox("Vendor profile", profiles.company_key.tolist(),
                                       format_func=vendor_labels.get, key="vendor_profile_selection")
        selected_profile = profiles[profiles.company_key == selected_vendor].iloc[0]

        def profile_text(field: str) -> str:
            value = selected_profile.get(field, "")
            return "" if pd.isna(value) else str(value)

        with st.form(f"edit_vendor_profile_{selected_vendor}"):
            contact_person = st.text_input("Contact Person", profile_text("contact_person"))
            mobile = st.text_input("Mobile Number", profile_text("mobile"))
            whatsapp = st.text_input("WhatsApp Number", profile_text("whatsapp"))
            alternate_numbers = st.text_input("Alternate Numbers", profile_text("alternate_numbers"))
            email = st.text_input("Email Address", profile_text("email"))
            alternate_email = st.text_input("Alternate Email", profile_text("alternate_email"))
            full_address = st.text_area("Full Address", profile_text("full_address"))
            city = st.text_input("City", profile_text("city"))
            state = st.text_input("State", profile_text("state"))
            pin_code = st.text_input("PIN Code", profile_text("pin_code"))
            gstin = st.text_input("GSTIN", profile_text("gstin"))
            website = st.text_input("Website", profile_text("website"))
            vendor_type = st.selectbox(
                "Manufacturer / Distributor / Dealer / Supplier",
                ["", "Manufacturer", "Distributor", "Dealer", "Supplier"],
                index=(["", "Manufacturer", "Distributor", "Dealer", "Supplier"].index(profile_text("vendor_type"))
                       if profile_text("vendor_type") in {"", "Manufacturer", "Distributor", "Dealer", "Supplier"} else 0),
            )
            product_categories = st.text_input("Product Categories", profile_text("product_categories"))
            vendor_status = st.selectbox(
                "Vendor Status", ["Active", "Inactive"],
                index=0 if profile_text("vendor_status") != "Inactive" else 1,
            )
            verify_submit = st.form_submit_button("Save and verify these details", type="primary")
        if verify_submit:
            try:
                store.sync_vendor_profile({
                    "company_name": vendor_labels[selected_vendor],
                    "contact_person": contact_person, "mobile": mobile, "whatsapp": whatsapp,
                    "alternate_numbers": alternate_numbers, "email": email, "alternate_email": alternate_email,
                    "full_address": full_address, "city": city, "state": state, "pin_code": pin_code,
                    "gstin": gstin, "website": website, "vendor_type": vendor_type,
                    "product_categories": product_categories,
                }, "Manual profile verification", verified=True, target_company_key=selected_vendor)
                store.set_vendor_status(selected_vendor, vendor_status)
                refresh("Vendor profile saved and verified. Linked product and catalogue records use the same vendor profile.")
            except Exception as error:
                st.error(str(error) if isinstance(error, ValueError) else "Vendor profile could not be saved.")

    recent = metrics["recently_updated"]
    st.markdown("#### Recently updated vendors")
    if recent:
        show_table(pd.DataFrame(recent).rename(columns={
            "company_name": "Company Name", "profile_updated_at": "Last Updated",
        }))
    else:
        st.caption("No vendor contact profiles have been updated yet.")

    contact_queue = store.vendor_match_queue()
    st.markdown("#### Unmatched / verification queue")
    if contact_queue.empty:
        st.success("No vendor contact matches need manual verification.")
    else:
        show_table(contact_queue[["detected_name", "candidate_company_key", "source", "reason", "created_at"]].rename(columns={
            "detected_name": "Detected Name", "candidate_company_key": "Possible Vendor",
            "source": "Source", "reason": "Reason", "created_at": "Detected At",
        }))
        queue_labels = {
            int(row.id): f"{row.detected_name or 'Name missing'} — {row.reason}"
            for row in contact_queue.itertuples(index=False)
        }
        if profiles.empty:
            st.info("Create or import a vendor profile before resolving these records.")
        else:
            selected_queue = st.selectbox("Select a record to verify", list(queue_labels),
                                          format_func=queue_labels.get, key="vendor_contact_review_selection")
            selected_target = st.selectbox("Link to existing vendor", profiles.company_key.tolist(),
                                           format_func=vendor_labels.get, key="vendor_contact_review_target")
            if st.button("Confirm match and verify contact details", key="confirm_vendor_contact_match"):
                try:
                    store.resolve_vendor_contact_review(int(selected_queue), selected_target)
                    refresh("Vendor match confirmed and profile synchronized.")
                except Exception as error:
                    st.error(str(error) if isinstance(error, ValueError) else "Vendor match could not be verified.")

    st.caption("To add or sync product catalogues, use Upload documents. Rows with a clear Company/Vendor column or company-named worksheet are mapped to that vendor; records without a reliable match remain unmatched.")
    catalogue_records = store.product_records()
    unmatched_records = catalogue_records[
        catalogue_records.company_key.fillna("").eq("")
        | ~catalogue_records.company_key.isin(profiles.company_key if not profiles.empty else [])
    ] if not catalogue_records.empty else catalogue_records
    if not unmatched_records.empty:
        with st.expander(f"Show {len(unmatched_records):,} unmatched catalogue records"):
            show_table(unmatched_records[["company_name", "product_name", "sku", "source_file", "source_sheet"]].rename(columns={
                "company_name": "Vendor", "product_name": "Product", "sku": "Model / SKU",
                "source_file": "Catalogue", "source_sheet": "Sheet",
            }))

elif page == "Uploaded ZIPs":
    st.subheader("Uploaded ZIP Files")
    st.write("Every original vendor ZIP saved through the dashboard appears here separately. Downloading returns the exact original ZIP bytes and original filename.")
    if upload_archives.empty:
        st.info("No ZIP upload has been archived yet. Go to Upload documents and save a vendor ZIP.")
    else:
        unique_vendors = vendors.drop_duplicates("company_key")
        company_names = unique_vendors.sort_values("company_name", key=lambda s: s.str.casefold()).company_name.tolist()
        st.metric("Company head count", f"{len(company_names):,}", help="Unique companies currently stored in the dashboard across all uploaded ZIP files.")
        st.caption(f"One cumulative count across {len(upload_archives)} uploaded ZIP file(s). A company uploaded in multiple ZIPs is counted once.")

        with st.expander(f"Show {len(company_names)} company names"):
            if company_names:
                show_table(pd.DataFrame({"No.": range(1, len(company_names)+1), "Company Name": company_names}))
            else:
                st.caption("No companies are currently stored.")

        st.markdown("#### Download uploaded ZIP files")
        st.caption("These are source-archive downloads only; their contents are not used as separate company head counts.")
        for row in upload_archives.itertuples(index=False):
            with st.container(border=True):
                c1, c2 = st.columns([3.6, 1.4], vertical_alignment="center")
                c1.markdown(f"**{row.filename}**")
                c1.caption(f"{int(row.processed_files)} files read | {round(int(row.size_bytes)/(1024*1024),1)} MB")
                payload = store.read_upload_archive(row.id)
                if payload is not None:
                    c2.download_button(f"Download {row.filename}", payload, row.filename, "application/zip", type="primary", width="stretch", key=f"download_uploaded_zip_{row.id}")
                else:
                    c2.warning("ZIP unavailable")

elif page == "Review files":
    st.subheader("Check unclear documents")
    if not review_queue.empty:
        st.markdown("### Company match review queue")
        show_table(review_queue[["detected_name", "possible_company", "canonical_id", "confidence", "evidence", "source", "status"]].rename(columns={"detected_name":"Detected name", "possible_company":"Possible company", "canonical_id":"Company ID", "confidence":"Confidence", "evidence":"Evidence", "source":"Source", "status":"Status"}))
        st.caption("These records were not automatically merged because the company match was uncertain.")
    st.caption("Recognised supporting certificates stay under Other documents. Only unclear classifications and unavailable files need attention.")
    show_all=st.checkbox("Show all documents for correction")
    queue=documents if show_all else documents[documents.needs_review | ~documents.available]
    show_table(queue[["company_name","filename","method","reason"]].rename(columns={"company_name":"Company Name","filename":"File","method":"Classification","reason":"Reason"}))
    if not queue.empty:
        lookup={int(r.id):f"{r.company_name or 'Unassigned'} | {r.filename}" for r in queue.itertuples(index=False)}
        selected_doc=st.selectbox("Select file to review",list(lookup),format_func=lookup.get)
        doc=queue[queue.id==selected_doc].iloc[0]
        with st.form(f"review_{selected_doc}"):
            company=st.text_input("Correct company name",value=doc.company_name)
            types=st.multiselect("Document type(s)",DOCUMENT_TYPES,default=doc.types)
            st.caption("Leave types empty to confirm a supporting/non-checklist document.")
            note=st.text_input("Note (optional)")
            submit=st.form_submit_button("Save correction",type="primary")
        if submit:
            try:
                store.correct_document(selected_doc,company,types,note)
                refresh("Correction saved. The company checklist is updated.")
            except Exception as error:
                st.error(str(error) if isinstance(error,ValueError) else "Correction could not be saved. Check storage access.")
        data=document_bytes(store, selected_doc, doc.file_hash)
        if data is not None:
            st.download_button("Download original for review",data,doc.filename,key="review_download")
        st.caption("Source path: "+doc.original_path)
    else:
        st.success("No files are waiting for review.")

elif page == "🤖 Vendor AI Assistant":
    vendor_ai_page()

else:
    st.subheader("Data storage & backups")
    if store.cloud:
        st.success("PostgreSQL storage is configured. Files, company records and reset backups are saved there.")
    else:
        st.info("Local data is saved in the vendor_data folder beside app.py. Closing the browser or resetting search does not delete it.")
        st.caption("For Streamlit Community Cloud, configure DATABASE_URL. Its local disk is not guaranteed to persist.")
    st.caption("Password protection is a shared-team control, not individual roles. Restrict app access when using PAN, Aadhaar and bank documents.")
    st.markdown("#### Download or restore a checkpoint")
    if st.button("Prepare full data backup",key="prepare_backup"):
        try:
            with st.spinner("Creating a backup..."):
                st.session_state["backup_download"] = store.backup_bytes()
        except Exception as error:
            st.error(str(error) if isinstance(error,ValueError) else "Backup failed. Saved data was not changed.")
    if data:=st.session_state.get("backup_download"):
        st.download_button("Download data backup",data,"Vendor_Dashboard_Backup.zip","application/zip")
    with st.expander("Restore Checkpoint"):
        restore_file=st.file_uploader("Backup ZIP made by this dashboard",type=["zip"],key="restore_upload")
        if st.button("Restore Checkpoint",disabled=restore_file is None):
            try:
                result=store.restore_backup(restore_file.getvalue())
                refresh(f"Restored {result['restored']} documents; {result['duplicates']} repeats skipped. Existing data was kept.")
            except Exception as error:
                st.error(str(error) if isinstance(error,ValueError) else "Restore could not finish. Existing data was kept; check the backup and retry.")
        backups=store.backup_list()
        if backups:
            ids=[b["id"] for b in backups]
            picked=st.selectbox("Saved checkpoints",ids)
            b1,b2=st.columns(2)
            if b1.button("Restore Checkpoint"):
                try:
                    result=store.restore_backup(store.read_backup(picked))
                    refresh(f"Restored {result['restored']} documents from the saved reset backup.")
                except Exception:
                    st.error("Restore failed. Existing data was kept; check storage and retry.")
            if b2.button("Download checkpoint"):
                st.session_state["backup_download"] = store.read_backup(picked)
                st.rerun()
    st.subheader("Delete ALL dashboard data")
    with st.container(border=True):
        st.error("**Permanent delete:** this removes every company, classified document/file, upload-history row, saved backup and every original ZIP in Uploaded ZIP Files. This action cannot be undone.")
        status_before = store.reset_status()
        active_items = sum(int(status_before.get(k, 0)) for k in ("companies", "vendor_profiles", "vendor_match_queue", "documents", "history", "backups", "uploaded_zips", "legacy_documents", "legacy_vendors", "stored_document_files", "stored_zip_files", "other_runtime_files"))
        c1, c2, c3 = st.columns(3)
        c1.metric("Companies to delete", int(status_before.get("companies", 0)))
        c2.metric("Documents to delete", int(status_before.get("documents", 0)))
        c3.metric("Uploaded ZIPs to delete", int(status_before.get("uploaded_zips", 0)))
        if active_items == 0:
            st.success("Everything is already empty. You can still run the reset again to verify a clean state.")
        acknowledged = st.checkbox("I understand this permanently deletes ALL dashboard data and ALL uploaded ZIP files.", key="reset_acknowledged")
        confirmation = st.text_input("Type RESET HISTORY to confirm", key="reset_confirmation", placeholder="RESET HISTORY")
        reset_ready = bool(acknowledged and confirmation.strip() == "RESET HISTORY")
        st.button(
            "DELETE ALL DATA NOW",
            type="primary",
            disabled=not reset_ready,
            key="reset_history_button",
            width="stretch",
            on_click=execute_delete_all_data,
        )
        if not reset_ready:
            st.caption("The red delete button activates only after you tick the box and type RESET HISTORY exactly.")
        if reset_error := st.session_state.pop("reset_error", None):
            st.error(reset_error)
    with st.expander("Upload history"):
        rows=[]
        for event in store.history():
            details=event["details"]
            rows.append({"Time (UTC)":event["time"],"Action":event["action"],"Source":details.get("source",""),"Companies in upload":details.get("detected_companies",""),"New files":details.get("saved_files",""),"Repeats":details.get("duplicate_files","")})
        if rows:
            show_table(pd.DataFrame(rows))
        else:
            st.info("No completed uploads yet. Select Upload documents, choose a ZIP, and click Save documents. Large direct and Drive uploads appear here after the import finishes; the original ZIP may remain at its source.")
    with st.expander("Folder structure & matching"):
        st.code("Any handover vendor/\n  01 - Company A/\n    GST.pdf\n    PAN Card.pdf\n  02 - Company B/\n    ISO.pdf\n    Cancelled Cheque.jpg",language="text")
        st.write("Company folders decide ownership. Handover names and generic section folders are ignored, not appended to company names.")
        st.write("Identical bytes within the same company count once. Different document versions remain separate files. A company counts once even with several documents.")
        st.caption("Limits: 5 GB Drive download, 2 GB direct browser upload, 5,000 entries, 128 MB per document and 5 GB expanded data. Large originals remain at their source; skipped files appear in the upload summary.")
    st.subheader("Company name cleanup")
    st.caption("Merge existing records such as 'Alpha Ltd', 'alpha ltd.' and 'Alpha   Ltd' into one company. Documents are retained; identical files are combined.")
    if st.button("Merge duplicate company names", key="merge_duplicate_companies"):
        try:
            result = store.merge_duplicate_companies()
            refresh(f"Merged {result['merged_companies']} duplicate company record(s) and {result['merged_documents']} duplicate document record(s).")
        except Exception:
            logging.getLogger(__name__).exception("Duplicate company merge failed")
            st.error("Duplicate company merge failed. Existing data was not intentionally changed; check storage and retry.")
