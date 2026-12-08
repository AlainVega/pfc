# Plataforma de datos para el transporte público

La plataforma integra ubicaciones GPS, validaciones de pasajes y un catálogo GTFS Schedule. Kafka recibe los eventos, Spark Structured Streaming procesa los flujos y ClickHouse almacena los datos de transporte. Airflow coordina las cargas y las consultas de streaming. Grafana permite consultar recorridos, validaciones y expediciones, además de las métricas y los registros de los servicios.

## 1. Preparar la instalación

Usá Linux x86-64, Git, Make, Python 3.10 o posterior y Docker con el complemento Compose. En Windows, el entorno de referencia es Ubuntu 22.04 en WSL 2 con integración de Docker Desktop y contenedores Linux. Cloná el repositorio dentro del sistema de archivos de Ubuntu. El equipo de referencia tiene 12 CPU lógicas y 32 GiB de memoria, con un límite de 24 GiB para WSL. Usá almacenamiento SSD para los volúmenes y conexión a Internet durante la construcción inicial.

```bash
git clone https://github.com/AlainVega/pfc.git
cd pfc
make preparar-instalacion
make verificar-instalacion
```

La preparación crea un archivo privado `.env` con las contraseñas de esta instalación. Guardalo junto con el respaldo de tus volúmenes. Incluimos el catálogo de 50 agencias en [gtfs18-completo.zip](producer/gtfs-st/gtfs18-completo.zip). Su SHA-256 es `8ae4bdc81631d4470cad8580196de68ba582c8bb8bf20d919be76f74f6cceaed`.

El ZIP está listo para usar. Para generar otro catálogo a partir de las geometrías y paradas incluidas, ejecutá estos comandos desde la raíz en Linux. La carpeta de salida debe ser nueva. El generador conserva la cobertura del ZIP base cuando se indica `--base`.

```bash
python3 -m venv .venv
.venv/bin/pip install geopandas==1.1.1
.venv/bin/python producer/generar_gtfs_revisado.py \
  --base producer/gtfs-st/gtfs18-completo.zip --salida datos/catalogo
```

## 2. Levantar la plataforma

```bash
make build
make up-platform
make ps
```

En el primer arranque, Make espera a que PostgreSQL acepte consultas en la base de Airflow antes de iniciar el resto de los servicios. Esperá a que Airflow acepte el inicio de sesión y a que Spark muestre los dos workers activos. Los contenedores de inicialización terminan con código 0. Los volúmenes pertenecen al proyecto Compose de este clon.

| Interfaz | Dirección local | Qué comprobar |
| --- | --- | --- |
| Airflow | [localhost:8085](http://localhost:8085) | Lista de DAG. Ingresá con `AIRFLOW_ADMIN_USER` y `AIRFLOW_ADMIN_PASSWORD` de `.env`. |
| Spark Master | [localhost:8088](http://localhost:8088) | Dos workers activos y la aplicación Spark Connect. |
| Kafka UI | [localhost:8080](http://localhost:8080) | Tres brokers y, después de la inicialización, los dos tópicos. |
| API GTFS | [localhost:8020/gtfs-st.zip](http://localhost:8020/gtfs-st.zip) | Descarga del catálogo. |
| Grafana | [localhost:3000](http://localhost:3000) | Usá `GRAFANA_ADMIN_USER` y `GRAFANA_ADMIN_PASSWORD` de `.env`. |
| Prometheus | [localhost:9090/targets](http://localhost:9090/targets) | Estado de los puntos de recolección. |

## 3. Cargar los datos iniciales y los tableros

Ejecutá estos comandos en orden, desde la raíz del clon. El primero configura el quórum de Kafka, crea los tópicos, prepara la base replicada `transit` y registra las conexiones de Airflow. El segundo ejecuta el DAG `gtfs_schedule_load`. El tercero prepara los perfiles operativos y deja las consultas detenidas.

```bash
make inicializar-servicios
make cargar-gtfs
make preparar-streams
make verificar-plataforma
make inicializar-grafana
```

El inicializador de Grafana comprueba las fuentes e importa los tableros que falten. Podés editarlos y guardarlos desde la interfaz. Los mapas usan OpenStreetMap por defecto y necesitan acceso a Internet para descargar las teselas. Si preferís las capas CARTO incluidas en los tableros, completá `CARTO_API_KEY` en tu `.env` antes del primer arranque. Las consultas analíticas llegan a ClickHouse mediante HAProxy. PostgreSQL conserva los metadatos de Airflow.

## 4. Simular un recorrido manualmente

1. En Airflow, habilitá y ejecutá `ejecutar_stream_transporte`. Cuando termine correctamente, ejecutá `ejecutar_stream_expediciones`. Usá los parámetros iniciales y conservá los checkpoints. En Spark Connect deben aparecer las consultas de ubicaciones, validaciones y expediciones.
2. Desde la terminal del clon, ejecutá el productor. Este ejemplo distribuye 100 vehículos entre las agencias del catálogo. Durante dos minutos cada vehículo emite una ubicación y una validación cada diez segundos.

   ```bash
   docker compose run --rm --no-deps producer-flota \
     --vehiculos 100 --intervalo 10 --duracion 120
   ```

3. En Kafka UI observá los tópicos `ubicaciones_gps_protobuf` y `validaciones`. En Grafana, abrí **transporte → Mapa**, elegí **Últimos 15 minutos** y seleccioná **All** en los filtros **Empresas** y **Resultado de validación**. Con esos filtros, al finalizar el ejemplo en una instalación nueva, deberías ver **100 vehículos** en el mapa de ubicaciones y **1.200 validaciones** distribuidas en el mapa de calor.
4. Abrí **Transporte - Expediciones detectadas** y mirá el panel **Detalle de expediciones**. Durante los dos minutos del ejemplo ya podés ver la hora de `inicio`. La columna `fin` queda vacía mientras la expedición está abierta. Para observar también el cierre, usá `--duracion 480` en el comando del paso 2. El productor simula seis minutos por sentido y, en ocho minutos, los vehículos alcanzan la cabecera e inician el regreso.
5. Cuando termine el productor y se procese el último lote, ejecutá en Airflow `detener_stream_transporte` y `detener_stream_expediciones`. Podés consultar los datos ya almacenados con las consultas de streaming detenidas.

El productor informa en la terminal cuántos mensajes confirmó Kafka en cada tópico. Para otra emisión, volvé a iniciar las consultas y ejecutá el mismo comando.

## 5. Detener y volver a arrancar

```bash
make stop-platform
make up-platform
```

Los volúmenes conservan el catálogo, los eventos, los checkpoints y los tableros. Reutilizá el mismo directorio y el mismo `.env`. Para diagnosticar un servicio, usá por ejemplo `make logs SERVICE=spark-connect`. Para una carga GTFS fallida, consultá el registro de la tarea en Airflow.

## Documentación

- [Libro del proyecto](libro/main.pdf) y [resumen](libro/resumen-libro.pdf).
- [Compilación de los documentos](libro/README.md).
- [Del bus al tablero](defensa/del-bus-al-tablero.mp4) y [vista conjunta de la plataforma](defensa/vista-conjunta.mp4).
