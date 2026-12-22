"""Optional foreground supervisor. Starts exactly one child and never submits a command."""
import argparse
from collections import deque
from contextlib import closing
from math import isfinite
from multiprocessing import get_context
from pathlib import Path
import signal
import sys
from threading import Event, Lock
from time import monotonic

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def run_proxy(sender):
    from proxy_app import main
    lock = Lock()

    def heartbeat(worker):
        # 两条线程共用一条单向管道。这里没有持有运行状态锁。
        with lock:
            sender.send(worker)

    main(heartbeat=heartbeat)


def monitor(child, incoming, stop, timeout):
    """Observe worker progress, independent of Controller availability and HTTP status."""
    started = monotonic()
    last = {"sample": started, "response": started}
    while not stop.is_set() and child.is_alive():
        if incoming.poll(min(.25, timeout)):
            try:
                worker = incoming.recv()
            except EOFError:
                child.join(1)
                break
            if isinstance(worker, tuple) and worker[0] == "writer" and worker[1] >= timeout:
                print("Writer exceeded watchdog timeout.", file=sys.stderr, flush=True)
                return False
            if worker == "sample_only":
                last.pop("response", None)
                worker = "sample"
            if worker in last:
                last[worker] = monotonic()
        stalled = [name for name, when in last.items() if monotonic() - when >= timeout]
        if stalled:
            print("Worker heartbeat timeout:", ", ".join(stalled), file=sys.stderr, flush=True)
            return False
    return child.exitcode == 0


def supervise(target=run_proxy, args=(), *, timeout=30., delay=1., max_restarts=3, stop=None):
    """A rolling limit prevents a bad configuration from causing a restart loop."""
    context = get_context("spawn")
    restarts = deque()
    stop = stop or Event()
    while not stop.is_set():
        reader, writer = context.Pipe(duplex=False)
        with reader, writer, closing(context.Process(target=target, args=(writer, *args))) as child:
            child.start()
            writer.close()
            try:
                clean = monitor(child, reader, stop, timeout)
            finally:
                # 确认自己启动的旧进程已经退出，再允许启动下一个实例。
                if child.is_alive():
                    child.terminate()
                    child.join(3)
                    if child.is_alive():
                        child.kill()
                child.join()
            if clean or stop.is_set():
                return 0
            print(f"Proxy exited with code {child.exitcode}.", file=sys.stderr, flush=True)
        now = monotonic()
        while restarts and now - restarts[0] >= 60:
            restarts.popleft()
        if len(restarts) >= max_restarts:
            print("Restart limit reached. Check the proxy logs.", file=sys.stderr)
            return 1
        restarts.append(now)
        stop.wait(delay * 2 ** (len(restarts) - 1))
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timeout", type=float, default=30., help="Worker or writer timeout in seconds")
    options = parser.parse_args()
    if not isfinite(options.timeout) or options.timeout <= 0:
        parser.error("--timeout must be positive and finite")
    stopping = Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stopping.set())
    raise SystemExit(supervise(stop=stopping, timeout=options.timeout))
