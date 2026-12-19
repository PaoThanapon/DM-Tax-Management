# DM-Tax-Management

Web app for a K-POP trading company that imports from and exports to South Korea.
It calculates import duty and VAT automatically, converts KRW to THB, keeps invoices
and customs documents with each entry, and produces a monthly tax summary with a CSV download.

Stack: Python 3 · Django · SQLite · Django templates + Bootstrap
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

Start over at any time: `python manage.py reset_data` deletes all products, rates, entries,
change history and attached files (asks first; users are kept, VAT 7% comes back).
Add `--seed` to reload the demo data in the same step.

Open http://127.0.0.1:8000

| Page | URL |
|---|---|
| Monthly summary + CSV | `/summary/` |
| Yearly summary (12 months + total) + CSV | `/summary/year/` |
| Imports (list / new) | `/imports/` |
| Sales & exports (list / new) | `/sales/` |
| Settings: products, duty %, VAT % | `/admin/` |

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

Example: FOB 100,000 · freight 10,000 · insurance 1,000 · duty 10% · VAT 7%
→ CIF 111,000 · duty 11,100 · VAT 8,547 · total 19,647
→ landed cost 122,100 · total paid 130,647.

## Changing rates without breaking history

- Duty % (per product) and VAT % are **histories with effective dates** (`DutyRate`, `VatRate`).
  A rate change is a new row; old rows stay.
- On every save, an entry looks up the rates **in force on its own date** and stores them with
  the computed THB amounts. So changing settings never changes saved entries, and correcting an
  old entry (e.g. wrong product or date) still gets the right rates for that date.
- Entries are edited in the app (`/imports/<id>/edit/`); each edit needs a reason and is stored in
  `EntryChange` with every old → new value, shown on the entry's page.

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
