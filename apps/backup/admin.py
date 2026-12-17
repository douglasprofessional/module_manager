"""Admin do módulo de backup.

Os campos gerados pelo sistema (``arquivo``, ``checksum_sha256``,
``tamanho_bytes``) e os carimbos de tempo são somente-leitura: são produzidos
pelo serviço, não editados à mão. Nenhum segredo é exibido (o modelo não guarda
segredos).
"""
from __future__ import annotations

from django.contrib import admin
from django.utils.translation import gettext_lazy as _

from apps.backup.models import Backup, Restauracao


@admin.register(Backup)
class BackupAdmin(admin.ModelAdmin):
    """Admin de backups: visão operacional dos artefatos gerados."""

    list_display = ("criado_em", "tipo", "escopo", "status", "tamanho")
    list_filter = ("tipo", "status", "criado_em")
    search_fields = ("rotulo", "escopo", "arquivo")
    readonly_fields = (
        "arquivo",
        "checksum_sha256",
        "tamanho_bytes",
        "criado_em",
        "concluido_em",
    )
    ordering = ("-criado_em",)

    @admin.display(description=_("tamanho"))
    def tamanho(self, obj: Backup) -> str:
        return obj.tamanho_texto()


@admin.register(Restauracao)
class RestauracaoAdmin(admin.ModelAdmin):
    """Somente leitura: restaurações só acontecem pelo fluxo protegido da tela."""

    list_display = ("criado_em", "rotulo", "assinatura", "status", "executado_por")
    list_filter = ("status", "assinatura", "tipo")
    search_fields = ("rotulo", "nome_original", "arquivo")

    def has_add_permission(self, request) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False
