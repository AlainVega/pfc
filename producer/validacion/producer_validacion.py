"""Generación de transacciones sintéticas y serialización de las validaciones."""
from __future__ import annotations

import random
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from validacion.validation_pb2 import Validation


TIPOS_TARJETA = ("GENERAL", "ESTUDIANTE", "DISCAPACITADO")
PESOS_TIPO = (0.75, 0.20, 0.05)
TARIFAS = {"GENERAL": 3400, "ESTUDIANTE": 1750, "DISCAPACITADO": 0}
# Importe sintético en guaraníes; no modela una política real de recargas.
RECARGA_SIMULADA = 50_000
EPS_ID = {"JAHA": 1, "MAS": 2}
RESULTADOS = (
    "APROBADO",
    "RECHAZADO_FONDOS_INSUFICIENTES",
    "RECHAZADO_TARJETA_BLOQUEADA",
    "ERROR_DE_LECTURA",
    "TRASBORDO",
)
PESOS_RESULTADO = {
    "GENERAL": (0.88, 0.07, 0.03, 0.02, 0.00),
    "ESTUDIANTE": (0.85, 0.10, 0.03, 0.02, 0.00),
    "DISCAPACITADO": (0.00, 0.00, 0.00, 0.00, 1.00),
}


@dataclass
class Tarjeta:
    """Representa el estado mutable de una tarjeta simulada."""

    tipo: str
    saldo: int
    eps: str


def crear_tarjetas(cantidad: int, generador: random.Random) -> dict[str, Tarjeta]:
    """Crea el pool de tarjetas con tipo, saldo y EPS iniciales."""
    return {
        str(uuid.UUID(int=generador.getrandbits(128))): Tarjeta(
            tipo=generador.choices(TIPOS_TARJETA, weights=PESOS_TIPO, k=1)[0],
            saldo=generador.randint(10_000, 150_000),
            eps=generador.choice(tuple(EPS_ID)),
        )
        for _ in range(cantidad)
    }


def simular_validacion(
    vehiculo: str,
    tarjetas: dict[str, Tarjeta],
    generador: random.Random,
) -> dict[str, Any]:
    """Recarga si falta saldo y genera una validación con resultados sintéticos.

    La recarga ocurre antes del intento y no publica otro evento. Evita que un
    pool reutilizado agote todas sus tarjetas durante una ejecución prolongada.
    Los rechazos sorteados mantienen sus probabilidades incluso tras recargar.
    """
    card_id = generador.choice(tuple(tarjetas))
    tarjeta = tarjetas[card_id]
    tarifa = TARIFAS[tarjeta.tipo]
    if tarjeta.saldo < tarifa:
        tarjeta.saldo += RECARGA_SIMULADA
    saldo_anterior = tarjeta.saldo
    resultado = generador.choices(
        RESULTADOS, weights=PESOS_RESULTADO[tarjeta.tipo], k=1
    )[0]
    if resultado == "APROBADO" and saldo_anterior < tarifa:
        resultado = "RECHAZADO_FONDOS_INSUFICIENTES"
    importe = tarifa if resultado == "APROBADO" else 0
    tarjeta.saldo -= importe

    evento = {
        "validation_id": str(uuid.uuid4()),
        "card_id": card_id,
        "card_type": tarjeta.tipo,
        "identidad": EPS_ID[tarjeta.eps],
        "mean_id": vehiculo,
        "result": resultado,
        "datetime": datetime.now(timezone.utc),
        "fare_amount": importe,
        "balance_before": saldo_anterior,
        "balance_after": tarjeta.saldo,
    }
    return evento


def serializar_protobuf(evento: dict[str, Any]) -> bytes:
    """Serializa los campos del contrato ``validation.proto``."""
    mensaje = Validation(
        validation_id=evento["validation_id"],
        card_id=evento["card_id"],
        card_type=Validation.CardType.Value(evento["card_type"]),
        identidad=evento["identidad"],
        mean_id=evento["mean_id"],
        result=Validation.ValidationResult.Value(evento["result"]),
    )
    mensaje.datetime.FromDatetime(evento["datetime"])
    if "latitude" in evento and "longitude" in evento:
        mensaje.latitude = evento["latitude"]
        mensaje.longitude = evento["longitude"]
        mensaje.route_id = evento["route_id"]
        mensaje.agency_id = evento["agency_id"]
    return mensaje.SerializeToString()
