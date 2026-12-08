FROM spark:4.1.1-java21-python3@sha256:3b47846a2f4450f064947fa19b0656bc450cf7e84b80630325f624324d12b691

LABEL maintainer="Alain Vega"
LABEL version="1.1"
LABEL description="Spark 4.1.1 con parche SPARK-55271"

USER root

# Instalar dependencias del sistema
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    wget \
    git \
    vim \
    nano \
    python3 \
    python3-pip \
    python3-dev \
    python3-distutils \
    libpq-dev \
    libssl-dev \
    libffi-dev \
    build-essential \
    libgeos-dev \
    libproj-dev \
    net-tools \
    iputils-ping \
    dnsutils \
    && rm -rf /var/lib/apt/lists/*

# Crear symlink de python3 a python para asegurar compatibilidad
RUN ln -sf /usr/bin/python3 /usr/bin/python

# Actualizar pip, setuptools y wheel
RUN pip3 install --upgrade --no-cache-dir pip setuptools wheel

# Instalar dependencias Python
RUN pip3 install --no-cache-dir \
    pyspark==4.1.1 \
    pandas==2.3.3 \
    pyarrow==24.0.0 \
    numpy==2.2.6 \
    grpcio==1.80.0 \
    grpcio-status==1.80.0 \
    zstandard==0.25.0

# Variables de entorno para Python y Spark
ENV PYSPARK_PYTHON=/usr/bin/python3 \
    PYSPARK_DRIVER_PYTHON=/usr/bin/python3 \
    PYTHON_BIN_SHORT=/usr/bin/python3 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DEBIAN_FRONTEND=noninteractive \
    PATH=/usr/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

# Crear directorios necesarios
RUN mkdir -p /opt/spark/work /opt/spark/data /opt/spark/logs /tmp/spark-checkpoints && \
    chmod 1777 /tmp/spark-checkpoints && chown -R 185:0 /opt/spark/work /opt/spark/data /opt/spark/logs

WORKDIR /opt/spark

# Incluye el conector Kafka con el parche oficial de SPARK-55271.
COPY jars/spark-sql-kafka-0-10_2.13-4.1.4-SNAPSHOT.jar /opt/spark/jars/
COPY jars/kafka-clients-3.9.1.jar /opt/spark/jars/
COPY jars/spark-token-provider-kafka-0-10_2.13-4.1.4-SNAPSHOT.jar /opt/spark/jars/
COPY jars/commons-pool2-2.12.1.jar /opt/spark/jars/

# Verificar instalación
RUN echo "=== Versiones ===" && \
    python3 --version && \
    python3 -c "import pyspark; print('PySpark:', pyspark.__version__)" && \
    echo "=== Python executable ===" && \
    which python3

# El callback conecta antes de importar SparkSession, pandas y PyArrow.
# El parche comprueba version y SHA-256; no modifica los timeouts de Spark.
COPY patches/patch_foreach_batch_worker.py /opt/spark/patches/patch_foreach_batch_worker.py
RUN python3 /opt/spark/patches/patch_foreach_batch_worker.py

# Empaquetar el conector corregido en la imagen de driver y ejecutores.
COPY clickhouse-spark-runtime-4.0_2.13-0.10.0.jar /opt/spark/jars/
COPY patches/patch_clickhouse_client.py /opt/spark/patches/patch_clickhouse_client.py
COPY patches/clickhouse/ /opt/spark/patches/clickhouse/
RUN python3 /opt/spark/patches/patch_clickhouse_client.py

USER spark

EXPOSE 7077 8080 8081 7078 15002 4040 8888

CMD ["/bin/bash"]
