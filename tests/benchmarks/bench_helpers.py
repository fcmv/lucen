import math
import random
import zlib


def light(x):
    return x * 2 + 1


def squeeze(block):
    """Compress one block. Releases the GIL for the duration of the deflate.

    The other bodies here are interpreter work start to finish, so no workload
    built on them can tell a backend that shares memory from one that copies
    it. This one can: threads run it concurrently and ship nothing, processes
    run it concurrently and pickle every block twice.
    """
    return zlib.compress(block, 6)


def pseudo_random_block(size, seed=12345):
    """A deterministic block that does not compress away to nothing.

    Deterministic because the benchmark compares a run against a golden run
    built from a second call to the same factory, and a Mersenne Twister seeded
    by hand gives the same bytes on every platform and version. Incompressible
    because a block of zeroes, or one tiled from a smaller pattern, would
    deflate faster than it takes to hand it over - the opposite of the workload
    this exists to represent.
    """
    return random.Random(seed).randbytes(size)


def heavy(x):
    acc = 0.0
    for k in range(400):
        acc += math.sin(x * 0.001 + k) * math.cos(k * 0.5)
    return acc


def medium(x):
    acc = 0.0
    for k in range(40):
        acc += math.sqrt(abs(x) + k)
    return acc


def combine(parent, weight):
    return parent * 0.5 + weight
