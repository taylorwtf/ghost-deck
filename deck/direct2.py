import glob,os,signal,time,select,binascii
me=os.getpid()
for p in glob.glob('/proc/[0-9]*'):
    pid=int(p.split('/')[-1])
    if pid==me: continue
    try: cl=open(p+'/cmdline','rb').read().replace(b'\0',b' ').decode()
    except Exception: continue
    if ('lte_watch.py' in cl or 'qcsuper' in cl) and 'python' in cl:
        try: os.kill(pid,signal.SIGKILL)
        except Exception: pass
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
