"""Detecta expediciones operacionales a partir de posiciones GPS y un GTFS fijado.

La salida distingue la identidad operacional de la plantilla GTFS: siempre puede
existir ``run_id`` aunque ``trip_id`` permanezca nulo por ambigüedad horaria.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Iterable
from functools import lru_cache
from uuid import NAMESPACE_URL, uuid5

import numpy as np

from integracion_gtfs import FeedGTFS


RADIO_TIERRA_M = 6_371_000


def distancia_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Distancia aproximada en metros entre dos coordenadas lon/lat cercanas."""
    lon0, lat0 = a
    lon1, lat1 = b
    lat_media = math.radians((lat0 + lat1) / 2)
    x = math.radians(lon1 - lon0) * math.cos(lat_media)
    y = math.radians(lat1 - lat0)
    return RADIO_TIERRA_M * math.hypot(x, y)


def progreso(linea: list[tuple[float, float]], punto: tuple[float, float]) -> tuple[float, float]:
    """Devuelve fracción recorrida y distancia al segmento más próximo."""
    if len(linea) < 2:
        raise ValueError("Un shape necesita al menos dos puntos")
    lat_ref = math.radians(punto[1])

    def xy(coordenada: tuple[float, float]) -> tuple[float, float]:
        return (
            math.radians(coordenada[0] - punto[0]) * math.cos(lat_ref) * RADIO_TIERRA_M,
            math.radians(coordenada[1] - punto[1]) * RADIO_TIERRA_M,
        )

    acumulada = 0.0
    mejor_distancia = math.inf
    mejor_avance = 0.0
    longitudes = [distancia_m(a, b) for a, b in zip(linea, linea[1:])]
    total = sum(longitudes)
    for (a, b), longitud in zip(zip(linea, linea[1:]), longitudes):
        ax, ay = xy(a)
        bx, by = xy(b)
        dx, dy = bx - ax, by - ay
        denominador = dx * dx + dy * dy
        t = 0.0 if denominador == 0 else max(0.0, min(1.0, -(ax * dx + ay * dy) / denominador))
        distancia = math.hypot(ax + t * dx, ay + t * dy)
        if distancia < mejor_distancia:
            mejor_distancia = distancia
            mejor_avance = acumulada + t * longitud
        acumulada += longitud
    return (mejor_avance / total if total else 0.0), mejor_distancia


class GeometriaShape:
    """Prepara longitudes y busca segmentos sin recorrerlos en Python por GPS.

    NumPy selecciona candidatos; el resultado final usa las operaciones escalares
    originales. Los segmentos a menos de 1e-8 m del mínimo también se revisan en
    orden, conservando el primer segmento en empates y cruces del trazado.
    """

    def __init__(self, linea: list[tuple[float, float]]) -> None:
        if len(linea) < 2:
            raise ValueError("Un shape necesita al menos dos puntos")
        self.linea = tuple(linea)
        self.coordenadas = np.asarray(linea, dtype=float)
        self.longitudes = [distancia_m(a, b) for a, b in zip(linea, linea[1:])]
        self.acumuladas = []
        acumulada = 0.0
        for longitud in self.longitudes:
            self.acumuladas.append(acumulada)
            acumulada += longitud
        self.total = acumulada

    def proyectar(self, punto: tuple[float, float]) -> tuple[float, float]:
        """Devuelve el mismo avance y distancia usando una geometría preparada."""
        coseno = math.cos(math.radians(punto[1]))
        x = np.radians(self.coordenadas[:, 0] - punto[0]) * coseno * RADIO_TIERRA_M
        y = np.radians(self.coordenadas[:, 1] - punto[1]) * RADIO_TIERRA_M
        dx, dy = np.diff(x), np.diff(y)
        denominador = dx * dx + dy * dy
        t = np.zeros_like(denominador)
        np.divide(-(x[:-1] * dx + y[:-1] * dy), denominador,
                  out=t, where=denominador != 0)
        np.clip(t, 0.0, 1.0, out=t)
        distancias = np.hypot(x[:-1] + t * dx, y[:-1] + t * dy)
        minimo = float(distancias.min())
        candidatos = np.flatnonzero(distancias <= minimo + max(1e-8, minimo * 1e-12))
        mejor_distancia, mejor_avance = math.inf, 0.0
        for indice in candidatos:
            a, b = self.linea[indice], self.linea[indice + 1]
            ax = math.radians(a[0] - punto[0]) * coseno * RADIO_TIERRA_M
            ay = math.radians(a[1] - punto[1]) * RADIO_TIERRA_M
            bx = math.radians(b[0] - punto[0]) * coseno * RADIO_TIERRA_M
            by = math.radians(b[1] - punto[1]) * RADIO_TIERRA_M
            sx, sy = bx - ax, by - ay
            divisor = sx * sx + sy * sy
            fraccion = 0.0 if divisor == 0 else max(0.0, min(1.0, -(ax * sx + ay * sy) / divisor))
            distancia = math.hypot(ax + fraccion * sx, ay + fraccion * sy)
            if distancia < mejor_distancia:
                mejor_distancia = distancia
                mejor_avance = self.acumuladas[indice] + fraccion * self.longitudes[indice]
        return (mejor_avance / self.total if self.total else 0.0), mejor_distancia


@dataclass(frozen=True)
class Posicion:
    """Lectura mínima requerida por el detector."""

    vehicle_id: str
    route_id: str
    event_time: datetime
    longitude: float
    latitude: float
    feed_version: str
    driver_id: str | None = None


@dataclass
class Expedicion:
    """Ejecución inferida de un vehículo en un único sentido."""

    run_id: str
    vehicle_id: str
    driver_id: str | None
    feed_version: str
    route_id: str
    direction_id: int
    trip_id: str | None
    service_date: date
    start_time: str
    started_at: datetime
    ended_at: datetime | None
    closure_reason: str | None
    assignment_method: str
    evidence: dict[str, object] = field(default_factory=dict)

    def como_fila(self) -> dict[str, object]:
        """Convierte el resultado al esquema de ``transit.service_runs``."""
        return {
            "run_id": self.run_id,
            "vehicle_id": self.vehicle_id,
            "driver_id": self.driver_id,
            "feed_version": self.feed_version,
            "route_id": self.route_id,
            "direction_id": self.direction_id,
            "trip_id": self.trip_id,
            "service_date": self.service_date,
            "start_time": self.start_time,
            "started_at": self.started_at.astimezone(timezone.utc),
            "ended_at": self.ended_at.astimezone(timezone.utc) if self.ended_at else None,
            "closure_reason": self.closure_reason,
            "assignment_method": self.assignment_method,
            "evidence": json.dumps(self.evidence, ensure_ascii=False, sort_keys=True),
            "updated_at": datetime.now(timezone.utc),
        }


class DetectorExpediciones:
    """Reconstruye expediciones de forma determinista desde eventos ordenados."""

    def __init__(
        self,
        feed: FeedGTFS,
        radio_cabecera_m: float = 150,
        inactividad: timedelta = timedelta(minutes=10),
        distancia_shape_max_m: float = 250,
        permanencia_cabecera: timedelta = timedelta(minutes=2),
        cache_proyecciones: int = 0,
        cache_candidatos: int = 0,
    ) -> None:
        self.feed = feed
        self.radio_cabecera_m = radio_cabecera_m
        self.inactividad = inactividad
        self.distancia_shape_max_m = distancia_shape_max_m
        self.permanencia_cabecera = permanencia_cabecera
        self.shapes = self._shapes_por_ruta_sentido()
        self.geometrias = {clave: GeometriaShape(shape) for clave, shape in self.shapes.items()}
        self.longitudes_shapes = {clave: geometria.total for clave, geometria in self.geometrias.items()}
        if cache_proyecciones < 0:
            raise ValueError("El límite de proyecciones debe ser no negativo")
        # La geometría y el feed pertenecen a esta instancia. Cero desactiva
        # retención para conservar una referencia batch sin caché.
        self._proyectar_memorizado = lru_cache(maxsize=cache_proyecciones)(self._proyectar)
        if isinstance(cache_candidatos, bool) or not isinstance(cache_candidatos, int) or cache_candidatos < 0:
            raise ValueError("El límite de candidatos debe ser un entero no negativo")
        # El feed es fijo durante la vida del detector. Cada versión usa su
        # propia instancia; cero conserva el oráculo batch sin retención.
        self._candidatos_memorizados = lru_cache(maxsize=cache_candidatos)(self._buscar_candidatos)

    def _buscar_candidatos(self, ruta: str, sentido: int, fecha: date, hora: str) -> tuple[str, ...]:
        """Retiene una respuesta inmutable del GTFS de esta instancia."""
        return tuple(self.feed.viajes_candidatos(ruta, sentido, fecha, hora))

    def estadisticas_candidatos(self) -> dict[str, int]:
        """Informa reutilización y límite de la caché de consultas GTFS."""
        info = self._candidatos_memorizados.cache_info()
        return {"hits": info.hits, "misses": info.misses,
                "size": info.currsize, "limit": info.maxsize}

    def _proyectar(self, ruta: str, sentido: int, longitude: float,
                   latitude: float) -> tuple[float, float]:
        """Calcula sin redondear; la caché distingue ruta, sentido y coordenadas."""
        return self.geometrias[(ruta, sentido)].proyectar((longitude, latitude))

    def estadisticas_proyecciones(self) -> dict[str, int]:
        """Devuelve contadores acumulados de la caché acotada de esta instancia."""
        info = self._proyectar_memorizado.cache_info()
        return {"hits": info.hits, "misses": info.misses,
                "size": info.currsize, "limit": info.maxsize}

    def _shapes_por_ruta_sentido(self) -> dict[tuple[str, int], list[tuple[float, float]]]:
        shape_id_por_clave: dict[tuple[str, int], set[str]] = {}
        for viaje in self.feed.tablas.get("trips", []):
            sentido = viaje.get("direction_id")
            shape_id = viaje.get("shape_id")
            if sentido in {"0", "1"} and shape_id:
                shape_id_por_clave.setdefault((viaje["route_id"], int(sentido)), set()).add(shape_id)
        puntos: dict[str, list[dict[str, str]]] = {}
        for punto in self.feed.tablas.get("shapes", []):
            puntos.setdefault(punto["shape_id"], []).append(punto)
        resultado = {}
        for clave, ids in shape_id_por_clave.items():
            if len(ids) != 1:
                continue
            filas = sorted(puntos[next(iter(ids))], key=lambda p: int(p["shape_pt_sequence"]))
            resultado[clave] = [(float(p["shape_pt_lon"]), float(p["shape_pt_lat"])) for p in filas]
        return resultado

    @staticmethod
    def _horario_local(instante: datetime) -> tuple[date, str]:
        from zoneinfo import ZoneInfo

        local = instante.astimezone(ZoneInfo("America/Asuncion"))
        return local.date(), local.strftime("%H:%M:%S")

    def _crear(self, primera: Posicion, ultima: Posicion, direction_id: int, metodo: str,
               evidencias: dict[str, object], abierta: bool = False) -> Expedicion:
        fecha, hora = self._horario_local(primera.event_time)
        # La lista pertenece a esta expedición: su evidencia no puede mutar
        # la respuesta retenida y afectar otras publicaciones o vehículos.
        candidatos = list(self._candidatos_memorizados(primera.route_id, direction_id, fecha, hora))
        trip_id = candidatos[0] if len(candidatos) == 1 else None
        identidad = json.dumps([
            primera.feed_version, primera.vehicle_id, primera.route_id, direction_id,
            primera.event_time.astimezone(timezone.utc).isoformat(),
        ], separators=(",", ":"))
        evidencia = {**evidencias, "trip_candidates": candidatos,
                     "trip_resolution": "unico" if trip_id else ("ambiguo" if candidatos else "sin_candidato")}
        return Expedicion(
            run_id=str(uuid5(NAMESPACE_URL, identidad)), vehicle_id=primera.vehicle_id,
            driver_id=primera.driver_id,
            feed_version=primera.feed_version, route_id=primera.route_id,
            direction_id=direction_id, trip_id=trip_id, service_date=fecha,
            start_time=hora, started_at=primera.event_time,
            ended_at=None if abierta else ultima.event_time + timedelta(milliseconds=1),
            closure_reason=None if abierta else "cabecera" if evidencias.get("fin_en_cabecera") else "inactividad",
            assignment_method=metodo, evidence=evidencia,
        )

    def detectar(self, posiciones: Iterable[Posicion], hasta: datetime | None = None) -> list[Expedicion]:
        """Detecta salidas, llegadas y cortes; no escoge sentidos en empate.

        ``hasta`` es el instante de evaluación. Un tramo con salida y sentido
        confirmados se emite abierto; se cierra al llegar o por inactividad.
        """
        por_vehiculo: dict[str, list[Posicion]] = {}
        for posicion in posiciones:
            por_vehiculo.setdefault(posicion.vehicle_id, []).append(posicion)
        expediciones: list[Expedicion] = []
        for eventos in por_vehiculo.values():
            inicio_resultados = len(expediciones)
            eventos.sort(key=lambda p: p.event_time)
            grupo: list[Posicion] = []
            sentido_pendiente: int | None = None
            for evento in eventos:
                if grupo and (evento.route_id != grupo[-1].route_id
                              or evento.driver_id != grupo[-1].driver_id
                              or evento.feed_version != grupo[-1].feed_version
                              or evento.event_time - grupo[-1].event_time > self.inactividad):
                    expedicion = self._resolver_grupo(grupo)
                    if expedicion:
                        expediciones.append(expedicion)
                    grupo = []
                    sentido_pendiente = None
                grupo.append(evento)
                expedicion = self._resolver_grupo(grupo, exigir_llegada=True)
                if expedicion:
                    expediciones.append(expedicion)
                    # La llegada puede ser la única muestra de la cabecera
                    # compartida. Conserva el ancla; la próxima expedición
                    # requiere avance confirmado y respeta los cortes anteriores.
                    grupo = [evento]
                    sentido_pendiente = 1 - expedicion.direction_id
                elif sentido_pendiente is not None:
                    shape = self.shapes.get((evento.route_id, sentido_pendiente))
                    cerca_salida = shape and distancia_m(
                        (evento.longitude, evento.latitude), shape[0]
                    ) <= self.radio_cabecera_m
                    if self._resolver_grupo(grupo, abierta=True) is not None:
                        sentido_pendiente = None
                    elif cerca_salida:
                        # Una llegada temprana o la permanencia pueden preceder
                        # a otra muestra de cabecera. Renueva solo el ancla
                        # pendiente; nunca recorta una salida ya confirmada.
                        grupo = [evento]
            if grupo and hasta is not None and hasta - grupo[-1].event_time > self.inactividad:
                expedicion = self._resolver_grupo(grupo)
                if expedicion:
                    expedicion.ended_at = grupo[-1].event_time + self.inactividad
                    expedicion.evidence["closure"] = "inactividad"
                    expediciones.append(expedicion)
            elif grupo:
                expedicion = self._resolver_grupo(grupo, abierta=True)
                if expedicion:
                    expedicion.evidence["closure"] = "abierta"
                    expediciones.append(expedicion)
            runs_vehiculo = expediciones[inicio_resultados:]
            for indice, run in enumerate(runs_vehiculo):
                if not run.evidence.get("fin_en_cabecera"):
                    continue
                if run.ended_at is None:
                    continue
                limite = run.ended_at - timedelta(milliseconds=1) + self.permanencia_cabecera
                if indice + 1 < len(runs_vehiculo):
                    limite = min(limite, runs_vehiculo[indice + 1].started_at)
                run.ended_at = limite
                run.evidence["closure"] = "cabecera"
                run.evidence["terminal_grace_seconds"] = int(
                    self.permanencia_cabecera.total_seconds()
                )
        return expediciones

    def _resolver_grupo(
        self, eventos: list[Posicion], exigir_llegada: bool = False,
        abierta: bool = False,
    ) -> Expedicion | None:
        if len(eventos) < 2:
            return None
        ruta = eventos[0].route_id
        evaluaciones = []
        for sentido in (0, 1):
            shape = self.shapes.get((ruta, sentido))
            if not shape:
                continue
            cerca_inicio = distancia_m((eventos[0].longitude, eventos[0].latitude), shape[0]) <= self.radio_cabecera_m
            cerca_fin = distancia_m((eventos[-1].longitude, eventos[-1].latitude), shape[-1]) <= self.radio_cabecera_m
            # Una cabecera incompatible descarta el sentido antes de proyectar
            # toda la trayectoria; luego se comprueba el tramo pendiente.
            if not cerca_inicio or (exigir_llegada and not cerca_fin):
                continue
            avance_final = self._proyectar_memorizado(
                ruta, sentido, eventos[-1].longitude, eventos[-1].latitude)
            restante_m = (1 - avance_final[0]) * self.longitudes_shapes[(ruta, sentido)]
            # Pasar cerca de la cabecera antes de un rodeo final no es llegar.
            # Usa la misma tolerancia en metros sobre el trazado pendiente.
            cerca_fin = cerca_fin and restante_m <= self.radio_cabecera_m
            if exigir_llegada and not cerca_fin:
                continue
            avances = [self._proyectar_memorizado(ruta, sentido, p.longitude, p.latitude)
                       for p in eventos[:-1]]
            avances.append(avance_final)
            incremento = avances[-1][0] - avances[0][0]
            distancia_max = max(d for _, d in avances)
            if cerca_inicio and incremento > .05 and distancia_max <= self.distancia_shape_max_m:
                evaluaciones.append((sentido, cerca_fin, incremento, distancia_max))
        candidatos = [e for e in evaluaciones if e[1]] if exigir_llegada else evaluaciones
        if len(candidatos) != 1:
            return None
        sentido, llegada, incremento, distancia_max = candidatos[0]
        return self._crear(
            eventos[0], eventos[-1], sentido,
            "cabeceras_y_progreso_shape_v1",
            {"inicio_en_cabecera": True, "fin_en_cabecera": llegada,
             "progreso_observado": round(incremento, 6),
             "distancia_shape_max_m": round(distancia_max, 2),
             "event_count": len(eventos)},
            abierta=abierta,
        )
