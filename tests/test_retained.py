import hashlib
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

from contextstitch.hybrid import handle, Project


def check(repo, body):
    startup = handle(repo, None, dict(session_id="replay", hook_event_name="SessionStart"))
    context = startup["hookSpecificOutput"]["additionalContext"]
    request = dict(id=1, jsonrpc="2.0", method="tools/call",
                   params=dict(name="recall", arguments={"focus":"project requirements"}))
    proc = subprocess.run([sys.executable,"-I","-m","contextstitch.mcp_server","--repo",str(repo)],
                          input=json.dumps(request)+"\n",capture_output=True,text=True,timeout=15,check=True)
    result = json.loads(proc.stdout)["result"]["content"][0]["text"]
    for text in (context, result):
        section = text.split("## Explicitly retained user requirements")[1]
        assert json.loads(section.splitlines()[1])["text"] == body
    with sqlite3.connect(repo/".contextstitch/cs.db-lifecycle.sqlite3") as con:
        rows = con.execute("SELECT channel,records FROM recall_outputs ORDER BY id DESC LIMIT 2").fetchall()
        assert [r[0] for r in rows] == ["mcp","startup"]
        assert all(json.loads(r[1])[0]["sha256"] == hashlib.sha256(body.encode()).hexdigest() for r in rows)


def test_retention():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        Project.create(root).close()
        handle(root,None,dict(session_id="first",hook_event_name="UserPromptSubmit",
                              prompt="unrelated <retain>Keep this requirement</retain>"))
        for i in range(8):
            handle(root,None,dict(session_id=str(i),hook_event_name="Stop",
                                  last_assistant_message=f"<handoff>Other {i}</handoff>"))
        check(root,"Keep this requirement")


if __name__ == "__main__":
    test_retention()
    if len(sys.argv)>1:
        count = misses = 0
        for path in sorted(Path(sys.argv[1]).glob("trial-*/report.json")):
            data = json.loads(path.read_text())
            with tempfile.TemporaryDirectory() as tmp:
                repo = shutil.copytree(path.parent/"cs/memory",Path(tmp)/"copy")
                check(repo,json.dumps(data["expected"]))
            count += 1
            misses += any(r.get("score")=="unknown" and r["arm"]=="cs" for r in data["runs"])
        print("Replayed",count,"including",misses,"previous misses")
    print("PASS")
