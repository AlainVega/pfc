"""Mide callbacks sin agregar acciones ni reevaluar el estado del streaming."""
from __future__ import annotations

import json
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from collections.abc import Iterator
from typing import Any


@contextmanager
def medir_lote(spark: Any, flujo: str, batch_id: int) -> Iterator[dict[str, Any]]:
    """Etiqueta los jobs y registra tiempo de pared; append incluye el cálculo.

    La etiqueta permite cruzar jobs, stages y callback sin registrar datos ni
    credenciales. No mide por separado la escritura de ClickHouse: para eso
    se necesita su query_log. El guardado del estado de las tareas puede ocurrir
    dentro de append; no confundirlo con el registro de offsets del driver.
    """
    etiqueta = f"perfil:{flujo}:{batch_id}"
    muestra: dict[str, Any] = {
        "flujo": flujo, "batch_id": int(batch_id),
        "inicio": datetime.now(timezone.utc).isoformat(), "correcto": False,
    }
    inicio = time.perf_counter()
    spark.addTag(etiqueta)
    try:
        yield muestra
        muestra["correcto"] = True
    finally:
        muestra["callback_segundos"] = time.perf_counter() - inicio
        muestra["fin"] = datetime.now(timezone.utc).isoformat()
        print("PERFIL_TRANSPORTE " + json.dumps(muestra), flush=True)
        spark.removeTag(etiqueta)
