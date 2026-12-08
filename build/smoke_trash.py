#!/usr/bin/env python3
"""Exercise the packaged Trash RPC and timer using synthetic isolated data only.

Native Trash moves are followed by recovery into the evidence directory. No device,
model, microphone, cloud, user profile or real conversation is used. Every home is a new
folder under the printed root, never the real home, and each environment passes
``build/run_scratch.py``'s checks before the core starts (exit 2 on a refusal), which set
``HF_HUB_CACHE`` beside the home when it is unset.

The packaged core must report this checkout's version (``escuchito_core.__version__``,
the one source MIG-5 asks for): ``1.0.0-dev`` before L26, ``1.0.0`` after.

    python3 build/smoke_trash.py --core <the frozen core's escuchito-core>
"""
from pathlib import Path
from datetime import datetime, timedelta, timezone
import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_scratch  # build/run_scratch.py, PD-5's outer layer
import escuchito_core
from escuchito_core.db import open_db
from escuchito_core.rpc.client import RpcClient
from escuchito_core import review

IDS = (1, 2, 3)


def seed(root, *, days, aged=False):
    state, vault = root / "state", root / "vault"
    (state / "library").mkdir(parents=True)
    (state / "audio").mkdir()
    vault.mkdir()
    (state / "settings.json").write_text(json.dumps({"source":"mic", "standby_enabled":False,
        "consent_accepted":False, "onboarding_complete":True,
        "deleted_retention_days":days, "transcripts_dir":str(vault)}))
    conn = open_db(state / "escuchito.sqlite3")
    now = datetime.now(timezone.utc).isoformat()
    for ident in IDS:
        transcript = (vault if ident == 3 else state / "library") / f"synthetic-{ident}.md"
        transcript.write_text(f"Synthetic conversation {ident}. No real speech.\n")
        audio = state / "audio" / f"synthetic-{ident}.wav"
        audio.write_bytes(b"synthetic audio ownership test")
        conn.execute("INSERT INTO sessions(id,uuid,kind,status,started_at,created_at,updated_at,transcript_path) VALUES(?,?,?,?,?,?,?,?)",
            (ident, f"synthetic-trash-{ident}", "live", "published", now, now, now, str(transcript)))
        conn.execute("INSERT INTO segments(session_id,seq,source,status,started_at,start_reason,media_path) VALUES(?,?,?,?,?,?,?)",
            (ident,0,"mic","transcribed",now,"user",str(audio)))
        if aged:
            review.update(conn, ident, {"deleted":True,"deleted_at":(datetime.now(timezone.utc)-timedelta(days=31)).isoformat()})
    conn.close()
    shutil.copytree(state,root/"preserved-before")
    shutil.copytree(vault,root/"vault-before")
    return state,vault


def trashed(state):
    """The recordings the store records as moved to the Trash, read without writing."""
    with sqlite3.connect((state / "escuchito.sqlite3").as_uri() + "?mode=ro", uri=True) as conn:
        return {ident for ident in IDS if review.metadata(conn, ident).get("trashed_at")}


def run(core, root, *, automatic=False):
    state,vault=seed(root,days=30 if automatic else 0,aged=automatic)
    # HF_HUB_CACHE checked, or set beside the home: never the real shared cache
    env=run_scratch.scratch_env({**os.environ,"ESCUCHITO_HOME":str(state),"ESCUCHITO_TRANSCRIPTS_DIR":str(vault)})
    with (root/"core.log").open("w") as log:
        proc=subprocess.Popen([str(core),"app"],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=log,env=env)
        client=RpcClient.over_process(proc)
        try:
            version=client.call("ping")["version"]
            assert version==escuchito_core.__version__,(version,escuchito_core.__version__)
            if automatic:
                deadline=time.monotonic()+20
                while trashed(state)!=set(IDS) and time.monotonic()<deadline:
                    time.sleep(.2)
            else:
                assert client.call("settings.get")["deleted_retention_days"]==0
                result=client.call("transcripts.batch",{"ids":[1,404],"action":"delete"})
                assert (result["succeeded"],result["failed"])==(1,1),result
                result=client.call("transcripts.batch",{"ids":[2,3],"action":"delete"})
                assert result["succeeded"]==2,result
                assert (state/"library/synthetic-1.md").exists()
                result=client.call("transcripts.empty_deleted",{},timeout=120)
                assert result=={"trashed":3,"failed":0,"errors":[],"preserved_external":1},result
            assert trashed(state)==set(IDS),trashed(state)
            assert (vault/"synthetic-3.md").is_file()
        finally:
            client.close(); client.join(10)
            proc.wait(timeout=20)
            assert proc.returncode==0
    conn=open_db(state/"escuchito.sqlite3")
    assert conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]==3
    assert conn.execute("SELECT COUNT(*) FROM segments").fetchone()[0]==3
    recovered=root/"recovered-from-trash";recovered.mkdir()
    moved=[]
    for ident in IDS:
        data=review.metadata(conn,ident)
        assert data["trashed_at"]
        for item in data["trash_plan"]["files"]:
            source=Path(item["trash_path"])
            assert source.is_file() and not Path(item["path"]).exists()
            target=recovered/(str(len(moved))+"-"+Path(item["path"]).name)
            shutil.move(source,target)
            moved.append(str(target))
    conn.close()
    assert len(moved)==5
    return {"automatic":automatic,"files_moved_and_recovered":len(moved),"vault_preserved":True,"identity_preserved":True}


def main():
    parser=argparse.ArgumentParser();parser.add_argument("--core",type=Path,required=True);args=parser.parse_args()
    root=Path(tempfile.mkdtemp(prefix="escuchito-packaged-trash-",dir="/private/tmp"))
    try:
        results=[run(args.core,root/"manual"),run(args.core,root/"automatic",automatic=True)]
    except run_scratch.Refused as exc:
        print(json.dumps({"passed":False,"root":str(root),"error":f"refused: {exc}"}))
        sys.exit(2)
    report={"passed":True,"root":str(root),"version":escuchito_core.__version__,"checks":results}
    (root/"result.json").write_text(json.dumps(report,indent=2)+"\n")
    print(json.dumps(report))

if __name__=="__main__": main()
