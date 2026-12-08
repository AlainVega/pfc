"""Inicializa servicios vacíos con los DAG operativos, sin migrar datos existentes."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import subprocess
import time

from cliente_clickhouse import consulta, verificar as verificar_replicas
from cliente_airflow import ejecutar_dag, perfiles, remoto, validar_perfiles

ROOT = Path(__file__).resolve().parents[1]
TOPICOS = ('ubicaciones_gps_protobuf', 'validaciones')


def comprobar_proyecto(requeridos: set[str]) -> None:
    """Evita que un clon nuevo configure contenedores de otro checkout."""
    activos = subprocess.check_output(['docker', 'compose', 'ps', '--status', 'running', '--services'], text=True).splitlines()
    if faltan := requeridos.difference(activos):
        raise ValueError('Servicios pendientes de arranque: ' + ', '.join(sorted(faltan)))


def kafka(herramienta: str, argumentos: list[str], nodo: int = 1) -> str:
    """Usa la CLI oficial sin iniciar un segundo exportador JMX."""
    p = subprocess.run(['docker', 'compose', 'exec', '-T', '-e', 'KAFKA_OPTS=', f'kafka-broker-{nodo}',
        '/opt/kafka/bin/' + herramienta, *argumentos], capture_output=True, text=True, timeout=90)
    if p.returncode:
        raise RuntimeError(f'Falló {herramienta} en broker {nodo}; revisar su disponibilidad')
    return p.stdout


def votantes(texto: str) -> set[int]:
    """Lee el listado JSON del comando describe --status de Kafka 4.1."""
    for linea in texto.splitlines():
        if linea.startswith('CurrentVoters:'):
            return {int(v['id'] if isinstance(v, dict) else v)
                    for v in json.loads(linea.split(':', 1)[1])}
    raise ValueError('Kafka no informó CurrentVoters')


def validar_topicos(texto: str) -> None:
    """Rechaza tópicos sin líder o con alguna de sus tres réplicas fuera del ISR."""
    vistos = set()
    for linea in texto.splitlines():
        if not re.search(r'\bPartition:', linea):
            continue
        def campo(nombre: str) -> str:
            match = re.search(r'\b' + nombre + r':\s*(\S+)', linea)
            if not match:
                raise ValueError('Descripción Kafka incompleta')
            return match[1]
        topico = campo('Topic')
        if topico not in TOPICOS:
            continue
        if campo('Leader') == '-1' or set(campo('Replicas').split(',')) != {'1', '2', '3'}:
            raise ValueError(f'{topico}: faltan líder o réplicas esperadas')
        if set(campo('Isr').split(',')) != {'1', '2', '3'}:
            raise ValueError(f'{topico}: esperar sincronización de los tres ISR')
        vistos.add(topico)
    if vistos != set(TOPICOS):
        raise ValueError('Faltan tópicos operativos en Kafka')


def inicializar_kafka() -> None:
    """Añade solo votantes ausentes y crea únicamente los tópicos que faltan."""
    estado = ['--bootstrap-server', 'kafka-broker-1:9092', 'describe', '--status']
    actuales = votantes(kafka('kafka-metadata-quorum.sh', estado))
    if not actuales <= {1, 2, 3} or 1 not in actuales:
        raise ValueError('Quórum distinto del esperado; requiere revisión, no inicialización')
    for nodo in (2, 3):
        if nodo not in actuales:
            kafka('kafka-metadata-quorum.sh', ['--bootstrap-controller', 'kafka-broker-1:9093',
                  '--command-config', '/tmp/tesis-kafka.properties', 'add-controller'], nodo)
    if votantes(kafka('kafka-metadata-quorum.sh', estado)) != {1, 2, 3}:
        raise ValueError('Los tres controladores todavía no están incorporados')
    for topico in TOPICOS:
        kafka('kafka-topics.sh', ['--bootstrap-server', 'kafka-broker-1:9092', '--create',
              '--if-not-exists', '--topic', topico, '--partitions', '1', '--replication-factor', '3',
              '--config', 'min.insync.replicas=2', '--config', 'retention.ms=604800000'])
    print('Kafka: tres votantes; tópicos presentes. No se alteran tópicos existentes.', flush=True)


def inicializar_clickhouse() -> None:
    """Crea la base replicada vacía; rechaza una base de otra arquitectura."""
    for nodo in ('clickhouse-replica-1', 'clickhouse-replica-2'):
        actual = consulta(nodo, "SELECT engine FROM system.databases WHERE name='transit'")
        if actual and actual != [{'engine': 'Replicated'}]:
            raise ValueError(f'{nodo}: transit ya existe y no es Replicated; no se migra ni reemplaza')
        if not actual:
            consulta(nodo, "CREATE DATABASE transit ENGINE=Replicated('/tesis/databases/transit','01','{replica}')",
                     sincronizar=True)
    print('ClickHouse: base transit replicada disponible en ambos nodos.', flush=True)


def inicializar_airflow() -> None:
    """Crea conexiones y pool ausentes, conservando y contrastando los existentes."""
    respuesta = remoto('''
import os
from airflow.models import Connection, Pool
creadas=[]
with create_session() as db:
    opciones=[dict(conn_id='clickhouse_conn_id2',conn_type='clickhousedb',
        host='clickhouse-proxy',port=8123,schema='transit',
        login=os.environ['CLICKHOUSE_USER'],password=os.environ['CLICKHOUSE_PASSWORD']),
        dict(conn_id='spark_connect_conn_id',conn_type='spark_connect',host='spark-connect',port=15002)]
    for valores in opciones:
        existente=db.query(Connection).filter(Connection.conn_id==valores['conn_id']).one_or_none()
        if existente is None:
            db.add(Connection(**valores));creadas.append(valores['conn_id'])
        elif any(getattr(existente,k)!=v for k,v in valores.items()):
            raise ValueError('Conexión existente incompatible: '+valores['conn_id']+'; se conserva')
    pool=db.query(Pool).filter(Pool.pool=='spark_stream_control').one_or_none()
    if pool is None:
        db.add(Pool(pool='spark_stream_control',slots=1,include_deferred=False,
            description='Serializa arranque, detención y heartbeat de Spark Connect'))
    elif pool.slots!=1:
        raise ValueError('El pool existente no tiene un slot; se conserva')
print(json.dumps({'conexiones_creadas':creadas,'pool':'spark_stream_control'}))
''')
    print('Airflow:', json.dumps(respuesta), flush=True)


def preparar_streams(salida: Path) -> None:
    """Registra perfiles mediante los DAG; termina con los streams deshabilitados."""
    estado = perfiles()
    if any(e.get('enabled') for e in estado.values()):
        raise ValueError('Hay streams habilitados; detenerlos con sus DAG antes de inicializar')
    # No se reconfiguran checkpoints de una instalación existente.
    if any(e.get('checkpoint_paths') for e in estado.values()):
        validar_perfiles(estado)
        print('Perfiles existentes compatibles: conservados.', flush=True)
        return
    try:
        ejecutar_dag('ejecutar_stream_transporte', salida, {
            'motor_validaciones': 'directo', 'particiones_validaciones': 8,
            'gps_trigger_milisegundos': 250, 'validaciones_trigger_milisegundos': 250})
        ejecutar_dag('ejecutar_stream_expediciones', salida, {
            'motor': 'incremental_v3', 'ventana_segundos': 60, 'trigger_segundos': 1})
    finally:
        for job in ('transporte', 'expediciones'):
            if perfiles()[job].get('enabled'):
                ejecutar_dag('detener_stream_' + job, salida)
    validar_perfiles(perfiles())
    print('Perfiles operativos preparados y detenidos. No se emitieron eventos.', flush=True)


def main() -> None:
    """Separa inicialización de servicios, carga GTFS y preparación de streams."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('accion', choices=('servicios', 'gtfs', 'streams', 'verificar'))
    parser.add_argument('--salida', type=Path,
                        default=ROOT / 'datos/instalacion' / time.strftime('%Y%m%dT%H%M%S'))
    args = parser.parse_args()
    requeridos = {'airflow-scheduler', 'clickhouse-replica-1', 'clickhouse-replica-2'}
    if args.accion in ('servicios', 'verificar'):
        requeridos.update({'kafka-broker-1', 'kafka-broker-2', 'kafka-broker-3'})
    comprobar_proyecto(requeridos)
    if args.accion == 'servicios':
        inicializar_kafka()
        inicializar_clickhouse()
        inicializar_airflow()
    elif args.accion in ('gtfs', 'streams'):
        args.salida.mkdir(parents=True, exist_ok=False)
        if args.accion == 'gtfs':
            if any(e.get('enabled') for e in perfiles().values()):
                raise ValueError('Detener los streams antes de cargar GTFS')
            ejecutar_dag('gtfs_schedule_load', args.salida)
            verificar_replicas(2)
        else:
            preparar_streams(args.salida)
    else:
        verificar_replicas(2)
        validar_perfiles(perfiles())
        quorum = kafka('kafka-metadata-quorum.sh',
                       ['--bootstrap-server', 'kafka-broker-1:9092', 'describe', '--status'])
        if votantes(quorum) != {1, 2, 3}:
            raise ValueError('El quórum no tiene los tres controladores esperados')
        topicos = kafka('kafka-topics.sh', ['--bootstrap-server', 'kafka-broker-1:9092',
                       '--describe', '--topic', 'ubicaciones_gps_protobuf|validaciones'])
        validar_topicos(topicos)
        print('Réplicas, perfiles, tres votantes y los tres ISR de ambos tópicos comprobados.')


if __name__ == '__main__':
    main()
