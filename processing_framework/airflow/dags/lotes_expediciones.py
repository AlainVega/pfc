"""Agrupa un lote antiguo en disco sin dividir la historia de un vehículo."""
from __future__ import annotations

from contextlib import contextmanager
from itertools import groupby, islice
from pathlib import Path
import pickle
import sqlite3
from tempfile import TemporaryDirectory
from typing import Any, Iterable, Iterator

MAX_GPS_POR_LOTE = 10000
MAX_REGISTROS_POR_PARTICION = 10000


@contextmanager
def grupos_en_disco(filas: Iterable[Any], limite: int = MAX_GPS_POR_LOTE) -> Iterator[Iterator[list[Any]]]:
    """Agrupa filas locales completas; limpia solo su archivo temporal privado.

    No persiste checkpoints ni sustituye Kafka. El pickle solo contiene filas
    producidas en este proceso, nunca archivos recibidos de otro origen.
    Se valida el mayor vehículo antes de entregar grupos para evitar escrituras
    parciales de un lote antiguo que exceda el contrato soportado por vehículo.
    """
    if type(limite) is not int or limite < 1:
        raise ValueError("El límite de filas debe ser positivo")
    with TemporaryDirectory(prefix="expediciones-lote-") as directory:
        db = sqlite3.connect(Path(directory) / "gps.sqlite")
        try:
            # Es una copia descartable del lote Kafka, nunca el estado durable.
            # Un corte obliga a reconstruirla; no necesita journal ni fsync.
            db.execute("PRAGMA journal_mode=OFF")
            db.execute("PRAGMA synchronous=OFF")
            db.execute("PRAGMA cache_size=-8192")
            db.execute("PRAGMA temp_store=FILE")
            db.execute("CREATE TABLE gps (orden INTEGER PRIMARY KEY, vehiculo TEXT NOT NULL, fila BLOB NOT NULL)")
            source = iter(filas)
            while batch := list(islice(source, 1000)):
                db.executemany("INSERT INTO gps(vehiculo,fila) VALUES (?,?)",
                               ((r.vehicle_id, pickle.dumps(r, protocol=5)) for r in batch))
            db.commit()
            db.execute("CREATE INDEX por_vehiculo ON gps(vehiculo,orden)")
            exceso = db.execute("SELECT count(*) FROM gps GROUP BY vehiculo HAVING count(*)>? LIMIT 1", (limite,)).fetchone()
            if exceso:
                raise ValueError(f"Lote antiguo con más de {limite} GPS de un vehículo; no se trunca ni avanza el checkpoint")

            def grupos() -> Iterator[list[Any]]:
                """Conserva cada vehículo entero y limita las filas de cada grupo."""
                cursor = db.execute("SELECT vehiculo,fila FROM gps ORDER BY vehiculo,orden")
                block = []
                for _, rows in groupby(cursor, key=lambda r: r[0]):
                    vehicle = [pickle.loads(row[1]) for row in rows]
                    if block and len(block) + len(vehicle) > limite:
                        yield block
                        block = []
                    block.extend(vehicle)
                if block:
                    yield block

            yield grupos()
        finally:
            db.close()
