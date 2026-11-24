"""Execute the first N code cells of a notebook in one namespace: python run_notebook.py NOTEBOOK N"""
import json
import sys

nb = json.load(open(sys.argv[1]))
stop = int(sys.argv[2]) if len(sys.argv) > 2 else 10**6
g = {"__name__": "__main__"}
code = [c for c in nb["cells"] if c["cell_type"] == "code"]
for c in code[:stop]:
    exec("".join(c["source"]), g)
print("ran", min(stop, len(code)), "code cells")
