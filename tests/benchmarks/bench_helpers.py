import math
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


def pseudo_random_block(size):
    """A deterministic block that does not compress away to nothing.

    Deterministic because the benchmark compares a run against a golden run
    built from a second call to the same factory; incompressible-ish because a
    block of zeroes would deflate faster than it takes to hand it over, which
    is the opposite of the workload this is here to represent.
    """
    out = bytearray(size)
    state = 12345
    for i in range(size):
        state = (1103515245 * state + 12345) & 0x7FFFFFFF
        out[i] = (state >> 16) & 0xFF
    return bytes(out)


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
