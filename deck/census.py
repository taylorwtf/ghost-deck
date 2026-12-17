import os,glob,time
from server.logging_util import RateLimitedLogger
_LOG=RateLimitedLogger('deck.census',interval=60.0)
needles=['lte_watch','lte_decode','qcsuper','usb_pull','deck_server','rf_collector','rf_watchdog','deck_watchdog']
procs={}; diag=[]; now=int(time.time())
for p in glob.glob('/proc/[0-9]*'):
    pid=p.split('/')[-1]
    try:
        with open(p+'/cmdline','rb') as fh:
            cl=fh.read().replace(b'\0',b' ').decode('utf8','replace').strip()
    except OSError as exc:
        _LOG.debug('cmdline',exc,context=pid)
        continue
    for n in needles:
        if n in cl: procs.setdefault(n,[]).append(pid)
    for fd in glob.glob(p+'/fd/*'):
        try: t=os.readlink(fd)
        except OSError as exc:
            _LOG.debug('readlink',exc,context=fd)
            continue
        if 'diag' in t: diag.append((pid,cl[:55],t))
print('NOW',now)
print('CENSUS:')
for n in needles: print('  %-14s %s'%(n,procs.get(n,'MISSING')))
print('DIAG HOLDERS:')
for d in diag: print('  ',d)
try:
    m=os.path.getmtime('/root/deck/rf.db'); print('RFDB age_s',now-int(m))
except Exception as e: print('ERR rf.db',e)
ur='/root/deck/lte/usb_ring'
try:
    fs=sorted(glob.glob(ur+'/*'),key=os.path.getmtime)
    if fs:
        m=os.path.getmtime(fs[-1]); print('USB_RING newest',fs[-1].split('/')[-1],'age_s',now-int(m))
    else: print('USB_RING empty')
except Exception as e: print('ERR usb_ring',e)
