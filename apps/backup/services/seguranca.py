"""Primitivas de segurança dos pacotes de backup. SEGURANÇA CRÍTICA.

Três responsabilidades, todas sem efeitos colaterais no banco:

1. **Assinatura** (``EscritorZipAssinado`` / ``verificar_assinatura``): todo
   pacote gerado traz ``manifesto.json`` (SHA-256 e tamanho de cada arquivo) e
   ``manifesto.sig`` (HMAC-SHA256 do manifesto com o ``SECRET_KEY``, aceitando
   também ``SECRET_KEY_FALLBACKS``). Um pacote cuja assinatura confere foi gerado
   por este servidor (ou por outro com o mesmo ``SECRET_KEY``) e não foi
   alterado depois.

2. **Leitura defensiva de zip** (``abrir_zip_seguro``): nunca usa
   ``extractall``. Recusa caminhos absolutos/``..``/barras invertidas, links
   simbólicos, entradas cifradas, duplicadas ou fora da allowlist de nomes, e
   impõe limites de tamanho descompactado e de taxa de compressão (zip bomb).
   Os limites são reaplicados na leitura real (os cabeçalhos podem mentir).

3. **Inspeção de fixture** (``inspecionar_fixture``): valida a estrutura do
   JSON do ``dumpdata`` e quais modelos ele pode conter, conforme o escopo
   (um módulo ou o sistema inteiro). Modelos fora do permitido recusam o
   pacote; alguns são descartados de propósito (sessões, contenttypes,
   permissões, o próprio histórico de backups e a auditoria, que é só de
   acréscimo e nunca é sobrescrita por uma restauração).
"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import re
import stat
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from django.conf import settings
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac

# ---------------------------------------------------------------------------
# Constantes
# ---------------------------------------------------------------------------
FORMATO_PACOTE = "modulos-backup"
VERSAO_PACOTE = 2
NOME_MANIFESTO = "manifesto.json"
NOME_ASSINATURA = "manifesto.sig"
_SAL_ASSINATURA = "apps.backup.manifesto"

# Limites de leitura (proteção contra zip bomb / exaustão de memória).
LIMITE_FIXTURE_BYTES = 512 * 1024 * 1024          # JSON descompactado
LIMITE_TOTAL_DESCOMPACTADO = 3 * 1024 * 1024 * 1024
LIMITE_ENTRADAS = 50_000
TAXA_COMPRESSAO_MAXIMA = 200                       # descompactado / compactado
TAXA_MINIMO_BYTES = 10 * 1024 * 1024               # só avalia a taxa acima disso
_BLOCO = 64 * 1024

# Extensões de mídia aceitas na restauração (os uploads do sistema são imagens).
EXTENSOES_MIDIA = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".ico", ".avif", ".bmp"}

# Nomes de arquivo permitidos dentro de um pacote.
_NOMES_FIXOS = {NOME_MANIFESTO, NOME_ASSINATURA, "MIGRACAO-EASYPANEL.md", ".env.exemplo"}
_RE_DADOS = re.compile(r"^dados/[a-z][a-z0-9_]*\.json\.gz$")
_RE_BANCO = re.compile(r"^banco/(db\.sqlite3|postgres\.dump)$")

# Modelos que NUNCA são restaurados (descartados em silêncio, com aviso).
MODELOS_DESCARTADOS = {
    "sessions.session",           # tokens de sessão: nunca ressuscitar logins
    "contenttypes.contenttype",   # gerenciados pelas migrações
    "auth.permission",            # idem
    "admin.logentry",             # histórico do admin (auditoria)
    "nucleo.registroauditoria",   # auditoria é só de acréscimo
}
APPS_DESCARTADOS = {"backup"}     # histórico de backups/restaurações deste servidor
# Modelos extras permitidos numa restauração completa (fora dos módulos).
MODELOS_EXTRAS_COMPLETO = {"auth.group"}


class PacoteInvalido(Exception):
    """O arquivo enviado não é um pacote de backup aceitável (mensagem amigável)."""


# ---------------------------------------------------------------------------
# Assinatura
# ---------------------------------------------------------------------------
def _assinar(dados: bytes, segredo: str | None = None) -> str:
    return salted_hmac(_SAL_ASSINATURA, dados, secret=segredo, algorithm="sha256").hexdigest()


def verificar_assinatura(manifesto: bytes, assinatura: str) -> bool:
    """Confere a assinatura contra ``SECRET_KEY`` e ``SECRET_KEY_FALLBACKS``."""
    assinatura = (assinatura or "").strip()
    if not assinatura:
        return False
    segredos = [settings.SECRET_KEY, *getattr(settings, "SECRET_KEY_FALLBACKS", [])]
    return any(constant_time_compare(_assinar(manifesto, s), assinatura) for s in segredos if s)


def _sha256_bytes(dados: bytes) -> str:
    return hashlib.sha256(dados).hexdigest()


def sha256_arquivo(caminho: Path) -> str:
    digest = hashlib.sha256()
    with open(caminho, "rb") as arquivo:
        for bloco in iter(lambda: arquivo.read(_BLOCO), b""):
            digest.update(bloco)
    return digest.hexdigest()


class EscritorZipAssinado:
    """Envolve um ``ZipFile`` registrando o hash de cada arquivo escrito.

    Ao ``finalizar``, grava ``manifesto.json`` e ``manifesto.sig``.
    """

    def __init__(self, zip_saida: zipfile.ZipFile) -> None:
        self.zip = zip_saida
        self.arquivos: dict[str, dict] = {}

    def write(self, caminho: Path, arcname: str) -> None:
        self.zip.write(caminho, arcname=arcname)
        self.arquivos[arcname] = {
            "sha256": sha256_arquivo(caminho),
            "tamanho": Path(caminho).stat().st_size,
        }

    def writestr(self, arcname: str, dados: str | bytes) -> None:
        bruto = dados.encode("utf-8") if isinstance(dados, str) else dados
        self.zip.writestr(arcname, bruto)
        self.arquivos[arcname] = {"sha256": _sha256_bytes(bruto), "tamanho": len(bruto)}

    def finalizar(self, *, tipo: str, escopo: str, extras: dict | None = None) -> None:
        engine = (settings.DATABASES.get("default", {}).get("ENGINE") or "").split(".")[-1]
        manifesto = {
            "formato": FORMATO_PACOTE,
            "versao": VERSAO_PACOTE,
            "tipo": tipo,
            "escopo": escopo,
            "gerado_em": timezone.localtime().isoformat(),
            "engine_banco": engine,
            # Instalação de origem (informativo: ajuda a reconhecer o arquivo
            # quando ele é restaurado em outra instalação).
            "origem": getattr(settings, "SITE_URL", "") or "",
            "arquivos": self.arquivos,
            **(extras or {}),
        }
        bruto = json.dumps(manifesto, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
        self.zip.writestr(NOME_MANIFESTO, bruto)
        self.zip.writestr(NOME_ASSINATURA, _assinar(bruto))


# ---------------------------------------------------------------------------
# Leitura defensiva
# ---------------------------------------------------------------------------
def _ler_limitado(fluxo, limite: int, descricao: str) -> bytes:
    """Lê no máximo ``limite`` bytes; acima disso recusa (não confia em cabeçalhos)."""
    buffer = io.BytesIO()
    total = 0
    for bloco in iter(lambda: fluxo.read(_BLOCO), b""):
        total += len(bloco)
        if total > limite:
            raise PacoteInvalido(f"{descricao} excede o tamanho máximo permitido.")
        buffer.write(bloco)
    return buffer.getvalue()


def _nome_seguro(nome: str) -> bool:
    if not nome or nome.startswith("/") or "\\" in nome or ":" in nome or "\x00" in nome:
        return False
    partes = PurePosixPath(nome).parts
    return bool(partes) and all(p not in ("", ".", "..") for p in partes)


def _eh_midia(nome: str) -> bool:
    return nome.startswith("media/") and len(nome) > len("media/")


@dataclass
class ConteudoZip:
    """Resultado da leitura defensiva de um pacote ``.zip``."""

    zip: zipfile.ZipFile
    entradas: dict[str, zipfile.ZipInfo]
    midias: list[str] = field(default_factory=list)
    midias_ignoradas: list[str] = field(default_factory=list)

    def ler(self, nome: str, limite: int) -> bytes:
        info = self.entradas[nome]
        with self.zip.open(info) as fluxo:
            return _ler_limitado(fluxo, limite, f"O arquivo '{nome}'")


def abrir_zip_seguro(caminho: Path) -> ConteudoZip:
    """Abre e valida a estrutura de um ``.zip`` de backup (sem extrair nada)."""
    try:
        arquivo_zip = zipfile.ZipFile(caminho)
    except (zipfile.BadZipFile, OSError) as exc:
        raise PacoteInvalido("O arquivo não é um .zip válido.") from exc

    infos = arquivo_zip.infolist()
    if len(infos) > LIMITE_ENTRADAS:
        raise PacoteInvalido("O pacote tem arquivos demais.")

    entradas: dict[str, zipfile.ZipInfo] = {}
    midias: list[str] = []
    ignoradas: list[str] = []
    total = 0
    for info in infos:
        nome = info.filename
        if nome.endswith("/"):
            continue  # entrada de diretório: nada a ler
        if not _nome_seguro(nome):
            raise PacoteInvalido("O pacote contém um caminho de arquivo inseguro.")
        if stat.S_ISLNK(info.external_attr >> 16):
            raise PacoteInvalido("O pacote contém links simbólicos (não permitido).")
        if info.flag_bits & 0x1:
            raise PacoteInvalido("O pacote contém arquivos cifrados (não suportado).")
        if nome in entradas:
            raise PacoteInvalido("O pacote contém arquivos duplicados.")
        # O dump nativo do banco nunca é extraído pela tela (só tem o hash
        # conferido, em streaming): limites de descompactação não se aplicam a
        # ele. Assim um backup grande legítimo (ex.: sqlite com páginas vazias,
        # que comprime muito) não é confundido com zip bomb.
        if not _RE_BANCO.match(nome):
            if info.file_size > TAXA_MINIMO_BYTES and info.compress_size and (
                info.file_size / info.compress_size > TAXA_COMPRESSAO_MAXIMA
            ):
                raise PacoteInvalido("O pacote tem taxa de compressão suspeita (possível zip bomb).")
            total += info.file_size
            if total > LIMITE_TOTAL_DESCOMPACTADO:
                raise PacoteInvalido("O conteúdo descompactado do pacote é grande demais.")

        if nome in _NOMES_FIXOS or _RE_DADOS.match(nome) or _RE_BANCO.match(nome):
            entradas[nome] = info
        elif _eh_midia(nome):
            if PurePosixPath(nome).suffix.lower() in EXTENSOES_MIDIA:
                entradas[nome] = info
                midias.append(nome)
            else:
                ignoradas.append(nome)
        else:
            raise PacoteInvalido("O pacote contém arquivos que não pertencem a um backup do sistema.")

    return ConteudoZip(zip=arquivo_zip, entradas=entradas, midias=midias, midias_ignoradas=ignoradas)


def descompactar_gzip(dados: bytes, descricao: str) -> bytes:
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(dados)) as fluxo:
            return _ler_limitado(fluxo, LIMITE_FIXTURE_BYTES, descricao)
    except (OSError, EOFError) as exc:
        raise PacoteInvalido(f"{descricao} não é um .gz válido.") from exc


def ler_gzip_arquivo(caminho: Path) -> bytes:
    try:
        with gzip.open(caminho, "rb") as fluxo:
            return _ler_limitado(fluxo, LIMITE_FIXTURE_BYTES, "O fixture")
    except (OSError, EOFError) as exc:
        raise PacoteInvalido("O arquivo não é um .json.gz válido.") from exc


# ---------------------------------------------------------------------------
# Inspeção do fixture
# ---------------------------------------------------------------------------
@dataclass
class Fixture:
    objetos: list[dict]
    contagem: dict[str, int]
    descartados: dict[str, int]
    apps: set[str]


def apps_restauraveis() -> set[str]:
    """Apps que podem ser restaurados (allowlist de backup, sem o próprio backup)."""
    from apps.backup.services.backup_service import modulos_disponiveis

    return {app for app, _rotulo in modulos_disponiveis()} - APPS_DESCARTADOS


def inspecionar_fixture(bruto: bytes, escopo: str | None) -> Fixture:
    """Valida o JSON do fixture e filtra os modelos conforme o ``escopo``.

    ``escopo``: ``"completo"``, um ``app_label`` da allowlist ou ``None``
    (descobrir: só aceito se todos os objetos forem de um único app).
    """
    from django.apps import apps as django_apps

    try:
        dados = json.loads(bruto.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise PacoteInvalido("Os dados do backup não são um JSON válido.") from exc
    if not isinstance(dados, list):
        raise PacoteInvalido("Os dados do backup não têm o formato esperado (lista de objetos).")

    permitidos_apps = apps_restauraveis()
    objetos: list[dict] = []
    contagem: dict[str, int] = {}
    descartados: dict[str, int] = {}
    apps_vistos: set[str] = set()

    for item in dados:
        if not isinstance(item, dict) or not isinstance(item.get("model"), str) or not isinstance(
            item.get("fields"), dict
        ):
            raise PacoteInvalido("Os dados do backup contêm um objeto malformado.")
        rotulo = item["model"].lower()
        app_label = rotulo.split(".", 1)[0]
        if rotulo in MODELOS_DESCARTADOS or app_label in APPS_DESCARTADOS:
            descartados[rotulo] = descartados.get(rotulo, 0) + 1
            continue
        try:
            django_apps.get_model(rotulo)
        except (LookupError, ValueError) as exc:
            raise PacoteInvalido(f"O backup contém um tipo de dado desconhecido: {rotulo}.") from exc

        if app_label not in permitidos_apps and rotulo not in MODELOS_EXTRAS_COMPLETO:
            raise PacoteInvalido(f"O backup contém dados não restauráveis: {rotulo}.")
        apps_vistos.add(app_label)
        contagem[rotulo] = contagem.get(rotulo, 0) + 1
        objetos.append(item)

    if escopo is None:
        modulos = apps_vistos - {"auth"}
        if len(modulos) != 1 or apps_vistos - modulos:
            raise PacoteInvalido(
                "Não foi possível identificar o módulo deste backup antigo "
                "(ele mistura dados de mais de um módulo)."
            )
        escopo = next(iter(modulos))

    if escopo != "completo":
        if escopo not in permitidos_apps:
            raise PacoteInvalido("O módulo deste backup não pode ser restaurado.")
        intrusos = sorted(r for r in contagem if r.split(".", 1)[0] != escopo)
        if intrusos:
            raise PacoteInvalido(
                "O backup do módulo contém dados de outros módulos: " + ", ".join(intrusos[:5]) + "."
            )
    else:
        superusuario_ativo = any(
            o["model"].lower() == "contas.usuario"
            and o["fields"].get("is_superuser") is True
            and o["fields"].get("is_active", True) is True
            for o in objetos
        )
        if not superusuario_ativo:
            raise PacoteInvalido(
                "O backup completo não tem nenhum superusuário ativo: restaurá-lo "
                "deixaria o sistema sem acesso administrativo."
            )

    if not objetos:
        raise PacoteInvalido("O backup não contém dados restauráveis.")
    return Fixture(objetos=objetos, contagem=contagem, descartados=descartados, apps=apps_vistos)
