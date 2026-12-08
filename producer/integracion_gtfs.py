"""Resolución conservadora de viajes desde un ZIP GTFS fijado por el llamador."""

import csv
import hashlib
import io
from importlib.resources import files
from datetime import date, datetime, time, timedelta
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5
from zipfile import ZipFile
from zoneinfo import ZoneInfo
from typing import Protocol


DIAS = ('monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday')


class ConsultorClickHouse(Protocol):
    """Contrato mínimo de lectura implementado por ClickHouseHook."""

    def get_records(self, sql: str, parameters: dict | None = None) -> list[tuple]: ...


COLUMNAS_GTFS_OPERACIONAL = {
    'calendar': ('service_id', 'monday', 'tuesday', 'wednesday', 'thursday',
                 'friday', 'saturday', 'sunday', 'start_date', 'end_date'),
    'calendar_dates': ('service_id', 'date', 'exception_type'),
    'trips': ('route_id', 'service_id', 'trip_id', 'direction_id', 'shape_id'),
    'frequencies': ('trip_id', 'start_time', 'end_time', 'headway_secs', 'exact_times'),
    'stop_times': ('trip_id', 'departure_time', 'stop_sequence'),
    'shapes': ('shape_id', 'shape_pt_lon', 'shape_pt_lat', 'shape_pt_sequence'),
}


def segundos_gtfs(horario: str) -> int:
    """Convierte HH:MM:SS, incluyendo horas posteriores a 24, sin truncarlas."""
    h, m, s = map(int, horario.split(':'))
    if h < 0 or not 0 <= m < 60 or not 0 <= s < 60:
        raise ValueError('Horario GTFS inválido')
    return h * 3600 + m * 60 + s


def instante_servicio(fecha: date, horario: str, zona: str = 'America/Asuncion') -> datetime:
    """Interpreta segundos GTFS desde mediodía menos 12 horas (también con DST)."""
    from datetime import timezone
    # Usar la base versionada de Python; el tzdata del sistema puede ser antiguo.
    with files('tzdata').joinpath('zoneinfo', *zona.split('/')).open('rb') as archivo:
        tz = ZoneInfo.from_file(archivo, key=zona)
    mediodia = datetime.combine(fecha, time(12), tz).astimezone(timezone.utc)
    return mediodia + timedelta(seconds=segundos_gtfs(horario) - 43200)


class FeedGTFS:
    """Mantiene tablas y huella del ZIP, sin consultar una versión activa mutable."""

    def __init__(self, ruta: Path) -> None:
        self.sha256 = hashlib.sha256(ruta.read_bytes()).hexdigest()
        with ZipFile(ruta) as archivo:
            self.tablas = {
                nombre[:-4]: list(csv.DictReader(io.StringIO(archivo.read(nombre).decode('utf-8-sig'))))
                for nombre in archivo.namelist() if nombre.endswith('.txt')
            }
        info = self.tablas.get('feed_info', [])
        if len(info) != 1:
            raise ValueError('Se requiere exactamente una fila en feed_info.txt')
        self.version = info[0].get('feed_version') or self.sha256[:16]

    @classmethod
    def desde_tablas(
        cls, version: str, tablas: dict[str, list[dict[str, object]]]
    ) -> 'FeedGTFS':
        """Construye una referencia GTFS desde tablas ya versionadas.

        El detector trabaja con el formato textual de GTFS. Esta conversión
        mantiene una única implementación para datos provenientes del ZIP o
        de ClickHouse.
        """
        feed = cls.__new__(cls)
        feed.version = version
        feed.sha256 = ''
        feed.tablas = {
            nombre: [
                {
                    columna: '' if valor is None else (
                        valor.strftime('%Y%m%d') if isinstance(valor, date)
                        else str(valor)
                    )
                    for columna, valor in fila.items()
                }
                for fila in filas
            ]
            for nombre, filas in tablas.items()
        }
        return feed

    def servicios_activos(self, fecha: date) -> set[str]:
        """Aplica calendar_dates después del calendario semanal."""
        dia = fecha.strftime('%Y%m%d')
        servicios = {
            r['service_id'] for r in self.tablas.get('calendar', [])
            if r['start_date'] <= dia <= r['end_date'] and r[DIAS[fecha.weekday()]] == '1'
        }
        for r in self.tablas.get('calendar_dates', []):
            if r['date'] == dia:
                if r['exception_type'] == '1':
                    servicios.add(r['service_id'])
                elif r['exception_type'] == '2':
                    servicios.discard(r['service_id'])
        return servicios

    def viajes_candidatos(self, route_id: str, direction_id: int, fecha: date, inicio: str) -> list[str]:
        """Devuelve candidatos, sin inventar una salida exacta para exact_times=0."""
        activos = self.servicios_activos(fecha)
        segundos = segundos_gtfs(inicio)
        candidatos = []
        for trip in self.tablas.get('trips', []):
            if (trip['route_id'] != route_id or trip.get('direction_id') != str(direction_id)
                    or trip['service_id'] not in activos):
                continue
            trip_id = trip['trip_id']
            frecuencias = [r for r in self.tablas.get('frequencies', []) if r['trip_id'] == trip_id]
            if frecuencias:
                coincide = any(
                    segundos_gtfs(f['start_time']) <= segundos < segundos_gtfs(f['end_time'])
                    and (f.get('exact_times', '0') in ('', '0')
                         or (segundos - segundos_gtfs(f['start_time'])) % int(f['headway_secs']) == 0)
                    for f in frecuencias
                )
            else:
                paradas = sorted((r for r in self.tablas.get('stop_times', []) if r['trip_id'] == trip_id),
                                 key=lambda r: int(r['stop_sequence']))
                coincide = bool(paradas and paradas[0].get('departure_time')
                                and segundos_gtfs(paradas[0]['departure_time']) == segundos)
            if coincide:
                candidatos.append(trip_id)
        return sorted(candidatos)


def cargar_feed_clickhouse(
    consultor: ConsultorClickHouse, version: str
) -> FeedGTFS:
    """Carga la referencia operacional desde una versión fija de ClickHouse."""
    tablas: dict[str, list[dict[str, object]]] = {}
    for tabla, columnas in COLUMNAS_GTFS_OPERACIONAL.items():
        filas = consultor.get_records(
            f"SELECT {', '.join(columnas)} FROM transit.{tabla} "
            "WHERE feed_version = %(version)s",
            parameters={'version': version},
        )
        tablas[tabla] = [dict(zip(columnas, fila)) for fila in filas]
    return FeedGTFS.desde_tablas(version, tablas)


def identificar_run(origen: str, vehicle_id: str, evento_inicio: str) -> str:
    """Clave estable del evento de salida; no cambia al corregir la plantilla GTFS."""
    import json
    return str(uuid5(NAMESPACE_URL, json.dumps([origen, vehicle_id, evento_inicio])))
