"""Publica una ubicación y una validación por vehículo en cada intervalo."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import os
from pathlib import Path
import random
import signal
import threading
import time

from confluent_kafka import KafkaError, Message, Producer
from shapely.geometry import LineString, Point

from flota.planificacion import crear_flota
from integracion_gtfs import FeedGTFS
from producer_gps import crear_puntos, crear_ubicacion
from validacion.producer_validacion import crear_tarjetas, serializar_protobuf, simular_validacion


def crear_ciclo(feed: FeedGTFS, route: str, samples: int) -> list[Point]:
    """Muestrea ida y vuelta incluyendo ambas cabeceras, sin agregar envíos.

    Cada sentido ocupa ``samples`` intervalos. La llegada se emite en el
    último intervalo y el siguiente sentido comienza en el intervalo siguiente.
    Las geometrías GTFS se conservan, aunque sus cabeceras no coincidan.
    """
    if samples < 2:
        raise ValueError('Cada sentido necesita al menos dos muestras para incluir sus extremos')
    points = []
    for direction in (0, 1):
        trip = next(t for t in feed.tablas['trips']
                    if t['route_id'] == route and str(t['direction_id']) == str(direction))
        shape = sorted((s for s in feed.tablas['shapes'] if s['shape_id'] == trip['shape_id']),
                       key=lambda s: int(s['shape_pt_sequence']))
        line = LineString([(float(s['shape_pt_lon']), float(s['shape_pt_lat'])) for s in shape])
        points.extend(crear_puntos(line, samples))
    return points


def main() -> None:
    """Emite durante el tiempo indicado y confirma las entregas al finalizar."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--feed', type=Path, default=Path('/datos/gtfs.zip'))
    parser.add_argument('--vehiculos', type=int, default=100)
    parser.add_argument('--intervalo', type=int, choices=(1, 10), default=10)
    parser.add_argument('--duracion', type=int, default=120, help='Duración de la emisión en segundos')
    parser.add_argument('--segundos-sentido', type=int, default=360)
    args = parser.parse_args()
    if args.duracion <= 0 or args.duracion % args.intervalo:
        parser.error('La duración debe ser positiva y múltiplo del intervalo')
    if args.segundos_sentido < 2 * args.intervalo or args.segundos_sentido % args.intervalo:
        parser.error('Cada sentido requiere al menos dos muestras y una duración múltiplo del intervalo')

    feed = FeedGTFS(args.feed)
    fleet = crear_flota(feed, args.vehiculos)
    rutas = {v['route_id'] for v in fleet}
    paths = {route: crear_ciclo(feed, route, args.segundos_sentido // args.intervalo) for route in rutas}
    prefijo = datetime.now(timezone.utc).strftime('flota-%Y%m%dT%H%M%S%fZ-')
    for v in fleet:
        v['vehicle_id'] = prefijo + v['vehicle_id']
    gps_rng = random.Random(20260923)
    tarjetas_rng = random.Random(20260923)
    tarjetas = crear_tarjetas(max(100, len(fleet)), tarjetas_rng)
    producer = Producer({
        'bootstrap.servers': os.environ['KAFKA_BOOTSTRAP_SERVERS'],
        'enable.idempotence': True,
        'acks': 'all',
    })
    topico_gps = os.getenv('KAFKA_TOPIC', 'ubicaciones_gps_protobuf')
    confirmados: Counter[str] = Counter()
    error_entrega = None
    detener = threading.Event()

    def confirmar(error: KafkaError | None, mensaje: Message) -> None:
        nonlocal error_entrega
        if error:
            error_entrega = error
            detener.set()
        else:
            confirmados[mensaje.topic()] += 1

    signal.signal(signal.SIGTERM, lambda *_: detener.set())
    signal.signal(signal.SIGINT, lambda *_: detener.set())
    print(f'{len(fleet)} vehículos, {len({v["agency_id"] for v in fleet})} agencias y {len(rutas)} rutas', flush=True)
    inicio = time.monotonic()
    try:
        for paso in range(args.duracion // args.intervalo):
            for indice, v in enumerate(fleet):
                instante = inicio + (paso + indice / len(fleet)) * args.intervalo
                if detener.wait(max(0, instante - time.monotonic())):
                    break
                recorrido = paths[v['route_id']]
                gps = crear_ubicacion(v, recorrido[paso % len(recorrido)], gps_rng)
                validacion = simular_validacion(v['vehicle_id'], tarjetas, tarjetas_rng)
                validacion.update(latitude=gps.latitude, longitude=gps.longitude,
                                  route_id=v['route_id'], agency_id=v['agency_id'])
                clave = v['vehicle_id'].encode()
                producer.produce(topico_gps, key=clave, value=gps.SerializeToString(), on_delivery=confirmar)
                producer.produce('validaciones', key=clave, value=serializar_protobuf(validacion), on_delivery=confirmar)
                producer.poll(0)
            if detener.is_set():
                break
    finally:
        pendientes = producer.flush(30)
        print(f'Confirmados por Kafka: {confirmados[topico_gps]} GPS y {confirmados["validaciones"]} validaciones.')
    if error_entrega or pendientes:
        raise SystemExit(f'Entrega incompleta: {pendientes} mensajes pendientes. Error: {error_entrega}')
