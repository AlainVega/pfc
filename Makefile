SHELL := /bin/bash
.DEFAULT_GOAL := help
COMPOSE := docker compose
PYTHON := python3

.PHONY: help preparar-instalacion verificar-instalacion validar build up-platform stop-platform ps logs inicializar-servicios cargar-gtfs preparar-streams inicializar-grafana verificar-plataforma

help: ## Lista los comandos disponibles
	@awk 'BEGIN {FS = ":.*## "} /^[a-z-]+:.*## / {printf "%-24s %s\n", $$1, $$2}' $(MAKEFILE_LIST)

preparar-instalacion: ## Genera las credenciales locales para una instalación nueva
	$(PYTHON) scripts/preparar_instalacion.py preparar

verificar-instalacion: ## Comprueba Docker, configuración, ZIP GTFS y conectores
	$(PYTHON) scripts/preparar_instalacion.py verificar

validar: ## Comprueba la configuración del único archivo Compose
	$(COMPOSE) --profile simulacion config --quiet

build: ## Construye los servicios locales y el productor
	$(COMPOSE) build airflow-scheduler spark-connect producer-gtfs producer-flota

up-platform: ## Arranca los servicios después de que PostgreSQL acepte consultas
	$(COMPOSE) up -d --wait --wait-timeout 900 airflow-postgresql
	$(COMPOSE) up -d

stop-platform: ## Detiene los servicios y conserva los volúmenes
	$(COMPOSE) --profile simulacion stop

ps: ## Muestra el estado de los servicios
	$(COMPOSE) ps -a

logs: ## Muestra el registro reciente de un servicio, por ejemplo SERVICE=spark-connect
	$(COMPOSE) logs --tail 100 $(SERVICE)

inicializar-servicios: ## Configura Kafka, ClickHouse y las conexiones de Airflow
	$(PYTHON) scripts/inicializar_plataforma.py servicios

cargar-gtfs: ## Carga el catálogo desde la API mediante el DAG de Airflow
	$(PYTHON) scripts/inicializar_plataforma.py gtfs

preparar-streams: ## Registra los perfiles iniciales y deja detenidas las consultas
	$(PYTHON) scripts/inicializar_plataforma.py streams

inicializar-grafana: ## Comprueba las fuentes e importa tableros editables
	$(PYTHON) scripts/inicializar_grafana.py

verificar-plataforma: ## Verifica las réplicas, el quórum, los tópicos y los perfiles
	$(PYTHON) scripts/inicializar_plataforma.py verificar
