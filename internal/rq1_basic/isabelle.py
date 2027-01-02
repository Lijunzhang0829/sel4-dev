import base64, json, subprocess
from pathlib import Path
HERE = Path(__file__).resolve().parent

def isabelle(stage, ordered, full=True):
    if full:
        goals = json.loads((stage/'task/benchmark.json').read_bytes())['contracts']
        if {r['id'] for r, _ in ordered} != {g['id'] for g in goals}:
            raise ValueError('incomplete submission')
    name=json.loads((stage/'task/profile.json').read_bytes())['name']
    data=json.dumps({r['id']:item for r,item in ordered}).encode()
    script='set -eo pipefail\necho '+base64.b64encode(data).decode()+' | base64 -d >files/batch.json\n'
    script+="""./pm check-batch files/batch.json |tee files/check
./pm accept "$(awk 'NR==1{print $1}' files/check)"
./pm status --limit 1
"""
    script += "./pm build --full\n" if full else "./pm build\n"
    return subprocess.run(['bash',HERE/'run.sh',name,stage,'cli'],input=script,text=True).returncode
