"""Write a fictional Virtuoso workspace for trying the work library without Cadence (README, docs/WORK_LIBRARY.md).

Usage: python examples/make_work_library.py <new folder>

The folder gets a ``cds.lib`` that defines two libraries:

- ``MY_VCO_LIB``, a design library. Its ``data.dm`` holds only the attribute ``techLibName`` = ``example_tech``, the way an
  OA library records its technology attachment. It is not a real OA database; Virtuoso cannot open it.
- ``example_tech``, standing for the technology library (a ``tech.db`` file with a line of text).

``example_tech`` is an alias of the fictional example binding ``demo_a``, so ``launch worklib set ... --library
MY_VCO_LIB --no-probe`` locks a project to ``demo_a``.
"""
import sys
from pathlib import Path


def make(folder):
    folder = Path(folder)
    if folder.exists() and any(folder.iterdir()):
        raise SystemExit('%s exists and is not empty' % folder)
    for name in ('MY_VCO_LIB', 'example_tech'):
        (folder / name).mkdir(parents=True)
        (folder / name / 'cdsinfo.tag').write_text('CDSLIBRARY\nNAMESPACE LibraryUnix\n')
    (folder / 'MY_VCO_LIB' / 'data.dm').write_bytes(b'techLibName\x00\x00\x07example_tech\x00')
    (folder / 'example_tech' / 'tech.db').write_text('fictional technology library of the example work library\n')
    (folder / 'cds.lib').write_text('DEFINE MY_VCO_LIB ./MY_VCO_LIB\nDEFINE example_tech ./example_tech\n')
    return folder / 'cds.lib'


if __name__ == '__main__':
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    print(make(sys.argv[1]))
