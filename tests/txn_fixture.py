"""For tests that mock the native run: do on the file system what the prologue of ``cellguard.CellGuard.stage``
does in Virtuoso (record which guarded cells exist when the run starts)."""
import json
import re
from pathlib import Path


def run_prologue(body, libpath):
    out = re.search(r'txnOut=outfile\(("(?:[^"\\]|\\.)*")\)', body)
    if not out:
        return None
    txn = re.search(r'"TXN\\t([0-9a-f]+)\\n"', body).group(1)
    cells = re.findall(r'"([^"]+)"', re.search(r'foreach\(txnCell list\(([^)]*)\)', body).group(1))
    rows = ['TXN\t' + txn] + ['CELL\t%s\t%s' % (c, 'present' if (Path(libpath) / c).exists() else 'absent')
                              for c in cells]
    path = Path(json.loads(out.group(1)))
    path.write_text('\n'.join(rows) + '\n')
    return path
