import sqlite3
p = "/root/deck/rf.db"
c = sqlite3.connect(p)
ts = [r[0] for r in c.execute("select name from sqlite_master where type='table'")]
print("TABLES", ts)
for t in ts:
    try:
        n = c.execute("select count(*) from " + t).fetchone()[0]
        print(t, n)
    except Exception as e:
        print(t, "ERR", e)