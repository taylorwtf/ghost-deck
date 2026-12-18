from db import RFDB, ro_db
p = RFDB
with ro_db(p) as c:
    ts = [r[0] for r in c.execute("select name from sqlite_master where type='table'")]
    print("TABLES", ts)
    for t in ts:
        try:
            n = c.execute("select count(*) from " + t).fetchone()[0]
            print(t, n)
        except Exception as e:
            print(t, "ERR", e)