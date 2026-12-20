# DM-Tax-Management

Web app for a K-POP trading company that imports from and exports to South Korea.
It calculates import duty and VAT automatically, converts KRW to THB, keeps invoices
and customs documents with each entry, and produces a monthly tax summary with a CSV download.

Stack: Python 3, Django, SQLite, Django templates and Bootstrap
Languages: Thai (default) and English — **TH | EN** button in the top bar.

## Run

```bash
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python manage.py migrate
python manage.py seed_demo         # optional: demo data + user admin / admin
python manage.py runserver
```

No demo data wanted? `python manage.py seed_admin` creates only the Settings login (admin / admin;
`--username` / `--password` for your own).

Start over at any time: `python manage.py reset_data` deletes all products, rates, entries,
change history and attached files (asks first; users are kept, VAT 7% comes back) and starts the
ids from 1 again. Add `--seed` to reload the demo data in the same step.

Open http://127.0.0.1:8000

| Page | URL |
|---|---|
| Monthly summary + CSV | `/summary/` |
| Yearly summary (12 months + total) + CSV | `/summary/year/` |
| Imports (list / new; filter by month or a date range, search invoice no.) | `/imports/` |
| Sales & exports (list / new; same filters) | `/sales/` |
| Settings: products, duty %, VAT %, customs exchange rates, suppliers, customers, users (no groups or per-user permissions yet) | `/admin/` |

## Invoices: head and detail

An invoice can hold several products. Each entry is a **head** with one or more **detail** lines:

| Model | Table | Holds |
|---|---|---|
| `ImportHead` | `tax_import_head` | date, supplier invoice no., supplier, currency, rate, freight, insurance, documents, invoice totals |
| `ImportDetail` | `tax_import_detail` | product, quantity, FOB, the product's duty %, its share of freight / insurance, CIF, duty, VAT |
| `SaleHead` | `tax_sale_head` | date, `K-INV-xxxxx`, customer, sale type, currency, rate, documents, totals |
| `SaleDetail` | `tax_sale_detail` | product, quantity, amount |

The form has a row per product ("+ Add product", × to remove). Edit, void, the lock and the change
history work on the whole invoice; the history names the line (`Line 2: FOB`), including lines
added or removed. Migration 0018 turned every earlier entry into a head with one line.

Ids are per table and never reused (SQLite `AUTOINCREMENT`): deleting rows leaves gaps, so links
and history never point at the wrong row. The numbers that must run without gaps are the sales
invoice numbers, and they do. `reset_data` starts every table from 1 again.

## How the tax is calculated

`tax/calc.py` (pure functions, `Decimal`, rounded half-up to 0.01):

```
amounts in KRW → THB (× exchange rate)
CIF        = FOB + freight + insurance
Duty       = CIF × duty %
Import VAT = (CIF + duty) × VAT %
Total tax  = duty + import VAT
Landed cost = CIF + duty            (real cost: import VAT is reclaimed as input VAT)
Total paid  = CIF + duty + import VAT (cash needed at customs)
Sale VAT   = amount × VAT %   (export: 0%)
```

Several products on one import: freight and insurance are for the whole shipment, so they are
shared over the lines **in proportion to each line's FOB** (in THB), the satang left over going to
the lines with the largest remainders so the shares add up exactly. Each line then gets its own
CIF, duty at its own product's rate and VAT; the invoice totals are the sums of the lines. A sale
converts each line and charges VAT once on the invoice total. Each line's FOB is converted to THB
and rounded on its own (it is that product's customs value), so a KRW invoice's THB total is the sum
of the rounded lines and can differ by a satang from converting the KRW total in one go.

Example: FOB 100,000, freight 10,000, insurance 1,000, duty 10% and VAT 7%
give CIF 111,000, duty 11,100, VAT 8,547 and total tax 19,647,
so the landed cost is 122,100 and the total paid 130,647.

## Changing rates without breaking history

- Duty % (per product) and VAT % are **histories with effective dates** (`DutyRate`, `VatRate`).
  A rate change is a new row; old rows stay. A row is in force from its date up to the next
  row's date (its period).
- **Every save looks the rates up by the invoice's date**: a new invoice, an edit (whatever was
  changed: date, product, a line added or removed, products swapped) and a restore. The rates and
  the computed THB amounts are stored with the invoice too, for the record.
- **Settings is strict, so that lookup always gives a saved invoice the rate it already stores:**
  - a row that active (not voided) invoices fall under is locked: it cannot be changed or deleted.
    The Settings pages show "N invoices (locked)" next to it. To change a rate, add a new row with
    the date it takes effect;
  - a new row (or a row moved to another date) cannot start where active invoices already are:
    it must start after the last invoice that uses the row before it;
  - rows nobody uses can be changed and deleted freely.
  So no change in Settings ever alters a saved invoice. Customs exchange rates are not locked:
  the form only fills them in, and the rate stored is the one typed from the documents.
- A voided invoice holds no row, so Settings may change while it is voided. Restoring it prices it
  again with the rates in force on its date and logs every changed value in the history (if its
  date has no rate any more, the restore is refused).
- If a rate changes between Preview and Save, Save is refused with a popup asking to preview again.
- Entries are edited in the app (`/imports/<id>/edit/`); each edit needs a reason and is stored in
  `EntryChange` with every old → new value, shown on the entry's page.

## Customs exchange rates

- Settings → customs exchange rates (`ExchangeRate`): currency, effective date, import rate and
  export rate (THB per 1 KRW), typed from the Customs Department's rate table.
- The entry form fills in the rate in force on the entry's date when KRW is picked or the date
  changes: imports use the import rate, sales the export rate. A note under the field says which
  row it came from; if there is none, the field is left for the user to type. The rate can
  always be changed by hand.
- The entry stores the rate it was saved with, so changing a row never changes a saved entry,
  and an edit page keeps the stored rate unless the date or currency is changed.
- Not automatic: the Customs site answers scripts with 403 and has no public API, so rates are
  typed in Settings. Fetching them is planned for when an official source is available.

## Input rules

- FOB and sale amount > 0, and still at least 0.01 THB after conversion; freight and insurance ≥ 0;
  quantity 1 – 2,147,483,647; duty % and VAT % 0–100.
- Attachments: PDF, JPG or PNG, at most 10 MB.
- Suppliers and customers are tables (`Supplier`, `Customer`) picked from a dropdown. "+ Add" next to
  the dropdown opens a popup that adds a name without leaving the form (an existing name, in any case,
  is picked instead). Names can be renamed in Settings; one that is used by an entry cannot be deleted.
- Concurrency and repeats (covered by `ConcurrencyTests`, which fire requests from several threads):
  - Each entry has a `version` (+1 on every saved edit, void and restore). A save claims it with one
    conditional UPDATE (`WHERE version = <version the form was opened at>`), so of two saves of the
    same form only one goes through, and a form opened before someone else's save, void or restore is
    refused with the typed values kept. An edit writes only the form's fields, never the void columns.
  - A new-entry form carries a one-time `form_token` (unique column): the same form sent twice saves
    once and the second send shows the saved entry. The Save button also sends the form only once.
  - SQLite runs in `IMMEDIATE` transaction mode, so writers queue instead of failing with "database
    is locked", and two sales saved at once get consecutive invoice numbers.
  - Known limits: the edit lock belongs to a browser, not a tab (no login yet), and opening the edit
    page (a GET) takes it. If a rate in Settings changes between Preview and Save, Save is refused
    with a popup asking to preview again (the old preview is removed), so what is saved is what was shown. A file uploaded by a save that then fails stays in `media/`. A file that an edit replaces or drops
  (a new invoice scan; an export changed to domestic loses its export declaration) also stays in
  `media/` on purpose: the change history names it as the old value, so the evidence is kept.
- Migrations cannot be reversed past 0018 (head/detail) once the database has entries: an invoice
  with several products has no single-product form to go back to. (0014, typed supplier/customer
  names into rows, has no way back either.) Back up `db.sqlite3` before migrating.
- Entries are voided, never deleted: "Void entry" asks for a reason (logged in the change history),
  keeps the entry visible but crossed out, and leaves it out of every total, summary and CSV. A voided
  sale keeps its invoice number; a voided import frees its invoice no. (the per-supplier unique rule
  only covers active imports). "Restore" undoes it, also with a reason.
- One person edits an entry at a time (`EditLock`). The edit page takes the lock and renews it every
  minute while it is used (it stops after 15 minutes without typing or clicks, so a forgotten tab does
  not block others); Save or Cancel gives it back, and a closed tab lets it run out after 5 minutes. Anyone else
  sees a "being edited" page that opens the form by itself when the entry is free. A save that comes
  after the lock was lost is refused, with the typed values kept in the form.
- Imports: supplier is required, and an invoice no. may repeat across suppliers but not within one
  supplier (invoice no. case-insensitive; enforced by a DB constraint). Sales: customer is optional.
- Sales: we issue the invoice, so the app numbers it on save: `K-INV-00001`, `K-INV-00002`, …
  Five digits is a minimum width, not a limit (`K-INV-99999` → `K-INV-100000`); the next number
  comes from an integer column (`invoice_seq`), never from comparing text.
- Future dates are allowed (useful for testing).
- CSV downloads prefix text starting with `= + - @` with `'`, so Excel never runs it as a formula.

## Translations

UI text is marked with Django i18n (`{% translate %}`, `gettext_lazy`). Thai strings live in
`locale/th/LC_MESSAGES/django.po`; the compiled `django.mo` is committed, so nothing extra is
needed to run. After changing text:

```bash
python manage.py makemessages -l th --no-wrap --no-location --ignore=.venv
# edit locale/th/LC_MESSAGES/django.po
python manage.py compilemessages -l th --ignore=.venv   # needs GNU gettext
```

The CSV report stays in English so its layout is the same whichever language is selected.

## Deploy

Locally nothing needs setting: without `DJANGO_ENV` the app runs in development mode
(`DEBUG` on, a built-in dev key). On a server, set these environment variables wherever that
host starts the app (shell `export`, systemd `Environment=`, Docker `environment:`, or the
cloud provider's dashboard):

| Variable | Value |
|---|---|
| `DJANGO_ENV` | `production` (turns `DEBUG` off) |
| `DJANGO_SECRET_KEY` | a long random string, kept out of git; the app refuses to start without it |
| `DJANGO_ALLOWED_HOSTS` | comma-separated domains, e.g. `tax.example.com` |

```bash
DJANGO_ENV=production DJANGO_SECRET_KEY=change-me DJANGO_ALLOWED_HOSTS=localhost python manage.py runserver
```

A real deploy also needs a WSGI server (e.g. gunicorn), static files (`collectstatic`) and HTTPS.

## Test

```bash
python manage.py test
```
