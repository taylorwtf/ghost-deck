import glob,os,signal,time,select,binascii
from server.logging_util import RateLimitedLogger
_LOG=RateLimitedLogger('deck.direct2',interval=60.0)
me=os.getpid()
for p in glob.glob('/proc/[0-9]*'):
    pid=int(p.split('/')[-1])
    if pid==me: continue
    try:
        with open(p+'/cmdline','rb') as fh:
            cl=fh.read().replace(b'\0',b' ').decode()
    except OSError as exc:
        _LOG.debug('cmdline',exc,context=str(pid))
        continue
    if ('lte_watch.py' in cl or 'qcsuper' in cl) and 'python' in cl:
        try: os.kill(pid,signal.SIGKILL)
        except OSError as exc:
            _LOG.debug('kill',exc,context=str(pid))
time.sleep(1)
try:
    fd=os.open('/dev/diag',os.O_RDWR|os.O_NONBLOCK|os.O_NOCTTY)
except Exception as e:
    print('OPEN FAIL',repr(e)); raise SystemExit
end=time.time()+10; total=0; first=b''
while time.time()<end:
    r,_,_=select.select([fd],[],[],0.5)
    if r:
        try: d=os.read(fd,65536)
        except Exception: d=b''
        if d:
            total+=len(d)
            if len(first)<400: first+=d
print('total bytes in 10s:',total)
print('first hex:',binascii.hexlify(first[:200]).decode() if first else '(none)')
os.close(fd)
