"""Distribución de vehículos entre agencias y rutas que tienen ida y vuelta."""
from collections import Counter, defaultdict

from integracion_gtfs import FeedGTFS


def crear_flota(feed: FeedGTFS, total: int) -> list[dict[str, str]]:
    """Asigna al menos un vehículo a cada agencia y alterna sus rutas elegibles."""
    agencies, routes, trips, shapes = (feed.tablas[t] for t in ('agency', 'routes', 'trips', 'shapes'))
    agency_ids = sorted({a['agency_id'] for a in agencies}, key=lambda x: (len(x),x))
    if not agency_ids or len(agency_ids) != len(agencies):
        raise ValueError('El catálogo necesita agencias con identificadores únicos')
    points = Counter(p['shape_id'] for p in shapes)
    directions: dict[str, set[str]] = defaultdict(set)
    for trip in trips:
        if points[trip['shape_id']] >= 2:
            directions[trip['route_id']].add(trip['direction_id'])
    eligible: dict[str, list[str]] = defaultdict(list)
    for route in routes:
        if {'0','1'} <= directions[route['route_id']]:
            eligible[route['agency_id']].append(route['route_id'])
    missing = set(agency_ids)-set(eligible)
    if missing:
        raise ValueError(f'Agencias sin ruta con geometría en ambos sentidos: {sorted(missing)}')
    if total < len(agency_ids):
        raise ValueError(f'Se necesitan al menos {len(agency_ids)} vehículos para representar todas las agencias')
    fleet = []
    for index in range(total):
        agency = agency_ids[index % len(agency_ids)]
        routes = sorted(eligible[agency], key=lambda route: (len(route), route))
        fleet.append({
            'vehicle_id': f'flota-{total}-v{index + 1:04d}',
            'agency_id': agency,
            'route_id': routes[(index // len(agency_ids)) % len(routes)],
        })
    return fleet
