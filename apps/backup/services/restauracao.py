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

Portabilidade (um backup gerado aqui funciona, do jeito que é, em OUTRA
instalação da aplicação):

- Referências a registros que não existem no destino (ex.: o autor de um post
  ou o responsável por um cartão, apontados pelo e-mail do usuário) ficam
  vazias quando o campo permite, em vez de impedir a restauração.
- Num backup de módulo, registros locais que não estão no backup mas ainda são
  usados por outros módulos (ex.: um usuário dono de cartões) são MANTIDOS.
- Segredos cifrados com a chave de outra instalação (senha SMTP, chaves de
  API, credenciais SSH) ficam vazios e são listados para recadastro, em vez de
  parecerem configurados sem funcionar.
"""
from __future__ import annotations

import logging
import os
import tempfile
import uuid
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from django.apps import apps as django_apps
from django.conf import settings
from django.core import serializers
from django.core.cache import cache
from django.core.exceptions import FieldDoesNotExist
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
    origem: str = ""
    gerado_em: str = ""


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
        avisos.append(
            "A assinatura não pôde ser conferida com a chave desta instalação: o backup foi gerado em "
            "outra instalação (ou alterado depois de baixado)."
        )

    nome_dados = "dados/dados_completos.json.gz" if escopo == "completo" else f"dados/{escopo}.json.gz"
    if nome_dados not in conteudo.entradas:
        raise PacoteInvalido("O pacote não contém os dados esperados.")
    fixture = _fixture_do_zip(conteudo, nome_dados, escopo)
    origem = manifesto.get("origem")
    gerado_em = manifesto.get("gerado_em")
    return Plano(
        tipo=tipo,
        escopo=escopo,
        verificada=verificada,
        fixture=fixture,
        conteudo_zip=conteudo,
        avisos=avisos,
        origem=origem[:200] if isinstance(origem, str) else "",
        gerado_em=gerado_em[:40] if isinstance(gerado_em, str) else "",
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
        portabilidade = analisar_portabilidade(plano)
        restauracao.resumo = {
            "contagem": dict(sorted(plano.fixture.contagem.items())),
            "total_objetos": sum(plano.fixture.contagem.values()),
            "descartados": dict(sorted(plano.fixture.descartados.items())),
            "avisos": plano.avisos + portabilidade["avisos"],
            "origem": plano.origem,
            "gerado_em": plano.gerado_em,
            "usuarios": portabilidade["usuarios"],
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
        desvinculadas = ajustar_referencias(plano.fixture.objetos, aplicar=True, escopo=plano.escopo)
        segredos = tratar_segredos(plano.fixture.objetos, aplicar=True)
        caminho_fixture = _gravar_fixture_temporario(plano.fixture.objetos)
        removidos, mantidos = _substituir_dados(plano, caminho_fixture)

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
        if mantidos:
            partes.append(f"{mantidos} registro(s) local(is) mantido(s) por ainda serem usados por outros módulos")
        if desvinculadas:
            partes.append(f"{sum(desvinculadas.values())} referência(s) a registros inexistentes aqui ficaram vazias")
        if segredos:
            partes.append(f"{segredos} segredo(s) cifrado(s) com outra chave ficaram vazios (recadastre-os)")
        if restauracao.restaurar_midia and plano.midias:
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


def _substituir_dados(plano: Plano, caminho_fixture: Path) -> tuple[int, int]:
    """Remove o que não está no backup e carrega o backup — numa transação só.

    Retorna ``(removidos, mantidos)``.
    """
    modelos = _modelos_do_escopo(plano.escopo)
    removidos = mantidos = 0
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
                usados = _usados_por_outros_modulos(alvo, plano.escopo)
                if usados:
                    mantidos += len(usados)
                    alvo = alvo.exclude(pk__in=usados)
            removidos += alvo.count()
            alvo.delete()

        call_command("loaddata", str(caminho_fixture), ignorenonexistent=True, verbosity=0)

        if plano.escopo in ("completo", "contas"):
            usuario_modelo = django_apps.get_model(settings.AUTH_USER_MODEL)
            if not usuario_modelo._base_manager.filter(is_superuser=True, is_active=True).exists():
                raise RestauracaoRecusada("A restauração deixaria o sistema sem nenhum superusuário ativo.")
    return removidos, mantidos


def _apps_afetados(queryset, escopo: str) -> set[str]:
    """Apps (fora do escopo) que seriam apagados/alterados ao apagar ``queryset``."""
    collector = Collector(using=router.db_for_write(queryset.model))
    collector.collect(queryset)
    afetados = {modelo._meta.app_label for modelo in collector.data}
    afetados |= {qs.model._meta.app_label for qs in collector.fast_deletes}
    afetados |= {campo.model._meta.app_label for (campo, _valor) in collector.field_updates}
    # "backup" (histórico local) e "admin" (log do admin) não são dados de módulo.
    return afetados - {escopo, "backup", "admin"}


def _usados_por_outros_modulos(queryset, escopo: str) -> set:
    """PKs que NÃO podem ser apagados por um backup de módulo (outros módulos os usam).

    Num backup de módulo, apagar algo nunca pode apagar ou alterar dados de
    outro módulo: esses registros são mantidos como estão.
    """
    if not _apps_afetados(queryset, escopo):
        return set()
    modelo = queryset.model
    return {
        obj.pk
        for obj in queryset.iterator()
        if _apps_afetados(modelo._base_manager.filter(pk=obj.pk), escopo)
    }


# ---------------------------------------------------------------------------
# Portabilidade entre instalações
# ---------------------------------------------------------------------------
def _chave_natural_do_fixture(modelo, campos: dict):
    """Chave natural de um objeto do fixture (ex.: e-mail do usuário), se houver."""
    if not hasattr(modelo, "natural_key"):
        return None
    simples = {}
    for nome, valor in campos.items():
        try:
            campo = modelo._meta.get_field(nome)
        except FieldDoesNotExist:
            continue
        if campo.concrete and not campo.is_relation:
            simples[campo.attname] = valor
    try:
        return tuple(modelo(**simples).natural_key())
    except Exception:
        return None


def ajustar_referencias(objetos: list[dict], aplicar: bool, escopo: str) -> Counter:
    """Desvincula referências a registros que não existem no destino.

    Uma referência é "ausente" quando o registro apontado não está no backup
    nem existe nesta instalação. Se o campo aceita vazio, ela fica vazia (ou é
    removida da lista, em muitos-para-muitos); se for obrigatória, a
    restauração é recusada com uma mensagem clara. Retorna a contagem de
    referências desvinculadas por tipo de dado apontado.

    Para os tipos de dado do próprio escopo, só vale o que está no backup: o
    que existe hoje e não está nele será apagado pela substituição.
    """
    substituidos = set(_modelos_do_escopo(escopo))
    presentes: dict = {}
    for obj in objetos:
        modelo = django_apps.get_model(obj["model"])
        conjunto = presentes.setdefault(modelo, set())
        if obj.get("pk") is not None:
            conjunto.add(("pk", str(obj["pk"])))
        natural = _chave_natural_do_fixture(modelo, obj["fields"])
        if natural is not None:
            conjunto.add(("nk", natural))

    cache_existe: dict = {}

    def existe(alvo, valor) -> bool:
        if isinstance(valor, list):
            chave = ("nk", tuple(valor))
        else:
            chave = ("pk", str(valor))
        if chave in presentes.get(alvo, set()):
            return True
        if alvo in substituidos:
            return False
        if (alvo, chave) not in cache_existe:
            try:
                if chave[0] == "nk":
                    alvo._default_manager.get_by_natural_key(*valor)
                    cache_existe[(alvo, chave)] = True
                else:
                    cache_existe[(alvo, chave)] = alvo._base_manager.filter(pk=valor).exists()
            except Exception:
                cache_existe[(alvo, chave)] = False
        return cache_existe[(alvo, chave)]

    desvinculadas: Counter = Counter()
    for obj in objetos:
        modelo = django_apps.get_model(obj["model"])
        for nome, valor in list(obj["fields"].items()):
            if valor is None or valor == []:
                continue
            try:
                campo = modelo._meta.get_field(nome)
            except FieldDoesNotExist:
                continue
            if not (campo.is_relation and campo.concrete and campo.related_model):
                continue
            alvo = campo.related_model
            rotulo = alvo._meta.label_lower
            if campo.many_to_many:
                validos = [v for v in valor if existe(alvo, v)]
                if len(validos) != len(valor):
                    desvinculadas[rotulo] += len(valor) - len(validos)
                    if aplicar:
                        obj["fields"][nome] = validos
            elif not existe(alvo, valor):
                if not campo.null:
                    raise PacoteInvalido(
                        f"O backup depende de um registro que não existe nesta instalação "
                        f"({obj['model']} → {rotulo}). Restaure antes o backup completo ou o módulo de origem."
                    )
                desvinculadas[rotulo] += 1
                if aplicar:
                    obj["fields"][nome] = None
    return desvinculadas


def tratar_segredos(objetos: list[dict], aplicar: bool) -> int:
    """Conta (e, se ``aplicar``, esvazia) segredos que a chave local não decifra.

    Segredos (campos ``*_criptografada``) cifrados com a chave de outra
    instalação não podem ser lidos aqui. Esvaziá-los faz a tela mostrar "não
    configurado" (em vez de parecer configurado e falhar no uso).
    """
    from apps.nucleo.criptografia import descriptografar

    ilegiveis = 0
    for obj in objetos:
        for nome, valor in list(obj["fields"].items()):
            if not nome.endswith("_criptografada") or not isinstance(valor, str) or not valor:
                continue
            try:
                descriptografar(valor)
            except Exception:
                ilegiveis += 1
                if aplicar:
                    obj["fields"][nome] = ""
    return ilegiveis


def analisar_portabilidade(plano: Plano) -> dict:
    """Avisos sobre o que muda ao restaurar este backup NESTA instalação."""
    avisos: list[str] = []
    desvinculadas = ajustar_referencias(plano.fixture.objetos, aplicar=False, escopo=plano.escopo)
    for rotulo, qtd in sorted(desvinculadas.items()):
        nome = "usuário(s)" if rotulo == settings.AUTH_USER_MODEL.lower() else rotulo
        avisos.append(
            f"{qtd} referência(s) a {nome} que não existem nesta instalação ficarão vazias "
            "(ex.: autor ou responsável)."
        )
    segredos = tratar_segredos(plano.fixture.objetos, aplicar=False)
    if segredos:
        avisos.append(
            f"{segredos} segredo(s) (senha SMTP, chaves de API, credenciais SSH) foram cifrados com a chave "
            "de outra instalação e ficarão vazios: recadastre-os depois (ou use a mesma "
            "PROSPECTA_FERNET_KEY da origem)."
        )
    usuarios = sorted(
        o["fields"].get("email", "")
        for o in plano.fixture.objetos
        if o["model"].lower() == settings.AUTH_USER_MODEL.lower() and o["fields"].get("is_active", True)
    )[:1000]
    return {"avisos": avisos, "usuarios": usuarios}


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
