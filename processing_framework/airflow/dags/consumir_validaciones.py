#!/usr/bin/env python3
"""Consume validaciones Protobuf desde Kafka con Structured Streaming."""

from __future__ import annotations

import os

from pyspark.sql import DataFrame, SparkSession
from pyspark.sql import functions as F
from pyspark.sql.protobuf.functions import from_protobuf
from pyspark.sql.streaming import StreamingQuery


KAFKA_BOOTSTRAP_SERVERS = os.getenv("KAFKA_BOOTSTRAP_SERVERS", "kafka-broker-1:9092")
KAFKA_TOPIC = os.getenv("KAFKA_TOPIC", "validaciones")
STARTING_OFFSETS = os.getenv("STARTING_OFFSETS", "latest")
VALIDATION_DESC_PATH = os.getenv(
    "VALIDATION_DESC_PATH", "/opt/spark/protos/validation.desc"
)
CHECKPOINT_PATH = os.getenv(
    "CHECKPOINT_PATH", "/tmp/spark-checkpoints/validaciones"
)
TRIGGER_INTERVAL = os.getenv("TRIGGER_INTERVAL", "5 seconds")
MESSAGE_NAME = "operation.Validation"


def leer_kafka(
    spark: SparkSession,
    topic: str = KAFKA_TOPIC,
    starting_offsets: str = STARTING_OFFSETS,
    *, max_offsets_per_trigger: int | None = None,
    max_records_per_partition: int | None = None,
) -> DataFrame:
    """Crea el stream de entrada desde el tópico de validaciones."""
    reader = (
        spark.readStream.format("kafka")
        .option("kafka.bootstrap.servers", KAFKA_BOOTSTRAP_SERVERS)
        .option("subscribe", topic)
        .option("startingOffsets", starting_offsets)
        .option("failOnDataLoss", "true")
    )
    for nombre, valor in (("maxOffsetsPerTrigger", max_offsets_per_trigger),
                          ("maxRecordsPerPartition", max_records_per_partition)):
        if valor is not None:
            if type(valor) is not int or valor < 1:
                raise ValueError(f"{nombre} debe ser un entero positivo")
            reader = reader.option(nombre, valor)
    return reader.load()


def deserializar_validaciones(stream_kafka: DataFrame, *, contexto_directo: bool = False) -> DataFrame:
    """Deserializa Protobuf y normaliza campos de negocio y trazabilidad."""
    stream_decodificado = stream_kafka.select(
        from_protobuf(
            F.col("value"),
            MESSAGE_NAME,
            descFilePath=VALIDATION_DESC_PATH,
            options={"mode": "FAILFAST"},
        ).alias("validation"),
        F.col("topic").alias("broker_topic"),
        F.col("partition").alias("broker_partition"),
        F.col("offset").alias("broker_offset"),
        F.col("timestamp").alias("received_at"),
    )

    contexto = [F.col("validation." + campo).alias(campo) for campo in
                ("latitude", "longitude", "route_id", "agency_id")] if contexto_directo else []
    return stream_decodificado.select(
        F.col("validation.validation_id").alias("validation_id"),
        F.col("validation.card_id").alias("card_id"),
        # Proto3 omite del payload los enums con valor cero. Spark los expone
        # como NULL, por lo que se restituye el valor definido por el contrato.
        F.coalesce(F.col("validation.card_type"), F.lit("GENERAL")).alias(
            "card_type"
        ),
        F.col("validation.identidad").alias("device_id"),
        F.col("validation.mean_id").alias("vehicle_id"),
        F.coalesce(F.col("validation.result"), F.lit("APROBADO")).alias(
            "validation_result"
        ),
        F.col("validation.datetime").alias("event_time"),
        F.col("broker_topic"),
        F.col("broker_partition"),
        F.col("broker_offset"),
        F.col("received_at"),
        F.current_timestamp().alias("processed_at"),
        *contexto,
    )


def iniciar_salida_consola(validaciones: DataFrame) -> StreamingQuery:
    """Inicia un sink de diagnóstico que conserva offsets mediante checkpoint."""
    return (
        validaciones.writeStream.queryName("validaciones_protobuf")
        .format("console")
        .outputMode("append")
        .option("truncate", "false")
        .option("checkpointLocation", CHECKPOINT_PATH)
        .trigger(processingTime=TRIGGER_INTERVAL)
        .start()
    )


def main() -> None:
    """Ejecuta el consumidor hasta recibir una señal de terminación."""
    spark = SparkSession.builder.appName("consumidor-validaciones").getOrCreate()
    spark.sparkContext.setLogLevel(os.getenv("SPARK_LOG_LEVEL", "WARN"))

    stream_kafka = leer_kafka(spark)
    validaciones = deserializar_validaciones(stream_kafka)
    consulta = iniciar_salida_consola(validaciones)

    try:
        consulta.awaitTermination()
    finally:
        consulta.stop()
        spark.stop()


if __name__ == "__main__":
    main()
