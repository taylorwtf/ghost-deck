import os,termios,tty,select,time,sys
from server.logging_util import RateLimitedLogger
_LOG=RateLimitedLogger('deck.atdrv',interval=60.0)
PORT='/dev/at_usb0'
CMDS=['AT','ATI','AT+GMR','AT+GSN','AT+CGSN','AT+CSQ','AT+CFUN?','AT+COPS?','AT+XCAP?','AT+QCFG?','AT+EMST?','AT+RB?','AT+XRES?','AT+DCAP?']
try:
    fd=os.open(PORT,os.O_RDWR|os.O_NOCTTY|os.O_NONBLOCK)
except Exception as e:
    print('OPEN FAIL:',repr(e)); sys.exit(0)
try:
    tty.setraw(fd)
except Exception as e:
    print('RAW FAIL:',repr(e))
def ask(cmd,wait=1.2):
    try:
        os.write(fd,(cmd+'\r\n').encode())
    except Exception as e:
        return ('WRITEFAIL '+repr(e)).encode()
    end=time.time()+wait; buf=b''
    while time.time()<end:
        r,_,_=select.select([fd],[],[],0.15)
        if r:
            try: d=os.read(fd,1024)
            except Exception: d=b''
            if d:
                buf+=d
                if b'OK' in buf or b'ERROR' in buf or buf.endswith(b'>'):
                    break
    return buf
for c in CMDS:
    print('>> '+c)
    resp=ask(c).decode('utf8','replace').strip()
    print(resp if resp else '(no response)')
try: os.close(fd)
except OSError as exc: _LOG.debug('close',exc)
print('=== ATDRV DONE ===')
