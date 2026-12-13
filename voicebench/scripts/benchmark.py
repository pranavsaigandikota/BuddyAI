"""Export measured run data, never invented resume metrics."""
import argparse,json,time
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'worker'))
from evaluate import percentile
import httpx
p=argparse.ArgumentParser();p.add_argument('run_id');p.add_argument('--api',default='http://localhost:8080');p.add_argument('--output',default='benchmark-results/report.json');args=p.parse_args()
r=httpx.get(args.api+'/api/runs/'+args.run_id);r.raise_for_status();data=r.json();report={'run':data['run'],'variants':{}}
for variant in ['baseline','candidate']:
 rows=[x for x in data['results'] if x['variant']==variant and x['body']]
 report['variants'][variant]={'cases':len(rows),'pass_rate':sum(bool(x['body'].get('passed')) for x in rows)/len(rows) if rows else None,'provenance':sorted(set(x['body'].get('provenance','unknown') for x in rows)),'latency':{stage:{'p50':percentile([x['body'].get('timings',{}).get(stage) for x in rows],.5),'p95':percentile([x['body'].get('timings',{}).get(stage) for x in rows],.95)} for stage in ['asr_ms','llm_ms','synthesis_ms','first_audio_ms','total_ms']}}
path=Path(args.output);path.parent.mkdir(parents=True,exist_ok=True);path.write_text(json.dumps(report,indent=2));print(json.dumps(report,indent=2))
