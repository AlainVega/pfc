"""Tiempos del callback de expediciones sin registrar datos de pasajeros o vehículos."""

from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from time import perf_counter, process_time
from typing import Iterator


@dataclass
class MedicionExpediciones:
    """Acumula tiempo de pared y CPU del proceso Python, no de los ejecutores JVM."""

    etapas: dict[str, dict[str, float]] = field(default_factory=dict)
    contadores: dict[str, int] = field(default_factory=dict)

    @contextmanager
    def etapa(self, nombre: str) -> Iterator[None]:
        """Mide una etapa incluso si falla y propaga la excepción original."""
        inicio, cpu = perf_counter(), process_time()
        try:
            yield
        finally:
            etapa = self.etapas.setdefault(nombre, {"wall_seconds": 0.0, "python_cpu_seconds": 0.0})
            etapa["wall_seconds"] += perf_counter() - inicio
            etapa["python_cpu_seconds"] += process_time() - cpu


@contextmanager
def medir_lote(batch_id: int) -> Iterator[MedicionExpediciones]:
    """Emite un resumen por invocación; batch_id puede repetirse ante reintentos."""
    medicion = MedicionExpediciones()
    inicio, cpu = perf_counter(), process_time()
    error = None
    try:
        yield medicion
    except BaseException as exc:
        error = type(exc).__name__
        raise
    finally:
        print("EXPEDICIONES_PERFIL " + json.dumps({
            "batch_id": batch_id,
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "wall_seconds": perf_counter() - inicio,
            "python_cpu_seconds": process_time() - cpu,
            "error_type": error,
            "stages": medicion.etapas,
            "counts": medicion.contadores,
        }), flush=True)
