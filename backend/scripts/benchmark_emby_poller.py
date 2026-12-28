"""Reproduce the Emby poller's serial versus bounded-concurrent fetch cost."""

import argparse
import asyncio
import time


async def _request(delay):
    await asyncio.sleep(delay)


async def _serial(count, delay):
    for _ in range(count):
        await _request(delay)


async def _concurrent(count, delay, limit):
    semaphore = asyncio.Semaphore(limit)

    async def one():
        async with semaphore:
            await _request(delay)

    await asyncio.gather(*(one() for _ in range(count)))


async def _measure(fn, *args):
    started = time.perf_counter()
    await fn(*args)
    return (time.perf_counter() - started) * 1000


async def main(delay, limit, counts):
    print(f"delay_ms={delay * 1000:.1f} concurrency={limit}")
    for count in counts:
        serial_ms = await _measure(_serial, count, delay)
        concurrent_ms = await _measure(_concurrent, count, delay, limit)
        print(
            f"connections={count} serial_ms={serial_ms:.1f} "
            f"concurrent_ms={concurrent_ms:.1f} speedup={serial_ms / concurrent_ms:.2f}x"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--delay-ms", type=float, default=100)
    parser.add_argument("--concurrency", type=int, default=20)
    parser.add_argument("--connections", type=int, nargs="+", default=[10, 50])
    args = parser.parse_args()
    asyncio.run(main(args.delay_ms / 1000, args.concurrency, args.connections))
