"""Static evidence for MCP facts. Never import or execute candidate files."""
import ast
import json
import re
import tomllib


def normalize(name):
    return re.sub(r"[ _-]+", "_", name.strip().casefold())


def unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON keys")
    return result


def verify(path, args):
    text = path.read_text(encoding="utf-8")
    quote = args["quote"]
    if not quote.strip() or quote not in text:
        raise ValueError("Quote must match the source verbatim")
    predicate = normalize(args["predicate"])
    target = normalize(args["subject"]) if predicate in {"uses", "is"} else predicate
    suffix = path.suffix.lower()
    try:
        if suffix == ".py":
            tree = ast.parse(text)
            for n in ast.walk(tree):
                if isinstance(n, ast.alias):
                    name = n.asname or n.name.split(".")[0]
                elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
                                    ast.ExceptHandler, ast.MatchAs, ast.MatchStar)):
                    name = n.name
                else:
                    continue
                if name == "*" or (name and normalize(name) == target):
                    raise ValueError("Ambiguous binding for claimed key")
            writes = [n for n in ast.walk(tree) if isinstance(n, ast.Name)
                      and isinstance(n.ctx, (ast.Store, ast.Del)) and normalize(n.id) == target]
            if len(writes) != 1:
                raise ValueError("Expected one unambiguous assignment to the claimed key")
            node = next((n for n in tree.body if
                         (isinstance(n, ast.Assign) and n.targets == writes) or
                         (isinstance(n, ast.AnnAssign) and n.target is writes[0])), None)
            if node is None or not isinstance(node.value, ast.Constant):
                raise ValueError("Expected a module-level scalar literal assignment")
            segment = ast.get_source_segment(text, node)
            start = sum(map(len, text.splitlines(keepends=True)[:node.lineno-1]))
            start += len(text.splitlines()[node.lineno-1].encode()[:node.col_offset].decode())
            if not any(text.startswith(quote, start-i) for i in range(len(quote))
                       if i <= start and quote.startswith(segment, i)):
                raise ValueError("Quote must cover the actual assignment")
            value = node.value.value
        elif suffix in {".json", ".toml"}:
            if suffix == ".json":
                data = json.loads(text, object_pairs_hook=unique)
                cited = json.loads("{" + quote.strip().removesuffix(",") + "}", object_pairs_hook=unique)
            else:
                data = tomllib.loads(text)
                cited = tomllib.loads(quote)
            if not isinstance(data, dict):
                raise ValueError("Expected a configuration object")
            keys = [k for k in data if normalize(k) == target]
            if len(keys) != 1 or list(cited) != keys:
                raise ValueError("Quote one matching top-level key and value")
            value = data[keys[0]]
            if type(value) is not type(cited[keys[0]]) or value != cited[keys[0]]:
                raise ValueError("Quoted value differs from the configured value")
        else:
            raise ValueError("Supported MCP fact sources are .py, .json and .toml")
    except (SyntaxError, RecursionError) as exc:
        raise ValueError("Cannot parse source safely") from exc
    if type(value) not in (str, int, float, bool) or str(value).casefold() != args["value"].casefold():
        raise ValueError("Claim differs from the assigned scalar value")
