import json,time,os,glob
P='/data/adb/edge-core/lte_state.json'
def rd():
    try:
        with open(P, 'r', encoding='utf-8') as fh:
            return json.load(fh)
    except Exception as e:
        return {'err': str(e)}
d1=rd()
if isinstance(d1,dict):
    print('keys',sorted(d1.keys()))
    print('bytes1',d1.get('bytes'),'state',d1.get('state'),'rrc_logs_total',d1.get('rrc_logs_total'))
    print('diag_decode_ts',d1.get('diag_decode_ts'),'bridge_clients',d1.get('bridge_clients'))
    print('last_rotation',d1.get('last_rotation'),'capture_error',d1.get('capture_error'),'ring_trimmed',d1.get('ring_trimmed'))
time.sleep(6)
d2=rd()
if isinstance(d2,dict) and isinstance(d1,dict):
    print('bytes2',d2.get('bytes'),'delta',d2.get('bytes',0)-d1.get('bytes',0))
R='/root/deck/lte/ring'
fs=sorted(glob.glob(R+'/*'),key=os.path.getmtime)[-4:]
for f in fs: print('ring',f.split('/')[-1],os.path.getsize(f))
