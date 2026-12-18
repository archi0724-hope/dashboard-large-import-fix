from io import BytesIO

import pandas as pd

from storage import Store
from vendor_contacts import read_vendor_contacts
from vendor_core import Decision


class Upload:
    def __init__(self, filename, content):
        self.name = filename
        self._content = content

    def getvalue(self):
        return self._content


def test_contact_import_matches_variations_and_preserves_verified_details(tmp_path):
    store = Store(tmp_path)
    created = store.sync_vendor_profile({
        "company_name": "Alpha Medical", "email": "sales@alpha.example",
        "mobile": "+91 98765 43210",
    }, "Seed contact list", verified=True)

    outcome = store.sync_vendor_profile({
        "company_name": "Alpha Medikal", "email": "SALES@alpha.example",
        "mobile": "9123456789",
    }, "Catalogue extraction")

    profiles = store.vendor_profiles()
    assert created["status"] == "created"
    assert outcome["status"] == "updated"
    assert len(profiles) == 1
    assert profiles.iloc[0].company_name == "Alpha Medical"
    assert profiles.iloc[0].mobile == "9876543210"
    assert len(store.vendor_match_queue()) == 1
    queue_id = int(store.vendor_match_queue().iloc[0].id)
    store.resolve_vendor_contact_review(queue_id, created["company_key"])
    assert store.vendor_profiles().iloc[0].mobile == "9123456789"
    assert store.vendor_match_queue().empty


def test_contact_import_flags_ambiguous_names_without_spaces(tmp_path):
    store = Store(tmp_path)
    store.upsert_vendors(pd.DataFrame({"company_name": ["ABC Medical", "A BC Medical"]}))

    outcome = store.sync_vendor_profile(
        {"company_name": "ABCMEDICAL"}, "Catalogue extraction",
    )

    assert outcome["status"] == "review"
    assert len(store.vendors()) == 2
    assert len(store.vendor_match_queue()) == 1


def test_contact_import_reads_headerless_vendor_workbook(tmp_path):
    workbook = BytesIO()
    pd.DataFrame([
        ["index", "medicom", "medicom4international@gmail.com", "9891514065"],
        [0, "SAI INDUSTRIES", "saiindustries999@gmail.com", "9421155423"],
    ]).to_excel(workbook, index=False, header=False)
    upload = Upload("VENDER CONTACT LIST.xlsx", workbook.getvalue())

    records = read_vendor_contacts(upload)
    result = Store(tmp_path).import_vendor_contacts(records, upload.name)
    profiles = Store(tmp_path).vendor_profiles().set_index("company_name")

    assert result["created"] == 2
    assert profiles.loc["medicom", "email"] == "medicom4international@gmail.com"
    assert profiles.loc["SAI INDUSTRIES", "mobile"] == "9421155423"


def test_company_wise_catalogue_rows_map_to_individual_vendors(tmp_path):
    store = Store(tmp_path)
    store.sync_vendor_profile({"company_name": "Alpha Medical"}, "Existing contact list")
    payload = b"catalogue fixture"
    store.save_document(
        "Company_Wise_Catalogue_and_Prices.xlsx",
        payload,
        Decision(None, ("Catalogue",), "Needs review", "Vendor is read from rows."),
    )
    document_id = store.document_id_for("Company_Wise_Catalogue_and_Prices.xlsx", payload)
    store.save_product_records(document_id, [
        {"vendor_name": "Alpha Medikal", "product_name": "Surgical Gloves", "record_type": "price", "price": 125},
        {"vendor_name": "Beta Devices", "product_name": "Surgical Gloves", "record_type": "price", "price": 118},
    ])

    records = store.product_records("Surgical Gloves")
    assert set(records.company_name) == {"Alpha Medical", "Beta Devices"}
    assert set(records.price) == {118, 125}
    assert len(store.vendors()) == 2
    assert store.vendor_dashboard_counts()["vendors_without_products"] == 0


def test_vendor_dashboard_counts_new_profiles_created_in_last_30_days(tmp_path):
    store = Store(tmp_path)
    store.sync_vendor_profile({"company_name": "Recent Medical"}, "Catalogue extraction")
    store.sync_vendor_profile({"company_name": "Old Medical"}, "Catalogue extraction")

    with store.connection() as db:
        db.execute(
            "UPDATE vdd_vendors SET created_at=? WHERE company_name=?",
            ("2000-01-01T00:00:00+00:00", "Old Medical"),
        )

    assert store.vendor_dashboard_counts()["new_vendors"] == 1


def test_document_review_does_not_replace_row_level_vendor_mapping(tmp_path):
    store = Store(tmp_path)
    payload = b"multi vendor catalogue"
    store.save_document(
        "unmatched catalogue.xlsx", payload,
        Decision(None, ("Catalogue",), "Needs review", "Vendor not found in filename."),
    )
    document_id = store.document_id_for("unmatched catalogue.xlsx", payload)
    store.save_product_records(document_id, [
        {"vendor_name": "Alpha Medical", "product_name": "Gloves"},
        {"product_name": "Masks"},
    ])

    store.correct_document(document_id, "Beta Devices", ["Catalogue"])

    records = store.product_records()
    assert dict(zip(records.product_name, records.company_name)) == {
        "Gloves": "Alpha Medical", "Masks": "Beta Devices",
    }
