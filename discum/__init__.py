from .__version__ import __version__
from .discum import Client

# p09: patches applied to the vendored discum 1.4.1 (`# PATCH p01` / `# PATCH p02` markers). Documentation only:
# no code reads this list at runtime.
STYDIS_PATCHES = [
    "p01-seq: gateway sequence number fix",
    "p01-backoff: exponential backoff with jitter",
    "p01-heartbeat: zombie detection on missed ACK",
    "p01-threadpool: bounded ThreadPoolExecutor(4)",
    "p01-timeout: default HTTP timeout (10, 30)",
    "p01-buildnum: build-number scrape with 10s timeout",
    "p02-buildnum: discord.py-self style build scrape + state cache",
]