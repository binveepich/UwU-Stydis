VERSION = (1, 4, 1)

# p09: the vendored fork (discum/ PATCH p01 / p02), not vanilla discum 1.4.1; the patch list is STYDIS_PATCHES in __init__.py
__version__ = '.'.join(map(str, VERSION)) + '-stydis'
