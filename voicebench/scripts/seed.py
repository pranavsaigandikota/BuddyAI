"""Create a versioned suite and comparison run via the public API."""
import argparse,json
from pathlib import Path
import httpx
p=argparse.ArgumentParser();p.add_argument('--api',default='http://localhost:8080');p.add_argument('--config',default='configs/fixture.json');args=p.parse_args()
root=Path(__file__).resolve().parents[1]
with httpx.Client(base_url=args.api,timeout=30) as c:
 r=c.post('/api/suites',json=json.loads((root/'suites/buddy-v1.json').read_text()));r.raise_for_status();suite=r.json()['id']
 r=c.post('/api/runs',json={'suite_id':suite,'name':Path(args.config).stem+' comparison','configs':json.loads((root/args.config).read_text())});r.raise_for_status();print(json.dumps(r.json()))
