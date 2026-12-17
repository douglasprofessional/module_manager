"""Execução de tarefas longas do módulo de backup fora da requisição HTTP.

Gerar ou restaurar um backup grande pode levar mais que o ``--timeout`` do
Gunicorn (60s): dentro da requisição, o worker seria morto no meio do trabalho,
deixando o registro preso em "Executando". Aqui a tarefa roda numa thread do
próprio processo e a tela acompanha o status pelo banco.

Se o processo for reiniciado no meio (deploy), a transação aberta é desfeita
pelo banco e o registro fica "Executando" até ser marcado como interrompido
pelas views (ver ``marcar_interrompidos``).
"""
from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from typing import Any

from django.db import close_old_connections, connection

logger = logging.getLogger("modulos.backup.execucao")


def em_segundo_plano(funcao: Callable[..., Any], *args: Any, **kwargs: Any) -> threading.Thread:
    """Executa ``funcao`` numa thread, com conexões de banco próprias e limpas."""

    def _alvo() -> None:
        close_old_connections()
        try:
            funcao(*args, **kwargs)
        except Exception:  # pragma: no cover - a função já registra o próprio erro
            logger.exception("Tarefa de backup em segundo plano falhou.")
        finally:
            connection.close()

    # Não-daemon: num desligamento gracioso o processo espera a tarefa acabar.
    thread = threading.Thread(target=_alvo, name=f"backup-{funcao.__name__}", daemon=False)
    thread.start()
    return thread
