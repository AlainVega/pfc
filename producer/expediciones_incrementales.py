"""Estado compacto de expediciones con ventana explícita de desorden.

El detector batch permanece independiente como oráculo. El llamador persiste
cambios y rechazos antes de confirmar el estado; este módulo no realiza I/O.
"""
from __future__ import annotations

import base64
import zlib
import copy
import json
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from asignacion_expediciones import DetectorExpediciones, Expedicion, Posicion, distancia_m

ALGORITMO = "acumuladores-shape-v1"
MAX_ESTADO_BYTES = 64 * 1024 * 1024


def recuperar_estado(texto: str) -> dict:
    """Lee v3 con descompresión acotada y rechazo de corrupción."""
    raw = json.loads(texto) if texto else {}
    if raw.get("codec"):
        if raw.get("version") != 3 or raw["codec"] != "zlib-base64":
            raise ValueError("Formato de estado desconocido")
        try:
            contenido = base64.b64decode(raw["datos"], validate=True)
            decoder = zlib.decompressobj()
            descomprimido = decoder.decompress(contenido, MAX_ESTADO_BYTES + 1)
            if (len(descomprimido) > MAX_ESTADO_BYTES or not decoder.eof
                    or decoder.unused_data or decoder.unconsumed_tail):
                raise ValueError("Estado comprimido incompleto o excedido")
            raw = json.loads(descomprimido)
        except (ValueError, zlib.error) as exc:
            raise ValueError("Estado comprimido inválido") from exc
    return raw


def serializar_estado(estado: dict) -> str:
    """Comprime el resumen y el búfer; no vuelve a incluir historia consolidada."""
    contenido = json.dumps(estado, separators=(",", ":"), sort_keys=True, allow_nan=False).encode()
    if len(contenido) > MAX_ESTADO_BYTES:
        raise ValueError("Estado supera el límite de bytes")
    return json.dumps({"version": 3, "codec": "zlib-base64",
                       "datos": base64.b64encode(zlib.compress(contenido, 1)).decode("ascii")},
                      separators=(",", ":"))


def orden(p: Posicion) -> tuple:
    """Orden total idéntico al contexto anterior."""
    return p.event_time, p.route_id, p.driver_id or "", p.longitude, p.latitude


def posicion_dict(p: Posicion) -> dict:
    """Serializa campos inmutables sin copias profundas ni pérdida temporal."""
    return {"vehicle_id": p.vehicle_id, "route_id": p.route_id,
            "event_time": p.event_time.isoformat(), "longitude": p.longitude,
            "latitude": p.latitude, "feed_version": p.feed_version, "driver_id": p.driver_id}


def posicion_leer(p: dict) -> Posicion:
    """Recupera una posición del estado durable."""
    return Posicion(**{**p, "event_time": datetime.fromisoformat(p["event_time"])})


def run_dict(run: Expedicion) -> dict:
    """Conserva el contrato durable y copia solo la evidencia mutable."""
    return {"run_id": run.run_id, "vehicle_id": run.vehicle_id, "driver_id": run.driver_id,
            "feed_version": run.feed_version, "route_id": run.route_id,
            "direction_id": run.direction_id, "trip_id": run.trip_id,
            "service_date": run.service_date.isoformat(), "start_time": run.start_time,
            "started_at": run.started_at.isoformat(),
            "ended_at": run.ended_at.isoformat() if run.ended_at else None,
            "closure_reason": run.closure_reason, "assignment_method": run.assignment_method,
            "evidence": copy.deepcopy(run.evidence)}


def run_leer(value: dict) -> Expedicion:
    """Recupera una expedición provisional."""
    return Expedicion(**{**value, "service_date": date.fromisoformat(value["service_date"]),
                         "started_at": datetime.fromisoformat(value["started_at"]),
                         "ended_at": datetime.fromisoformat(value["ended_at"]) if value["ended_at"] else None})


@dataclass
class Grupo:
    """Estadísticos suficientes para evaluar ambos sentidos de un grupo ordenado."""
    primera: Posicion
    ultima: Posicion
    cantidad: int = 0
    # sentido -> progreso inicial, progreso final, máxima distancia al shape.
    avances: dict[int, list[float]] = field(default_factory=dict)

    def agregar(self, detector: DetectorExpediciones, p: Posicion) -> None:
        """Proyecta únicamente el GPS nuevo."""
        for sentido in (0, 1):
            if (p.route_id, sentido) not in detector.shapes:
                continue
            avance, distancia = detector._proyectar_memorizado(p.route_id, sentido, p.longitude, p.latitude)
            anterior = self.avances.get(sentido)
            self.avances[sentido] = [anterior[0] if anterior else avance, avance,
                                    max(anterior[2], distancia) if anterior else distancia]
        self.ultima = p
        self.cantidad += 1

    def resolver(self, detector: DetectorExpediciones, *, llegada: bool = False,
                 abierta: bool = False) -> Expedicion | None:
        """Aplica los umbrales batch a los acumuladores exactos."""
        if self.cantidad < 2:
            return None
        candidatos = []
        for sentido, (inicial, final, maxima) in self.avances.items():
            shape = detector.shapes[(self.primera.route_id, sentido)]
            inicio = distancia_m((self.primera.longitude, self.primera.latitude), shape[0]) <= detector.radio_cabecera_m
            fin = (distancia_m((self.ultima.longitude, self.ultima.latitude), shape[-1]) <= detector.radio_cabecera_m
                   and (1 - final) * detector.longitudes_shapes[(self.primera.route_id, sentido)] <= detector.radio_cabecera_m)
            incremento = final - inicial
            if inicio and incremento > .05 and maxima <= detector.distancia_shape_max_m and (not llegada or fin):
                candidatos.append((sentido, fin, incremento, maxima))
        if len(candidatos) != 1:
            return None
        sentido, fin, incremento, maxima = candidatos[0]
        return detector._crear(self.primera, self.ultima, sentido, "cabeceras_y_progreso_shape_v1",
                               {"inicio_en_cabecera": True, "fin_en_cabecera": fin,
                                "progreso_observado": round(incremento, 6),
                                "distancia_shape_max_m": round(maxima, 2),
                                "event_count": self.cantidad}, abierta=abierta)


@dataclass
class Motor:
    """Resumen del prefijo ordenado: un grupo y un cierre ajustable."""
    grupo: Grupo | None = None
    sentido_pendiente: int | None = None
    terminal: Expedicion | None = None

    def emitir(self, detector: DetectorExpediciones, run: Expedicion, salida: dict[str, Expedicion]) -> None:
        """Ajusta la gracia anterior al confirmar otra salida."""
        if self.terminal and self.terminal.run_id != run.run_id:
            self.terminal.ended_at = min(self.terminal.ended_at, run.started_at)
            salida[self.terminal.run_id] = copy.deepcopy(self.terminal)
            self.terminal = None
        if run.evidence.get("fin_en_cabecera") and run.ended_at:
            run.ended_at += detector.permanencia_cabecera - timedelta(milliseconds=1)
            run.evidence.update(closure="cabecera", terminal_grace_seconds=int(detector.permanencia_cabecera.total_seconds()))
            self.terminal = copy.deepcopy(run)
        salida[run.run_id] = run

    def agregar(self, detector: DetectorExpediciones, p: Posicion, salida: dict[str, Expedicion]) -> None:
        """Consume un GPS ordenado conservando las transiciones de cabecera."""
        if self.grupo:
            ultima = self.grupo.ultima
            if (p.route_id != ultima.route_id or p.driver_id != ultima.driver_id
                    or p.feed_version != ultima.feed_version or p.event_time - ultima.event_time > detector.inactividad):
                run = self.grupo.resolver(detector)
                if run:
                    self.emitir(detector, run, salida)
                self.grupo, self.sentido_pendiente = None, None
        if self.grupo is None:
            self.grupo = Grupo(p, p)
        self.grupo.agregar(detector, p)
        run = self.grupo.resolver(detector, llegada=True)
        if run:
            self.emitir(detector, run, salida)
            self.grupo = Grupo(p, p)
            self.grupo.agregar(detector, p)
            self.sentido_pendiente = 1 - run.direction_id
        elif self.sentido_pendiente is not None:
            shape = detector.shapes.get((p.route_id, self.sentido_pendiente))
            if self.grupo.resolver(detector, abierta=True):
                self.sentido_pendiente = None
            elif shape and distancia_m((p.longitude, p.latitude), shape[0]) <= detector.radio_cabecera_m:
                self.grupo = Grupo(p, p)
                self.grupo.agregar(detector, p)

    def evaluar(self, detector: DetectorExpediciones, hasta: datetime, salida: dict[str, Expedicion]) -> None:
        """Publica la expedición abierta o su cierre por inactividad."""
        if self.terminal:
            salida[self.terminal.run_id] = copy.deepcopy(self.terminal)
        if not self.grupo:
            return
        inactiva = hasta - self.grupo.ultima.event_time > detector.inactividad
        run = self.grupo.resolver(detector, abierta=not inactiva)
        if run:
            if inactiva:
                run.ended_at = self.grupo.ultima.event_time + detector.inactividad
            run.evidence["closure"] = "inactividad" if inactiva else "abierta"
            self.emitir(detector, run, salida)

    def serializar(self) -> dict:
        """Representa los acumuladores y anclas necesarias."""
        grupo = None
        if self.grupo:
            grupo = {"primera": posicion_dict(self.grupo.primera), "ultima": posicion_dict(self.grupo.ultima),
                     "cantidad": self.grupo.cantidad, "avances": self.grupo.avances}
        return {"grupo": grupo, "sentido_pendiente": self.sentido_pendiente,
                "terminal": run_dict(self.terminal) if self.terminal else None}

    @classmethod
    def recuperar(cls, value: dict) -> Motor:
        """Recupera el resumen durable."""
        grupo = value["grupo"]
        return cls(Grupo(posicion_leer(grupo["primera"]), posicion_leer(grupo["ultima"]), int(grupo["cantidad"]),
                         {int(k): list(v) for k, v in grupo["avances"].items()}) if grupo else None,
                   value["sentido_pendiente"], run_leer(value["terminal"]) if value["terminal"] else None)


@dataclass(frozen=True)
class Entrada:
    """GPS con identidad Kafka para recuperación sin doble acumulación."""
    posicion: Posicion
    topic: str = ""
    partition: int = 0
    offset: int = -1


@dataclass
class Resultado:
    """Cambios a persistir antes del contexto, incluyendo retractaciones."""
    cambios: list[tuple[Expedicion, bool]]
    contexto: str
    tardias: list[Entrada]
    ultima: Posicion | None
    actual: Expedicion | None
    puntos_buffer: int


def procesar_incremental(detector: DetectorExpediciones, entradas: list[Entrada], contexto: str = "",
                        *, hasta: datetime, ventana_segundos: int = 60, limite_posiciones: int = 10000,
                        generacion: str = "") -> Resultado:
    """Consolida el prefijo y recalcula únicamente la ventana reciente.

    Los offsets identifican reintentos de un mismo tópico; recrearlo requiere
    una migración. La ventana avanza por reloj sin GPS solo tras la inactividad.
    """
    if ventana_segundos < 0:
        raise ValueError("La ventana debe ser no negativa")
    raw = recuperar_estado(contexto)
    if raw and (raw.get("version") != 3 or raw.get("algoritmo") != ALGORITMO):
        raise ValueError("El contexto requiere migración explícita a v3")
    if raw and raw["ventana_segundos"] != ventana_segundos:
        raise ValueError("Cambiar la ventana requiere migración explícita")
    motor = Motor.recuperar(raw["base"]) if raw else Motor()
    buffer = [posicion_leer(p) for p in raw.get("buffer", [])]
    corte = datetime.fromisoformat(raw["corte"]) if raw.get("corte") else None
    ultima = posicion_leer(raw["ultima"]) if raw.get("ultima") else None
    recibidos = dict(raw.get("offsets", {}))
    publicados = raw.get("publicados", {})
    tardias, nuevos = [], []
    for e in sorted(entradas, key=lambda e: (e.topic, e.partition, e.offset)):
        p = e.posicion
        if p.feed_version != detector.feed.version:
            raise ValueError("El contexto requiere su versión GTFS original")
        if ultima and p.vehicle_id != ultima.vehicle_id:
            raise ValueError("El contexto debe pertenecer a un único vehículo")
        clave = json.dumps([e.topic, e.partition], separators=(",", ":"))
        if e.offset >= 0:
            if e.offset <= recibidos.get(clave, -1):
                continue
            recibidos[clave] = e.offset
        if corte and p.event_time < corte:
            tardias.append(e)
        else:
            nuevos.append(p)
            if ultima is None or orden(p) > orden(ultima):
                ultima = p
    eventos = sorted(set(buffer + nuevos), key=orden)
    if len({p.vehicle_id for p in eventos}) > 1:
        raise ValueError("El contexto debe pertenecer a un único vehículo")
    if ultima and ultima.feed_version != detector.feed.version:
        raise ValueError("El contexto requiere su versión GTFS original")
    if ultima:
        nuevo_corte = ultima.event_time - timedelta(seconds=ventana_segundos)
        if not entradas and hasta - ultima.event_time > detector.inactividad:
            nuevo_corte = hasta - timedelta(seconds=ventana_segundos)
        corte = max(corte, nuevo_corte) if corte else nuevo_corte
    definitivos: dict[str, Expedicion] = {}
    buffer = []
    for p in eventos:
        if corte and p.event_time < corte:
            motor.agregar(detector, p, definitivos)
        else:
            buffer.append(p)
    if len(buffer) > limite_posiciones:
        raise ValueError("Ventana supera el límite de posiciones; no se trunca")
    # La punta se guarda antes de evaluar el reloj: un cierre por inactividad
    # no debe contaminar el acumulador que recibirá posiciones nuevas.
    # Solo se reutiliza cuando no hubo cierres dentro de la ventana anterior
    # ni al consolidar su prefijo, y las entradas son estrictamente posteriores.
    # En desorden, empates o cruces de cabecera se reproduce la ventana acotada.
    ultima_previa = posicion_leer(raw["ultima"]) if raw.get("ultima") else None
    avanzar = bool(raw.get("punta") and buffer and not definitivos and ultima_previa
                   and all(orden(p) > orden(ultima_previa) for p in nuevos))
    provisional = Motor.recuperar(raw["punta"]) if avanzar else copy.deepcopy(motor)
    pendientes: dict[str, Expedicion] = {}
    for p in (sorted(set(nuevos), key=orden) if avanzar else buffer):
        provisional.agregar(detector, p, pendientes)
    punta = provisional.serializar() if not pendientes else None
    provisional.evaluar(detector, hasta, pendientes)
    resultados = {**definitivos, **pendientes}
    cambios = [(run, False) for key, run in resultados.items() if publicados.get(key) != run_dict(run)]
    # Una cabecera tardía puede cambiar un UUID provisional. La retractación
    # evita dejar dos expediciones lógicas en el mismo tramo.
    for key, value in publicados.items():
        if key not in resultados:
            cambios.append((run_leer(value), True))
    actual = pendientes[next(reversed(pendientes))] if pendientes else None
    if actual and ultima and (actual.route_id != ultima.route_id or actual.driver_id != ultima.driver_id):
        actual = None
    estado = {"version": 3, "algoritmo": ALGORITMO, "ventana_segundos": ventana_segundos,
              "generacion": generacion or raw.get("generacion", ""),
              "base": motor.serializar(), "buffer": [posicion_dict(p) for p in buffer],
              "corte": corte.isoformat() if corte else None,
              "ultima": posicion_dict(ultima) if ultima else None,
              "offsets": recibidos, "publicados": {k: run_dict(v) for k, v in pendientes.items()}}
    if punta is not None:
        estado["punta"] = punta
    return Resultado(cambios, serializar_estado(estado),
                     tardias, ultima, actual, len(buffer))


def migrar_contexto(detector: DetectorExpediciones, contexto: str, *, hasta: datetime,
                    ventana_segundos: int = 60) -> Resultado:
    """Convierte v1/v2 por reproducción y exige equivalencia antes de devolver v3.

    El llamador conserva el texto anterior como respaldo. No equivale a poder
    degradar v3 a v2: el historial descartado requeriría una reconstrucción GPS.
    """
    from estado_expediciones import recuperar_contexto

    anterior = recuperar_contexto(contexto)
    esperado = detector.detectar(anterior.posiciones, hasta=hasta)
    result = procesar_incremental(detector, [Entrada(p) for p in anterior.posiciones],
                                 hasta=hasta, ventana_segundos=ventana_segundos)
    obtenido = {run.run_id: run_dict(run) for run, eliminado in result.cambios if not eliminado}
    if obtenido != {run.run_id: run_dict(run) for run in esperado}:
        raise ValueError("La migración no coincide con el detector batch")
    return result
