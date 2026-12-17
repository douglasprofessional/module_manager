"""Identificação do IP real do cliente atrás de proxies reversos.

Atrás do Nginx (e eventualmente de um proxy TLS externo), ``REMOTE_ADDR`` é
sempre o IP do proxy mais próximo. Isso faria o throttling de login agrupar
TODOS os usuários num único IP (permitindo bloquear o login do admin de
qualquer lugar) e a auditoria registrar o IP do proxy.

``TRUSTED_PROXY_COUNT`` informa quantos proxies confiáveis, cada um anexando
o IP anterior ao ``X-Forwarded-For``, ficam entre o cliente e o Gunicorn:

- ``0``: sem proxy, usa ``REMOTE_ADDR`` (padrão seguro);
- ``1``: só o Nginx do docker-compose;
- ``2``: proxy TLS externo (Traefik/NPM/Cloudflare...) + Nginx.

Lê o X-Forwarded-For da DIREITA para a esquerda: valores que o próprio
cliente forjar ficam à esquerda e são ignorados.
"""
from __future__ import annotations

import ipaddress

from django.conf import settings
from django.http import HttpRequest


def _ip_valido(valor: str) -> str:
    valor = (valor or "").strip()
    try:
        return str(ipaddress.ip_address(valor))
    except ValueError:
        return ""


def obter_ip_cliente(request: HttpRequest) -> str:
    """Retorna o IP do cliente (string vazia se indeterminável)."""
    remoto = _ip_valido(request.META.get("REMOTE_ADDR", ""))
    try:
        confiaveis = max(0, int(getattr(settings, "TRUSTED_PROXY_COUNT", 0) or 0))
    except (TypeError, ValueError):
        confiaveis = 0
    if confiaveis == 0:
        return remoto

    cabecalho = request.META.get("HTTP_X_FORWARDED_FOR", "")
    saltos = [parte.strip() for parte in cabecalho.split(",") if parte.strip()]
    if not saltos:
        return remoto
    # Com N proxies confiáveis, o cliente é o N-ésimo item a partir da direita;
    # se houver menos itens que o esperado, o mais à esquerda é o melhor palpite
    # disponível (todos foram adicionados por proxies confiáveis).
    candidato = saltos[-confiaveis] if len(saltos) >= confiaveis else saltos[0]
    return _ip_valido(candidato) or remoto
