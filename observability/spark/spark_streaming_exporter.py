"""Expone métricas de Structured Streaming de Spark como texto Prometheus."""

from __future__ import annotations

import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import URLError
from urllib.request import urlopen

SPARK_METRICS_URL = "http://spark-connect:4040/metrics/json/"
METRIC_PATTERN = re.compile(
    r"^(?P<application>[^.]+)\.driver\.spark\.streaming\."
    r"(?P<query>[^.]+)\.(?P<metric>[^.]+)$"
)
METRIC_NAMES = {
    "inputRate-total": "spark_streaming_input_rows_per_second",
    "processingRate-total": "spark_streaming_processed_rows_per_second",
    "latency": "spark_streaming_latency_milliseconds",
    "states-rowsTotal": "spark_streaming_state_rows",
    "states-usedBytes": "spark_streaming_state_bytes",
    "eventTime-watermark": "spark_streaming_event_time_watermark_milliseconds",
}


def escape_label(value: str) -> str:
    """Escapa un valor para usarlo como etiqueta Prometheus."""
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def collect_metrics() -> str:
    """Obtiene los gauges de Spark y genera la exposición Prometheus."""
    with urlopen(SPARK_METRICS_URL, timeout=3) as response:
        payload = json.load(response)

    samples: list[str] = []
    emitted_types: set[str] = set()
    for source_name, measurement in payload.get("gauges", {}).items():
        match = METRIC_PATTERN.match(source_name)
        if not match:
            continue
        metric_name = METRIC_NAMES.get(match.group("metric"))
        value = measurement.get("value")
        if metric_name is None or not isinstance(value, (int, float)):
            continue
        if metric_name not in emitted_types:
            samples.append(f"# TYPE {metric_name} gauge")
            emitted_types.add(metric_name)
        application = escape_label(match.group("application"))
        query = escape_label(match.group("query"))
        samples.append(
            f'{metric_name}{{application="{application}",query="{query}"}} {value}'
        )

    samples.append("# TYPE spark_streaming_exporter_up gauge")
    samples.append("spark_streaming_exporter_up 1")
    return "\n".join(samples) + "\n"


class MetricsHandler(BaseHTTPRequestHandler):
    """Atiende el endpoint de métricas consumido por Prometheus."""

    def do_GET(self) -> None:  # noqa: N802 - nombre requerido por BaseHTTPRequestHandler
        """Devuelve las métricas o un estado HTTP apropiado."""
        if self.path not in {"/", "/metrics"}:
            self.send_error(404)
            return
        try:
            body = collect_metrics().encode()
            status = 200
        except (OSError, URLError, json.JSONDecodeError, TimeoutError):
            body = b"# TYPE spark_streaming_exporter_up gauge\nspark_streaming_exporter_up 0\n"
            status = 503
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        """Evita generar un log por cada scrape exitoso."""


def main() -> None:
    """Inicia el servidor HTTP del exportador."""
    ThreadingHTTPServer(("0.0.0.0", 9103), MetricsHandler).serve_forever()


if __name__ == "__main__":
    main()
