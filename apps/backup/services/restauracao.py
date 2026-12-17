"""Restauração de backups ENVIADOS pela tela. SEGURANÇA CRÍTICA.

Garantias:

- **Só fixture Django**: os dados entram pelo desserializador do Django
  (``loaddata``), que só cria/atualiza instâncias de modelos. O dump nativo do
  banco (``banco/postgres.dump``) que venha no pacote é IGNORADO: o
  ``pg_restore`` executa SQL arbitrário do arquivo com o usuário do banco (em
  geral superusuário do Postgres), o que permitiria executar comandos no
  servidor a partir de um arquivo adulterado. Ele segue disponível para
  recuperação manual por linha de comando.
- **Validação dupla**: o pacote é validado no envio e de novo, do zero, no
  momento da execução (o checksum do arquivo tem de ser o mesmo).
- **Tudo ou nada**: a remoção dos dados atuais e a carga do backup rodam numa
  ÚNICA transação; qualquer erro desfaz tudo.
- **Backup de segurança**: antes de tocar em qualquer dado, gera um backup
  completo do estado atual (sem ele, a restauração não começa).
- **Escopo fechado**: um backup de módulo só pode conter dados daquele módulo,
  e "substituir" um módulo é recusado se apagaria/alteraria dados de outro.
- **Auditoria intocada**: o log de auditoria é só de acréscimo; o backup nunca
  o apaga nem o sobrescreve.
- **Uma por vez**: nunca há duas restaurações executando ao mesmo tempo.
"""
from __future__ import annotations

import logging
import os
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from django.apps import apps as django_apps
from django.conf import settings
from django.core import serializers
from django.core.cache import cache
from django.core.management import call_command
from django.db import router, transaction
from django.db.models.deletion import Collector
from django.utils import timezone

from apps.backup.models import Backup, Restauracao
from apps.backup.services import seguranca
from apps.backup.services.seguranca import PacoteInvalido

logger = logging.getLogger("modulos.backup.restauracao")

ROTULOS_TIPO = {
    Backup.Tipo.MODULO: "Módulo",
    Backup.Tipo.COMPLETO: "Completo",
    Backup.Tipo.EASYPANEL: "Migração EasyPanel",
}


class RestauracaoRecusada(Exception):
    """A restauração não pode prosseguir (mensagem amigável para a tela)."""


# ---------------------------------------------------------------------------
# Leitura e validação do pacote
# ---------------------------------------------------------------------------
@dataclass
class Plano:
    """O que um pacote validado contém e como restaurá-lo."""

    tipo: str
    escopo: str
    verificada: bool
    fixture: seguranca.Fixture
    conteudo_zip: seguranca.ConteudoZip | None = None
    midias: list[str] = field(default_factory=list)
    avisos: list[str] = field(default_factory=list)


def _rotulo_escopo(escopo: str) -> str:
    if escopo == "completo":
        return "Sistema inteiro"
    from apps.backup.services.backup_service import modulos_disponiveis

    return dict(modulos_disponiveis()).get(escopo, escopo)


def montar_plano(caminho: Path) -> Plano:
    """Lê o pacote (``.zip`` novo/antigo ou ``.json.gz`` antigo) e valida tudo."""
    with open(caminho, "rb") as arquivo:
        assinatura_magica = arquivo.read(4)

    if assinatura_magica[:2] == b"\x1f\x8b":
        # Backup de módulo ANTIGO (.json.gz solto): sem assinatura possível.
        fixture = seguranca.inspecionar_fixture(seguranca.ler_gzip_arquivo(caminho), escopo=None)
        escopo = next(iter(fixture.apps - {"auth"}))
        return Plano(tipo=Backup.Tipo.MODULO, escopo=escopo, verificada=False, fixture=fixture)

    if assinatura_magica != b"PK\x03\x04":
        raise PacoteInvalido("Formato não reconhecido: envie um .zip ou .json.gz gerado pelo módulo de Backup.")

    conteudo = seguranca.abrir_zip_seguro(caminho)
    avisos: list[str] = []
    if conteudo.midias_ignoradas:
        avisos.append(
            f"{len(conteudo.midias_ignoradas)} arquivo(s) de mídia com extensão não permitida serão ignorados."
        )
    if any(nome.startswith("banco/") for nome in conteudo.entradas):
        avisos.append("O dump nativo do banco incluído no pacote não é usado pela tela (só por linha de comando).")

    if seguranca.NOME_MANIFESTO in conteudo.entradas:
        plano = _plano_assinado(conteudo, avisos)
    else:
        plano = _plano_zip_antigo(conteudo, avisos)
    plano.midias = conteudo.midias if plano.escopo == "completo" else []
    return plano


def _plano_assinado(conteudo: seguranca.ConteudoZip, avisos: list[str]) -> Plano:
    import json

    bruto = conteudo.ler(seguranca.NOME_MANIFESTO, 50 * 1024 * 1024)
    assinatura = ""
    if seguranca.NOME_ASSINATURA in conteudo.entradas:
        assinatura = conteudo.ler(seguranca.NOME_ASSINATURA, 1024).decode("ascii", "replace")
    verificada = seguranca.verificar_assinatura(bruto, assinatura)

    try:
        manifesto = json.loads(bruto.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise PacoteInvalido("O manifesto do pacote está corrompido.") from exc
    if not isinstance(manifesto, dict) or manifesto.get("formato") != seguranca.FORMATO_PACOTE:
        raise PacoteInvalido("O manifesto não é de um backup deste sistema.")

    tipo = manifesto.get("tipo")
    escopo = manifesto.get("escopo")
    if tipo not in ROTULOS_TIPO or not isinstance(escopo, str):
        raise PacoteInvalido("O manifesto do pacote tem tipo/escopo inválido.")

    arquivos = manifesto.get("arquivos")
    if not isinstance(arquivos, dict):
        raise PacoteInvalido("O manifesto do pacote não lista os arquivos.")

    if verificada:
        # Cada arquivo do zip tem de estar no manifesto, com o MESMO hash.
        presentes = set(conteudo.entradas) - {seguranca.NOME_MANIFESTO, seguranca.NOME_ASSINATURA}
        if presentes != set(arquivos):
            raise PacoteInvalido("O pacote foi alterado: a lista de arquivos não confere com a assinatura.")
        for nome in presentes:
            esperado = (arquivos.get(nome) or {}).get("sha256")
            info = conteudo.entradas[nome]
            if not esperado or _sha256_entrada(conteudo, info) != esperado:
                raise PacoteInvalido("O pacote foi alterado: um arquivo não confere com a assinatura.")
    else:
        avisos.append("A assinatura não confere com a chave deste servidor (outro servidor ou arquivo alterado).")

    nome_dados = "dados/dados_completos.json.gz" if escopo == "completo" else f"dados/{escopo}.json.gz"
    if nome_dados not in conteudo.entradas:
        raise PacoteInvalido("O pacote não contém os dados esperados.")
    fixture = _fixture_do_zip(conteudo, nome_dados, escopo)
    return Plano(
        tipo=tipo, escopo=escopo, verificada=verificada, fixture=fixture, conteudo_zip=conteudo, avisos=avisos
    )


def _plano_zip_antigo(conteudo: seguranca.ConteudoZip, avisos: list[str]) -> Plano:
    nome_dados = "dados/dados_completos.json.gz"
    if nome_dados not in conteudo.entradas:
        raise PacoteInvalido("O pacote não contém os dados de um backup completo.")
    tipo = Backup.Tipo.EASYPANEL if "MIGRACAO-EASYPANEL.md" in conteudo.entradas else Backup.Tipo.COMPLETO
    fixture = _fixture_do_zip(conteudo, nome_dados, "completo")
    return Plano(
        tipo=tipo, escopo="completo", verificada=False, fixture=fixture, conteudo_zip=conteudo, avisos=avisos
    )


def _fixture_do_zip(conteudo: seguranca.ConteudoZip, nome: str, escopo: str) -> seguranca.Fixture:
    compactado = conteudo.ler(nome, seguranca.LIMITE_FIXTURE_BYTES)
    bruto = seguranca.descompactar_gzip(compactado, f"O arquivo '{nome}'")
    return seguranca.inspecionar_fixture(bruto, escopo)


def _sha256_entrada(conteudo: seguranca.ConteudoZip, info) -> str:
    import hashlib

    digest = hashlib.sha256()
    total = 0
    with conteudo.zip.open(info) as fluxo:
        for bloco in iter(lambda: fluxo.read(64 * 1024), b""):
            total += len(bloco)
            if total > seguranca.LIMITE_TOTAL_DESCOMPACTADO:
                raise PacoteInvalido("Um arquivo do pacote excede o tamanho máximo permitido.")
            digest.update(bloco)
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# Etapa 1: validação (logo após o envio)
# ---------------------------------------------------------------------------
def validar(restauracao_id: int) -> None:
    """Valida o pacote enviado e grava o resumo (status PRONTO ou INVALIDO)."""
    restauracao = Restauracao.objects.get(pk=restauracao_id)
    caminho = restauracao.caminho_seguro()
    try:
        if caminho is None:
            raise PacoteInvalido("Arquivo enviado não encontrado.")
        plano = montar_plano(caminho)
        if plano.conteudo_zip is not None:
            plano.conteudo_zip.zip.close()
        restauracao.tipo = plano.tipo
        restauracao.escopo = plano.escopo
        restauracao.rotulo = f"{ROTULOS_TIPO.get(plano.tipo, plano.tipo)} — {_rotulo_escopo(plano.escopo)}"
        restauracao.assinatura = (
            Restauracao.Assinatura.VALIDA if plano.verificada else Restauracao.Assinatura.NAO_VERIFICADA
        )
        restauracao.total_midia = len(plano.midias)
        restauracao.resumo = {
            "contagem": dict(sorted(plano.fixture.contagem.items())),
            "total_objetos": sum(plano.fixture.contagem.values()),
            "descartados": dict(sorted(plano.fixture.descartados.items())),
            "avisos": plano.avisos,
        }
        restauracao.status = Restauracao.Status.PRONTO
        restauracao.mensagem = ""
    except PacoteInvalido as exc:
        restauracao.status = Restauracao.Status.INVALIDO
        restauracao.mensagem = str(exc)
    except Exception:
        logger.exception("Falha inesperada ao validar o backup enviado #%s.", restauracao_id)
        restauracao.status = Restauracao.Status.INVALIDO
        restauracao.mensagem = "Não foi possível ler o arquivo enviado."
    restauracao.save()


# ---------------------------------------------------------------------------
# Etapa 2: execução (após a confirmação com senha)
# ---------------------------------------------------------------------------
def reservar_execucao(restauracao_id: int, usuario, restaurar_midia: bool) -> bool:
    """Passa de PRONTO para EXECUTANDO de forma atômica (evita execução dupla).

    Recusa se outra restauração já estiver executando.
    """
    with transaction.atomic():
        if Restauracao.objects.select_for_update().filter(status=Restauracao.Status.EXECUTANDO).exists():
            return False
        return bool(
            Restauracao.objects.filter(pk=restauracao_id, status=Restauracao.Status.PRONTO).update(
                status=Restauracao.Status.EXECUTANDO,
                executado_por=usuario,
                restaurar_midia=restaurar_midia,
                iniciado_em=timezone.now(),
                mensagem="",
            )
        )


def executar(restauracao_id: int) -> None:
    """Executa uma restauração já reservada (status EXECUTANDO)."""
    restauracao = Restauracao.objects.select_related("executado_por").get(pk=restauracao_id)
    if restauracao.status != Restauracao.Status.EXECUTANDO:
        return
    usuario = restauracao.executado_por
    caminho_fixture: Path | None = None
    plano: Plano | None = None
    try:
        caminho = restauracao.caminho_seguro()
        if caminho is None or seguranca.sha256_arquivo(caminho) != restauracao.checksum_sha256:
            raise RestauracaoRecusada("O arquivo enviado mudou ou sumiu desde a validação.")
        plano = montar_plano(caminho)  # revalida do zero
        if plano.escopo != restauracao.escopo:
            raise RestauracaoRecusada("O conteúdo do arquivo não confere com a validação.")

        seguranca_bk = _backup_de_seguranca(restauracao, usuario)
        caminho_fixture = _gravar_fixture_temporario(plano.fixture.objetos)
        removidos = _substituir_dados(plano, caminho_fixture)

        midias = 0
        if restauracao.restaurar_midia and plano.midias and plano.conteudo_zip is not None:
            midias = _restaurar_midias(plano.conteudo_zip, plano.midias)

        try:
            cache.clear()  # painéis/contadores em cache refletem o estado antigo
        except Exception:
            logger.warning("Não foi possível limpar o cache após a restauração.")

        restauracao.refresh_from_db()
        restauracao.status = Restauracao.Status.CONCLUIDO
        restauracao.backup_seguranca = seguranca_bk
        restauracao.concluido_em = timezone.now()
        partes = [
            f"{sum(plano.fixture.contagem.values())} registro(s) restaurado(s)",
            f"{removidos} registro(s) que não estavam no backup removido(s)",
        ]
        if restauracao.restaurar_midia:
            partes.append(f"{midias} arquivo(s) de mídia restaurado(s)")
        restauracao.mensagem = "; ".join(partes) + "."
        restauracao.save()
        _auditar(restauracao, "backup:restauracao_concluida")
    except (RestauracaoRecusada, PacoteInvalido) as exc:
        _falhar(restauracao_id, str(exc))
    except Exception as exc:
        logger.exception("Falha ao restaurar o backup #%s.", restauracao_id)
        _falhar(restauracao_id, _mensagem_erro_carga(exc))
    finally:
        if caminho_fixture is not None:
            caminho_fixture.unlink(missing_ok=True)
        if plano is not None and plano.conteudo_zip is not None:
            plano.conteudo_zip.zip.close()


def _falhar(restauracao_id: int, mensagem: str) -> None:
    Restauracao.objects.filter(pk=restauracao_id).update(
        status=Restauracao.Status.ERRO,
        concluido_em=timezone.now(),
        mensagem=f"{mensagem} Nenhum dado foi alterado.",
    )
    restauracao = Restauracao.objects.filter(pk=restauracao_id).first()
    if restauracao is not None:
        _auditar(restauracao, "backup:restauracao_falhou")


def _mensagem_erro_carga(exc: Exception) -> str:
    texto = str(exc)
    if "matching query does not exist" in texto or "DoesNotExist" in exc.__class__.__name__:
        return (
            "O backup aponta para registros que não existem neste sistema (por exemplo, um "
            "usuário). Restaure primeiro um backup completo ou crie esses registros."
        )
    if "IntegrityError" in exc.__class__.__name__ or "IntegrityError" in texto:
        return "Os dados do backup conflitam com a estrutura atual do banco (integridade)."
    return f"Erro ao carregar os dados do backup ({exc.__class__.__name__})."


def _backup_de_seguranca(restauracao: Restauracao, usuario) -> Backup:
    from apps.backup.services.backup_service import backup_completo

    backup = backup_completo(incluir_media=restauracao.restaurar_midia, criado_por=usuario)
    if backup.status != Backup.Status.CONCLUIDO:
        raise RestauracaoRecusada("Não foi possível gerar o backup de segurança do estado atual.")
    backup.rotulo = f"Segurança antes da restauração #{restauracao.pk}"
    backup.save(update_fields=["rotulo"])
    return backup


def _gravar_fixture_temporario(objetos: list[dict]) -> Path:
    import json

    diretorio = Path(settings.BACKUPS_DIR)
    diretorio.mkdir(parents=True, exist_ok=True)
    caminho = diretorio / f".tmp_restauracao_{uuid.uuid4().hex}.json"
    with open(caminho, "w", encoding="utf-8") as saida:
        json.dump(objetos, saida, ensure_ascii=False)
    return caminho


def _modelos_do_escopo(escopo: str) -> list:
    """Modelos cujos dados são substituídos (respeitando os descartes de segurança)."""
    if escopo == "completo":
        apps_alvo = seguranca.apps_restauraveis()
        extras = seguranca.MODELOS_EXTRAS_COMPLETO
    else:
        apps_alvo, extras = {escopo}, set()
    modelos = []
    for modelo in django_apps.get_models():
        rotulo = modelo._meta.label_lower
        if rotulo in seguranca.MODELOS_DESCARTADOS:
            continue
        if modelo._meta.app_label in apps_alvo or rotulo in extras:
            if not modelo._meta.proxy and modelo._meta.managed:
                modelos.append(modelo)
    return modelos


def _chaves_do_backup(objetos: list[dict]) -> dict:
    """Para cada modelo: pks (ou chaves naturais) presentes no backup."""
    import json

    chaves: dict = {}
    fluxo = json.dumps(objetos)
    for desserializado in serializers.deserialize(
        "json", fluxo, ignorenonexistent=True, handle_forward_references=True
    ):
        obj = desserializado.object
        modelo = type(obj)
        registro = chaves.setdefault(modelo, {"pks": set(), "naturais": set()})
        # Com chave natural, o desserializador já preenche o pk dos registros que
        # existem aqui; por isso a comparação desses modelos é SEMPRE pela chave
        # natural (senão usuários existentes seriam apagados e recriados).
        if hasattr(obj, "natural_key"):
            registro["naturais"].add(tuple(obj.natural_key()))
        elif obj.pk is not None:
            registro["pks"].add(obj.pk)
    return chaves


def _substituir_dados(plano: Plano, caminho_fixture: Path) -> int:
    """Remove o que não está no backup e carrega o backup — numa transação só."""
    modelos = _modelos_do_escopo(plano.escopo)
    removidos = 0
    with transaction.atomic():
        chaves = _chaves_do_backup(plano.fixture.objetos)
        for modelo in modelos:
            registro = chaves.get(modelo, {"pks": set(), "naturais": set()})
            existentes = modelo._base_manager.all()
            if hasattr(modelo, "natural_key"):
                # Modelos com chave natural (ex.: usuários pelo e-mail): mantém os
                # mesmos IDs para quem continua existindo -> nada vira NULL fora.
                remover_pks = [
                    o.pk for o in existentes.iterator() if tuple(o.natural_key()) not in registro["naturais"]
                ]
                alvo = existentes.filter(pk__in=remover_pks)
            else:
                alvo = existentes.exclude(pk__in=registro["pks"])
            if not alvo.exists():
                continue
            if plano.escopo != "completo":
                _recusar_se_afeta_outros_modulos(alvo, plano.escopo)
            removidos += alvo.count()
            alvo.delete()

        call_command("loaddata", str(caminho_fixture), ignorenonexistent=True, verbosity=0)

        if plano.escopo in ("completo", "contas"):
            usuario_modelo = django_apps.get_model(settings.AUTH_USER_MODEL)
            if not usuario_modelo._base_manager.filter(is_superuser=True, is_active=True).exists():
                raise RestauracaoRecusada("A restauração deixaria o sistema sem nenhum superusuário ativo.")
    return removidos


def _recusar_se_afeta_outros_modulos(queryset, escopo: str) -> None:
    """Num backup de módulo, apagar algo não pode tocar dados de outro módulo."""
    collector = Collector(using=router.db_for_write(queryset.model))
    collector.collect(queryset)
    afetados = {modelo._meta.app_label for modelo in collector.data}
    afetados |= {qs.model._meta.app_label for qs in collector.fast_deletes}
    afetados |= {campo.model._meta.app_label for (campo, _valor) in collector.field_updates}
    # "backup" (histórico local) e "admin" (log do admin) não são dados de módulo.
    afetados -= {escopo, "backup", "admin"}
    if afetados:
        raise RestauracaoRecusada(
            "Substituir este módulo apagaria ou alteraria dados de outros módulos "
            f"({', '.join(sorted(afetados))}). Use um backup completo."
        )


def _restaurar_midias(conteudo: seguranca.ConteudoZip, nomes: list[str]) -> int:
    """Grava os arquivos de mídia em MEDIA_ROOT (sem sair dele, sem apagar outros)."""
    raiz = Path(settings.MEDIA_ROOT).resolve()
    raiz.mkdir(parents=True, exist_ok=True)
    total = 0
    for nome in nomes:
        relativo = PurePosixPath(nome).relative_to("media")
        destino = (raiz / Path(*relativo.parts)).resolve()
        if raiz not in destino.parents:
            continue  # defesa extra: nunca escreve fora de MEDIA_ROOT
        destino.parent.mkdir(parents=True, exist_ok=True)
        fd, temporario = tempfile.mkstemp(dir=destino.parent, prefix=".tmp_midia_")
        try:
            with os.fdopen(fd, "wb") as saida, conteudo.zip.open(conteudo.entradas[nome]) as fluxo:
                gravado = 0
                for bloco in iter(lambda: fluxo.read(64 * 1024), b""):
                    gravado += len(bloco)
                    if gravado > seguranca.LIMITE_TOTAL_DESCOMPACTADO:
                        raise PacoteInvalido("Um arquivo de mídia excede o tamanho permitido.")
                    saida.write(bloco)
            os.replace(temporario, destino)
            total += 1
        except Exception:
            Path(temporario).unlink(missing_ok=True)
            logger.warning("Falha ao restaurar um arquivo de mídia.")
    return total


def _auditar(restauracao: Restauracao, acao: str) -> None:
    try:
        from apps.nucleo.models import RegistroAuditoria

        RegistroAuditoria.objects.create(
            usuario=restauracao.executado_por,
            acao=acao,
            objeto_repr=f"#{restauracao.pk} {restauracao.rotulo}"[:255],
        )
    except Exception:
        logger.exception("Falha ao auditar a restauração #%s.", restauracao.pk)
