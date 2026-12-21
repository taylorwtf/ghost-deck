import os,termios,tty,select,time,sys
try:
    from deck.brand import format_status
except ImportError:
    from brand import format_status
PORT='/dev/at_usb0'
print('PHASE1 open test',flush=True); t0=time.time()
try:
    fd=os.open(PORT,os.O_RDWR|os.O_NONBLOCK)
    print('OPENED fd=%d in %.2fs'%(fd,time.time()-t0),flush=True)
except Exception as e:
    print('OPENFAIL',repr(e),flush=True); sys.exit(0)
try: tty.setraw(fd)
except Exception as e: print('RAWFAIL',repr(e),flush=True)
def ask(cmd,wait=1.0):
    try: os.write(fd,(cmd+'\r\n').encode())
    except Exception as e: return ('WF'+repr(e)).encode()
    end=time.time()+wait; buf=b''
    while time.time()<end:
        r,_,_=select.select([fd],[],[],0.15)
        if r:
            try: d=os.read(fd,1024)
            except Exception: d=b''
            if d:
                buf+=d
                if b'OK' in buf or b'ERROR' in buf: break
    return buf
for c in ['AT','ATI','AT+CSQ','AT+GSN']:
    print('>> '+c,flush=True)
    r=ask(c).decode('utf8','replace').strip()
    print(r if r else '(none)',flush=True)
print(format_status('atdrv2', 'done'),flush=True)
