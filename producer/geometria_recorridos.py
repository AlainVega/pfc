"""Separación reproducible de un redondo; las cabeceras inferidas no son oficiales."""

import json
from dataclasses import asdict, dataclass
from math import hypot, isfinite
from pathlib import Path
from typing import Sequence

from pyproj import Transformer


CABECERAS_PATH = Path(__file__).resolve().parent / "config" / "cabeceras.json"


def cargar_retornos_sinteticos(ruta: Path = CABECERAS_PATH) -> set[str]:
    """Rutas autorizadas explícitamente para invertir el trazado en simulación."""
    documento = json.loads(ruta.read_text(encoding="utf-8"))
    return {k for k, v in documento["cabeceras"].items()
            if v.get("retorno_sintetico") is True}


def cargar_cabeceras(ruta: Path = CABECERAS_PATH) -> dict[str, tuple[float, float]]:
    """Lee las cabeceras declaradas y devuelve coordenadas (longitud, latitud)."""
    documento = json.loads(ruta.read_text(encoding="utf-8"))
    if documento.get("schema_version") != 1:
        raise ValueError("Versión de configuración de cabeceras no soportada")
    cabeceras = {}
    for route_id, registro in documento["cabeceras"].items():
        lon, lat = float(registro["longitude"]), float(registro["latitude"])
        if not (isfinite(lon) and isfinite(lat) and -180 <= lon <= 180 and -90 <= lat <= 90):
            raise ValueError(f"Coordenadas inválidas para la ruta {route_id}")
        if not registro.get("source", "").strip():
            raise ValueError(f"Falta la fuente de la cabecera de la ruta {route_id}")
        cabeceras[str(route_id)] = (lon, lat)
    return cabeceras


@dataclass(frozen=True)
class CorteRecorrido:
    """Evidencia del corte, en el orden original de los vértices."""

    indice: int
    metodo: str
    cierre_m: float
    distancia_cabeceras_m: float
    longitud_ida_m: float
    longitud_vuelta_m: float
    fraccion_longitud: float
    distancia_cabecera_declarada_m: float | None = None

    def segmentos(self, coordenadas: Sequence) -> tuple[list, list]:
        """Devuelve ambos sentidos, preservando el orden o invirtiéndolo explícitamente."""
        coords = list(coordenadas)
        if self.metodo == "retorno_sintetico_invertido_v1":
            return coords, list(reversed(coords))
        return coords[:self.indice + 1], coords[self.indice:]

    def como_dict(self) -> dict:
        """Devuelve evidencia serializable para revisión del trazado."""
        return asdict(self)


def separar_recorrido(
    coordenadas: Sequence[Sequence[float]],
    cabecera_b: tuple[float, float] | None = None,
    tolerancia_m: float = 200,
    retorno_sintetico: bool = False,
) -> CorteRecorrido:
    """Usa una cabecera WGS84 o infiere el vértice más alejado del origen.

    La inferencia requiere un redondo cerrado dentro de la tolerancia y una
    única zona extrema continua. No identifica cabeceras oficiales ni sirve
    para circuitos sin ida/vuelta. Los rechazos requieren revisión manual.
    """
    if len(coordenadas) < 3 or tolerancia_m <= 0:
        raise ValueError("Se requieren tres vértices y una tolerancia positiva")
    proyector = Transformer.from_crs(4326, 32721, always_xy=True)
    puntos = [proyector.transform(*p[:2]) for p in coordenadas]
    distancia = lambda a, b: hypot(a[0] - b[0], a[1] - b[1])
    radiales = [distancia(puntos[0], p) for p in puntos]
    if retorno_sintetico:
        if radiales[-1] <= tolerancia_m:
            raise ValueError("El retorno sintético requiere un trazado abierto")
        if cabecera_b is None:
            raise ValueError("El retorno sintético requiere declarar B en el punto final")
        error_b = distancia(puntos[-1], proyector.transform(*cabecera_b))
        if error_b > 1:
            raise ValueError("B debe coincidir con el punto final para invertir el trazado")
        longitud = sum(distancia(a, b) for a, b in zip(puntos, puntos[1:]))
        return CorteRecorrido(len(puntos) - 1, "retorno_sintetico_invertido_v1",
                              radiales[-1], radiales[-1], longitud, longitud, .5, error_b)
    if radiales[-1] > tolerancia_m:
        raise ValueError(f"Geometría abierta: cierre de {radiales[-1]:.1f} m")
    distancia_declarada = None
    if cabecera_b is not None:
        destino = proyector.transform(*cabecera_b)
        distancias = [distancia(p, destino) for p in puntos]
        indice = min(range(len(puntos)), key=distancias.__getitem__)
        if distancias[indice] > tolerancia_m:
            raise ValueError("La cabecera indicada no está sobre el recorrido")
        distancia_declarada = distancias[indice]
        metodo = "cabecera_declarada"
    else:
        indice = max(range(len(puntos)), key=radiales.__getitem__)
        metodo = "extremo_radial_inferido_v1"
    if indice in (0, len(puntos) - 1) or radiales[indice] < 2 * tolerancia_m:
        raise ValueError("No se distinguen dos cabeceras interiores separadas")
    # Varias visitas separadas al extremo requieren identificar cuál es el giro.
    cerca = [distancia(p, puntos[indice]) <= tolerancia_m for p in puntos]
    entradas = sum(actual and not previo for previo, actual in zip([False] + cerca, cerca))
    if cabecera_b is None and entradas != 1:
        raise ValueError("Varias visitas a la cabecera candidata: corte ambiguo")
    tramos = [distancia(a, b) for a, b in zip(puntos, puntos[1:])]
    ida, vuelta = sum(tramos[:indice]), sum(tramos[indice:])
    if min(ida, vuelta) / max(ida, vuelta) < 0.25:
        raise ValueError("Longitudes por sentido incompatibles: revisar cabeceras")
    return CorteRecorrido(indice, metodo, radiales[-1], radiales[indice], ida, vuelta, ida / (ida + vuelta), distancia_declarada)
