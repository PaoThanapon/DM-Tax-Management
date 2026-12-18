# DM-Tax-Management

Import/export tax management web app (Thailand ⇄ South Korea, KRW/THB).

Stack: Python 3 · Django · SQLite · Django templates

## Run

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python manage.py migrate
python manage.py runserver
```

## Test

```bash
python manage.py test
```
