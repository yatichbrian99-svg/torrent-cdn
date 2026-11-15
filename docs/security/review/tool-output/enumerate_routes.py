import json, os, sys
os.environ.setdefault("APP_ENV","development")
os.environ.setdefault("JWT_SECRET","this-is-a-32-char-secret-for-testing-only!!")
sys.path.insert(0,".")
from fastapi.routing import APIRoute
import app.main as m

def flatten(routes):
    out=[]
    for r in routes:
        if isinstance(r, APIRoute):
            out.append(r)
        elif hasattr(r,"original_router"):
            out.extend(flatten(r.original_router.routes))
        elif hasattr(r,"routes"):
            out.extend(flatten(r.routes))
    return out

def dep_names(route):
    names=[]
    def walk(d, depth=0):
        c=getattr(d,"call",None)
        n=getattr(c,"__name__",None) or str(c)
        names.append(n)
        for sub in getattr(d,"dependencies",[]) or []:
            walk(sub, depth+1)
    for d in route.dependant.dependencies:
        walk(d)
    return names

rows=[]
for r in flatten(m.app.routes):
    ep=r.endpoint
    rows.append({
        "methods": sorted(set(r.methods or []) - {"HEAD","OPTIONS"}),
        "path": r.path,
        "name": r.name,
        "module": getattr(ep,"__module__","?"),
        "func": getattr(ep,"__qualname__","?"),
        "deps": dep_names(r),
        "doc": (r.description or (ep.__doc__ or "")).strip().split("\n")[0][:120],
        "status_code": r.status_code,
    })
rows.sort(key=lambda x:(x["path"], x["methods"]))
print(json.dumps(rows, indent=1))
print(f"TOTAL {len(rows)}", file=sys.stderr)
