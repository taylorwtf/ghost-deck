import sqlite3,os,glob
import deck_config

cands=[]
for base in [deck_config.DECK_DIR, deck_config.DECK_STATE_DIR, deck_config.DECK_DATA_DIR]:
    cands+=glob.glob(os.path.join(base,'rf.db')); cands+=glob.glob(os.path.join(base,'*','rf.db'))
db=None
for c in cands:
    if os.path.exists(c) and os.path.getsize(c)>0: db=c;break
if not db:
    for root,dirs,files in os.walk(deck_config.DECK_DIR):
        if 'rf.db' in files: db=os.path.join(root,'rf.db');break
print('rf.db:',db)
if db:
    try:
        con=sqlite3.connect('file:%s?mode=ro'%db,uri=True,timeout=5)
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
