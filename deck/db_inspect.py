import db_util

p = "/root/deck/rf.db"
with db_util.read_conn(p) as c:
    ts = [r[0] for r in c.execute("select name from sqlite_master where type='table'")]
    print("TABLES", ts)
    for t in ts:
        try:
            n = c.execute("select count(*) from " + t).fetchone()[0]
            print(t, n)
        except Exception as e:
            print(t, "ERR", e)