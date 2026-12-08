#!/usr/bin/env bash
# Solo se ejecuta al inicializar un volumen vacío; no rota usuarios existentes.
set -euo pipefail
: "${AIRFLOW_DB_USER:?}" "${AIRFLOW_DB_NAME:?}" "${AIRFLOW_DB_PASSWORD:?}"

psql --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" --set ON_ERROR_STOP=1 <<'SQL'
\getenv airflow_user AIRFLOW_DB_USER
\getenv airflow_db AIRFLOW_DB_NAME
\getenv airflow_password AIRFLOW_DB_PASSWORD
CREATE USER :"airflow_user" WITH PASSWORD :'airflow_password';
CREATE DATABASE :"airflow_db" OWNER :"airflow_user";
SQL
