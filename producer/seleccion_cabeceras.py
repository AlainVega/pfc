#!/usr/bin/env python3
"""Selecciona y caracteriza las cabeceras de los recorridos metropolitanos."""

import hashlib
import json
from collections import Counter
from math import hypot
from pathlib import Path

from pyproj import Transformer

from geometria_recorridos import CABECERAS_PATH, cargar_cabeceras, cargar_retornos_sinteticos, separar_recorrido


ROOT = Path(__file__).resolve().parent
GEOJSON_PATH = ROOT / "Itinerarios de Buses Metropolitanos.geojson"


def analizar_rutas() -> dict:
    """Conserva declaraciones, candidatos e incidencias sin alterar el GeoJSON."""
    raw = GEOJSON_PATH.read_bytes()
    config_raw = CABECERAS_PATH.read_bytes()
    declarations = json.loads(config_raw)["cabeceras"]
    terminals = cargar_cabeceras()
    synthetic_returns = cargar_retornos_sinteticos()
    projector = Transformer.from_crs(4326, 32721, always_xy=True)
    routes = []
    for feature in json.loads(raw)["features"]:
        props = feature["properties"]
        route_id = str(props["id"])
        geometry = feature["geometry"]
        if geometry["type"] != "LineString":
            raise ValueError(f"Geometría no soportada para la ruta {route_id}")
        coords = geometry["coordinates"]
        points = [projector.transform(*p[:2]) for p in coords]
        declared = declarations.get(route_id)
        error = ""
        try:
            cut = separar_recorrido(coords, terminals.get(route_id), retorno_sintetico=route_id in synthetic_returns)
            index = cut.indice
            kind = "declarada" if declared else "inferida"
        except ValueError as exc:
            error = str(exc)
            kind = "abierta" if error.startswith("Geometría abierta") else "ambigua"
            # Orientación visual exclusivamente: el rechazo no produce un corte GTFS.
            distances = [hypot(p[0] - points[0][0], p[1] - points[0][1]) for p in points]
            index = max(range(len(points)), key=distances.__getitem__)

        target = terminals.get(route_id, coords[index])
        tx, ty = projector.transform(*target)
        inside = [hypot(x - tx, y - ty) <= 200 for x, y in points]
        visits = sum(value and (i == 0 or not inside[i - 1]) for i, value in enumerate(inside))
        warnings = [message for message in [error, (declared or {}).get("review_note")] if message]
        if visits > 1:
            warnings.append(f"El trazado entra {visits} veces en la zona de 200 m. Confirmar la cabecera no distingue por sí solo cuál pasada usar.")
        routes.append({
            "id": route_id,
            "line": str(props.get("linea") or "Sin línea"),
            "name": str(props.get("nombre-iti") or "Sin nombre"),
            "agency": str(props.get("empresa") or "Sin empresa"),
            "kind": kind,
            "warnings": warnings,
            "coordinates": coords,
            "candidateIndex": index,
            "candidate": coords[index],
            "declared": declared,
            "syntheticReturn": route_id in synthetic_returns,
        })
    if len({route["id"] for route in routes}) != len(routes):
        raise ValueError("Hay route_id duplicados en el GeoJSON")
    counts = Counter(route["kind"] for route in routes)
    return {
        "schema_version": 1,
        "geojson_sha256": hashlib.sha256(raw).hexdigest(),
        "cabeceras_sha256": hashlib.sha256(config_raw).hexdigest(),
        "counts": dict(counts),
        "routes": sorted(routes, key=lambda row: int(row["id"])),
    }
