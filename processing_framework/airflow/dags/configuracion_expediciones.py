"""Configuración durable del motor y las tablas de expediciones."""
from __future__ import annotations

import re


def validar_configuracion(value: dict | None) -> dict:
    """Normaliza parámetros; un estado previo sin configuración usa el motor v2."""
    if not value:
        return {"motor": "contexto_v2", "database": "transit", "ventana_segundos": 60}
    if value.get("motor") not in {"contexto_v2", "incremental_v3"}:
        raise ValueError("Motor de expediciones desconocido")
    database = value.get("database", "transit")
    ventana = value.get("ventana_segundos", 60)
    if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", database):
        raise ValueError("Base de expediciones inválida")
    if type(ventana) is not int or not 1 <= ventana <= 600:
        raise ValueError("La ventana debe estar entre 1 y 600 segundos")
    resultado = {"motor": value["motor"], "database": database, "ventana_segundos": ventana}
    trigger = value.get("trigger_segundos")
    if trigger is not None:
        if type(trigger) is not int or not 1 <= trigger <= 600:
            raise ValueError("El trigger debe estar entre 1 y 600 segundos")
        resultado["trigger_segundos"] = trigger
    return resultado
