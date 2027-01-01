"""Run all tests in several processes at the same time: python tests/parallel.py [PROCESSES]"""
import os
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))


def names(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from names(item)
        else:
            yield item.id()


def run(tests):
    return subprocess.run([sys.executable, "-m", "unittest", "-v"] + tests, cwd=HERE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)


if __name__ == "__main__":
    tests = sorted(names(unittest.defaultTestLoader.discover(HERE)))
    count = min(int(sys.argv[1]) if sys.argv[1:] else 2 * (os.cpu_count() or 1), len(tests))
    with ThreadPoolExecutor(count) as pool:
        results = list(pool.map(run, [tests[i::count] for i in range(count)]))
    for r in results:
        sys.stdout.buffer.write(r.stdout)
    sys.stdout.flush()
    failed = sum(r.returncode != 0 for r in results)
    print("\n%d tests in %d processes, %s" % (len(tests), count, "%d processes failed" % failed if failed else "all passed"))
    sys.exit(failed > 0)
