import os, sys

_DECK_DIR = os.path.dirname(os.path.abspath(__file__))
if _DECK_DIR not in sys.path:
    sys.path.insert(0, _DECK_DIR)
import db_helper

p = "/root/deck/rf.db"
with db_helper.connect_ro(p) as c:
    ts = [r[0] for r in c.execute("select name from sqlite_master where type='table'")]
    print("TABLES", ts)
    for t in ts:
        try:
            n = c.execute("select count(*) from " + t).fetchone()[0]
            print(t, n)
        except Exception as e:
            print(t, "ERR", e)