"""Contrato de configuración del transporte, independiente de Airflow y Spark."""
from __future__ import annotations

from collections.abc import Callable
from typing import Any, TypeVar
from pathlib import PurePosixPath
import json

T = TypeVar("T")
PARTICIONES_HISTORICAS = 200


def particiones_registradas(estado: dict[str, Any]) -> int:
    """Usa ocho en instalaciones nuevas y conserva el particionado histórico."""
    return estado.get('validation_partitions', PARTICIONES_HISTORICAS if estado.get('checkpoint_paths') else 8)


def motor_registrado(estado: dict[str, Any]) -> str:
    """Usa directo en instalaciones nuevas y conserva checkpoints históricos."""
    return estado.get("validation_engine") or ("join" if estado else "directo")


def preparar_motor(estado: dict[str, Any], motor: str, rutas: dict[str, str], migrar: bool) -> dict[str, Any]:
    """Exige checkpoint nuevo y parada explícita al cambiar el operador de estado."""
    if motor not in {"join", "asof_v2", "directo"}:
        raise ValueError("Motor de validaciones desconocido")
    if motor != motor_registrado(estado):
        if estado.get("enabled") or not migrar:
            raise ValueError("Cambiar motor requiere migración explícita con el job detenido")
        anterior = estado.get("checkpoint_paths", {}).get("validaciones_clickhouse")
        if anterior and str(PurePosixPath(anterior)) == str(PurePosixPath(rutas["validaciones_clickhouse"])):
            raise ValueError("Cambiar motor requiere otro checkpoint de validaciones")
    return {**estado, "validation_engine": motor}


def preparar_configuracion(
    estado: dict[str, Any], rutas: dict[str, str], particiones: int, migrar: bool,
) -> dict[str, Any]:
    """Valida cambios explícitos sin reutilizar el estado de otro particionado.

    Un registro antiguo sin número de particiones corresponde a 200. Cambiar
    el número exige otra ruta de validaciones y un job detenido. Este contrato
    no copia offsets ni reconstruye el estado del join.
    """
    if isinstance(particiones, bool) or not isinstance(particiones, int) or particiones < 1:
        raise ValueError("Las particiones deben ser un entero positivo")
    if set(rutas) != {"ubicaciones_clickhouse", "validaciones_clickhouse"}:
        raise ValueError("Se requieren ambos checkpoints de transporte")
    if any(not p.startswith("/tmp/spark-checkpoints/") or ".." in p.split("/") for p in rutas.values()):
        raise ValueError("Los checkpoints deben estar bajo /tmp/spark-checkpoints/")
    rutas = {nombre: str(PurePosixPath(ruta)) for nombre, ruta in rutas.items()}
    if len(set(rutas.values())) != 2:
        raise ValueError("GPS y validaciones requieren checkpoints distintos")
    anteriores = estado.get("checkpoint_paths")
    if anteriores:
        anteriores = {nombre: str(PurePosixPath(ruta)) for nombre, ruta in anteriores.items()}
    previas = estado.get("validation_partitions", PARTICIONES_HISTORICAS)
    if anteriores:
        if particiones != previas and rutas["validaciones_clickhouse"] == anteriores["validaciones_clickhouse"]:
            raise ValueError("Cambiar las particiones requiere otro checkpoint de validaciones")
        if rutas != anteriores or particiones != previas:
            if not migrar or estado.get("enabled", False):
                raise ValueError("Detenga el job y solicite una migración explícita de configuración")
    return {**estado, "checkpoint_paths": dict(rutas), "validation_partitions": particiones}


def iniciar_con_particiones(spark: Any, particiones: int, iniciar: Callable[[], T]) -> T:
    """Fija el SQLConf de inicio de una query y restaura el de su sesión.

    Spark captura la configuración al iniciar la consulta. La restauración
    evita cambiar GPS u otras consultas que se inicien después en esa sesión.
    """
    if isinstance(particiones, bool) or not isinstance(particiones, int) or particiones < 1:
        raise ValueError("Las particiones deben ser un entero positivo")
    clave = "spark.sql.shuffle.partitions"
    anterior = spark.conf.get(clave)
    try:
        spark.conf.set(clave, str(particiones))
        return iniciar()
    finally:
        spark.conf.set(clave, anterior)


def validar_offsets_inicio(offsets: dict[str, str]) -> dict[str, str]:
    """Acepta un corte explícito por fuente o el comportamiento histórico vacío."""
    if not offsets:
        return {}
    if set(offsets) != {"gps", "gps_join", "validaciones"}:
        raise ValueError("El corte requiere offsets de GPS, GPS del join y validaciones")
    for texto in offsets.values():
        valor = json.loads(texto)
        if not isinstance(valor, dict) or len(valor) != 1:
            raise ValueError("Cada fuente requiere exactamente un tópico")
        for particiones in valor.values():
            if not isinstance(particiones, dict) or not particiones:
                raise ValueError("Se requieren offsets explícitos por partición")
            for particion, offset in particiones.items():
                if not particion.isdigit() or isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
                    raise ValueError("Particiones y offsets deben ser enteros no negativos")
    gps = json.loads(offsets["gps"])
    join = json.loads(offsets["gps_join"])
    if gps.keys() != join.keys():
        raise ValueError("GPS y GPS del join deben usar el mismo tópico")
    for topic, partes in gps.items():
        if partes.keys() != join[topic].keys() or any(join[topic][p] > n for p, n in partes.items()):
            raise ValueError("El contexto GPS no puede comenzar después del corte GPS")
    return dict(offsets)


INTERVALOS_HISTORICOS = {
    "ubicaciones_clickhouse": "5 seconds",
    "validaciones_clickhouse": "5 seconds",
}


def resolver_intervalo(*, segundos: int | None, milisegundos: int | None, actual: str) -> str:
    """Resuelve una unidad explícita y conserva el valor registrado si ambas faltan."""
    if segundos is not None and milisegundos is not None:
        raise ValueError("Indique segundos o milisegundos, no ambos para una consulta")
    for valor, unidad in ((segundos, "seconds"), (milisegundos, "milliseconds")):
        if valor is not None:
            if isinstance(valor, bool) or not isinstance(valor, int) or valor < 1:
                raise ValueError("El intervalo debe ser un entero positivo")
            return f"{valor} {unidad}"
    return actual


def preparar_intervalos(estado: dict[str, Any], intervalos: dict[str, str]) -> dict[str, Any]:
    """Persiste disparadores por consulta y exige detener el job para cambiarlos.

    Los registros antiguos representan el perfil histórico de cinco segundos.
    Cambiar solo el disparador no altera el estado ni exige otro checkpoint.
    """
    import re

    if set(intervalos) != set(INTERVALOS_HISTORICOS):
        raise ValueError("Se requieren intervalos de GPS y validaciones")
    for value in intervalos.values():
        if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]* (?:milliseconds?|seconds?|minutes?)", value):
            raise ValueError("Intervalo de procesamiento inválido")
    anteriores = estado.get("trigger_intervals", INTERVALOS_HISTORICOS)
    if estado.get("enabled") and intervalos != anteriores:
        raise ValueError("Detenga el job antes de cambiar sus intervalos")
    return {**estado, "trigger_intervals": dict(intervalos)}
