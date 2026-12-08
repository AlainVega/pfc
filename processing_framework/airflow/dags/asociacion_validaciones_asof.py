"""As-of experimental con índices temporales e intercambios de estado agrupados.

Requiere un checkpoint nuevo. Conserva el mínimo de los watermarks de ambas
fuentes y publica correcciones cuando aparece una posición previa más reciente.
El estado binario pertenece exclusivamente a este operador y a su checkpoint.
"""
from __future__ import annotations

from collections.abc import Callable


def crear_transicion() -> Callable:
    """Construye lógica serializable por valor, sin instalar módulos en workers."""
    from bisect import bisect_right

    def avanzar(estado: tuple, entradas: list[dict], marca: int,
                ventana: int, vehiculo: str | None) -> tuple[tuple, list[dict], int | None]:
        """Busca una posición por offset y descarta estado vencido por watermark.

        Fechas en microsegundos para no introducir pérdida de precisión. No se
        unen vehículos nulos. En empates se conserva el primer GPS recibido.
        El watermark decide caducidad; no se eliminan datos por reloj de pared.
        """
        gps, pendientes = estado
        for fila in entradas:
            instante = fila['instante']
            if instante is None or instante <= marca:
                continue
            if fila['tipo'] == 'gps':
                if vehiculo is not None:
                    gps.setdefault(instante, fila['posicion'])
            else:
                val = fila['validacion']
                identidad = (val['broker_topic'], val['broker_partition'], val['broker_offset'])
                pendientes.setdefault(identidad, (instante, val, None))
        tiempos = sorted(gps)
        salida, conservar = [], {}
        for identidad, (instante, val, anterior) in pendientes.items():
            indice = bisect_right(tiempos, instante) - 1
            mejor = tiempos[indice] if indice >= 0 and instante - tiempos[indice] <= ventana else None
            if mejor is not None and (anterior is None or mejor > anterior):
                salida.append(dict(val, **gps[mejor], gps_us=mejor,
                                   position_age_seconds=instante // 1000000 - mejor // 1000000))
                anterior = mejor
            elif instante < marca and anterior is None:
                salida.append(dict(val, agency_id=None, route_id=None,
                                   vehicle_latitude=None, vehicle_longitude=None,
                                   gps_us=None, position_age_seconds=None))
            if instante >= marca:
                conservar[identidad] = (instante, val, anterior)
        gps = {t: gps[t] for t in tiempos if t >= marca - ventana}
        vencimientos = [t + ventana for t in gps]
        vencimientos.extend(item[0] for item in conservar.values())
        siguiente = min(vencimientos) if vencimientos else None
        return (gps, conservar), salida, siguiente

    return avanzar


def iniciar_asof(validaciones, ubicaciones, *, ventana_segundos: int = 60,
                 watermark: str = '30 seconds', grupos_estado: int = 8,
                 api_estado: str = 'filas'):
    """Une fuentes tipadas sin convertir cada evento a un payload JSON.

    Permite comparar la API de filas y la de Pandas por bloques. El DAG usa
    pandas_agrupado solo si se elige explícitamente el motor experimental.
    """
    import pickle
    from pyspark.sql import Row, functions as F, types as T
    from pyspark.sql.streaming import StatefulProcessor

    if ventana_segundos <= 0 or grupos_estado <= 0:
        raise ValueError('La ventana y la cantidad de grupos deben ser positivas')
    if validaciones.sparkSession.conf.get('spark.sql.streaming.multipleWatermarkPolicy') != 'min':
        raise ValueError('As-of requiere multipleWatermarkPolicy=min')
    avanzar = crear_transicion()
    ventana = ventana_segundos * 1000000
    columnas = validaciones.columns
    fuente_val = validaciones.select('vehicle_id', 'event_time',
        F.unix_micros('event_time').alias('instante'), F.lit('validacion').alias('tipo'),
        F.struct(*columnas).alias('validacion')).withWatermark('event_time', watermark)
    campos_gps = ['agency_id', 'route_id', 'vehicle_latitude', 'vehicle_longitude']
    fuente_gps = ubicaciones.select(F.col('gps_vehicle_id').alias('vehicle_id'),
        F.col('gps_event_time').alias('event_time'),
        F.unix_micros('gps_event_time').alias('instante'), F.lit('gps').alias('tipo'),
        F.struct(*campos_gps).alias('posicion')).withWatermark('event_time', watermark)
    fuente = (fuente_val.unionByName(fuente_gps, allowMissingColumns=True)
              .withColumn('_grupo', F.pmod(F.xxhash64('vehicle_id'), F.lit(grupos_estado))))
    schema = T.StructType(list(validaciones.schema.fields) + [
        T.StructField(c, ubicaciones.schema[c].dataType, True) for c in campos_gps
    ] + [T.StructField('gps_us', T.LongType()), T.StructField('position_age_seconds', T.LongType())])
    nombres = schema.fieldNames()

    def actualizar_grupo(estado, rows, marca):
        """Actualiza índices de vehículos aislados compartiendo una escritura."""
        entradas = {}
        for fila in rows:
            entradas.setdefault(fila['vehicle_id'], []).append(fila)
        nuevo, salida, vencimientos = {}, [], []
        for vehiculo in estado.keys() | entradas.keys():
            actualizado, filas, vencimiento = avanzar(estado.get(vehiculo, ({}, {})),
                entradas.get(vehiculo, []), marca, ventana, vehiculo)
            salida.extend(filas)
            if vencimiento is not None:
                nuevo[vehiculo] = actualizado
                vencimientos.append(vencimiento)
        return nuevo, salida, min(vencimientos) if vencimientos else None

    if api_estado == 'pandas_agrupado':
        from pyspark.sql.streaming.state import GroupStateTimeout

        def procesar_grupo(key, bloques, state):
            """Compara la API anterior, amortizando Pandas entre varios buses."""
            import pandas as pd

            previo = pickle.loads(state.get[0]) if state.exists else {}
            marca = state.getCurrentWatermarkMs() * 1000
            entradas = (fila for bloque in bloques for fila in bloque.to_dict('records'))
            nuevo, salida, vencimiento = actualizar_grupo(previo, entradas, marca)
            if vencimiento is None:
                state.remove()
            else:
                state.update((pickle.dumps(nuevo, protocol=5),))
                state.setTimeoutTimestamp(max(marca // 1000 + 1, vencimiento // 1000 + 1))
            if salida:
                yield pd.DataFrame(salida, columns=nombres)

        resultado = fuente.groupBy('_grupo').applyInPandasWithState(
            procesar_grupo, schema, 'contenido binary', 'append', GroupStateTimeout.EventTimeTimeout)
        return resultado.withColumn('gps_event_time', F.timestamp_micros('gps_us')).drop('gps_us')
    if api_estado != 'filas':
        raise ValueError('API de estado desconocida')

    class Asociador(StatefulProcessor):
        """Agrupa accesos al estado; conserva índices independientes por vehículo.

        Ocho grupos evitan efectuar lecturas y escrituras remotas por cada bus.
        Cambiar grupos_estado requiere otro checkpoint. No modifica la ventana.
        """

        def init(self, handle):
            self.handle = handle
            self.estado = handle.getValueState('asof_v2', 'contenido binary, timer long')

        def procesar(self, key, rows, timerValues, expirado=False):
            previo = self.estado.get()
            estado = pickle.loads(previo[0]) if previo else {}
            if previo and previo[1] is not None and not expirado:
                self.handle.deleteTimer(previo[1])
            marca = timerValues.getCurrentWatermarkInMs() * 1000
            nuevo, salida, vencimiento = actualizar_grupo(estado,
                (fila.asDict(recursive=True) for fila in rows), marca)
            if vencimiento is None:
                self.estado.clear()
            else:
                # Expirar estrictamente después del límite inclusivo, en ms.
                timer = max(marca // 1000 + 1, vencimiento // 1000 + 1)
                self.estado.update((pickle.dumps(nuevo, protocol=5), timer))
                self.handle.registerTimer(timer)
            for fila in salida:
                yield Row(**{nombre: fila[nombre] for nombre in nombres})

        def handleInputRows(self, key, rows, timerValues):
            yield from self.procesar(key, rows, timerValues)

        def handleExpiredTimer(self, key, timerValues, expiredTimerInfo):
            yield from self.procesar(key, iter(()), timerValues, expirado=True)

    return (fuente.groupBy('_grupo').transformWithState(
        Asociador(), schema, 'Append', 'EventTime', eventTimeColumnName='event_time')
        .withColumn('gps_event_time', F.timestamp_micros('gps_us')).drop('gps_us'))
