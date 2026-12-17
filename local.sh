#!/usr/bin/env bash
# ===========================================================================
# Utilitário de ambiente LOCAL. Não é usado pela produção (não entra na
# imagem como entrypoint, nem é chamado pelo docker-compose.yml).
#
#   ./local.sh setup     cria .venv, instala deps, migra, cria admin e dados demo
#   ./local.sh run       sobe o runserver em http://localhost:8000
#   ./local.sh manage …  executa qualquer comando do manage.py no .venv
#   ./local.sh reset     apaga o db.sqlite3 local e refaz o setup
#   ./local.sh up        sobe a stack Docker local (http://localhost:8080)
#   ./local.sh down      derruba a stack Docker local (mantém volumes)
#   ./local.sh logs      acompanha os logs da stack Docker local
# ===========================================================================
set -euo pipefail
cd "$(dirname "$0")"

VENV=".venv"
PY="$VENV/bin/python"
COMPOSE=(docker compose -f docker-compose.local.yml)

exige_env() {
  [ -f .env ] || { echo "!! .env não encontrado. Copie de .env.example."; exit 1; }
}

manage() { "$PY" manage.py "$@"; }

carregar_env() {
  # Exporta as variáveis do .env (para o createsuperuser --noinput).
  set -a; . ./.env; set +a
}

setup() {
  exige_env
  if command -v uv >/dev/null 2>&1; then
    # uv: não depende do python3-venv/pip do sistema.
    [ -x "$PY" ] || { echo "==> Criando ambiente virtual com uv ($VENV)..."; uv venv -q --python 3.12 "$VENV"; }
    echo "==> Instalando dependências (uv)..."
    uv pip install -q --python "$PY" -r requirements.txt
  else
    if [ ! -x "$PY" ]; then
      echo "==> Criando ambiente virtual ($VENV)..."
      python3 -m venv "$VENV" || {
        rm -rf "$VENV"
        echo "!! Falta o python3-venv. Instale um dos dois e rode de novo:"
        echo "     sudo apt install python3.12-venv"
        echo "     curl -LsSf https://astral.sh/uv/install.sh | sh"
        echo "   (ou use a stack Docker: ./local.sh up)"
        exit 1
      }
    fi
    echo "==> Instalando dependências..."
    "$PY" -m pip install -q --upgrade pip
    "$PY" -m pip install -q -r requirements.txt
  fi

  echo "==> Migrando banco..."
  manage migrate --noinput
  manage seed_templates_email || true

  carregar_env
  if [ -n "${DJANGO_SUPERUSER_EMAIL:-}" ] && [ -n "${DJANGO_SUPERUSER_PASSWORD:-}" ]; then
    echo "==> Garantindo superusuário ($DJANGO_SUPERUSER_EMAIL)..."
    manage createsuperuser --noinput >/dev/null 2>&1 && echo "   criado." || echo "   já existe."
  fi

  echo "==> Dados de demonstração (idempotente)..."
  for cmd in seed_prospeccao seed_kanban seed_sla seed_monitoramento seed_email_marketing seed_blog; do
    manage "$cmd" >/dev/null 2>&1 || echo "   ($cmd ignorado)"
  done
  manage seed_cupons --demo >/dev/null 2>&1 || manage seed_cupons >/dev/null 2>&1 || echo "   (seed_cupons ignorado)"
  manage habilitar_modulos_demo >/dev/null 2>&1 || true
  echo "==> Pronto. Rode: ./local.sh run"
}

case "${1:-}" in
  setup) setup ;;
  run)   exige_env; manage runserver "${2:-127.0.0.1:8000}" ;;
  manage) shift; exige_env; manage "$@" ;;
  reset) rm -f db.sqlite3 db.sqlite3-journal; setup ;;
  up)    [ -f local.env ] || { echo "!! local.env não encontrado."; exit 1; }
         "${COMPOSE[@]}" up -d --build; echo "==> http://localhost:8080" ;;
  down)  "${COMPOSE[@]}" down ;;
  logs)  "${COMPOSE[@]}" logs -f --tail=100 ;;
  *) sed -n '2,15p' "$0"; exit 1 ;;
esac
