"""Añade fuentes y dashboards operativos ausentes, sin sobrescribir cambios de UI."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import base64
import urllib.request
from functools import lru_cache
from typing import Any
from urllib.parse import quote

from inicializar_plataforma import comprobar_proyecto

ROOT = Path(__file__).resolve().parents[1]


@lru_cache(maxsize=None)
def environment(service: str) -> dict[str, str]:
    container = subprocess.check_output(['docker', 'compose', 'ps', '-q', service], text=True).strip()
    values = subprocess.check_output(['docker', 'inspect', '--format', '{{json .Config.Env}}', container], text=True)
    return dict(line.split('=', 1) for line in json.loads(values))


def api(path: str, data: dict | None = None) -> Any:
    """Consulta Grafana local con credenciales del contenedor solo en memoria."""
    env = environment('grafana')
    auth = base64.b64encode((env['GF_SECURITY_ADMIN_USER'] + ':' + env['GF_SECURITY_ADMIN_PASSWORD']).encode()).decode()
    req = urllib.request.Request('http://localhost:3000/api/' + path,
        data=json.dumps(data).encode() if data is not None else None,
        headers={'Authorization': 'Basic ' + auth, 'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=40) as response:
        return json.load(response)


def preparar_dashboard(original: dict, clave_mapa: str = '') -> dict:
    """Prepara una copia importable; la clave solo se envía a Grafana, no al repo."""
    texto = json.dumps(original)
    texto = texto.replace('prometheus-client', 'Prometheus')
    if clave_mapa:
        texto = texto.replace('CONFIGURAR_EN_GRAFANA', quote(clave_mapa, safe=''))
    dashboard = json.loads(texto)
    if not clave_mapa:
        for panel in dashboard.get('panels', []):
            options = panel.get('options', {})
            basemap = options.get('basemap', {})
            if 'CONFIGURAR_EN_GRAFANA' in str(basemap):
                options['basemap'] = {'type': 'osm-standard', 'name': 'OpenStreetMap', 'config': {}}
    dashboard.update(id=None, version=0, editable=True)
    return dashboard


def main() -> None:
    """Importa los tableros y comprueba las conexiones a sus fuentes."""
    comprobar_proyecto({'grafana', 'clickhouse-replica-1', 'clickhouse-replica-2', 'prometheus', 'loki'})
    clickhouse = environment('clickhouse-replica-1')
    fuentes = [
        {'uid': 'af5ammuptju2of', 'name': 'Prometheus', 'type': 'prometheus',
         'access': 'proxy', 'url': 'http://prometheus:9090'},
        {'uid': 'bf5bgr6yfx5a8d', 'name': 'Loki', 'type': 'loki',
         'access': 'proxy', 'url': 'http://loki:3100'},
        {'uid': 'clickhouse-transit-ha', 'name': 'ClickHouse - Transporte replicado',
         'type': 'grafana-clickhouse-datasource', 'access': 'proxy',
         'jsonData': {'host': 'clickhouse-proxy', 'port': 9000, 'protocol': 'native',
                      'username': clickhouse['CLICKHOUSE_USER'], 'defaultDatabase': 'transit'},
         'secureJsonData': {'password': clickhouse['CLICKHOUSE_PASSWORD']}},
    ]
    for nodo in ('clickhouse-replica-1', 'clickhouse-replica-2'):
        fuente = dict(fuentes[2])
        fuente.update(uid=nodo, name=nodo, jsonData={**fuentes[2]['jsonData'], 'host': nodo})
        fuentes.append(fuente)
    existentes = {s['uid']: s for s in api('datasources')}
    for fuente in fuentes:
        uid = fuente['uid']
        if uid not in existentes:
            api('datasources', fuente)
        elif existentes[uid]['type'] != fuente['type']:
            raise ValueError(f'Fuente existente incompatible: {uid}; no se reemplaza')
        if api(f'datasources/uid/{uid}/health').get('status') != 'OK':
            raise ValueError(f'La fuente {uid} no está sana; revisar plugin o conexión en Grafana')
    carpetas = {f['uid'] for f in api('folders?limit=1000')}
    for uid, title in [('ffy6bivsb0tfke', 'plataforma'), ('transporte', 'transporte')]:
        if uid not in carpetas:
            api('folders', {'uid': uid, 'title': title})
    catalogo = ROOT / 'visualization/grafana'
    archivos = [(p, 'transporte') for p in sorted((catalogo / 'transporte').glob('*.json'))]
    archivos += [(catalogo / nombre, 'ffy6bivsb0tfke')
                 for nombre in ('kafka-tecnico.json', 'spark-tecnico.json')]
    for path in sorted((catalogo / 'administrados-ui').glob('*.json')):
        carpeta = 'transporte' if path.stem in {'adb6glp', 'adjdwtm', 'adpkz76', 'advtrv7'} else 'ffy6bivsb0tfke'
        archivos.append((path, carpeta))
    archivos.extend((path, 'ffy6bivsb0tfke') for path in sorted((catalogo / 'arquitecturas').glob('*.json')))
    existentes_dash = {d['uid'] for d in api('search?type=dash-db&limit=1000')}
    clave = environment('grafana').get('CARTO_API_KEY', '')
    creados = 0
    for path, carpeta in archivos:
        dashboard = json.loads(path.read_text())
        if dashboard['uid'] in existentes_dash:
            continue
        dashboard = preparar_dashboard(dashboard, clave)
        api('dashboards/db', {'dashboard': dashboard, 'folderUid': carpeta, 'overwrite': False})
        live = api('dashboards/uid/' + dashboard['uid'])
        if live['meta'].get('provisioned') or not live['dashboard'].get('editable'):
            raise ValueError('El dashboard importado no quedó editable desde la UI')
        creados += 1
    print(f'Grafana: fuentes comprobadas; {creados} dashboards creados; existentes conservados.')


if __name__ == '__main__':
    main()
