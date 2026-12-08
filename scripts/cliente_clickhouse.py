"""Consulta el esquema y el estado de las réplicas de ClickHouse."""
from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NODOS = ('clickhouse-replica-1', 'clickhouse-replica-2')


def consulta(nodo: str, sentencia: str, *, sincronizar: bool = False) -> list[dict]:
    """Consulta mediante las credenciales internas, sin exportarlas al registro."""
    if nodo not in NODOS:
        raise ValueError('Nodo no permitido')
    query = sentencia if sincronizar else sentencia + ' FORMAT JSONEachRow'
    result = subprocess.run(
        ['docker', 'compose', 'exec', '-T', nodo, 'sh', '-c',
         'exec clickhouse-client --user "$CLICKHOUSE_USER" --password "$CLICKHOUSE_PASSWORD" --receive_timeout 120'],
        input=query, text=True, capture_output=True, timeout=135,
    )
    if result.returncode:
        raise RuntimeError(f'No se pudo consultar {nodo}; revisar el servidor')
    return [json.loads(line) for line in result.stdout.splitlines()]


def capturar() -> dict:
    """Registra contenedores, motores y replicas activas y registradas por tabla."""
    names = [*NODOS, 'clickhouse-keeper', 'clickhouse-proxy']
    activos = subprocess.check_output(['docker', 'compose', 'ps', '--status', 'running', '--services'], text=True).splitlines()
    containers = {nombre: {'running': nombre in activos} for nombre in names}
    result = dict(observed_at=datetime.now(timezone.utc).isoformat(), contenedores=containers, nodos={})
    for node in NODOS:
        if not containers[node]['running']:
            continue
        result['nodos'][node] = dict(
            base=consulta(node, "SELECT name,engine FROM system.databases WHERE name='transit'"),
            tablas=consulta(node, "SELECT name,engine FROM system.tables WHERE database='transit' ORDER BY name"),
            replicas=consulta(node, "SELECT table,replica_name,is_readonly,is_session_expired,"
                "active_replicas,total_replicas,queue_size,inserts_in_queue,part_mutations_in_queue,"
                "log_pointer,log_max_index FROM system.replicas WHERE database='transit' ORDER BY table"),
        )
    return result


def validar(estado: dict, nodos: int, *, sincronizadas: bool = False) -> None:
    """Rechaza una topologia distinta o sin coordinacion; no infiere salud por Docker."""
    if nodos not in (1, 2):
        raise ValueError('Se admiten uno o dos nodos')
    containers = estado['contenedores']
    expected = set(NODOS[:nodos])
    actual = {n for n in NODOS if containers[n]['running']}
    if actual != expected:
        raise RuntimeError(f'Se requieren {nodos} réplicas activas de ClickHouse')
    if any(not containers[n]['running'] for n in ('clickhouse-keeper', 'clickhouse-proxy')):
        raise RuntimeError('Keeper y HAProxy deben estar activos')
    primary = estado['nodos']['clickhouse-replica-1']['tablas']
    physical = {t['name'] for t in primary if t['engine'].startswith('Replicated')}
    if not physical or any(t['engine'] != 'View' and not t['engine'].startswith('Replicated') for t in primary):
        raise RuntimeError('El perfil operativo requiere tablas ReplicatedMergeTree')
    for node in NODOS[:nodos]:
        data = estado['nodos'][node]
        if data['base'] != [{'name': 'transit', 'engine': 'Replicated'}] or data['tablas'] != primary:
            raise RuntimeError(f'Esquema inesperado o incompleto en {node}')
        replicas = data['replicas']
        if {r['table'] for r in replicas} != physical:
            raise RuntimeError(f'Faltan tablas replicadas en {node}')
        for row in replicas:
            if (int(row['is_readonly']) or int(row['is_session_expired'])
                    or int(row['active_replicas']) != nodos or int(row['total_replicas']) < nodos):
                raise RuntimeError(f'Replica no disponible: {node}.{row["table"]}')
            pointer, maximum = int(row['log_pointer']), int(row['log_max_index'])
            # Tras SYSTEM SYNC, las tablas sin entradas en el log pueden informar 0/0.
            unread = pointer <= maximum and (pointer != 0 or maximum != 0)
            if sincronizadas and (int(row['queue_size']) or int(row['inserts_in_queue'])
                    or int(row['part_mutations_in_queue'])
                    or unread):
                raise RuntimeError(f'Replicacion pendiente: {node}.{row["table"]}')


def verificar(nodos: int) -> dict:
    """Comprueba el numero activo antes de emitir y devuelve evidencia sin secretos."""
    state = capturar()
    validar(state, nodos)
    state['nodos_objetivo'] = nodos
    return state
