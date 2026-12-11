"""Portable logical backup with verified bytes and a separately retained deletion journal."""
import contextlib
import hashlib
import json
import os
import re
import shutil
import tempfile
import zipfile
from pathlib import Path

from .database import ROOT
from .ingest import exclude, guard, identifier, ingest_page
from .media import CHUNK, open_object, publish_file


def journal_dir():
    return Path(os.getenv("ARCHIVE_JOURNAL_DIR",ROOT/".state"/"exclusions"))


def remember(pid):
    """Fsync the ID before acknowledging a deletion, also tolerating a prior interrupted call."""
    root=journal_dir()
    root.mkdir(parents=True,mode=0o700,exist_ok=True)
    with (root/identifier(pid)).open("ab") as marker:
        os.fsync(marker.fileno())
    fd=os.open(root,os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def apply_journal(db,folder):
    for entry in folder.iterdir():
        if entry.is_file() and re.fullmatch(r"[0-9]{1,32}",entry.name):
            if not db.execute("SELECT 1 FROM exclusions WHERE post_id=%s",(entry.name,)).fetchone():
                exclude(db,entry.name)


def recover_exclusions():
    from .database import connect
    root=journal_dir()
    root.mkdir(mode=0o700,parents=True,exist_ok=True)
    with connect() as db:
        apply_journal(db,root)


def lines(archive,name,rows):
    with archive.open(name,"w",force_zip64=True) as stream:
        for row in rows:
            stream.write(json.dumps(row,ensure_ascii=False,separators=(",",":")).encode()+b"\n")


def export_bundle(db,path):
    guard(db)
    with tempfile.NamedTemporaryFile(dir=path.parent,prefix=".archive-",suffix=".tmp") as temp:
        with zipfile.ZipFile(temp,"w",allowZip64=True) as archive:
            lines(archive,"posts.jsonl",(r["body"] for r in db.execute("""SELECT CASE WHEN s.post_id IS NULL THEN c.body ELSE
                c.body || jsonb_build_object('_evidence',s.body,'_provider',s.provider) END AS body FROM captured_items c
                LEFT JOIN source_records s USING(response_id,ordinal) ORDER BY c.response_id,c.ordinal""")))
            lines(archive,"marks.jsonl",db.execute("SELECT * FROM marks ORDER BY post_id"))
            lines(archive,"exclusions.jsonl",db.execute("SELECT post_id FROM exclusions ORDER BY post_id"))
            lines(archive,"relations.jsonl",db.execute("SELECT source_post_id,target_post_id,relation_type FROM post_relations ORDER BY source_post_id,target_post_id"))
            lines(archive,"rules.jsonl",db.execute("SELECT * FROM media_rules ORDER BY user_id,sha256"))
            records=db.execute("""SELECT pv.post_id,pv.content_sha256,s.slot_index,v.object_sha256 sha FROM post_versions pv
             JOIN media_slots s ON s.post_version_id=pv.version_id JOIN media_variants v USING(slot_id)
             WHERE v.state='verified' ORDER BY pv.post_id,pv.version_id,s.slot_index""")
            lines(archive,"media.jsonl",records)
            lines(archive,"profiles.jsonl",db.execute("""SELECT user_id,role,a.source_url,v.object_sha256 sha FROM profile_assets a
                  JOIN media_variants v USING(slot_id) WHERE v.state='verified'"""))
            objects=db.execute("""SELECT DISTINCT ON (o.sha256) r.*,o.size_bytes FROM objects o JOIN object_replicas r ON r.object_sha256=o.sha256
             WHERE r.state='verified' AND NOT r.retired AND EXISTS(SELECT 1 FROM media_variants v WHERE v.object_sha256=o.sha256)
             ORDER BY o.sha256,r.replica_id""")
            manifest={"format":1,"objects":{},"metadata":{}}
            for r in objects:
                sha=r["object_sha256"]
                total=0
                checksum=hashlib.sha256()
                with contextlib.closing(open_object(r)) as src,archive.open("objects/"+sha,"w",force_zip64=True) as dst:
                    for chunk in iter(lambda:src.read(CHUNK),b""):
                        checksum.update(chunk)
                        total+=len(chunk)
                        dst.write(chunk)
                if checksum.hexdigest()!=sha or total!=r["size_bytes"]:
                    raise ValueError("Stored media failed backup verification")
                manifest["objects"][sha]=total
            for name in ("posts","marks","rules","exclusions","media","profiles","relations"):
                with archive.open(name+".jsonl") as stream:
                    manifest["metadata"][name]=hashlib.file_digest(stream,"sha256").hexdigest()
            archive.writestr("manifest.json",json.dumps(manifest))
        temp.flush()
        os.fsync(temp.fileno())
        os.link(temp.name,path)
    return {"objects":len(manifest["objects"])}


def restore_bundle(db,path,latest_journal):
    if not latest_journal.is_dir():
        raise ValueError("Supply the latest independent journal directory")
    guard(db)
    apply_journal(db,latest_journal)
    with zipfile.ZipFile(path) as archive:
        manifest=json.loads(archive.read("manifest.json"))
        if manifest.get("format")!=1 or len(set(archive.namelist()))!=len(archive.namelist()):
            raise ValueError("Invalid archive manifest")
        for name in ("posts","marks","rules","exclusions","media","profiles","relations"):
            with archive.open(name+".jsonl") as f:
                if hashlib.file_digest(f,"sha256").hexdigest()!=manifest["metadata"].get(name):
                    raise ValueError("Invalid backup metadata checksum")
        def records(name):
            with archive.open(name+".jsonl") as f:
                for line in f:
                    yield json.loads(line)
        for row in records("exclusions"):
            exclude(db,identifier(row["post_id"]))
        for row in records("rules"):
            db.execute("INSERT INTO users(user_id) VALUES (%s) ON CONFLICT DO NOTHING",(identifier(row["user_id"]),))
            db.execute("INSERT INTO media_rules VALUES (%s,%s) ON CONFLICT DO NOTHING",(row["user_id"],row["sha256"]))
        count=0
        for row in records("posts"):
            source=row.pop("_provider","restore")
            if source not in ("fxembed","twitterapi","restore"):
                raise ValueError("Invalid provider in archive")
            if "_evidence" in row:
                from .evidence import sanitize
                row["_evidence"]=sanitize(row["_evidence"])
            count+=ingest_page(db,{"posts":[row]},source)["saved"]
        for row in records("relations"):
            source,target=identifier(row["source_post_id"]),identifier(row["target_post_id"])
            if db.execute("SELECT 1 FROM exclusions WHERE post_id=%s",(source,)).fetchone():
                continue
            for pid in (source,target):
                db.execute("INSERT INTO posts(post_id) VALUES (%s) ON CONFLICT DO NOTHING",(pid,))
            db.execute("""INSERT INTO post_relations SELECT %s,%s,%s,response_id,now() FROM captured_items WHERE post_id IN (%s,%s)
                        ORDER BY response_id DESC LIMIT 1 ON CONFLICT DO NOTHING""",(source,target,row["relation_type"],source,target))
        for row in records("marks"):
            db.execute("UPDATE marks SET liked=%s,bookmarked=%s WHERE post_id=%s",(row["liked"],row["bookmarked"],row["post_id"]))
        with tempfile.TemporaryDirectory(prefix="xarchive-restore-") as temp:
            from itertools import chain
            for row in chain(records("media"),records("profiles")):
                if "post_id" in row and db.execute("SELECT 1 FROM exclusions WHERE post_id=%s",(row["post_id"],)).fetchone():
                    continue
                sha=row["sha"]
                if not isinstance(sha,str) or not re.fullmatch("[0-9a-f]{64}",sha) or sha not in manifest["objects"]:
                    raise ValueError("Missing media manifest entry")
                dest=Path(temp)/sha
                if not dest.exists():
                    info=archive.getinfo("objects/"+sha)
                    if info.file_size!=manifest["objects"][sha] or info.file_size>int(os.getenv("ARCHIVE_MAX_MEDIA_BYTES",512*1024*1024)):
                        raise ValueError("Invalid backup object size")
                    with archive.open(info) as src,dest.open("xb") as dst:
                        shutil.copyfileobj(src,dst,CHUNK)
                    with dest.open("rb") as src:
                        if hashlib.file_digest(src,"sha256").hexdigest()!=sha:
                            raise ValueError("Invalid backup object checksum")
                if "user_id" in row:
                    v=db.execute("SELECT variant_id FROM profile_assets a JOIN media_variants USING(slot_id) WHERE user_id=%s AND role=%s AND a.source_url=%s",
                                 (row["user_id"],row["role"],row["source_url"])).fetchone()
                    if not v:
                        continue
                else:
                    v=db.execute("""SELECT variant_id FROM post_versions JOIN media_slots ON post_version_id=version_id JOIN media_variants USING(slot_id)
                    WHERE post_id=%s AND content_sha256=%s AND slot_index=%s""",(row["post_id"],row["content_sha256"],row["slot_index"])).fetchone()
                if not v:
                    raise ValueError("Unable to match restored media slot")
                publish_file(db,v["variant_id"],dest,restore_verified=True)
                db.execute("UPDATE jobs SET state='succeeded',lease_owner=NULL,lease_until=NULL WHERE media_variant_id=%s",(v["variant_id"],))
    return {"recordSnapshots":count}

