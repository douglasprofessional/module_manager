"""Rotas do módulo de prospecção. Namespace: 'prospeccao' (seção 3 da SPEC)."""
from __future__ import annotations

from django.urls import path

from apps.prospeccao import views

app_name = "prospeccao"

urlpatterns = [
    path("", views.painel, name="painel"),
    path("painel-principal/", views.principal, name="principal"),
    path("empresas/", views.EmpresaListView.as_view(), name="lista"),
    path("empresas/<int:pk>/", views.EmpresaDetailView.as_view(), name="detalhe"),
    path("empresas/<int:pk>/atualizar-google/", views.atualizar_google, name="atualizar_google"),
    path("empresas/<int:pk>/diagnostico-ia/", views.diagnostico_ia, name="diagnostico_ia"),
    path("empresas/<int:pk>/crm/", views.crm_adicionar, name="crm_adicionar"),
    path("buscas/<int:pk>/crm/", views.crm_adicionar_busca, name="crm_adicionar_busca"),
    path("crm/", views.crm, name="crm"),
    path("crm/<int:pk>/excluir/", views.crm_excluir, name="crm_excluir"),
    path("crm/tags/", views.crm_tag_criar, name="crm_tag_criar"),
    path("crm/tags/excluir/", views.crm_tag_excluir, name="crm_tag_excluir"),
    path("conexoes/", views.conexoes, name="conexoes"),
    path("buscas/nova/", views.nova_busca, name="nova_busca"),
    path("buscas/<int:pk>/executar/", views.executar_busca, name="executar_busca"),
]
