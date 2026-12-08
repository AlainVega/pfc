"""Prepara un clon nuevo o comprueba requisitos sin reemplazar datos existentes."""
from __future__ import annotations

import argparse
import base64
import hashlib
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[1]
GTFS = Path('producer/gtfs-st/gtfs18-completo.zip')
CLAVES = ('POSTGRES_PASSWORD', 'AIRFLOW_DB_PASSWORD', 'AIRFLOW_ADMIN_PASSWORD',
          'AIRFLOW_API_SECRET_KEY', 'AIRFLOW_JWT_SECRET', 'CLICKHOUSE_PASSWORD',
          'GRAFANA_ADMIN_PASSWORD')


def comprobar_proyecto_vacio(root: Path) -> None:
    """No genera claves nuevas para un proyecto Docker que ya conserva volúmenes."""
    if os.environ.get('COMPOSE_FILE'):
        raise ValueError('COMPOSE_FILE está definido; revisar el despliegue antes de preparar un clon')
    proyecto = os.environ.get('COMPOSE_PROJECT_NAME') or re.sub(r'[^a-z0-9_-]', '', root.name.lower()).lstrip('-_')
    for args in (['volume', 'ls', '-q'], ['ps', '-aq']):
        p = subprocess.run(['docker', *args, '--filter', f'label=com.docker.compose.project={proyecto}'],
                           text=True, capture_output=True, timeout=30)
        if p.returncode:
            raise ValueError('Iniciar Docker antes de preparar; no se pudo descartar un proyecto previo')
        if p.stdout.strip():
            raise ValueError(f'El proyecto Docker {proyecto} ya tiene recursos; conservar su configuración')


def preparar(root: Path) -> None:
    """Crea configuración privada exclusivamente en un clon sin configuración/datos."""
    prohibidos = ('.env', 'docker-compose.override.yaml', 'db_data', 'kafka-data',
                  'grafana-data', 'data_persistency/clickhouse-data')
    existentes = [nombre for nombre in prohibidos if (root / nombre).exists() or (root / nombre).is_symlink()]
    if existentes:
        raise ValueError('No es un clon nuevo; se conservan: ' + ', '.join(existentes))
    valores = {nombre: secrets.token_hex(24) for nombre in CLAVES}
    valores['AIRFLOW_FERNET_KEY'] = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()
    valores['AIRFLOW_UID'] = str(os.getuid())
    if os.getuid() == 0:
        raise ValueError('Ejecutar como usuario normal, sin sudo')
    plantilla = (root / '.env.example').read_text()
    lineas = []
    for linea in plantilla.splitlines():
        clave, _, _ = linea.partition('=')
        lineas.append(f'{clave}={valores[clave]}' if clave in valores else linea)
    # O_EXCL impide sobrescribir o seguir un enlace aparecido tras la comprobación.
    fd = os.open(root / '.env', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as salida:
        salida.write('\n'.join(lineas) + '\n')
    for nombre in ('logs', 'plugins', 'control'):
        (root / 'processing_framework/airflow' / nombre).mkdir(parents=True, exist_ok=True)
    print('Creado .env privado para una instalación nueva.')
    print('Las claves quedan solamente en .env; no se muestran ni se envían a Git.')


def verificar_gtfs(path: Path) -> dict:
    """Comprueba que la API y el productor tendrán un ZIP GTFS legible y completo."""
    necesarios = {'agency.txt', 'routes.txt', 'stops.txt', 'trips.txt', 'stop_times.txt',
                  'shapes.txt', 'feed_info.txt'}
    if not path.is_file():
        raise ValueError(f'Falta {GTFS}; obtener el ZIP de referencia antes de construir la API')
    with zipfile.ZipFile(path) as archivo:
        faltantes = necesarios - set(archivo.namelist())
        if faltantes or archivo.testzip():
            raise ValueError('GTFS corrupto o incompleto: ' + ', '.join(sorted(faltantes)))
        if not {'calendar.txt', 'calendar_dates.txt'} & set(archivo.namelist()):
            raise ValueError('El GTFS necesita calendar.txt o calendar_dates.txt')
    return {'bytes': path.stat().st_size, 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}


def verificar(root: Path) -> None:
    """Comprueba Docker, Compose, entradas, montajes y paquetes; no inicia servicios."""
    if sys.version_info < (3, 10):
        raise ValueError('Se requiere Python 3.10 o posterior')
    for comando in ('docker', 'make', 'git'):
        if not shutil.which(comando):
            raise ValueError(f'Falta el comando {comando}')
    if not (root / '.env').is_file():
        raise ValueError('Falta .env; usar preparar solo si se trata de una instalación nueva')
    comandos = [(['docker', 'info', '--format', '{{.OSType}}'], 'Docker debe estar iniciado'),
                (['docker', 'compose', 'config', '--quiet'], 'Compose o .env no son válidos')]
    for comando, mensaje in comandos:
        p = subprocess.run(comando, cwd=root, capture_output=True, text=True, timeout=45)
        if p.returncode:
            raise ValueError(mensaje + '; consultar README. No se imprime el entorno resuelto.')
        if comando[1] == 'info' and p.stdout.strip() != 'linux':
            raise ValueError('Seleccionar contenedores Linux en Docker')
    datos = verificar_gtfs(root / GTFS)
    print(f'GTFS: {datos["bytes"]} bytes; SHA-256 {datos["sha256"]}')
    # Los descriptores y JAR se versionan; no deben ser archivos LFS sin descargar.
    for nombre in ('operation.desc', 'producer/validacion/validation.desc',
                   'processing_framework/spark/spark-protobuf_2.13-4.1.1.jar'):
        path = root / nombre
        if not path.is_file() or path.stat().st_size < 100:
            raise ValueError(f'Falta el recurso binario {nombre}')
    subprocess.run(['sha256sum', '-c', 'processing_framework/spark/jars/SHA256SUMS'],
                   cwd=root, check=True, stdout=subprocess.DEVNULL)
    print('Docker, Compose, GTFS y JAR comprobados. No se inició tráfico.')


def main() -> None:
    """Ejecuta únicamente la acción de preparación o comprobación seleccionada."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('accion', choices=('preparar', 'verificar'))
    args = parser.parse_args()
    try:
        if args.accion == 'preparar':
            comprobar_proyecto_vacio(ROOT)
        (preparar if args.accion == 'preparar' else verificar)(ROOT)
    except (ValueError, OSError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
        parser.exit(1, f'ERROR: {exc}\n')


if __name__ == '__main__':
    main()
