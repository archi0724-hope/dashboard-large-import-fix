# Vendor Document Dashboard

A Streamlit dashboard for importing vendor document ZIP files, building document checklists, reviewing upload history, and exporting results.

## Features

- Import vendor documents from a local ZIP file or a public Google Drive ZIP link.
- Validate ZIP size, file count, nesting, compression ratio, and file types before import.
- Cache dashboard snapshots by database revision and paginate catalogue searches to keep large workspaces responsive.
- Upload catalogue and price sheets directly from the Catalogue & Prices page; vendor names match across case and spacing variations.
- Detect vendors and document categories automatically.
- Sync imported vendor contacts into database-backed profiles with conservative name, email, mobile and GSTIN matching.
- Extract catalogue vendor identifiers, map company-wise product rows, compare vendor prices and review ambiguous matches.
- Import existing vendor contact workbooks without deleting source rows; verify and export the shared contact master.
- Review Yes/No checklist status and document-type counts.
- Export checklist data as CSV or Excel workbooks.
- Store local data in SQLite/filesystem or use PostgreSQL for durable hosted storage.

## Run Locally

Requires Python 3.12 or newer.

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m streamlit run app.py --server.address 127.0.0.1 --server.port 8501
```

Open <http://127.0.0.1:8501>.

Use **Vendor contacts** to import `VENDER CONTACT LIST.xlsx`. Upload company-wise catalogue and price workbooks through **Upload documents**; vendor/product associations use row company names or company-named worksheet tabs. Conflicting contact details are retained in the verification queue rather than replacing existing verified values.

To enable the local password gate, set `APP_PASSWORD` before starting Streamlit:

```powershell
$env:APP_PASSWORD = "use-a-long-local-password"
```

## Test

```powershell
python -m compileall -q app.py drive_import.py exports.py import_service.py storage.py vendor_core.py vendor_contacts.py catalogue_extraction.py
python -m pytest tests -q
```

## Deploy

See [DEPLOY.md](DEPLOY.md) for Windows and Streamlit Community Cloud deployment instructions.

For hosted deployment:

- Set `APP_PASSWORD` in the platform's secret settings.
- Set `DATABASE_URL` to a PostgreSQL connection string with `sslmode=require`.
- Use `app.py` as the Streamlit entry point.

## Data and Security

- Never commit vendor documents, ZIP uploads, exported workbooks, backups, or `.streamlit/secrets.toml`.
- Keep passwords and database credentials outside source control.
- Use PostgreSQL and provider backups for durable cloud records.
- Google Drive imports must use a link that permits downloading without an interactive sign-in.
- Test with synthetic documents before importing production data.
