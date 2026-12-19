from django.urls import path
from django.views.generic import RedirectView

from . import views

urlpatterns = [
    path("", RedirectView.as_view(pattern_name="summary"), name="home"),
    path("summary/", views.summary, name="summary"),
    path("summary/csv/", views.summary_csv, name="summary_csv"),
    path("summary/year/", views.summary_year, name="summary_year"),
    path("summary/year/csv/", views.summary_year_csv, name="summary_year_csv"),
    path("suppliers/new/", views.party_add, {"kind": "supplier"}, name="supplier_add"),
    path("customers/new/", views.party_add, {"kind": "customer"}, name="customer_add"),
]

for kind, plural in [("import", "imports"), ("sale", "sales")]:
    urlpatterns += [
        path(f"{plural}/", views.entry_list, {"kind": kind}, name=f"{kind}_list"),
        path(f"{plural}/new/", views.entry_create, {"kind": kind}, name=f"{kind}_create"),
        path(f"{plural}/<int:pk>/", views.entry_detail, {"kind": kind}, name=f"{kind}_detail"),
        path(f"{plural}/<int:pk>/edit/", views.entry_edit, {"kind": kind}, name=f"{kind}_edit"),
        path(f"{plural}/<int:pk>/void/", views.entry_void, {"kind": kind}, name=f"{kind}_void"),
        path(f"{plural}/<int:pk>/restore/", views.entry_void, {"kind": kind, "restore": True}, name=f"{kind}_restore"),
        path(f"{plural}/<int:pk>/lock/", views.entry_lock, {"kind": kind}, name=f"{kind}_lock"),
        path(f"{plural}/<int:pk>/unlock/", views.entry_unlock, {"kind": kind}, name=f"{kind}_unlock"),
    ]
