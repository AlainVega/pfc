FROM apache/airflow:3.3.1-python3.10@sha256:26c73230367b57b118f59897db3f24fc56733b029ee2993cdba5365c33f77556

USER root

# Instalamos dependencias del sistema
RUN apt-get update && apt-get install -y \
    wget \
    curl \
    procps \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

# Instalamos Java 21 manualmente, ya que no está disponible en los repositorios de Ubuntu 22.04
RUN wget https://download.oracle.com/java/21/latest/jdk-21_linux-x64_bin.tar.gz && \
    mkdir -p /usr/lib/jvm/jdk-21 && \
    tar -xvf jdk-21_linux-x64_bin.tar.gz -C /usr/lib/jvm/jdk-21 --strip-components=1 && \
    rm jdk-21_linux-x64_bin.tar.gz

# Definimos variables de entorno para Spark y Java
ENV SPARK_HOME="/opt/spark"
ENV JAVA_HOME="/usr/lib/jvm/jdk-21"
ENV PATH="${JAVA_HOME}:${SPARK_HOME}/bin:${SPARK_HOME}/sbin:${PATH}"
ENV SPARK_MASTER_PORT="7077"
ENV SPARK_MASTER_HOST="spark-master"

# Descargamos spark 4.1.1
RUN curl -o /tmp/spark-4.1.1-bin-hadoop3.tgz https://archive.apache.org/dist/spark/spark-4.1.1/spark-4.1.1-bin-hadoop3.tgz && \
    tar -xzf /tmp/spark-4.1.1-bin-hadoop3.tgz -C /opt/ && \
    mv /opt/spark-4.1.1-bin-hadoop3 ${SPARK_HOME} && \
    rm /tmp/spark-4.1.1-bin-hadoop3.tgz && \
    chown -R airflow ${SPARK_HOME}

# Instalamos el jar de clickhouse
RUN curl -o ${SPARK_HOME}/jars/clickhouse-spark-runtime-4.0_2.13-0.10.0.jar https://repo1.maven.org/maven2/com/clickhouse/spark/clickhouse-spark-runtime-4.0_2.13/0.10.0/clickhouse-spark-runtime-4.0_2.13-0.10.0.jar

USER airflow

# Instalamos los providers necesarios:
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
