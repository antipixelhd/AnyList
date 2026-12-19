"""Measure connection acquisition and occupancy in the disposable stress lab."""

import time
from collections import deque

from sqlalchemy import event
from sqlalchemy.exc import TimeoutError

from cpu_profile import task_origin


def observe_pool(engine, capacity):
    pool = engine.sync_engine.pool
    pool_connect = pool.connect
    acquisitions = deque(maxlen=20000)
    holds = deque(maxlen=20000)
    opened = deque(maxlen=20000)
    counts = dict(acquisitions=0, holds=0, opened=0)

    def connect():
        started = time.perf_counter()
        unix = time.time()
        checked_out = pool.checkedout()
        outcome = 'ok'
        try:
            return pool_connect()
        except TimeoutError:
            outcome = 'timeout'
            raise
        except BaseException:
            outcome = 'error'
            raise
        finally:
            counts['acquisitions'] += 1
            acquisitions.append([unix, (time.perf_counter() - started) * 1000, checked_out, outcome])

    pool.connect = connect

    @event.listens_for(pool, 'connect')
    def physical_connect(dbapi_connection, record):
        counts['opened'] += 1
        opened.append(time.time())

    @event.listens_for(pool, 'checkout')
    def checkout(dbapi_connection, record, proxy):
        record.record_info['stress_pool_probe'] = [time.time(), time.perf_counter(), 0.0, task_origin()]

    @event.listens_for(pool, 'checkin')
    def checkin(dbapi_connection, record):
        sample = record.record_info.pop('stress_pool_probe', None)
        if sample is not None:
            unix, started, statements, origin = sample
            counts['holds'] += 1
            holds.append([unix, (time.perf_counter() - started) * 1000, statements, origin])

    @event.listens_for(engine.sync_engine, 'before_cursor_execute')
    def begin_statement(conn, cursor, statement, parameters, context, executemany):
        info = conn.connection.record_info
        sample = info.get('stress_pool_probe') if info else None
        if sample is not None:
            context.stress_pool_statement = (time.perf_counter(), sample)

    def finish_statement(context):
        statement = getattr(context, 'stress_pool_statement', None)
        if statement is not None:
            started, sample = statement
            sample[2] += (time.perf_counter() - started) * 1000

    @event.listens_for(engine.sync_engine, 'after_cursor_execute')
    def end_statement(conn, cursor, statement, parameters, context, executemany):
        finish_statement(context)

    @event.listens_for(engine.sync_engine, 'handle_error')
    def failed_statement(error):
        if not error.is_pre_ping:
            finish_statement(error.execution_context)

    def report():
        return {
            'capacity': capacity,
            'acquisitions': list(acquisitions),
            'holds': list(holds),
            'opened': list(opened),
            'counts': counts,
        }

    return report
