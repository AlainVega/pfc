"""Actualiza geometrías sin perder cobertura ni identificadores del feed base."""

import csv
import hashlib
import io
from pathlib import Path
from zipfile import ZipFile, ZipInfo


SERVICIOS_CANONICOS = {'weekday', 'friday', 'weekend'}


def normalizar_servicios(tablas: dict[str, list[dict[str, str]]]) -> None:
    """Conserva patrones semanales excluyentes y sus filas dependientes."""
    calendario = [r for r in tablas['calendar.txt'] if r['service_id'] in SERVICIOS_CANONICOS]
    if {r['service_id'] for r in calendario} != SERVICIOS_CANONICOS:
        raise ValueError('El feed debe definir weekday, friday y weekend')
    for row in calendario:
        service_id = row['service_id']
        for dia in ('monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday'):
            row[dia] = '1' if (
                (service_id == 'weekday' and dia in {'monday', 'tuesday', 'wednesday', 'thursday'})
                or (service_id == 'friday' and dia == 'friday')
                or (service_id == 'weekend' and dia in {'saturday', 'sunday'})
            ) else '0'
    tablas['calendar.txt'] = calendario
    tablas['trips.txt'] = [r for r in tablas['trips.txt'] if r['service_id'] in SERVICIOS_CANONICOS]
    trip_ids = {r['trip_id'] for r in tablas['trips.txt']}
    tablas['stop_times.txt'] = [r for r in tablas['stop_times.txt'] if r['trip_id'] in trip_ids]
    tablas['frequencies.txt'] = [r for r in tablas['frequencies.txt'] if r['trip_id'] in trip_ids]


def leer_tablas(path: Path) -> dict[str, list[dict[str, str]]]:
    """Lee los CSV de un ZIP GTFS preservando sus valores textuales."""
    with ZipFile(path) as archive:
        return {name: list(csv.DictReader(io.StringIO(archive.read(name).decode('utf-8-sig'))))
                for name in archive.namelist() if name.endswith('.txt')}


def combinar(base: Path, generado: Path, salida: Path) -> dict:
    """Reemplaza shapes y stop_times conservando las claves de viajes existentes.

    Las rutas que no están en el ZIP generado se conservan íntegramente del base.
    Las nuevas rutas usan la empresa del base identificada por nombre exacto.
    """
    old, new = leer_tablas(base), leer_tablas(generado)
    tables = {name: [dict(row) for row in rows] for name, rows in old.items()}
    normalizar_servicios(tables)
    old_routes = {r['route_id']: r for r in old['routes.txt']}
    new_routes = {r['route_id']: r for r in new['routes.txt']}
    agencies = {r['agency_name']: r['agency_id'] for r in old['agency.txt']}
    if len(agencies) != len(old['agency.txt']):
        raise ValueError('Nombres de empresa duplicados en el feed base')
    generated_agencies = {r['agency_id']: r['agency_name'] for r in new['agency.txt']}
    for route_id, route in new_routes.items():
        if route_id not in old_routes:
            row = dict(route)
            row['agency_id'] = agencies[generated_agencies[row['agency_id']]]
            tables['routes.txt'].append(row)

    def key(row: dict) -> tuple[str, str, str]:
        return row['route_id'], row['service_id'], row['direction_id']

    original_trips = {key(row): row for row in tables['trips.txt']}
    if len(original_trips) != len(tables['trips.txt']):
        raise ValueError('El feed base requiere distinguir varias plantillas por servicio y sentido')
    if len({key(r) for r in new['trips.txt']}) != len(new['trips.txt']):
        raise ValueError('El feed generado contiene plantillas duplicadas')
    trip_map, shape_map = {}, {}
    for trip in new['trips.txt']:
        original = original_trips.get(key(trip))
        if original:
            trip_map[trip['trip_id']] = original['trip_id']
            shape_map[trip['shape_id']] = original['shape_id']
        else:
            if trip['route_id'] in old_routes:
                raise ValueError('Cambió el conjunto de servicios de una ruta existente')
            if trip['service_id'] not in {r['service_id'] for r in tables['calendar.txt']}:
                raise ValueError('La ruta nueva usa un servicio no definido en el base')
            trip_map[trip['trip_id']] = trip['trip_id']
            shape_map[trip['shape_id']] = trip['shape_id']
            tables['trips.txt'].append(dict(trip))
            tables['frequencies.txt'].extend(dict(r) for r in new['frequencies.txt']
                                           if r['trip_id'] == trip['trip_id'])

    expected = {r['trip_id'] for r in tables['trips.txt'] if r['route_id'] in new_routes}
    if not expected <= set(trip_map.values()):
        raise ValueError('Faltan viajes existentes en las rutas regeneradas')
    replaced_shapes = set(shape_map.values())
    tables['shapes.txt'] = [r for r in tables['shapes.txt'] if r['shape_id'] not in replaced_shapes]
    tables['shapes.txt'].extend({**r, 'shape_id': shape_map[r['shape_id']]} for r in new['shapes.txt'])
    tables['stop_times.txt'] = [r for r in tables['stop_times.txt'] if r['trip_id'] not in expected]
    tables['stop_times.txt'].extend({**r, 'trip_id': trip_map[r['trip_id']]} for r in new['stop_times.txt'])
    if not {r['stop_id'] for r in tables['stop_times.txt']} <= {r['stop_id'] for r in tables['stops.txt']}:
        raise ValueError('Las paradas regeneradas no existen en el feed base')
    for name, field in [('routes.txt', 'route_id'), ('trips.txt', 'trip_id')]:
        if len({r[field] for r in tables[name]}) != len(tables[name]):
            raise ValueError(f'Clave duplicada en {name}')

    def csv_text(rows: list[dict]) -> str:
        buffer = io.StringIO(newline='')
        writer = csv.DictWriter(buffer, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
        return buffer.getvalue()

    feed_info = tables['feed_info.txt']
    if len(feed_info) != 1:
        raise ValueError('Se requiere una fila en feed_info')
    content = ''.join(name + csv_text(rows) for name, rows in sorted(tables.items()) if name != 'feed_info.txt')
    content += csv_text([{k: v for k, v in feed_info[0].items() if k != 'feed_version'}])
    feed_info[0]['feed_version'] = 'sim-' + hashlib.sha256(content.encode()).hexdigest()[:16]
    with ZipFile(salida, 'x') as archive:
        for name, rows in sorted(tables.items()):
            archive.writestr(ZipInfo(name, date_time=(2000, 1, 1, 0, 0, 0)), csv_text(rows).encode())
    return {'feed_version': feed_info[0]['feed_version'],
            'sha256': hashlib.sha256(salida.read_bytes()).hexdigest(),
            'rutas_conservadas': sorted(set(old_routes) - set(new_routes), key=int),
            'rutas_regeneradas': sorted(new_routes, key=int),
            'rutas_nuevas': sorted(set(new_routes) - set(old_routes), key=int),
            'filas': {name: len(rows) for name, rows in tables.items()}}
