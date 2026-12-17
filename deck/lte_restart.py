import os,glob,signal
from server.logging_util import RateLimitedLogger
_LOG=RateLimitedLogger('deck.lte_restart',interval=60.0)
targets=['lte_watch.py','qcsuper','lte_decode.py']
me=os.getpid(); killed=[]
for p in glob.glob('/proc/[0-9]*'):
    pid=int(p.split('/')[-1])
    if pid==me: continue
    try:
        with open(p+'/cmdline','rb') as fh:
            cl=fh.read().replace(b'\0',b' ').decode('utf8','replace')
    except OSError as exc:
        _LOG.debug('cmdline',exc,context=str(pid))
        continue
    if 'python' not in cl: continue
    for t in targets:
        if t in cl:
            try: os.kill(pid,signal.SIGKILL); killed.append((pid,t))
            except OSError as exc:
                _LOG.debug('kill',exc,context=str(pid))
            break
for k in killed: print('KILLED',k)
print('killed_count',len(killed))
