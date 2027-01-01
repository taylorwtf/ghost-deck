import glob, os, sys

_DECK_DIR = os.path.dirname(os.path.abspath(__file__))
if _DECK_DIR and _DECK_DIR not in sys.path:
    sys.path.insert(0, _DECK_DIR)
try:
    from db_helper import connect_ro
except ImportError:  # pragma: no cover - package import path
    from deck.db_helper import connect_ro

cands=[]
for base in ['/root/deck','/data/adb/edge-core','/data/local']:
    cands+=glob.glob(base+'/rf.db'); cands+=glob.glob(base+'/*/rf.db')
db=None
for c in cands:
    if os.path.exists(c) and os.path.getsize(c)>0: db=c;break
if not db:
    for root,dirs,files in os.walk('/root/deck'):
        if 'rf.db' in files: db=os.path.join(root,'rf.db');break
print('rf.db:',db)
if db:
    try:
        with connect_ro(db) as con:
            cur=con.cursor()
            tabs=[r[0] for r in cur.execute("select name from sqlite_master where type='table'").fetchall()]
            print('tables:',tabs)
            for t in tabs:
                if any(k in t.lower() for k in ['cell','mib','sib','phy','rssi','lte','state','net','band']):
                    try:
                        cols=[d[0] for d in cur.execute('select * from %s limit 1'%t).description]
                        n=cur.execute('select count(*) from %s'%t).fetchone()[0]
                        print('--- %s (rows=%d) cols=%s ---'%(t,n,cols))
                        for r in cur.execute('select * from %s order by rowid desc limit 2'%t).fetchall(): print(r)
                    except Exception as e: print(t,'ERR',e)
    except Exception as e: print('DB ERR',repr(e))
