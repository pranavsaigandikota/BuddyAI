import argparse
import json
import logging
import os
from pathlib import Path
import threading
import time
import uuid
import httpx
from adapters import buddy,fixture
from evaluate import grade

logging.basicConfig(level=logging.INFO,format='%(message)s')
API=os.getenv('API_URL','http://localhost:8080')
TOKEN=os.getenv('WORKER_TOKEN','')

def save_artifact(job_id,data):
    bucket=os.getenv('ARTIFACT_BUCKET')
    if bucket:
        import boto3
        key=f'runs/{job_id}/first-audio.wav';boto3.client('s3').put_object(Bucket=bucket,Key=key,Body=data,ContentType='audio/wav');return 's3://'+bucket+'/'+key
    path=Path(os.getenv('ARTIFACT_DIR','artifacts'))/job_id/'first-audio.wav';path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(data);return str(path)

def execute(client,job,crash_after_commit=False):
    stop=threading.Event()
    def heartbeat():
        while not stop.wait(20):
            try:
                r=client.post(f'/api/jobs/{job["id"]}/heartbeat',json={'lease_token':job['lease_token']});r.raise_for_status()
                if not r.json()['renewed']:break
            except Exception:logging.exception('heartbeat_failed')
    thread=threading.Thread(target=heartbeat,daemon=True);thread.start()
    started=time.perf_counter();p=job['payload'];case=p['case'];config=p['config']
    try:
        actual=(fixture if config['adapter']=='fixture' else buddy)(case,config,p['clock'])
        if '_audio' in actual:actual['audio_artifact']=save_artifact(job['id'],actual.pop('_audio'))
        result={**actual,**grade(case['expected'],actual),'expected':case['expected'],'input':case['input']}
    except Exception as exc:
        result={'passed':False,'errors':[f'{type(exc).__name__}: {exc}'],'timings':{'total_ms':(time.perf_counter()-started)*1000},'spans':[],'provenance':'adapter-error','expected':case['expected'],'input':case['input']}
    try:
        response=client.post(f'/api/jobs/{job["id"]}/result',json={'lease_token':job['lease_token'],'result':result});response.raise_for_status()
        logging.info(json.dumps({'event':'result_committed','job_id':job['id'],'passed':result['passed'],'duplicate':response.json().get('duplicate')}))
        if crash_after_commit:os._exit(23)
    finally:stop.set();thread.join(timeout=1)

def main():
    parser=argparse.ArgumentParser();parser.add_argument('--once',action='store_true');parser.add_argument('--crash-after-commit',action='store_true');args=parser.parse_args()
    queue_url=os.getenv('SQS_QUEUE_URL');sqs=None
    if queue_url:
        import boto3
        sqs=boto3.client('sqs')
    with httpx.Client(base_url=API,timeout=30,headers={'X-Worker-Token':TOKEN}) as client:
        while True:
            receipt=None;job_id=None
            if sqs:
                messages=sqs.receive_message(QueueUrl=queue_url,WaitTimeSeconds=20,MaxNumberOfMessages=1,VisibilityTimeout=180).get('Messages',[])
                if not messages:
                    if args.once:return
                    continue
                receipt=messages[0]['ReceiptHandle'];job_id=json.loads(messages[0]['Body'])['job_id']
            try:
                claim=client.post('/api/jobs/claim',json={'job_id':job_id});
                if claim.status_code==409:continue
                claim.raise_for_status();job=claim.json()
                if job:execute(client,job,args.crash_after_commit)
                if receipt:sqs.delete_message(QueueUrl=queue_url,ReceiptHandle=receipt)
                if not job and not sqs:time.sleep(.5)
            except Exception:logging.exception('delivery_failed');time.sleep(1)
            if args.once:return
if __name__=='__main__':main()
