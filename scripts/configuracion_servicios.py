"""Resuelve credenciales de entorno para Airflow y Spark al iniciar el contenedor."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
from urllib.parse import quote


def requerido(nombre: str) -> str:
    """Lee un valor obligatorio sin incluir su contenido en los errores."""
    valor = os.environ.get(nombre, '')
    if not valor:
        raise ValueError(f'Falta la variable {nombre}')
    return valor


def conexion_airflow() -> str:
    """Construye la URI de metadatos escapando usuario, contraseña y base."""
    usuario = quote(os.environ.get('AIRFLOW_DB_USER', 'airflow'), safe='')
    clave = quote(requerido('AIRFLOW_DB_PASSWORD'), safe='')
    base = quote(os.environ.get('AIRFLOW_DB_NAME', 'airflow'), safe='')
    return f'postgresql+psycopg2://{usuario}:{clave}@airflow-postgresql:5432/{base}'


def valor_properties(valor: str) -> str:
    """Escapa caracteres que Java Properties interpreta como separadores."""
    return (valor.replace('\\', '\\\\').replace('\n', '\\n').replace('\r', '\\r')
            .replace('\t', '\\t').replace(' ', '\\ '))


def configurar_spark(plantilla: Path, destino: Path) -> None:
    """Crea una configuración privada sin escribir sobre la plantilla montada."""
    texto = plantilla.read_text()
    for nombre in ('CLICKHOUSE_USER', 'CLICKHOUSE_PASSWORD'):
        texto = texto.replace('${' + nombre + '}', valor_properties(requerido(nombre)))
    if '${CLICKHOUSE_' in texto:
        raise ValueError('La plantilla contiene variables ClickHouse desconocidas')
    destino.parent.mkdir(parents=True, exist_ok=True)
    # El descriptor se crea con permisos restringidos antes de escribir secretos.
    fd = os.open(destino, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, 'w') as salida:
        salida.write(texto)


def main() -> None:
    """Expone la URI solo al lector CMD de Airflow o inicia Spark sin registrarla."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('modo', choices=('airflow-db', 'spark'))
    args, comando = parser.parse_known_args()
    if args.modo == 'airflow-db':
        # Airflow conserva stdout literalmente, incluido un salto de línea final.
        print(conexion_airflow(), end='')
        return
    directorio = Path('/tmp/tesis-spark-conf')
    original = Path('/opt/spark/conf')
    if original.is_dir():
        shutil.copytree(original, directorio, dirs_exist_ok=True)
    else:
        directorio.mkdir(parents=True, exist_ok=True)
    configurar_spark(Path('/opt/tesis/spark-defaults.conf'), directorio / 'spark-defaults.conf')
    os.environ['SPARK_CONF_DIR'] = str(directorio)
    os.execv('/opt/entrypoint.sh', ['/opt/entrypoint.sh', *comando])


if __name__ == '__main__':
    main()
