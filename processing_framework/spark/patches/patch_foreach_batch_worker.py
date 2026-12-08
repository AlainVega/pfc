"""Difiere SparkSession hasta después de la conexión del callback en PySpark 4.1.1."""
from __future__ import annotations

import hashlib
from importlib.metadata import distribution
from pathlib import Path
import tempfile
from zipfile import ZipFile

MODULE = 'pyspark/sql/connect/streaming/worker/foreach_batch_worker.py'
ORIGINAL_SHA256 = 'a0a55abf96b63dccaf9ff301d4cb1b4c022fe55c9f7a36cfee57d5ba411d68a1'
IMPORT = b'from pyspark.sql.connect.session import SparkSession\n'
BEFORE = b'    try:\n        check_python_version(infile)\n'
AFTER = BEFORE + b'\n        # Cargar las dependencias de sesion despues de conectar con la JVM.\n        ' + IMPORT


def transform(original: bytes) -> bytes:
    """Rechaza otra versión en vez de modificar silenciosamente código desconocido."""
    if hashlib.sha256(original).hexdigest() != ORIGINAL_SHA256:
        raise ValueError('El worker no coincide con PySpark 4.1.1; revisar el parche')
    if original.count(IMPORT) != 1 or original.count(BEFORE) != 1:
        raise ValueError('Estructura inesperada del worker')
    result = original.replace(IMPORT, b'').replace(BEFORE, AFTER)
    compile(result, MODULE, 'exec')
    return result


def main() -> None:
    """Aplica el mismo cambio al ZIP de Spark y a la instalación Python de la imagen."""
    installed = distribution('pyspark')
    if installed.version != '4.1.1':
        raise ValueError('El parche requiere PySpark 4.1.1')
    archive = Path('/opt/spark/python/lib/pyspark.zip')
    wheel_file = Path(installed.locate_file(MODULE))
    with ZipFile(archive) as source:
        old = source.read(MODULE)
        patched = transform(old)
        if wheel_file.read_bytes() != old:
            raise ValueError('Las copias ZIP y Python del worker difieren')
        with tempfile.NamedTemporaryFile(dir=archive.parent, suffix='.zip', delete=False) as file:
            temporary = Path(file.name)
        try:
            with ZipFile(temporary, 'w') as target:
                target.comment = source.comment
                for entry in source.infolist():
                    target.writestr(entry, patched if entry.filename == MODULE else source.read(entry))
            temporary.chmod(archive.stat().st_mode & 0o777)
            temporary.replace(archive)
        finally:
            temporary.unlink(missing_ok=True)
    wheel_file.write_bytes(patched)
    print('foreachBatch: SparkSession se importa después de conectar; SHA256=' + hashlib.sha256(patched).hexdigest())


if __name__ == '__main__':
    main()
