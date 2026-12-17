import argparse
import os
import select
import sys
import termios
import time
import tty

PORT = '/dev/at_usb0'
CMDS = [
    'AT', 'ATI', 'AT+GMR', 'AT+GSN', 'AT+CGSN', 'AT+CSQ', 'AT+CFUN?',
    'AT+COPS?', 'AT+XCAP?', 'AT+QCFG?', 'AT+EMST?', 'AT+RB?', 'AT+XRES?',
    'AT+DCAP?',
]
QUICK_CMDS = ['AT', 'ATI', 'AT+CSQ', 'AT+GSN']


def build_parser():
    parser = argparse.ArgumentParser(
        description='Probe /dev/at_usb0 with AT commands.'
    )
    parser.add_argument(
        '--quick',
        action='store_true',
        help='Run the four-command quick probe (AT, ATI, AT+CSQ, AT+GSN) with open-timing output.',
    )
    return parser


def parse_args(argv=None):
    return build_parser().parse_args(argv)


def select_commands(quick=False):
    return list(QUICK_CMDS if quick else CMDS)


def ask(fd, cmd, wait=1.2):
    try:
        os.write(fd, (cmd + '\r\n').encode())
    except Exception as e:
        return ('WRITEFAIL ' + repr(e)).encode()
    end = time.time() + wait
    buf = b''
    while time.time() < end:
        r, _, _ = select.select([fd], [], [], 0.15)
        if r:
            try:
                d = os.read(fd, 1024)
            except Exception:
                d = b''
            if d:
                buf += d
                if b'OK' in buf or b'ERROR' in buf or buf.endswith(b'>'):
                    break
    return buf


def main(argv=None):
    args = parse_args(argv)
    t0 = None
    if args.quick:
        print('PHASE1 open test', flush=True)
        t0 = time.time()
    try:
        fd = os.open(PORT, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        if args.quick:
            print('OPENED fd=%d in %.2fs' % (fd, time.time() - t0), flush=True)
    except Exception as e:
        print('OPEN FAIL:', repr(e), flush=True)
        return 0
    try:
        tty.setraw(fd)
    except Exception as e:
        print('RAW FAIL:', repr(e), flush=True)
    wait = 1.0 if args.quick else 1.2
    for c in select_commands(args.quick):
        print('>> ' + c, flush=True)
        resp = ask(fd, c, wait=wait).decode('utf8', 'replace').strip()
        print(resp if resp else '(no response)', flush=True)
    try:
        os.close(fd)
    except Exception:
        pass
    print('=== ATDRV DONE ===', flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
