"""Normaliza el contexto enviado por el validador sin consultar el stream GPS."""
from __future__ import annotations

from pyspark.sql import DataFrame, functions as F


def seleccionar_contexto_directo(validaciones: DataFrame) -> DataFrame:
    """Conserva el evento; contexto ausente o inválido se publica nulo.

    La posición corresponde al datetime de la validación. La edad se escribe
    como cero por compatibilidad con la tabla; no es una antigüedad medida.
    Este modo no infiere ruta o agencia ni corrige con otro GPS.
    """
    correcto = F.coalesce(
        F.col("latitude").between(-90, 90)
        & F.col("longitude").between(-180, 180)
        & (F.length(F.trim("route_id")) > 0)
        & (F.length(F.trim("agency_id")) > 0), F.lit(False))
    return validaciones.select(
        *[F.col(c) for c in validaciones.columns if c not in
          {"latitude", "longitude", "route_id", "agency_id"}],
        F.when(correcto, F.col("agency_id")).alias("agency_id"),
        F.when(correcto, F.col("route_id")).alias("route_id"),
        F.when(correcto, F.col("latitude")).alias("vehicle_latitude"),
        F.when(correcto, F.col("longitude")).alias("vehicle_longitude"),
        F.when(correcto, F.lit(0).cast("long")).alias("position_age_seconds"),
        F.lit("evento").alias("position_source"),
    )
