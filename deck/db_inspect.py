import os, sys

_DECK_DIR = os.path.dirname(os.path.abspath(__file__))
if _DECK_DIR and _DECK_DIR not in sys.path:
    sys.path.insert(0, _DECK_DIR)
try:
    from db_helper import connect_ro
except ImportError:  # pragma: no cover - package import path
    from deck.db_helper import connect_ro

p = "/root/deck/rf.db"
with connect_ro(p) as c:
    ts = [r[0] for r in c.execute("select name from sqlite_master where type='table'")]
    print("TABLES", ts)
    for t in ts:
        try:
            n = c.execute("select count(*) from " + t).fetchone()[0]
            print(t, n)
        except Exception as e:
            print(t, "ERR", e)