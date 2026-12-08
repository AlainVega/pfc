#!/usr/bin/env bash
# Arranca KRaft dinámico utilizando únicamente las herramientas oficiales.
set -euo pipefail
config=/tmp/tesis-kafka.properties
cat > "$config" <<EOF
node.id=${KAFKA_NODE_ID:?}
process.roles=broker,controller
controller.listener.names=CONTROLLER
controller.quorum.bootstrap.servers=kafka-broker-1:9093,kafka-broker-2:9093,kafka-broker-3:9093
listeners=PLAINTEXT://:9092,PLAINTEXT_HOST://:${KAFKA_EXTERNAL_PORT:?},CONTROLLER://${KAFKA_INTERNAL_HOST:?}:9093
advertised.listeners=PLAINTEXT://${KAFKA_INTERNAL_HOST:?}:9092,PLAINTEXT_HOST://localhost:${KAFKA_EXTERNAL_PORT}
listener.security.protocol.map=CONTROLLER:PLAINTEXT,PLAINTEXT:PLAINTEXT,PLAINTEXT_HOST:PLAINTEXT
inter.broker.listener.name=PLAINTEXT
log.dirs=/var/lib/kafka/data
default.replication.factor=3
min.insync.replicas=2
offsets.topic.replication.factor=3
transaction.state.log.replication.factor=3
transaction.state.log.min.isr=2
unclean.leader.election.enable=false
# Margen para fsync en Docker Desktop; la detección de fallos puede tardar más.
# La recuperación local puede superar el minuto de registro predeterminado.
initial.broker.registration.timeout.ms=300000
# El canal RPC de heartbeat usa este intervalo como límite de reintento.
# Un margen mayor tolera pausas breves, pero demora la detección de un broker caído.
broker.heartbeat.interval.ms=5000
broker.session.timeout.ms=20000
controller.quorum.election.timeout.ms=5000
controller.quorum.fetch.timeout.ms=10000
controller.quorum.request.timeout.ms=20000
EOF
# En una instalación vacía, solo el nodo 1 funda el quórum; los otros se agregan
# con add-controller después de sincronizarse. Los nodos formateados se conservan.
flags=(--no-initial-controllers)
if [[ "$KAFKA_NODE_ID" == 1 ]]; then flags=(--standalone); fi
KAFKA_OPTS= /opt/kafka/bin/kafka-storage.sh format --ignore-formatted \
  --cluster-id "${CLUSTER_ID:?}" --config "$config" \
  --release-version 4.0 --feature kraft.version=1 "${flags[@]}"
exec /opt/kafka/bin/kafka-server-start.sh "$config"
