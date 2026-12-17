"""Formulário do módulo de backup (adendo 2 — MÓDULO 4).

``BackupForm`` coleta o ``tipo`` (módulo/completo), o ``escopo`` (app_label,
escolhido de ``modulos_disponiveis()`` — a ALLOWLIST) e ``incluir_media``.

A validação garante que, quando o tipo é ``modulo``, o escopo esteja de fato na
allowlist (defesa em profundidade — o serviço também revalida). O ``tipo`` usa
``RadioSelect`` para permitir um toggle CSS puro (sem JS inline, respeitando a
CSP ``script-src 'self'``) que mostra/oculta os campos conforme a escolha.
"""
from __future__ import annotations

from django import forms
from django.utils.translation import gettext_lazy as _

from apps.backup.models import Backup
from apps.backup.services import backup_service


def opcoes_modulo() -> list[tuple[str, str]]:
    """Módulos que podem ter backup próprio: só os RESTAURÁVEIS.

    O histórico do próprio módulo de Backup fica de fora: um arquivo dele nunca
    poderia ser restaurado (e todo backup gerado tem de ser utilizável).
    """
    from apps.backup.services.seguranca import APPS_DESCARTADOS

    return [(app, rotulo) for app, rotulo in backup_service.modulos_disponiveis() if app not in APPS_DESCARTADOS]


class BackupForm(forms.Form):
    """Escolhe o tipo, o escopo (quando módulo) e se inclui a mídia."""

    tipo = forms.ChoiceField(
        label=_("Tipo de backup"),
        choices=Backup.Tipo.choices,
        initial=Backup.Tipo.MODULO,
        widget=forms.RadioSelect,
    )
    escopo = forms.ChoiceField(
        label=_("Módulo"),
        required=False,
        widget=forms.Select(attrs={"class": "campo__entrada campo__entrada--select"}),
    )
    incluir_media = forms.BooleanField(
        label=_("Incluir mídia (uploads em MEDIA_ROOT)"),
        required=False,
    )

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        opcoes = opcoes_modulo()
        self.fields["escopo"].choices = [("", _("Selecione um módulo"))] + list(opcoes)

    def clean(self) -> dict:
        """Valida a coerência entre tipo e escopo (allowlist)."""
        dados = super().clean()
        tipo = dados.get("tipo")
        escopo = (dados.get("escopo") or "").strip()

        if tipo == Backup.Tipo.MODULO:
            allowlist = {app_label for app_label, _rotulo in opcoes_modulo()}
            if not escopo or escopo not in allowlist:
                self.add_error(
                    "escopo",
                    forms.ValidationError(
                        _("Selecione um módulo válido para o backup."),
                        code="escopo_invalido",
                    ),
                )
        return dados


# ---------------------------------------------------------------------------
# Restauração (envio de um backup baixado)
# ---------------------------------------------------------------------------
FRASE_CONFIRMACAO = "RESTAURAR"
EXTENSOES_ENVIO = (".zip", ".json.gz")


def limite_envio_bytes() -> int:
    from django.conf import settings

    return int(getattr(settings, "BACKUP_UPLOAD_MAX_MB", 500)) * 1024 * 1024


class EnvioBackupForm(forms.Form):
    """Recebe o arquivo de backup (.zip ou .json.gz antigo) para validação."""

    arquivo = forms.FileField(
        label=_("Arquivo de backup"),
        widget=forms.ClearableFileInput(attrs={"accept": ".zip,.gz", "class": "campo__entrada"}),
    )

    def clean_arquivo(self):
        arquivo = self.cleaned_data["arquivo"]
        nome = (arquivo.name or "").lower()
        if not nome.endswith(EXTENSOES_ENVIO):
            raise forms.ValidationError(
                _("Envie um arquivo .zip (ou .json.gz de versões antigas) gerado pelo módulo de Backup."),
                code="extensao",
            )
        if not arquivo.size:
            raise forms.ValidationError(_("O arquivo está vazio."), code="vazio")
        if arquivo.size > limite_envio_bytes():
            raise forms.ValidationError(
                _("O arquivo passa do limite de %(mb)s MB.") % {"mb": limite_envio_bytes() // (1024 * 1024)},
                code="tamanho",
            )
        return arquivo


class ConfirmarRestauracaoForm(forms.Form):
    """Confirmação forte: senha atual + frase digitada + ciência dos riscos."""

    senha = forms.CharField(
        label=_("Sua senha atual"),
        strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "current-password", "class": "campo__entrada"}),
    )
    frase = forms.CharField(
        label=_("Digite RESTAURAR para confirmar"),
        widget=forms.TextInput(attrs={"autocomplete": "off", "class": "campo__entrada"}),
    )
    restaurar_midia = forms.BooleanField(
        label=_("Restaurar também os arquivos de mídia (logo, fotos, imagens)"), required=False
    )
    ciente_nao_verificado = forms.BooleanField(
        label=_(
            "Entendo que a origem deste arquivo NÃO pôde ser verificada e que ele pode ter sido "
            "alterado depois de baixado."
        ),
        required=False,
    )

    def __init__(self, *args, usuario=None, restauracao=None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.usuario = usuario
        self.restauracao = restauracao
        if not (restauracao and restauracao.total_midia):
            del self.fields["restaurar_midia"]
        if restauracao and restauracao.verificada:
            del self.fields["ciente_nao_verificado"]
        else:
            self.fields["ciente_nao_verificado"].required = True

    def clean_frase(self):
        frase = (self.cleaned_data.get("frase") or "").strip()
        if frase != FRASE_CONFIRMACAO:
            raise forms.ValidationError(_("Digite exatamente RESTAURAR."), code="frase")
        return frase

    def clean_senha(self):
        senha = self.cleaned_data.get("senha") or ""
        if not (self.usuario and self.usuario.check_password(senha)):
            raise forms.ValidationError(_("Senha incorreta."), code="senha")
        return senha
