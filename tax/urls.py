from django.urls import path
from django.views.generic import RedirectView

from . import views

urlpatterns = [
    path("", RedirectView.as_view(pattern_name="summary"), name="home"),
    path("summary/", views.summary, name="summary"),
    path("summary/csv/", views.summary_csv, name="summary_csv"),
    path("summary/year/", views.summary_year, name="summary_year"),
    path("summary/year/csv/", views.summary_year_csv, name="summary_year_csv"),
]

for kind, plural in [("import", "imports"), ("sale", "sales")]:
    urlpatterns += [
        path(f"{plural}/", views.entry_list, {"kind": kind}, name=f"{kind}_list"),
        path(f"{plural}/new/", views.entry_create, {"kind": kind}, name=f"{kind}_create"),
        path(f"{plural}/<int:pk>/", views.entry_detail, {"kind": kind}, name=f"{kind}_detail"),
        path(f"{plural}/<int:pk>/edit/", views.entry_edit, {"kind": kind}, name=f"{kind}_edit"),
    ]
