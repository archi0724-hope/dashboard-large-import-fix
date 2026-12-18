from io import BytesIO
from pathlib import Path
import zipfile
from unittest.mock import patch

import pandas as pd
from streamlit.testing.v1 import AppTest
from storage import Store
from vendor_core import classify

APP=Path(__file__).resolve().parents[1]/'app.py'


def seed(path):
    store=Store(path)
    for company in ['Alpha Medical','Beta Devices']:
        store.save_document(f'{company}/GST.pdf',company.encode(),classify(f'{company}/GST.pdf'))
    return store


def app(path):
    at=AppTest.from_file(str(APP),default_timeout=40)
    at.secrets['VENDOR_DATA_DIR']=str(path)
    at.secrets['APP_PASSWORD']='test-only-password'
    at.session_state['authenticated']=True
    return at


def test_default_search_reset_totals_and_dropdown(tmp_path):
    store=seed(tmp_path)
    at=app(tmp_path).run(); assert not at.exception
    assert at.metric[0].label == 'Vendor headcount'
    assert at.metric[0].value=='2'
    type_metrics = {item.label: item.value for item in at.metric}
    assert type_metrics['GST'] == '2'
    assert type_metrics['PAN Card'] == '0'
    assert at.get('plotly_chart')
    at.text_input(key='company_search').set_value('Beta').run()
    assert not at.exception and at.metric[0].value=='2' # Global count stays global.
    selector=at.selectbox(key='company_selection')
    assert selector.options==['Beta Devices']
    assert any('Showing 1 of 2 companies' in item.value for item in at.caption)
    at.text_input(key='company_search').set_value('Not found').run()
    assert not at.exception and at.metric[0].value=='2'
    assert not any(x.label=='Select company' for x in at.selectbox)
    at.button(key='reset_filters').click().run()
    assert not at.exception and at.metric[0].value=='0'
    assert len(Store(tmp_path).documents())==2
    at.button(key='show_saved_data').click().run()
    assert not at.exception and at.metric[0].value=='2'


def test_excel_document_preview_shows_first_sheet_as_a_table(tmp_path):
    payload = BytesIO()
    pd.DataFrame({"Product": ["Surgical Gloves"], "Price": [125]}).to_excel(payload, index=False)
    store = Store(tmp_path)
    store.save_document("Alpha Medical/ASF PRICE LIST.xlsx", payload.getvalue(), classify("ASF PRICE LIST.xlsx"))

    at = app(tmp_path).run()
    next(button for button in at.button if button.label == "👁").click().run()

    assert not at.exception
    assert at.get("dataframe")
    assert any("Preview: Sheet1" in caption.value for caption in at.caption)


def test_catalogue_page_displays_vendor_comparison_and_source_document(tmp_path):
    store = Store(tmp_path)
    for company, price, payload in (
        ("Alpha Medical", 125, b"alpha catalogue"),
        ("Beta Devices", 118, b"beta catalogue"),
    ):
        store.sync_vendor_profile(
            {"company_name": company, "email": f"sales@{company.split()[0].lower()}.example"},
            "Contact list",
        )
        store.save_document(
            f"{company}/price-list.xlsx", payload,
            classify(f"{company}/price-list.xlsx", forced_company=company),
        )
        document_id = store.document_id_for(f"{company}/price-list.xlsx", payload)
        store.save_product_records(document_id, [{
            "vendor_name": company, "product_name": "Surgical Gloves",
            "record_type": "price", "price": price, "sku": "SG-10",
        }])

    at = app(tmp_path).run()
    at.radio(key="page").set_value("Catalogue & prices").run()

    assert not at.exception
    assert any(item.label == "Upload catalogue or price sheets" for item in at.file_uploader)
    assert at.selectbox(key="catalogue_product_detail").options
    assert any("Vendor-wise prices" in item.value for item in at.markdown)


def test_password_gate_and_empty_state(tmp_path):
    at=app(tmp_path)
    at.secrets['APP_PASSWORD']='unit-test-only-not-a-real-secret'
    at.session_state['authenticated']=False
    at.run(); assert not at.exception and not at.metric
    at.text_input[0].set_value('unit-test-only-not-a-real-secret')
    at.button[0].click().run()
    assert not at.exception and at.metric[0].value=='0'


def test_vendor_and_organizer_dashboards_are_available(tmp_path):
    seed(tmp_path)
    at = app(tmp_path).run()

    assert not at.exception
    assert at.title[0].value == "Vendor Document Dashboard"
    assert at.segmented_control(key="workspace_mode").options == ["Organizer", "Vendor"]
    assert any(item.label == "Navigate" for item in at.radio)
    assert at.radio(key="page").options == [
        "Companies & documents", "Catalogue & prices", "Vendor contacts", "Upload documents", "Uploaded ZIPs",
        "Review files", "🤖 Vendor AI Assistant", "Data & backups",
    ]
    at.radio(key="page").set_value("Vendor contacts").run()
    assert not at.exception
    assert any(item.label == "Total Vendors" for item in at.metric)
    at.segmented_control(key="workspace_mode").set_value("Organizer").run()
    assert not at.exception
    assert at.title[0].value == "Organizer Dashboard"
    assert at.radio(key="page").options == [
        "Organize companies", "Find products", "Import ZIP files", "Export & backups",
    ]
    at.segmented_control(key="workspace_mode").set_value("Vendor").run()
    assert not at.exception
    assert at.radio(key="page").value == "Catalogue & prices"


def test_upload_duplicate_export_and_navigation(tmp_path):
    buffer=BytesIO()
    with zipfile.ZipFile(buffer,'w') as z:
        z.writestr('Example vendor/01 - Alpha Medical/GST.txt',b'Synthetic GST test fixture')
        z.writestr('Sample vendor/02 - Beta Devices/PAN Card.txt',b'Synthetic PAN test fixture')
        z.writestr('Example vendor/Alpha Medical/scan001.txt',b'Synthetic unclear fixture')
        z.writestr('Example vendor/03 - Empty Company/',b'')
    class Upload:
        name='synthetic-fixture.zip'
        def getvalue(self):return buffer.getvalue()
    def fake_upload(*args,**kwargs):
        return [Upload()] if kwargs.get('key')=='document_uploads' else None
    at=app(tmp_path)
    with patch('streamlit.file_uploader',side_effect=fake_upload):
        at.run()
        at.radio(key='page').set_value('Upload documents').run()
        at.radio(key='import_source').set_value('Upload small files').run()
        at.button(key='save_documents').click().run()
        assert not at.exception
        stored=Store(tmp_path)
        assert len(stored.documents())==3 and len(stored.vendors())==3
        assert len(stored.upload_archives())==1
        assert int(stored.documents().needs_review.sum())==1
        at.button(key='save_documents').click().run()
        assert not at.exception and len(stored.documents())==3
        at.radio(key='page').set_value('Companies & documents').run()
        at.text_input(key='company_search').set_value('Beta').run()
        assert at.selectbox(key='company_selection').options==['Beta Devices']
        at.button(key='prepare_company_zip').click().run()
        assert not at.exception
        data=at.session_state['zip_company'][1]
        with zipfile.ZipFile(BytesIO(data)) as z:
            assert all(p.startswith('Beta_Devices/') for p in z.namelist())
            assert any(p.endswith('Beta_Devices_Checklist.xlsx') for p in z.namelist())
        for page in ['Uploaded ZIPs','Review files','Data & backups']:
            at.radio(key='page').set_value(page).run()
            assert not at.exception


def test_reset_requires_confirmation_and_deletes_uploaded_zips(tmp_path):
    seed(tmp_path)
    at=app(tmp_path).run()
    at.radio(key='page').set_value('Data & backups').run()
    button=at.button(key='reset_history_button')
    assert button.disabled
    next(c for c in at.checkbox if c.label.startswith('I understand')).check()
    at.text_input(key='reset_confirmation').set_value('RESET HISTORY').run()
    button=at.button(key='reset_history_button')
    assert not button.disabled
    button.click().run()
    assert not at.exception and at.metric[0].value=='0'
    store=Store(tmp_path)
    assert store.documents().empty and store.vendors().empty
    assert store.history()==[] and store.backup_list()==[]
    assert store.upload_archives().empty


def test_drive_import_ui(tmp_path):
    from contextlib import contextmanager
    from drive_import import DiskUpload
    output = BytesIO()
    with zipfile.ZipFile(output, 'w') as archive:
        archive.writestr('Batch/Alpha Medical/GST.txt', b'Drive fixture')
    @contextmanager
    def fake_download(link, progress):
        assert link == 'https://drive.google.com/open?id=abcdefghijk'
        progress(len(output.getvalue()))
        yield DiskUpload(BytesIO(output.getvalue()))
    at = app(tmp_path).run()
    at.radio(key='page').set_value('Upload documents').run()
    next(t for t in at.text_input if t.label == 'Google Drive ZIP link').set_value('https://drive.google.com/open?id=abcdefghijk').run()
    with patch('drive_import.download_drive_zip', fake_download):
        at.button(key='save_documents').click().run()
    assert not at.exception
    assert len(Store(tmp_path).documents()) == 1
    assert Store(tmp_path).upload_archives().empty
    assert any('original ZIP not copied' in item.value for item in at.info)


def test_vendor_ai_search_stores_timestamped_history(tmp_path):
    seed(tmp_path)
    at = app(tmp_path).run()
    at.radio(key="page").set_value("🤖 Vendor AI Assistant").run()
    at.button(key="vendor_ai_suggestion_0").click().run()

    assert not at.exception
    history = at.session_state["vendor_ai_search_history"]
    assert len(history) == 1
    assert history[0]["query"] == "Find vendors for surgical gloves"
    assert history[0]["timestamp"]
    assert "vendor results" in history[0]["response"] or "no matching" in history[0]["response"]
    assert len(at.session_state["vendor_ai_result_cache"]) == 1
