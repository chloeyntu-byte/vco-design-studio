"""Commands of two analysis tools: the static port impedance of the passive network (static_z.py) and the
Cap Array Lab workbook export (bank-ac already runs Cap Lab headlessly on real AC matrices)."""
from pathlib import Path


def cli_register(sub):
    c = sub.add_parser('z11', help='static passive impedance at a tank port (fast screening before HB, not PN evidence; also writes a Z11 Studio file)',
                       description='static passive impedance at a tank port (fast screening before HB, not PN evidence; also writes a Z11 Studio file)')
    c.add_argument('generated')
    c.add_argument('--output', required=True)
    c.add_argument('--port', default='OUTP,OUTN', help='two node names, e.g. OUTP,OUTN (differential) ')
    c.add_argument('--freq-ghz', required=True, help='comma list, e.g. 8,9,10,11,12 or a range start:stop:step')
    c = sub.add_parser('caplab-export', help='export a Cap Array Lab workbook for the generated design (optional GUI review)',
                       description='export a Cap Array Lab workbook for the generated design (optional GUI review)')
    c.add_argument('generated')
    c.add_argument('--output', required=True)
    c.add_argument('--port', default='OUTP,OUTN')


def _freqs(text):
    if ':' in text:
        a, b, s = (float(x) for x in text.split(':'))
        if s <= 0 or b < a:
            raise ValueError('range must be start:stop:step with step > 0')
        n = int(round((b - a) / s)) + 1
        return [(a + i * s) * 1e9 for i in range(n)]
    return [float(x) * 1e9 for x in text.split(',')]


def cli_dispatch(args):
    from .cliutil import EXIT_OK
    if args.command == 'z11':
        from .integrations import z11_analyze
        port = args.port.split(',')
        if len(port) != 2:
            raise ValueError('--port needs two node names')
        if Path(args.output).exists() and any(Path(args.output).iterdir()):
            raise FileExistsError('output exists and is not empty')
        out = z11_analyze(args.generated, args.output, port, _freqs(args.freq_ghz))
        return out, EXIT_OK
    if args.command == 'caplab-export':
        from .integrations import export_caplab
        port = args.port.split(',')
        return export_caplab(args.generated, args.output, port), EXIT_OK
    return None
