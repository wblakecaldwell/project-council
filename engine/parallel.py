"""Run independent steps a few at a time.

Plain daemon threads, so Ctrl-C stops the run right away instead of waiting for calls
still in flight (the AI tools get the same Ctrl-C and stop too). Results come back in the
order the work was given, so a run's output doesn't depend on which call finished first.
"""
import queue
import threading


def parallel_map(fn, items, workers=3):
    items = list(items)
    workers = max(1, min(int(workers or 1), len(items) or 1))
    if workers == 1:
        return [fn(x) for x in items]
    results = [None] * len(items)
    errors = []
    todo = queue.Queue()
    for i, x in enumerate(items):
        todo.put((i, x))

    def work():
        while not errors:
            try:
                i, x = todo.get_nowait()
            except queue.Empty:
                return
            try:
                results[i] = fn(x)
            except BaseException as e:  # noqa: BLE001 - handed to the main thread below
                errors.append(e)
                return

    threads = [threading.Thread(target=work, daemon=True) for _ in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        while t.is_alive():
            t.join(0.2)  # short waits keep Ctrl-C working in the main thread
    if errors:
        raise errors[0]
    return results
