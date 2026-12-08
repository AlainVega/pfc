"""Generación de posiciones sobre la geometría de cada recorrido GTFS."""
from datetime import datetime, timezone
import random
from typing import Any

import geopandas as gpd
import numpy as np
from operation_pb2 import Operation


def crear_puntos(geometry: Any, cantidad: int) -> gpd.GeoSeries:
    """Genera puntos equidistantes sobre un recorrido."""
    linea_proyectada = gpd.GeoSeries([geometry], crs="EPSG:4326").to_crs(epsg=32721).iloc[0]
    distancias = np.linspace(0, linea_proyectada.length, cantidad)
    puntos_proyectados = [linea_proyectada.interpolate(distancia) for distancia in distancias]
    return gpd.GeoSeries(puntos_proyectados, crs="EPSG:32721").to_crs(epsg=4326)


def crear_ubicacion(vehiculo: dict[str, str], punto: Any, generador: random.Random) -> Operation:
    """Construye la ubicación Protobuf que reciben los consumidores de GPS."""
    mensaje = Operation(
        identidad=int(vehiculo['agency_id']),
        agency_id=vehiculo['agency_id'],
        mean_id=vehiculo['vehicle_id'],
        driver_id=vehiculo['vehicle_id'] + '-driver',
        route_id=vehiculo['route_id'],
        type=Operation.OPERANDO,
        accuracy=generador.randint(5, 50),
        latitude=punto.y,
        longitude=punto.x,
        speed=generador.uniform(0, 20),
    )
    mensaje.datetime.FromDatetime(datetime.now(timezone.utc))
    return mensaje
