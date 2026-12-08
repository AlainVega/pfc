/* Licensed under the Apache License, Version 2.0. */
package com.clickhouse.spark.client

import com.clickhouse.client.api.ServerException
import com.clickhouse.spark.Logging
import java.io.EOFException
import java.net.{ConnectException, SocketException, SocketTimeoutException}
import scala.util.control.NonFatal

/** Espera la conmutacion del proxy sin repetir calculos ni esconder errores SQL. */
object RetryingOperation extends Logging {
  private val MaxAttempts = 8
  private val BudgetNanos = 30000000000L

  def isTransient(error: Throwable): Boolean = {
    var cause = error
    var depth = 0
    while (cause != null && depth < 16) {
      cause match {
        case _: ConnectException | _: SocketTimeoutException | _: SocketException | _: EOFException => return true
        case server: ServerException if Set(209, 210).contains(server.getCode) => return true
        case other if Set("NoHttpResponseException", "ConnectionRequestTimeoutException",
            "ConnectTimeoutException").contains(other.getClass.getSimpleName) => return true
        case _ =>
      }
      cause = cause.getCause
      depth += 1
    }
    false
  }

  /** El plazo evita nuevos intentos; no sustituye el timeout de una peticion activa. */
  def run[T](operation: => T): T = {
    val deadline = System.nanoTime() + BudgetNanos
    var attempt = 1
    while (true) {
      try return operation
      catch {
        case NonFatal(error) if isTransient(error) && attempt < MaxAttempts && System.nanoTime() < deadline =>
          val delayMillis = math.min(math.min(1000L << (attempt - 1), 4000L),
            math.max(1L, (deadline - System.nanoTime()) / 1000000L))
          // No registrar SQL, payload ni el mensaje de la excepcion: puede contener credenciales.
          log.warn(s"CLICKHOUSE_FAILOVER retry=$attempt delayMs=$delayMillis cause=${error.getClass.getSimpleName}")
          Thread.sleep(delayMillis)
          if (System.nanoTime() >= deadline) throw error
          attempt += 1
      }
    }
    throw new IllegalStateException("Bucle de reintentos finalizado inesperadamente")
  }
}
