import pymysql, sys, time
from adm_accounting.store import apply

now = int(time.time() * 1000000)
ident = "d" * 32
from adm_accounting.cluster import live_status
from adm_accounting.database import connect
import json

for i, (password, uid) in json.loads(sys.stdin.readline()).items():
    conn = pymysql.connect(
        host="db", user="adm_collector_" + i, password=password, database="accounting"
    )
    with conn.cursor() as c:
        c.execute("SET @cube_node_uuid=%s",(uid,))
    alias = "sample" + str(i)
    data = dict(node_uuid=uid,
        identities=[[ident, 7878, alias, now, now, "active"]],
        names=[[ident, now, alias]],
        config=[ident, now, "{}"],
        devices=[["sim", "fake", "test", "0", 0, now, now]],
        capabilities=[["sim", ident, now, now, "{}"]],
        sessions=[
            ["boot", "sid", ident, now, None, now, now, "test", "test", "active"]
        ],
        facts=[[now, 60000000, ident, "", 1, 10, 30, 1, 2, 1, 0]],
        health=[[now, 60000000, "test", ident, 1, 0, 0, 0, 0]],
    )
    for k in [1, 1, 2]:
        apply(conn, bytes([k]) * 16, now, data)
    with conn.cursor() as c:
        c.execute("select name from identity where id=%s", (ident,))
        assert c.fetchall() == ((alias,),)
        c.execute("select count(*) from metric where identity_id=%s", (ident,))
        assert c.fetchone()[0] == 2
        try:
            c.execute("select id from node_identity limit 1")
        except pymysql.MySQLError as e:
            assert e.args[0] == 1142
        else:
            raise AssertionError()
    print("collector", i, "isolated writes and retries passed")
    conn.close()
    for role in ("report", "monitor"):
        with connect(role, node=i) as db, db.cursor() as c:
            c.execute("select name from identity where id=%s", (ident,))
            assert c.fetchall() == ((alias,),)
    assert live_status(i, uid) == "在线", i
    print(i, "report, monitor, live snapshot passed")
