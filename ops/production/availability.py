"""Sample public login availability independently from the host controller."""
import http.client
import signal
import time
import urllib.request


def monitor(stopping, clock=time.monotonic, sleep=time.sleep, fetch=urllib.request.urlopen):
    samples = failures = 0
    outage = longest = 0.0
    down = None
    while True:
        started = clock()
        request = urllib.request.Request('https://anylist.win/login?availability=' + str(time.time_ns()),
                                         headers={'Cache-Control': 'no-cache', 'User-Agent': 'AnyList-Deploy-Check/1.0'})
        try:
            with fetch(request, timeout=2) as response:
                ok = response.status == 200 and bool(response.read(1))
        except (OSError, http.client.HTTPException, ValueError):
            ok = False
        samples += 1
        if not ok:
            failures += 1
            if down is None:
                down = started
        done = stopping()
        if down is not None and (ok or done):
            duration = (started if ok else clock()) - down
            outage += duration
            longest = max(longest, duration)
            if ok:
                down = None
        if done:
            break
        sleep(max(0, .5 - (clock() - started)))
    print(f'Public login from Actions - {samples} samples, {failures} failures, '
          f'estimated outage {outage:.2f}s, longest {longest:.2f}s'
          + (' (still down at last sample)' if down is not None else ''))


if __name__ == '__main__':
    stopped = False

    def stop(*_):
        global stopped
        stopped = True

    signal.signal(signal.SIGTERM, stop)
    monitor(lambda: stopped)
