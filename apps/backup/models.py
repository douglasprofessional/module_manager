"""Modelos do módulo de backup (adendo 2 — MÓDULO 4).

Define o modelo ``Backup``, que representa um artefato de backup gerado pelo
sistema:

- ``tipo`` ``modulo``: dados de UM app (fixture Django ``.json.gz``, restaurável
  com ``loaddata``);
- ``tipo`` ``completo``: um ``.zip`` com o fixture de todos os dados, o dump
  nativo do banco e, opcionalmente, a árvore de ``MEDIA_ROOT``.

O campo ``arquivo`` guarda SEMPRE apenas o nome relativo dentro de
``settings.BACKUPS_DIR`` (nunca um caminho absoluto vindo do usuário). O acesso
ao arquivo em si passa por ``caminho_absoluto()``/``existe()`` e, no download,
por validação anti path traversal na view.

Enums em PT-BR via ``models.TextChoices``.
"""
from __future__ import annotations

import logging
from pathlib import Path

from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _

logger = logging.getLogger("modulos.backup.models")

# Unidades para humanizar tamanhos de arquivo (base 1024).
_UNIDADES_TAMANHO = ("B", "KB", "MB", "GB", "TB", "PB")

# Mapa status -> classe de selo do design system (reutiliza tag-status--*).
_CLASSES_STATUS = {
    "pendente": "tag-status--pendente",
    "executando": "tag-status--executando",
    "concluido": "tag-status--concluida",
    "erro": "tag-status--erro",
}


class Backup(models.Model):
    """Um artefato de backup gerado pelo sistema (por módulo ou completo)."""

    class Tipo(models.TextChoices):
        MODULO = "modulo", _("Módulo")
        COMPLETO = "completo", _("Completo")
        EASYPANEL = "easypanel", _("Migração EasyPanel")

    class Status(models.TextChoices):
        PENDENTE = "pendente", _("Pendente")
        EXECUTANDO = "executando", _("Executando")
        CONCLUIDO = "concluido", _("Concluído")
        ERRO = "erro", _("Erro")

    tipo = models.CharField(
        _("tipo"),
        max_length=20,
        choices=Tipo.choices,
        default=Tipo.MODULO,
    )
    escopo = models.CharField(
        _("escopo"),
        max_length=100,
        help_text=_("app_label do módulo (backup por módulo) ou 'completo'."),
    )
    rotulo = models.CharField(
        _("rótulo"),
        max_length=160,
        blank=True,
        default="",
        help_text=_("Descrição amigável (ex.: 'Kanban' ou 'Estrutura completa')."),
    )
    arquivo = models.CharField(
        _("arquivo"),
        max_length=255,
        blank=True,
        default="",
        help_text=_("Nome do arquivo relativo dentro de BACKUPS_DIR (nunca caminho absoluto)."),
    )
    tamanho_bytes = models.BigIntegerField(_("tamanho (bytes)"), default=0)
    checksum_sha256 = models.CharField(_("checksum SHA-256"), max_length=64, blank=True, default="")
    incluir_media = models.BooleanField(_("incluir mídia"), default=False)
    status = models.CharField(
        _("status"),
        max_length=20,
        choices=Status.choices,
        default=Status.PENDENTE,
    )
    mensagem = models.TextField(_("mensagem"), blank=True, default="")
    # Autoteste pós-geração: o arquivo passou pelo MESMO validador do envio
    # para restauração? (None = não testado, ex.: backups antigos.)
    restauravel = models.BooleanField(_("restaurável pela tela"), null=True, blank=True)
    restauravel_motivo = models.CharField(_("motivo"), max_length=255, blank=True, default="")
    criado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="backups_gerados",
        verbose_name=_("criado por"),
    )
    criado_em = models.DateTimeField(_("criado em"), auto_now_add=True)
    concluido_em = models.DateTimeField(_("concluído em"), null=True, blank=True)

    class Meta:
        verbose_name = _("backup")
        verbose_name_plural = _("backups")
        ordering = ("-criado_em",)

    def __str__(self) -> str:
        return f"{self.get_tipo_display()} — {self.rotulo or self.escopo}"

    # -- Apresentação -------------------------------------------------------
    def tamanho_texto(self) -> str:
        """Humaniza ``tamanho_bytes`` (ex.: ``1536`` -> ``"1.5 KB"``)."""
        tamanho = float(self.tamanho_bytes or 0)
        for unidade in _UNIDADES_TAMANHO:
            if tamanho < 1024 or unidade == _UNIDADES_TAMANHO[-1]:
                if unidade == "B":
                    return f"{int(tamanho)} {unidade}"
                return f"{tamanho:.1f} {unidade}"
            tamanho /= 1024
        return f"{tamanho:.1f} {_UNIDADES_TAMANHO[-1]}"

    def classe_status(self) -> str:
        """Classe do selo de status (reutiliza ``tag-status--*`` do design system)."""
        return _CLASSES_STATUS.get(self.status, "tag-status--pendente")

    # -- Acesso ao arquivo (uso interno) -----------------------------------
    def caminho_absoluto(self) -> Path:
        """Caminho absoluto do arquivo dentro de ``BACKUPS_DIR`` (uso interno)."""
        return Path(settings.BACKUPS_DIR) / self.arquivo

    def existe(self) -> bool:
        """Indica se o arquivo existe e está dentro de ``BACKUPS_DIR`` (defensivo)."""
        if not self.arquivo:
            return False
        try:
            base = Path(settings.BACKUPS_DIR).resolve()
            alvo = self.caminho_absoluto().resolve()
        except (OSError, ValueError, RuntimeError):
            return False
        dentro = alvo == base or base in alvo.parents
        return dentro and alvo.is_file()

    @classmethod
    def marcar_interrompidos(cls, horas: int = 2) -> int:
        """Execuções presas (processo reiniciado no meio) viram ERRO."""
        from datetime import timedelta

        from django.utils import timezone

        limite = timezone.now() - timedelta(hours=horas)
        return cls.objects.filter(
            status__in=(cls.Status.PENDENTE, cls.Status.EXECUTANDO), criado_em__lt=limite
        ).update(status=cls.Status.ERRO, mensagem="Execução interrompida (o servidor reiniciou durante o backup).")


# Diretório (dentro de BACKUPS_DIR) dos arquivos ENVIADOS para restauração.
SUBDIR_RECEBIDOS = "recebidos"

_CLASSES_STATUS_RESTAURACAO = {
    "validando": "tag-status--executando",
    "pronto": "tag-status--pendente",
    "invalido": "tag-status--erro",
    "executando": "tag-status--executando",
    "concluido": "tag-status--concluida",
    "erro": "tag-status--erro",
}


class Restauracao(models.Model):
    """Um arquivo de backup ENVIADO pelo administrador e sua restauração.

    Fluxo: enviado -> ``validando`` -> ``pronto`` (ou ``invalido``) -> confirmação
    com senha -> ``executando`` -> ``concluido`` (ou ``erro``). O arquivo fica em
    ``BACKUPS_DIR/recebidos/`` com nome gerado pelo sistema; ``nome_original``
    serve apenas para exibição.
    """

    class Status(models.TextChoices):
        VALIDANDO = "validando", _("Validando")
        PRONTO = "pronto", _("Pronto para restaurar")
        INVALIDO = "invalido", _("Inválido")
        EXECUTANDO = "executando", _("Restaurando")
        CONCLUIDO = "concluido", _("Restaurado")
        ERRO = "erro", _("Erro")

    class Assinatura(models.TextChoices):
        VALIDA = "valida", _("Verificada")
        NAO_VERIFICADA = "nao_verificada", _("Não verificada")

    arquivo = models.CharField(_("arquivo"), max_length=255)
    nome_original = models.CharField(_("nome original"), max_length=255, blank=True, default="")
    tamanho_bytes = models.BigIntegerField(_("tamanho (bytes)"), default=0)
    checksum_sha256 = models.CharField(_("checksum SHA-256"), max_length=64, blank=True, default="")
    assinatura = models.CharField(
        _("assinatura"), max_length=20, choices=Assinatura.choices, default=Assinatura.NAO_VERIFICADA
    )
    tipo = models.CharField(_("tipo"), max_length=20, blank=True, default="")
    escopo = models.CharField(_("escopo"), max_length=100, blank=True, default="")
    rotulo = models.CharField(_("rótulo"), max_length=160, blank=True, default="")
    total_midia = models.PositiveIntegerField(_("arquivos de mídia"), default=0)
    resumo = models.JSONField(_("resumo"), default=dict, blank=True)
    status = models.CharField(_("status"), max_length=20, choices=Status.choices, default=Status.VALIDANDO)
    mensagem = models.TextField(_("mensagem"), blank=True, default="")
    restaurar_midia = models.BooleanField(_("restaurar mídia"), default=False)
    backup_seguranca = models.ForeignKey(
        Backup,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="restauracoes_protegidas",
        verbose_name=_("backup de segurança"),
    )
    criado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="backups_enviados",
        verbose_name=_("enviado por"),
    )
    executado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="restauracoes_executadas",
        verbose_name=_("restaurado por"),
    )
    criado_em = models.DateTimeField(_("enviado em"), auto_now_add=True)
    iniciado_em = models.DateTimeField(_("iniciado em"), null=True, blank=True)
    concluido_em = models.DateTimeField(_("concluído em"), null=True, blank=True)

    class Meta:
        verbose_name = _("restauração")
        verbose_name_plural = _("restaurações")
        ordering = ("-criado_em",)

    def __str__(self) -> str:
        return f"Restauração #{self.pk} — {self.rotulo or self.nome_original}"

    def tamanho_texto(self) -> str:
        return Backup(tamanho_bytes=self.tamanho_bytes).tamanho_texto()

    def classe_status(self) -> str:
        return _CLASSES_STATUS_RESTAURACAO.get(self.status, "tag-status--pendente")

    @property
    def em_andamento(self) -> bool:
        return self.status in (self.Status.VALIDANDO, self.Status.EXECUTANDO)

    @property
    def verificada(self) -> bool:
        return self.assinatura == self.Assinatura.VALIDA

    def caminho_absoluto(self) -> Path:
        return Path(settings.BACKUPS_DIR) / SUBDIR_RECEBIDOS / self.arquivo

    def caminho_seguro(self) -> Path | None:
        """Caminho resolvido SÓ se for um arquivo dentro de ``BACKUPS_DIR/recebidos``."""
        if not self.arquivo or Path(self.arquivo).name != self.arquivo:
            return None
        try:
            base = (Path(settings.BACKUPS_DIR) / SUBDIR_RECEBIDOS).resolve()
            alvo = self.caminho_absoluto().resolve()
        except (OSError, ValueError, RuntimeError):
            return None
        if base not in alvo.parents or not alvo.is_file():
            return None
        return alvo

    @classmethod
    def marcar_interrompidos(cls, horas: int = 6) -> int:
        """Validações/restaurações presas (processo reiniciado) viram ERRO.

        Uma restauração interrompida não deixa dados pela metade: ela roda numa
        única transação, desfeita pelo banco quando a conexão cai.
        """
        from datetime import timedelta

        from django.utils import timezone

        limite = timezone.now() - timedelta(hours=horas)
        presos = models.Q(status=cls.Status.VALIDANDO, criado_em__lt=limite) | models.Q(
            status=cls.Status.EXECUTANDO, iniciado_em__lt=limite
        )
        return cls.objects.filter(presos).update(
            status=cls.Status.ERRO,
            mensagem="Execução interrompida (o servidor reiniciou). Nenhuma alteração foi aplicada pela metade.",
        )
