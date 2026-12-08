import json
import subprocess
import sys
import tempfile
from pathlib import Path

from contextstitch.project import Project


def test_stdio():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        Project.create(root).close()
        (root / "store.py").write_text("storage = 'sqlite'\n")

        def run(*calls):
            requests = [("initialize", {"protocolVersion": "2025-06-18"}),
                        ("notifications/initialized", {}), ("tools/list", {})]
            requests.extend(("tools/call", {"name": n, "arguments": a}) for n, a in calls)
            data = "".join(json.dumps(dict(jsonrpc="2.0", method=m, params=a,
                                           **({} if i == 1 else {"id": i}))) + "\n"
                           for i, (m, a) in enumerate(requests))
            proc = subprocess.run([sys.executable, "-m", "contextstitch.mcp_server",
                                   "--repo", str(root)], input=data, text=True,
                                  stdout=subprocess.PIPE, check=True, timeout=15)
            rows = [json.loads(line) for line in proc.stdout.splitlines()]
            assert len(rows) == len(calls) + 2 and all("result" in r for r in rows), rows
            assert len(rows[1]["result"]["tools"]) == 6
            return [r["result"] for r in rows[2:]]

        fact = dict(subject="storage", predicate="uses", value="sqlite",
                    file="store.py", quote="storage = 'sqlite'")
        recall = ("recall", {"focus": "storage"})
        results = run(recall, ("remember", dict(fact, quote="storage = 'postgres'")),
                      ("remember", dict(fact, file="../outside")),
                      ("remember", fact), ("remember", fact),
                      ("handoff", {"summary": "Next verify migrations"}))
        assert [bool(r.get("isError")) for r in results] == [False, True, True, False, True, False], results
        text = run(recall)[0]["content"][0]["text"]
        assert "sqlite" in text and "Next verify migrations" in text, text


if __name__ == "__main__":
    test_stdio()
    print("PASS")
