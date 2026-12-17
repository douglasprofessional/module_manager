"""Views do módulo de backup (adendo 2 — MÓDULO 4).

Todo o módulo exige **superusuário**: um backup contém os hashes de senha de
todos os usuários e os segredos cifrados; restaurar reescreve o banco. Um
``is_staff`` comum não pode baixar nem restaurar (evita escalada de privilégio).

- ``BackupListView``: backups gerados + restaurações recentes.
- ``novo``: escolhe tipo/escopo/mídia e gera o backup EM SEGUNDO PLANO.
- ``baixar`` (GET): download com validação anti path traversal.
- ``excluir`` (POST): apaga o arquivo (só dentro de ``BACKUPS_DIR``) e o registro.
- ``restaurar_enviar``: recebe um backup baixado e o valida em segundo plano.
- ``restauracao_detalhe``: mostra o conteúdo validado e pede a confirmação
  forte (senha atual + frase + ciência) antes de restaurar.
- ``restauracao_excluir`` (POST): remove o arquivo enviado e o registro.
"""
from __future__ import annotations

import hashlib
import logging
import uuid
from functools import wraps
from pathlib import Path

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.views import redirect_to_login
from django.core.cache import cache
from django.db.models import QuerySet
from django.http import FileResponse, Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render, resolve_url
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_http_methods, require_POST
from django.views.generic import ListView

from apps.backup.forms import BackupForm, ConfirmarRestauracaoForm, EnvioBackupForm, limite_envio_bytes
from apps.backup.models import SUBDIR_RECEBIDOS, Backup, Restauracao
from apps.backup.services import backup_service, restauracao as servico_restauracao
from apps.backup.services.execucao import em_segundo_plano

logger = logging.getLogger("modulos.backup.views")

# Tentativas de senha na confirmação da restauração (por usuário).
LIMITE_TENTATIVAS_SENHA = 5
JANELA_TENTATIVAS_SEGUNDOS = 15 * 60


# ---------------------------------------------------------------------------
# Acesso
# ---------------------------------------------------------------------------
def _eh_superusuario(request: HttpRequest) -> bool:
    usuario = getattr(request, "user", None)
    return bool(usuario is not None and usuario.is_authenticated and usuario.is_superuser)


def _negar(request: HttpRequest) -> HttpResponse:
    if not getattr(request.user, "is_authenticated", False):
        return redirect_to_login(request.get_full_path(), resolve_url(settings.LOGIN_URL), "next")
    return render(request, "erros/403.html", status=403)


def superusuario_requerido(view_func):
    """Exige superusuário (o backup expõe senhas cifradas e reescreve o banco)."""

    @wraps(view_func)
    def _protegida(request: HttpRequest, *args, **kwargs) -> HttpResponse:
        if not _eh_superusuario(request):
            return _negar(request)
        return view_func(request, *args, **kwargs)

    return _protegida


class SuperusuarioRequeridoMixin:
    def dispatch(self, request: HttpRequest, *args, **kwargs) -> HttpResponse:
        if not _eh_superusuario(request):
            return _negar(request)
        return super().dispatch(request, *args, **kwargs)  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Auxiliares
# ---------------------------------------------------------------------------
def _ip(request: HttpRequest) -> str | None:
    """IP do cliente (considera TRUSTED_PROXY_COUNT; ver apps.nucleo.rede)."""
    from apps.nucleo.rede import obter_ip_cliente

    return obter_ip_cliente(request) or None


def _auditar(request: HttpRequest, acao: str, objeto: str = "") -> None:
    """Registra um evento de auditoria sem nunca quebrar o fluxo da view."""
    try:
        from apps.nucleo.models import RegistroAuditoria

        usuario = request.user if getattr(request.user, "is_authenticated", False) else None
        RegistroAuditoria.objects.create(
            usuario=usuario,
            acao=acao,
            objeto_repr=(objeto or "")[:255],
            ip=_ip(request),
        )
    except Exception:  # auditoria é best-effort
        logger.exception("Falha ao registrar auditoria (acao=%s).", acao)


def _dentro_de(caminho: Path, base: Path) -> bool:
    """Confirma que ``caminho`` (já resolvido) está dentro de ``base`` (resolvido)."""
    try:
        return caminho == base or caminho.is_relative_to(base)
    except ValueError:
        return False


def _resolver_dentro_do_diretorio(backup: Backup) -> Path | None:
    """Caminho resolvido do arquivo do backup, só se existir dentro de BACKUPS_DIR."""
    if not backup.arquivo:
        return None
    try:
        base = Path(settings.BACKUPS_DIR).resolve()
        alvo = backup.caminho_absoluto().resolve()
    except (OSError, ValueError, RuntimeError):
        return None
    if not _dentro_de(alvo, base) or not alvo.is_file():
        return None
    return alvo


# ---------------------------------------------------------------------------
# Backups gerados
# ---------------------------------------------------------------------------
class BackupListView(SuperusuarioRequeridoMixin, ListView):
    """Backups gerados (paginados) e as restaurações mais recentes."""

    model = Backup
    template_name = "backup/lista.html"
    context_object_name = "backups"
    paginate_by = 20

    def get_queryset(self) -> QuerySet[Backup]:
        Backup.marcar_interrompidos()
        return Backup.objects.select_related("criado_por").all()

    def get_context_data(self, **kwargs):
        contexto = super().get_context_data(**kwargs)
        Restauracao.marcar_interrompidos()
        restauracoes = list(Restauracao.objects.select_related("criado_por")[:10])
        contexto["restauracoes"] = restauracoes
        contexto["atualizar_sozinho"] = Backup.objects.filter(
            status__in=(Backup.Status.PENDENTE, Backup.Status.EXECUTANDO)
        ).exists() or any(r.em_andamento for r in restauracoes)
        return contexto


def _gerar_backup(tipo: str, escopo: str, incluir_media: bool, usuario_id: int) -> None:
    """Executado em segundo plano: gera o backup escolhido."""
    from apps.contas.models import Usuario

    usuario = Usuario.objects.filter(pk=usuario_id).first()
    if tipo == Backup.Tipo.MODULO:
        backup_service.backup_modulo(escopo, criado_por=usuario)
    elif tipo == Backup.Tipo.EASYPANEL:
        backup_service.backup_easypanel(incluir_media=True, criado_por=usuario)
    else:
        backup_service.backup_completo(incluir_media=incluir_media, criado_por=usuario)


@superusuario_requerido
@csrf_protect
@require_http_methods(["GET", "POST"])
def novo(request: HttpRequest) -> HttpResponse:
    """Escolhe tipo/escopo/mídia e dispara a geração em segundo plano."""
    if request.method == "POST":
        form = BackupForm(request.POST)
        if form.is_valid():
            tipo = form.cleaned_data["tipo"]
            escopo = form.cleaned_data.get("escopo") or ""
            incluir_media = bool(form.cleaned_data.get("incluir_media"))
            em_segundo_plano(_gerar_backup, tipo, escopo, incluir_media, request.user.pk)
            _auditar(request, f"backup:{tipo}_solicitado", objeto=escopo or tipo)
            messages.success(
                request,
                _("Backup iniciado. Esta página se atualiza sozinha até ele ficar pronto."),
                fail_silently=True,
            )
            return redirect("backup:lista")
    else:
        form = BackupForm()

    contexto = {"form": form, "modulos": backup_service.modulos_disponiveis()}
    return render(request, "backup/novo.html", contexto)


@superusuario_requerido
@require_http_methods(["GET"])
def baixar(request: HttpRequest, pk: int) -> HttpResponse:
    """Baixa o arquivo do backup com validação anti path traversal."""
    backup = get_object_or_404(Backup, pk=pk)
    alvo = _resolver_dentro_do_diretorio(backup)
    if alvo is None:
        raise Http404(_("Arquivo de backup não encontrado."))

    _auditar(request, "backup:baixado", objeto=backup.arquivo)
    nome_seguro = Path(backup.arquivo).name
    return FileResponse(open(alvo, "rb"), as_attachment=True, filename=nome_seguro)


@superusuario_requerido
@csrf_protect
@require_POST
def excluir(request: HttpRequest, pk: int) -> HttpResponse:
    """Apaga o arquivo (só se dentro de ``BACKUPS_DIR``) e o registro do backup."""
    backup = get_object_or_404(Backup, pk=pk)
    if backup.status in (Backup.Status.PENDENTE, Backup.Status.EXECUTANDO):
        messages.error(request, _("Aguarde o backup terminar para excluí-lo."), fail_silently=True)
        return redirect("backup:lista")
    rotulo = backup.rotulo or backup.escopo
    arquivo = backup.arquivo

    alvo = _resolver_dentro_do_diretorio(backup)
    if alvo is not None:
        try:
            alvo.unlink()
        except OSError:
            logger.exception("Falha ao remover o arquivo do backup %s.", backup.pk)

    backup.delete()
    _auditar(request, "backup:excluido", objeto=f"{rotulo} ({arquivo})")
    messages.success(request, _("Backup removido."), fail_silently=True)
    return redirect("backup:lista")


# ---------------------------------------------------------------------------
# Restauração
# ---------------------------------------------------------------------------
def _salvar_envio(arquivo) -> tuple[str, int, str]:
    """Grava o upload em BACKUPS_DIR/recebidos com nome do sistema; calcula o SHA-256."""
    diretorio = Path(settings.BACKUPS_DIR) / SUBDIR_RECEBIDOS
    diretorio.mkdir(parents=True, exist_ok=True)
    extensao = ".json.gz" if (arquivo.name or "").lower().endswith(".json.gz") else ".zip"
    nome = f"recebido_{timezone.localtime():%Y%m%d-%H%M%S}_{uuid.uuid4().hex[:8]}{extensao}"
    destino = diretorio / nome
    digest = hashlib.sha256()
    total = 0
    try:
        with open(destino, "xb") as saida:
            for bloco in arquivo.chunks():
                total += len(bloco)
                if total > limite_envio_bytes():
                    raise ValueError("limite")
                digest.update(bloco)
                saida.write(bloco)
    except Exception:
        destino.unlink(missing_ok=True)
        raise
    return nome, total, digest.hexdigest()


def _nome_exibicao(nome: str) -> str:
    """Nome original só para exibição: sem diretórios e sem caracteres de controle."""
    base = Path((nome or "").replace("\\", "/")).name
    return "".join(c for c in base if c.isprintable())[:255]


@superusuario_requerido
@csrf_protect
@require_http_methods(["GET", "POST"])
def restaurar_enviar(request: HttpRequest) -> HttpResponse:
    """Recebe um backup baixado e dispara a validação em segundo plano."""
    if request.method == "POST":
        form = EnvioBackupForm(request.POST, request.FILES)
        if form.is_valid():
            arquivo = form.cleaned_data["arquivo"]
            try:
                nome, tamanho, sha256 = _salvar_envio(arquivo)
            except ValueError:
                form.add_error("arquivo", _("O arquivo passa do limite permitido."))
            except OSError:
                logger.exception("Falha ao gravar o backup enviado.")
                form.add_error("arquivo", _("Não foi possível gravar o arquivo no servidor."))
            else:
                restauracao = Restauracao.objects.create(
                    arquivo=nome,
                    nome_original=_nome_exibicao(arquivo.name),
                    tamanho_bytes=tamanho,
                    checksum_sha256=sha256,
                    criado_por=request.user,
                )
                _auditar(request, "backup:enviado", objeto=f"#{restauracao.pk} {restauracao.nome_original}")
                em_segundo_plano(servico_restauracao.validar, restauracao.pk)
                return redirect("backup:restauracao_detalhe", pk=restauracao.pk)
    else:
        form = EnvioBackupForm()

    contexto = {"form": form, "limite_mb": limite_envio_bytes() // (1024 * 1024)}
    return render(request, "backup/restaurar_enviar.html", contexto)


def _chave_tentativas(usuario) -> str:
    return f"backup:restauracao:senha:{usuario.pk}"


@superusuario_requerido
@csrf_protect
@require_http_methods(["GET", "POST"])
def restauracao_detalhe(request: HttpRequest, pk: int) -> HttpResponse:
    """Mostra o conteúdo validado e executa a restauração após a confirmação forte."""
    Restauracao.marcar_interrompidos()
    restauracao = get_object_or_404(
        Restauracao.objects.select_related("criado_por", "executado_por", "backup_seguranca"), pk=pk
    )
    form = None
    if restauracao.status == Restauracao.Status.PRONTO:
        chave = _chave_tentativas(request.user)
        bloqueado = int(cache.get(chave, 0) or 0) >= LIMITE_TENTATIVAS_SENHA
        if request.method == "POST" and bloqueado:
            messages.error(request, _("Muitas tentativas de senha. Aguarde 15 minutos."), fail_silently=True)
            return redirect("backup:restauracao_detalhe", pk=pk)

        form = ConfirmarRestauracaoForm(
            request.POST or None, usuario=request.user, restauracao=restauracao
        )
        if request.method == "POST":
            if form.is_valid():
                cache.delete(chave)
                restaurar_midia = bool(form.cleaned_data.get("restaurar_midia"))
                if servico_restauracao.reservar_execucao(restauracao.pk, request.user, restaurar_midia):
                    _auditar(request, "backup:restauracao_iniciada", objeto=f"#{restauracao.pk} {restauracao.rotulo}")
                    em_segundo_plano(servico_restauracao.executar, restauracao.pk)
                    messages.success(
                        request,
                        _("Restauração iniciada. Esta página se atualiza sozinha até terminar."),
                        fail_silently=True,
                    )
                else:
                    messages.error(
                        request,
                        _("Já existe uma restauração em andamento ou esta já foi iniciada."),
                        fail_silently=True,
                    )
                return redirect("backup:restauracao_detalhe", pk=pk)
            if "senha" in form.errors:
                cache.set(chave, int(cache.get(chave, 0) or 0) + 1, JANELA_TENTATIVAS_SEGUNDOS)
                _auditar(request, "backup:restauracao_senha_incorreta", objeto=f"#{restauracao.pk}")
    elif request.method == "POST":
        return redirect("backup:restauracao_detalhe", pk=pk)

    resumo = restauracao.resumo or {}
    contexto = {
        "restauracao": restauracao,
        "form": form,
        "contagem": sorted((resumo.get("contagem") or {}).items()),
        "descartados": sorted((resumo.get("descartados") or {}).items()),
        "avisos": resumo.get("avisos") or [],
        "total_objetos": resumo.get("total_objetos") or 0,
        "origem": resumo.get("origem") or "",
        "gerado_em": resumo.get("gerado_em") or "",
        "usuario_fora_do_backup": (
            restauracao.status == Restauracao.Status.PRONTO
            and restauracao.escopo == "completo"
            and request.user.email not in (resumo.get("usuarios") or [])
        ),
    }
    return render(request, "backup/restauracao_detalhe.html", contexto)


@superusuario_requerido
@csrf_protect
@require_POST
def restauracao_excluir(request: HttpRequest, pk: int) -> HttpResponse:
    """Remove o arquivo enviado e o registro (nunca durante a execução)."""
    restauracao = get_object_or_404(Restauracao, pk=pk)
    if restauracao.em_andamento:
        messages.error(request, _("Aguarde a operação terminar para excluir."), fail_silently=True)
        return redirect("backup:restauracao_detalhe", pk=pk)
    alvo = restauracao.caminho_seguro()
    if alvo is not None:
        try:
            alvo.unlink()
        except OSError:
            logger.exception("Falha ao remover o arquivo enviado #%s.", restauracao.pk)
    _auditar(request, "backup:envio_excluido", objeto=f"#{restauracao.pk} {restauracao.nome_original}")
    restauracao.delete()
    messages.success(request, _("Arquivo enviado removido."), fail_silently=True)
    return redirect("backup:lista")
