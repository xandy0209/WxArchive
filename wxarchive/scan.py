"""扫描微信数据库，生成全部会话清单（sessions.json / sessions.csv）。"""
import csv
import gc
import hashlib
import json
import re
import shutil
import sqlite3
import tempfile
import datetime
from pathlib import Path

from . import core, runtime
from .core import w

BASE = runtime.BASE
SESSIONS_JSON = runtime.SESSIONS_JSON
SESSIONS_CSV = runtime.SESSIONS_CSV


def _noop(*a, **k):
    return None


def _candidate_cids(shard_info, contacts, tmpdir):
    """所有可能作为会话 id 的 username：各分片 Name2Id + contact.db + session.db。"""
    cand = set()
    for _, name2id, _ in shard_info:
        cand.update(v for v in name2id.values() if v)
    cand.update(contacts.keys())
    con = None
    try:
        sdb = Path(tmpdir) / "session.db"
        if w._decrypt_db_v4(core.DB_STORAGE / "session" / "session.db",
                            w.load_cached_wechat_key_for_account(core.ACCOUNT), sdb):
            con = sqlite3.connect(str(sdb))
            con.text_factory = bytes
            tabs = set(r[0].decode() if isinstance(r[0], bytes) else r[0]
                       for r in con.execute("select name from sqlite_master where type='table'"))
            if "SessionTable" in tabs:
                for (u,) in con.execute("select username from SessionTable"):
                    if u:
                        cand.add(u.decode("utf-8", "replace") if isinstance(u, bytes) else u)
            if "Name2Id" in tabs:
                for (u,) in con.execute("select user_name from Name2Id"):
                    if u:
                        cand.add(u.decode("utf-8", "replace") if isinstance(u, bytes) else u)
    except Exception:
        pass
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass
    return {c for c in cand if c}


def scan(log=_noop):
    """扫描全部分片，产出会话清单（按最近消息时间倒序，idx 从 1 开始）。

    注意：必须显式关闭分片连接后再删临时目录。Windows 下 SQLite 仍持有临时目录里
    解密分片的句柄时，删目录会抛 PermissionError [WinError 32]（扫描本身其实已成功）。
    """
    tmpdir = tempfile.mkdtemp(prefix="ck-scan-")
    shard_info = []
    try:
        return _scan_in(tmpdir, shard_info, log)
    finally:
        core.close_shards(shard_info)
        shard_info.clear()
        gc.collect()
        shutil.rmtree(tmpdir, ignore_errors=True)


def _scan_in(tmpdir, shard_info, log=_noop):
    msg_dbs, con_db, media_db = core.load_dbs(tmpdir, log=log)
    shard_info.extend(core.open_shards(msg_dbs))
    contacts = core.build_contacts(con_db)
    cand = _candidate_cids(shard_info, contacts, tmpdir)
    hash2cid = {hashlib.md5(c.encode("utf-8")).hexdigest(): c for c in cand}

    tables = set()
    for _, _, tabs in shard_info:
        tables.update(t for t in tabs if t.startswith("Msg_"))

    out = []
    unresolved = 0
    for table in sorted(tables):
        h = table[4:]
        cid = hash2cid.get(h) or ""
        if not cid:
            unresolved += 1
            continue
        seen = set()
        st = {"messages": 0, "image": 0, "voice": 0, "video": 0, "file": 0, "emoji": 0}
        months = {}
        first_ts = 0
        last_ts = 0
        for cur, _name2id, tabs in shard_info:
            if table not in tabs:
                continue
            for lid, sid, lt, ct, mc in cur.execute(
                    'select local_id, server_id, local_type, create_time, message_content from "%s"' % table):
                if sid:
                    if sid in seen:
                        continue
                    seen.add(sid)
                typ = int(lt or 0) & 0xFFFF
                st["messages"] += 1
                ct = int(ct or 0)
                if ct:
                    mk = datetime.datetime.fromtimestamp(ct).strftime("%Y-%m")
                    months[mk] = months.get(mk, 0) + 1
                if not first_ts or ct < first_ts:
                    first_ts = ct
                if ct > last_ts:
                    last_ts = ct
                if typ == 3:
                    st["image"] += 1
                elif typ == 34:
                    st["voice"] += 1
                elif typ == 43:
                    st["video"] += 1
                elif typ == 47:
                    st["emoji"] += 1
                elif typ == 49:
                    try:
                        raw = w._decompress_message(mc) or ""
                    except Exception:
                        raw = ""
                    mm = re.search(r"<appmsg.*?<type>(\d+)</type>", raw, re.S)
                    if mm and int(mm.group(1)) == 6:
                        st["file"] += 1
        if st["messages"] == 0:
            continue
        name = core.display_name(cid, contacts)
        kind = "群聊" if cid.endswith("@chatroom") else "单聊"
        out.append({
            "name": name, "kind": kind, "cid": cid,
            "messages": st["messages"], "image": st["image"], "voice": st["voice"],
            "video": st["video"], "file": st["file"], "emoji": st["emoji"],
            "first_ts": first_ts, "last_ts": last_ts,
            "first_s": core.ts_str(first_ts) if first_ts else "",
            "last_s": core.ts_str(last_ts) if last_ts else "",
            "months": dict(sorted(months.items())),
        })

    out.sort(key=lambda r: (-(r["last_ts"] or 0), r["name"]))
    for i, r in enumerate(out, 1):
        r["idx"] = str(i)

    doc = {
        "schema": "wechat-archive.sessions.v1",
        "scanned_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "account": core.ACCOUNT,
        "count": len(out),
        "unresolved_tables": unresolved,
        "sessions": out,
    }
    SESSIONS_JSON.parent.mkdir(parents=True, exist_ok=True)
    tmp = SESSIONS_JSON.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(SESSIONS_JSON)
    cols = ["idx", "name", "kind", "messages", "image", "voice", "video", "file", "emoji", "last_s", "first_s", "cid"]
    with SESSIONS_CSV.open("w", encoding="utf-8-sig", newline="") as f:
        wr = csv.writer(f)
        wr.writerow(cols)
        for r in out:
            wr.writerow([r.get(c, "") for c in cols])
    log("扫描完成：%d 个会话，%d 条消息（另有 %d 张表未识别会话）" % (
        len(out), sum(r["messages"] for r in out), unresolved))
    return doc


def load_sessions():
    if not SESSIONS_JSON.exists():
        return {"sessions": [], "scanned_at": None, "count": 0}
    return json.loads(SESSIONS_JSON.read_text(encoding="utf-8"))
