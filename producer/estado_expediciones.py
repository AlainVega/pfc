"""Contexto durable por vehículo para detectar expediciones entre microbatches."""

from __future__ import annotations

import base64
import json
import zlib
from dataclasses import dataclass
from datetime import datetime

from asignacion_expediciones import DetectorExpediciones, Expedicion, Posicion


MAX_CONTEXT_BYTES = 64 * 1024 * 1024


@dataclass
class ResultadoIncremental:
    """Expediciones recalculadas y tramo mínimo para continuar otro lote."""

    expediciones: list[Expedicion]
    posiciones: list[Posicion]
    desde_consolidado: datetime | None = None

    def serializar(self, *, comprimir: bool = False) -> str:
        """Emite JSON v1 o un sobre v2 que comprime exactamente esos mismos bytes."""
        texto = json.dumps({'version': 1,
                           'desde_consolidado': self.desde_consolidado.isoformat() if self.desde_consolidado else None,
                           'posiciones': [
            {'vehicle_id': p.vehicle_id, 'route_id': p.route_id,
             'event_time': p.event_time.isoformat(),
             'longitude': p.longitude, 'latitude': p.latitude,
             'feed_version': p.feed_version, 'driver_id': p.driver_id}
            for p in self.posiciones
        ]}, separators=(',', ':'), sort_keys=True)
        if not comprimir:
            return texto
        contenido = texto.encode('utf-8')
        if len(contenido) > MAX_CONTEXT_BYTES:
            raise ValueError('Contexto supera el límite de bytes sin comprimir')
        return json.dumps({'version': 2, 'codec': 'zlib-base64',
                           'datos': base64.b64encode(zlib.compress(contenido, 1)).decode('ascii')},
                          separators=(',', ':'))


def recuperar_contexto(texto: str) -> ResultadoIncremental:
    """Lee v1/v2 una sola vez; rechaza corrupción sin descartar el estado.

    El sobre v2 contiene el JSON v1 íntegro. La descompresión tiene límite de
    memoria y exige un único flujo completo. Volver a emitir v1 requiere este
    lector; un despliegue anterior que solo entiende v1 no puede leer v2.
    """
    if not texto:
        return ResultadoIncremental([], [])
    payload = json.loads(texto)
    if payload['version'] == 2:
        if payload.get('codec') != 'zlib-base64':
            raise ValueError('Codec de contexto no soportado')
        try:
            comprimido = base64.b64decode(payload['datos'], validate=True)
            decoder = zlib.decompressobj()
            contenido = decoder.decompress(comprimido, MAX_CONTEXT_BYTES + 1)
        except (ValueError, zlib.error) as exc:
            raise ValueError('Contexto comprimido inválido') from exc
        if (len(contenido) > MAX_CONTEXT_BYTES or not decoder.eof
                or decoder.unused_data or decoder.unconsumed_tail):
            raise ValueError('Contexto comprimido incompleto, excedido o con datos adicionales')
        payload = json.loads(contenido)
    if payload['version'] != 1:
        raise ValueError('Versión de contexto de expediciones no soportada')
    posiciones = [Posicion(**{**p, 'event_time': datetime.fromisoformat(p['event_time'])})
                  for p in payload['posiciones']]
    marca = payload.get('desde_consolidado')
    return ResultadoIncremental([], posiciones, datetime.fromisoformat(marca) if marca else None)


def leer_contexto(texto: str) -> list[Posicion]:
    """Recupera posiciones de ambas versiones sin cambiar la API del lector."""
    return recuperar_contexto(texto).posiciones


def procesar_contexto(
    detector: DetectorExpediciones,
    nuevas: list[Posicion],
    contexto: str = '',
    *,
    hasta: datetime,
    limite_posiciones: int = 10000,
) -> ResultadoIncremental:
    """Recalcula un vehículo sin perder su salida, trayectoria ni identidad.

    Retiene la última expedición y el tramo pendiente posterior, para poder
    ajustar la gracia terminal cuando se confirma la siguiente salida. Ignora
    reenvíos anteriores al tramo ya consolidado. Descarta grupos previos a un
    corte de servicio cuando ya no pueden modificar el cierre emitido.
    El límite falla explícitamente
    en lugar de truncar una trayectoria y fabricar una nueva salida.
    """
    recuperado = recuperar_contexto(contexto)
    anteriores = recuperado.posiciones
    desde = recuperado.desde_consolidado
    eventos = sorted(set(anteriores + [p for p in nuevas if desde is None or p.event_time >= desde]),
                     key=lambda p: (p.event_time, p.route_id, p.driver_id or '', p.longitude, p.latitude))
    if not eventos:
        return ResultadoIncremental([], [])
    if len({p.vehicle_id for p in eventos}) != 1:
        raise ValueError('El contexto debe pertenecer a un único vehículo')
    if any(p.feed_version != detector.feed.version for p in eventos):
        raise ValueError('El contexto requiere su versión GTFS original; no se mezclan feeds')
    # Localizar el grupo vigente incluso si un grupo anterior produjo un run.
    corte = 0
    for i in range(1, len(eventos)):
        anterior, actual = eventos[i - 1], eventos[i]
        if (actual.route_id != anterior.route_id or actual.driver_id != anterior.driver_id
                or actual.event_time - anterior.event_time > detector.inactividad):
            corte = i
    runs = detector.detectar(eventos, hasta=hasta)
    if runs:
        # Los runs previos se escriben antes de guardar este contexto reducido.
        ultima = runs[-1]
        desde = ultima.started_at
        # El grupo actual ya no puede acortar el cierre anterior si comienza
        # después de ese cierre. La trayectoria antigua ya se emitió en runs.
        if (corte and ultima.ended_at is not None
                and ultima.ended_at <= eventos[corte].event_time):
            desde = max(desde, eventos[corte].event_time)
        eventos = [p for p in eventos if p.event_time >= desde]
    else:
        # Un grupo descartado por cambio de servicio o inactividad no puede
        # aportar una salida válida al grupo actual.
        if corte:
            desde = eventos[corte].event_time
        eventos = eventos[corte:]
    if len(eventos) > limite_posiciones:
        raise ValueError(f'Contexto supera {limite_posiciones} posiciones; requiere revisión')
    return ResultadoIncremental(runs, eventos, desde)
