# DM-Tax-Management

Web app for a K-POP trading company that imports from and exports to South Korea.
It calculates import duty and VAT automatically, converts KRW to THB, keeps invoices
and customs documents with each entry, and produces a monthly tax summary with a CSV download.

Stack: Python 3 · Django · SQLite · Django templates + Bootstrap

## Run

```bash
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python manage.py migrate
python manage.py seed_demo         # optional: demo data + user admin / admin
python manage.py runserver
```

Open http://127.0.0.1:8000

| Page | URL |
|---|---|
| Monthly summary + CSV | `/summary/` |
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

- Duty % is set per product; VAT % is a dated history (`VatRate.effective_from`).
- When an entry is created it **copies** the duty % and the VAT % in force on its date,
  and stores the computed THB amounts. Changing settings later never changes saved entries.

## Test

```bash
python manage.py test
```
