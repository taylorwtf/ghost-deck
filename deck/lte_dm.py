import json
with open('/data/adb/edge-core/lte_state.json', 'r', encoding='utf-8') as fh:
    d = json.load(fh)
print('status',d.get('status'))
print('note',d.get('note'))
print('diag_open',d.get('diag_open'))
print('sim',d.get('sim'))
c=d.get('cells')
print('cells_type',type(c).__name__,'len',len(c) if hasattr(c,'__len__') else '?')
print('cells_preview',json.dumps(c)[:400] if c else c)
print('started',d.get('started'),'ts',d.get('ts'),'rrc_logs_total',d.get('rrc_logs_total'))
