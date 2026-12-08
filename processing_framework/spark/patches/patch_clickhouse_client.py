"""Compila el ajuste de conmutación sobre el conector ClickHouse 0.10.0 verificado."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
from zipfile import ZipFile

ORIGINAL_SHA256 = 'ae085440b956aafa32ee5f6799f66663b283dfab48fbb2625e3c1732f777d289'
JAR = Path('/opt/spark/jars/clickhouse-spark-runtime-4.0_2.13-0.10.0.jar')


def main() -> None:
    """Reemplaza solo NodeClient y su auxiliar; conserva el resto del JAR original."""
    if hashlib.sha256(JAR.read_bytes()).hexdigest() != ORIGINAL_SHA256:
        raise ValueError('El conector no coincide con 0.10.0; revisar el parche')
    sources = sorted((Path(__file__).parent/'clickhouse').glob('*.scala'))
    if {p.name for p in sources} != {'NodeClient.scala', 'RetryingOperation.scala'}:
        raise ValueError('Fuentes del parche incompletas o inesperadas')
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        classes = root/'classes'
        classes.mkdir()
        jars = sorted(JAR.parent.glob('*.jar'))
        # El fat JAR del conector incluye Scala: el compilador necesita primero
        # su biblioteca y reflect de Spark, con la misma versión que compiler.
        scala = [p for p in jars if p.name.startswith(('scala-library-', 'scala-reflect-', 'scala-compiler-'))]
        classpath = os.pathsep.join(str(p) for p in scala + [p for p in jars if p not in scala])
        java = str(Path(os.environ['JAVA_HOME'])/'bin/java')
        subprocess.run([java, '-Xmx512m', '-cp', classpath, 'scala.tools.nsc.Main',
                        '-classpath', classpath, '-d', str(classes), *map(str, sources)], check=True)
        replacements = {str(p.relative_to(classes)): p.read_bytes() for p in classes.rglob('*.class')}
        if not replacements or any(not p.startswith('com/clickhouse/spark/client/') for p in replacements):
            raise ValueError('La compilación produjo clases inesperadas')
        target = root/'patched.jar'
        with ZipFile(JAR) as original, ZipFile(target, 'w') as patched:
            patched.comment = original.comment
            for entry in original.infolist():
                patched.writestr(entry, replacements.pop(entry.filename, original.read(entry)))
            for name, content in replacements.items():
                patched.writestr(name, content)
        JAR.write_bytes(target.read_bytes())
    print('ClickHouse 0.10.0: conmutación con bloques conservados; SHA256=' + hashlib.sha256(JAR.read_bytes()).hexdigest())


if __name__ == '__main__':
    main()
