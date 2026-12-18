from io import BytesIO

import pandas as pd

from catalogue_extraction import extract_records
from import_service import import_documents
from storage import Store
from vendor_core import classify


class Upload:
    def __init__(self, name, payload):
        self.name = name
        self._payload = payload

    def getvalue(self):
        return self._payload


def workbook_bytes():
    output = BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        pd.DataFrame([
            ["Supplier catalogue", None, None],
            ["Product code", "Product name", "Price"],
            ["G-1", "Nitrile gloves", "₹ 120.50"],
        ]).to_excel(writer, sheet_name="Products", index=False, header=False)
        pd.DataFrame([
            ["Notes"],
            ["Wheelchair"],
        ]).to_excel(writer, sheet_name="More products", index=False, header=False)
    return output.getvalue()


def test_extracts_all_sheets_and_detects_header_row():
    kind, records = extract_records("Alpha Medical price list.xlsx", workbook_bytes())

    assert kind == "price"
    assert {record["product_name"] for record in records} >= {"Nitrile gloves"}
    assert any(record["source_sheet"] == "Products" and record["price"] == 120.5 for record in records)
    assert all(record["extraction_confidence"] == "high" for record in records)


def test_extracts_structured_catalogue_fields_from_csv():
    content = (
        "Product,Code,Brand,Specification,Pack Size,Price,GST,Availability\n"
        "Surgical Gloves,SG-100,Acme,Latex sterile powder-free,Box of 100,850,12%,In stock\n"
    ).encode()

    kind, records = extract_records("Acme surgical catalogue.csv", content)

    assert kind == "price"
    assert records[0]["product_name"] == "Surgical Gloves"
    assert records[0]["sku"] == "SG-100"
    assert records[0]["brand"] == "Acme"
    assert records[0]["pack_size"] == "Box of 100"
    assert records[0]["gst"] == 12


def test_company_wise_catalogue_rows_include_vendor_identity():
    output = BytesIO()
    pd.DataFrame([
        ["Company Name", "Product Name", "Model", "Price"],
        ["Alpha Medical", "Surgical Gloves", "SG-10", 125],
        ["Beta Devices", "Surgical Gloves", "SG-11", 118],
    ]).to_excel(output, index=False, header=False)

    kind, records = extract_records("Company_Wise_Catalogue_and_Prices.xlsx", output.getvalue())

    assert kind == "price"
    assert {record["vendor_name"] for record in records} == {"Alpha Medical", "Beta Devices"}


def test_import_persists_records_and_restart_is_duplicate_safe(tmp_path):
    upload = Upload("Alpha Medical price list.xlsx", workbook_bytes())
    store = Store(tmp_path)
    first = import_documents(store, [upload], forced_company="Alpha Medical", retain_archive=False)

    assert first.saved_files == 1
    assert len(store.product_records()) == 2
    second = import_documents(Store(tmp_path), [upload], forced_company="Alpha Medical", retain_archive=False)
    assert second.duplicate_files == 1
    assert len(store.product_records()) == 2


def test_import_company_wise_workbook_maps_each_row_to_its_vendor(tmp_path):
    output = BytesIO()
    pd.DataFrame([
        ["Company Name", "Product Name", "Price"],
        ["Alpha Medical", "Surgical Gloves", 125],
        ["Beta Devices", "Surgical Gloves", 118],
    ]).to_excel(output, index=False, header=False)
    upload = Upload("Company_Wise_Catalogue_and_Prices.xlsx", output.getvalue())
    store = Store(tmp_path)

    result = import_documents(store, [upload], retain_archive=False)

    records = store.product_records("Surgical Gloves")
    assert set(records.company_name) == {"Alpha Medical", "Beta Devices"}
    assert set(store.vendors().company_name) == {"Alpha Medical", "Beta Devices"}
    assert result.detected_companies == 2


def test_catalogue_upload_matches_existing_vendor_despite_missing_spaces(tmp_path):
    output = BytesIO()
    pd.DataFrame([
        ["Vendor Name", "Product Name", "Price"],
        ["ACMEMEDICAL", "Surgical Gloves", 125],
    ]).to_excel(output, index=False, header=False)
    upload = Upload("Company_Wise_Catalogue_and_Prices.xlsx", output.getvalue())
    store = Store(tmp_path)
    existing = store.sync_vendor_profile({
        "company_name": "Acme Medical", "email": "verified@acme.example",
    }, "Verified contact list", verified=True)

    result = import_documents(store, [upload], retain_archive=False)

    records = store.product_records("Surgical Gloves")
    profiles = store.vendor_profiles()
    assert result.saved_product_records == 1
    assert len(records) == 1
    assert records.iloc[0].company_key == existing["company_key"]
    assert profiles.iloc[0].company_name == "Acme Medical"
    assert profiles.iloc[0].email == "verified@acme.example"
    assert len(store.vendors()) == 1


def test_catalogue_page_queries_support_exact_totals_and_bounded_rows(tmp_path):
    store = Store(tmp_path)
    payload = b"paged catalogue"
    store.save_document(
        "Alpha Medical/price-list.xlsx", payload,
        classify("Alpha Medical/price-list.xlsx"),
    )
    document_id = store.document_id_for("Alpha Medical/price-list.xlsx", payload)
    store.save_product_records(document_id, [
        {"product_name": f"Product {index}", "record_type": "price", "price": index}
        for index in range(5)
    ])

    assert store.product_record_count(record_type="price") == 5
    page = store.product_records(record_type="price", limit=2, offset=2)
    assert len(page) == 2
    assert set(page.product_name) == {"Product 2", "Product 3"}
    assert store.product_records(record_type="catalogue", limit=2).empty


def test_same_document_is_not_stored_twice_when_vendor_assignment_changes(tmp_path):
    upload = Upload("price list.xlsx", workbook_bytes())
    store = Store(tmp_path)

    assert import_documents(store, [upload], forced_company="Alpha Medical", retain_archive=False).saved_files == 1
    repeat = import_documents(store, [upload], forced_company="Beta Medical", retain_archive=False)

    assert repeat.saved_files == 0
    assert repeat.duplicate_files == 1
    assert len(store.documents()) == 1


def test_backup_restore_reextracts_product_records(tmp_path):
    upload = Upload("Alpha Medical price list.xlsx", workbook_bytes())
    store = Store(tmp_path)
    import_documents(store, [upload], forced_company="Alpha Medical", retain_archive=False)
    backup = store.backup_bytes()

    restored = Store(tmp_path / "restored")
    result = restored.restore_backup(backup)

    assert result["restored"] == 1
    assert len(restored.product_records()) == 2


def test_store_startup_backfills_documents_imported_before_extraction(tmp_path):
    upload = Upload("Alpha Medical price list.xlsx", workbook_bytes())
    store = Store(tmp_path)
    import_documents(store, [upload], forced_company="Alpha Medical", retain_archive=False)
    with store.connection() as db:
        db.execute("DELETE FROM vdd_product_records")

    restarted = Store(tmp_path)

    assert len(restarted.product_records()) == 2


def test_legacy_product_frame_can_be_displayed_with_new_columns():
    legacy = pd.DataFrame([{
        "company_name": "Alpha Medical",
        "record_type": "price",
        "product_name": "Surgical Gloves",
        "sku": "SG-100",
        "unit": "Box",
        "price": 850,
        "currency": "INR",
        "source_sheet": "Products",
    }])
    required = [
        "company_name", "record_type", "product_name", "sku", "brand", "specification",
        "pack_size", "unit", "price", "mrp", "gst", "currency", "source_file",
        "source_sheet", "source_page", "extraction_confidence",
    ]

    display = legacy.reindex(columns=list(dict.fromkeys([*legacy.columns, *required])), fill_value="")

    assert list(display[required].columns) == required
    assert display.loc[0, "product_name"] == "Surgical Gloves"
    assert display.loc[0, "brand"] == ""


def test_search_index_signature_changes_when_products_are_saved(tmp_path):
    store = Store(tmp_path)
    before = store.search_index_signature()
    upload = Upload("Alpha Medical price list.xlsx", workbook_bytes())
    import_documents(store, [upload], forced_company="Alpha Medical", retain_archive=False)

    after = store.search_index_signature()

    assert before[2] == 0
    assert after[2] == 2
    assert before != after
