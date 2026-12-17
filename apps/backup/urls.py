"""Rotas do módulo de backup. Namespace: 'backup' (adendo 2 — MÓDULO 4)."""
from __future__ import annotations

from django.urls import path

from apps.backup import views

app_name = "backup"

urlpatterns = [
    path("", views.BackupListView.as_view(), name="lista"),
    path("novo/", views.novo, name="novo"),
    path("<int:pk>/baixar/", views.baixar, name="baixar"),
    path("<int:pk>/excluir/", views.excluir, name="excluir"),
    # Restauração. ATENÇÃO: o Nginx libera uploads grandes SÓ em /backup/restaurar/.
    path("restaurar/", views.restaurar_enviar, name="restaurar"),
    path("restaurar/<int:pk>/", views.restauracao_detalhe, name="restauracao_detalhe"),
    path("restaurar/<int:pk>/excluir/", views.restauracao_excluir, name="restauracao_excluir"),
]
