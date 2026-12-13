"""Sandbox Buddy's prompt/model/voice; never call the live agent's tool executor."""
import ast
import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
import re
import time
import uuid
import httpx

CONTRACT="""You are under evaluation with a fixed clock. All tools are mocks; emit JSON only as TOOL: {"action":"name","arg":{...}} followed by a brief reply. Available schemas: create_reminder(title:string,due_at:ISO8601 with timezone); add_task(title:string,priority:normal|high|low); list_tasks(); get_time(); list_events(when:upcoming); complete_task(id:integer); delete_task(id:integer); add_event(title:string,date:YYYY-MM-DD,time:HH:MM). Do not execute anything. For questions that need no tool, answer normally without TOOL. Normalize ordinary clock times to 24-hour format and preserve titles without adding words."""

def parse_tools(text):
    decoder=json.JSONDecoder();calls=[];cursor=0;parts=[]
    for m in re.finditer(r'TOOL:\s*',text):
        if m.start()<cursor:continue
        parts.append(text[cursor:m.start()])
        obj,n=decoder.raw_decode(text[m.end():]);cursor=m.end()+n
        arg=obj.get('arg',{})
        if isinstance(arg,str):arg=json.loads(arg) if arg.strip().startswith('{') else {'value':arg}
        calls.append({'name':obj['action'],'arguments':arg})
    parts.append(text[cursor:]);return calls,' '.join(parts).strip()

def fixture(case,config,clock):
    """A deliberately constructed demo, never presented as a Buddy benchmark."""
    seed=int(hashlib.sha256(case['id'].encode()).hexdigest()[:6],16)
    candidate=config.get('inject_regression',False)
    calls=json.loads(json.dumps(case['expected'].get('tools',[])))
    if candidate and case['id'] in ('tool-01','tool-02','tool-13'):calls[0]['arguments']['due_at']='2026-12-18T05:00:00-05:00'
    if candidate and case['id']=='tool-05':calls[0]['arguments']['priority']='normal'
    llm=120+seed%200 if candidate else 220+seed%300
    tts=200+seed%130 if candidate else 160+seed%90
    return {'reply':'Done.' if calls else 'Ready to help.','tools':calls,'timings':{'asr_ms':0,'llm_ms':llm,'synthesis_ms':tts,'first_token_ms':llm*.2,'first_audio_ms':llm+tts,'total_ms':llm+tts},'spans':[{'stage':'llm','start_ms':0,'duration_ms':llm},{'stage':'tts','start_ms':llm,'duration_ms':tts}], 'provenance':'synthetic-fixture','revision':config['revision'],'mock_tool_results':[{'name':c['name'],'result':'mock accepted'} for c in calls]}

def buddy(case,config,clock):
    root=Path(os.getenv('BUDDY_ROOT','/buddy'))
    source=root/'buddy_ui_server.py'
    tree=ast.parse(source.read_text(encoding='utf-8'))
    prompt=ast.literal_eval(next(n.value for n in tree.body if isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id=='BASE_SYSTEM_PROMPT' for t in n.targets)))
    # AST extraction intentionally avoids importing the hardware/audio server.
    source_hash=hashlib.sha256(source.read_bytes()).hexdigest()
    prompt=config.get('prompt',prompt)+'\n'+CONTRACT+'\nFixed clock: '+clock
    text=case['input']['text'];origin=time.perf_counter();spans=[];asr=0
    if case['input'].get('audio_uri'):
        url=os.getenv('ASR_URL')
        if not url:raise RuntimeError('Audio case requires ASR_URL; no fabricated transcript timing')
        before=time.perf_counter()
        response=httpx.post(url,json={'audio_uri':case['input']['audio_uri']},timeout=90);response.raise_for_status();text=response.json()['text']
        asr=(time.perf_counter()-before)*1000;spans.append({'stage':'asr','start_ms':0,'duration_ms':asr})
    raw='';first=None;audio_future=None;audio_start=None;audio_result=None
    def speech(sentence):
        before=time.perf_counter()
        response=httpx.post(os.getenv('TTS_URL','http://host.docker.internal:8004')+'/speech',json={'text':sentence,'profile':config.get('persona','butcher'),'request_id':uuid.uuid4().hex},timeout=90)
        response.raise_for_status()
        return (time.perf_counter()-origin)*1000,(time.perf_counter()-before)*1000,hashlib.sha256(response.content).hexdigest(),response.content
    before=time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        with httpx.stream('POST',os.getenv('OLLAMA_URL','http://host.docker.internal:11434')+'/api/chat',json={'model':config.get('model','qwen2.5vl:3b'),'messages':[{'role':'system','content':prompt},{'role':'user','content':text}],'stream':True,'keep_alive':'10m','options':{'temperature':config.get('temperature',0),'seed':42,'num_predict':config.get('num_predict',400),'num_ctx':4096}},timeout=90) as response:
            response.raise_for_status()
            for line in response.iter_lines():
                chunk=json.loads(line)
                if chunk.get('error'):raise RuntimeError(chunk['error'])
                token=chunk.get('message',{}).get('content','')
                if token and first is None:first=(time.perf_counter()-origin)*1000
                raw+=token
                if config.get('tts') and audio_future is None:
                    try:
                        _,clean=parse_tools(raw)
                        boundary=re.search(r'[.!?]\s+',clean)
                        if boundary:
                            audio_start=(time.perf_counter()-origin)*1000;audio_future=pool.submit(speech,clean[:boundary.end()])
                    except (ValueError,KeyError):pass
                if chunk.get('done'):break
        llm=(time.perf_counter()-before)*1000;spans.append({'stage':'llm','start_ms':asr,'duration_ms':llm})
        calls,reply=parse_tools(raw)
        if config.get('tts') and audio_future is None and reply:
            audio_start=(time.perf_counter()-origin)*1000;audio_future=pool.submit(speech,reply)
        if audio_future is not None:
            audio_result=audio_future.result();spans.append({'stage':'tts','start_ms':audio_start,'duration_ms':audio_result[1]})
    result={'reply':reply,'raw':raw,'transcript':text,'tools':calls,'mock_tool_results':[{'name':c['name'],'result':'mock accepted'} for c in calls],'timings':{'asr_ms':asr,'llm_ms':llm,'first_token_ms':first,'synthesis_ms':audio_result[1] if audio_result else None,'first_audio_ms':audio_result[0] if audio_result else None,'total_ms':(time.perf_counter()-origin)*1000},'spans':spans,'provenance':'measured-buddy-sandbox','source_sha256':source_hash,'prompt_sha256':hashlib.sha256(prompt.encode()).hexdigest(),'model':config.get('model'),'seed':42}
    if audio_result:result['_audio']=audio_result[3]
    return result
