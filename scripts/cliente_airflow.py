"""Ejecuta los DAG y consulta la configuración operativa de los streams."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import time
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]


def remoto(codigo: str) -> dict:
    """Consulta Airflow con un límite remoto; no modifica Variables directamente."""
    prefix = "import json\nfrom airflow.models import Variable,DagRun\nfrom airflow.utils.session import create_session\n"
    p = subprocess.run(['docker', 'compose', 'exec', '-T', 'airflow-scheduler', 'timeout', '55', 'python', '-'],
                       input=prefix + codigo, text=True, capture_output=True, timeout=65)
    if p.returncode:
        raise RuntimeError('No se pudo consultar Airflow; revisar el scheduler')
    return json.loads(p.stdout.strip().splitlines()[-1])


def perfiles() -> dict:
    """Lee los perfiles persistentes que también recupera el heartbeat."""
    return remoto("print(json.dumps({j:Variable.get('spark_streaming_estado_'+j,default_var={},deserialize_json=True) for j in ['transporte','expediciones']}))")


def validar_perfiles(estado: dict) -> None:
    """Exige el perfil fijado; una migración debe realizarse explícitamente por DAG."""
    trigger_transporte_ms = 250
    transporte = estado['transporte']
    expediciones = estado['expediciones'].get('configuracion_expediciones', {})
    expected = {name: f'{trigger_transporte_ms} milliseconds'
                for name in ('ubicaciones_clickhouse', 'validaciones_clickhouse')}
    if (transporte.get('validation_engine') != 'directo'
            or transporte.get('validation_partitions') != 8
            or transporte.get('trigger_intervals') != expected
            or expediciones.get('motor') != 'incremental_v3'
            or expediciones.get('database') != 'transit'
            or expediciones.get('ventana_segundos') != 60
            or expediciones.get('trigger_segundos') != 1):
        raise RuntimeError(f'El perfil operativo no coincide: configurar desde los DAG directo/8 particiones/{trigger_transporte_ms} ms y expediciones v3/transit/60 s/trigger 1 s antes de emitir')


def ejecutar_dag(nombre: str, salida: Path, parametros: dict | None = None) -> None:
    """Dispara una vez y espera incluso si la respuesta inicial de CLI se pierde."""
    run_id = 'plataforma-' + uuid4().hex
    comando = ['docker', 'compose', 'exec', '-T', 'airflow-scheduler', 'airflow', 'dags', 'trigger',
               nombre, '--run-id', run_id, '--conf', json.dumps(parametros or {}), '-o', 'json']
    try:
        p = subprocess.run(comando, text=True, capture_output=True, timeout=65)
        (salida / (nombre + '.log')).write_text(p.stdout + p.stderr)
    except subprocess.TimeoutExpired:
        (salida / (nombre + '.log')).write_text('Timeout de CLI; se consulta el mismo run sin volver a disparar.\n')
    limite = time.monotonic() + 900
    while time.monotonic() < limite:
        estado = remoto(f"""
with create_session() as db:
 r=db.query(DagRun).filter(DagRun.dag_id=={nombre!r},DagRun.run_id=={run_id!r}).one_or_none()
 print(json.dumps({{'dag':{nombre!r},'run_id':{run_id!r},'state':r.state if r else 'not_found'}}))
""")
        (salida / (nombre + '.json')).write_text(json.dumps(estado, indent=2) + '\n')
        if estado['state'] == 'success':
            return
        if estado['state'] == 'failed':
            raise RuntimeError(f'Falló {nombre}; no se inicia otro run automáticamente')
        time.sleep(5)
    raise TimeoutError(f'No terminó {nombre}; inspeccionar el run {run_id}')
