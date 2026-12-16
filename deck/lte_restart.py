import os,glob,signal
targets=['lte_watch.py','qcsuper','lte_decode.py']
me=os.getpid(); killed=[]
for p in glob.glob('/proc/[0-9]*'):
    pid=int(p.split('/')[-1])
    if pid==me: continue
    try: cl=open(p+'/cmdline','rb').read().replace(b'\0',b' ').decode('utf8','replace')
    except Exception: continue
    if 'python' not in cl: continue
    for t in targets:
        if t in cl:
            try: os.kill(pid,signal.SIGKILL); killed.append((pid,t))
            except Exception: pass
            break
for k in killed: print('KILLED',k)
print('killed_count',len(killed))
