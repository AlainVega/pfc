"""Reintenta solo lecturas ante cortes transitorios; nunca repite escrituras Spark."""
from __future__ import annotations

import errno
from http.client import IncompleteRead, RemoteDisconnected
import logging
import time
from typing import Callable, TypeVar
from urllib.error import HTTPError, URLError

LOGGER = logging.getLogger(__name__)
T = TypeVar('T')


def es_transitorio(error: Exception) -> bool:
    """Distingue transporte HTTP/ClickHouse de errores SQL, permisos o contratos."""
    if isinstance(error, HTTPError):
        return error.code in {502, 503, 504}
    if isinstance(error, URLError):
        return True
    if isinstance(error, (TimeoutError, ConnectionError, IncompleteRead, RemoteDisconnected)):
        return True
    if isinstance(error, OSError):
        return error.errno in {errno.ECONNRESET, errno.ECONNREFUSED, errno.ETIMEDOUT,
                               errno.EPIPE, errno.EHOSTUNREACH, errno.ENETUNREACH}
    text = str(error)
    return ('com.clickhouse.' in text and any(name in text for name in (
        'NoHttpResponseException', 'ConnectException', 'SocketTimeoutException',
        'ConnectionRequestTimeoutException', 'ConnectTimeoutException',
        'Connection reset', 'Broken pipe', 'EOFException')))


def leer_con_reintentos(operacion: Callable[[], T], nombre: str) -> T:
    """Da hasta ocho intentos/30 s para reconectar; la llamada conserva su timeout."""
    deadline = time.monotonic() + 30
    for attempt in range(1, 9):
        try:
            return operacion()
        except Exception as error:
            remaining = deadline - time.monotonic()
            if not es_transitorio(error) or attempt == 8 or remaining <= 0:
                raise
            delay = min(2 ** (attempt - 1), 4, remaining)
            LOGGER.warning('CLICKHOUSE_READ_RETRY operacion=%s intento=%s espera_s=%s tipo=%s',
                           nombre, attempt, delay, type(error).__name__)
            time.sleep(delay)
            if time.monotonic() >= deadline:
                raise
    raise AssertionError('Bucle de lecturas finalizado inesperadamente')
