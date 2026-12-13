"""Bounded context→clarification→proposal→verified action workflow."""
from datetime import datetime, timedelta
from hashlib import sha256
import json
import re
import threading
from zoneinfo import ZoneInfo

from buddy_context import resolve_context


def parse_due(text, now):
    """Parse a deliberately small date grammar; never invent a time or AM/PM."""
    text=text.lower(); day=None
    if 'tomorrow' in text: day=(now+timedelta(days=1)).date()
    elif 'today' in text: day=now.date()
    else:
        match=re.search(r'\b(20\d\d-\d\d-\d\d)\b',text)
        if match: day=datetime.fromisoformat(match[1]).date()
    match=re.search(r'\b(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b',text)
    if match:
        hour,minute=int(match[1]),int(match[2] or 0)
        if not 1<=hour<=12 or not 0<=minute<=59: return None,'What valid time should I use?'
        hour=hour%12+(12 if match[3]=='pm' else 0)
    else:
        match=re.search(r'\bat\s+(\d{1,2}):(\d{2})\b',text)
        if not match: return None,'What date and time should I remind you?' if day is None else f'What time on {day.isoformat()}? Please include AM or PM.'
        hour,minute=map(int,match.groups())
        if hour>23 or minute>59:return None,'What valid time should I use?'
    if day is None: return None,'What date should I use? Say today, tomorrow, or YYYY-MM-DD.'
    due=datetime.combine(day,datetime.min.time(),tzinfo=now.tzinfo).replace(hour=hour,minute=minute)
    roundtrip=due.astimezone(ZoneInfo('UTC')).astimezone(now.tzinfo)
    if roundtrip.replace(tzinfo=None)!=due.replace(tzinfo=None) or due.utcoffset()!=due.replace(fold=1).utcoffset():
        return None,'That local time is ambiguous or skipped by daylight saving. Choose a different time.'
    if due<=now:return None,'That time has passed. What future date and time should I use?'
    return due.isoformat(),None


def context_budget(items, max_items=3, max_chars=3500):
    """Budget selected text first; report character counts, never guessed token counts."""
    result=[];remaining=max_chars
    for item in sorted(items,key=lambda i: not i.get('selected'))[:max_items]:
        if remaining<=0:break
        record={key:item.get(key) for key in ('id','kind','source','project','captured_at','revision')}
        record['text']=str(item.get('text',''))[:min(1800,remaining)]
        remaining-=len(record['text']);result.append(record)
    return result,{'items':len(result),'characters':max_chars-remaining,'max_characters':max_chars}


class ContextWorkflow:
    def __init__(self,store,restore,zone='America/New_York'):
        self.store=store;self.restore=restore;self.zone=ZoneInfo(zone)
        self.pending=None;self.lock=threading.RLock()

    def workspace(self,snapshot):
        value=snapshot.get('workspace') or {'windows':[],'captured_by':'manual','project':snapshot.get('project')}
        value=dict(value);value.setdefault('project',snapshot.get('project'))
        value['id']=sha256(json.dumps(value,sort_keys=True).encode()).hexdigest()[:32]
        try:return self.store.get_workspace(value['id'])
        except KeyError:return self.store.save_workspace(value)

    def handle(self,text,snapshot,previous=None,now=None):
        with self.lock:return self._handle(text,snapshot,previous,now or datetime.now(self.zone))

    def _handle(self,text,snapshot,previous,now):
        original=text; lower=text.lower()
        if self.pending and lower.strip() in ('cancel','never mind','nevermind','forget it'):
            self.pending=None
            return {'reply':'Cancelled that context request.','decision':'cancelled'}
        recall=bool(re.search(r'\b(show|recall|remember|restore)\b.*\b(debugging|workspace|session|working on)\b',lower))
        restore=bool(re.search(r'\b(restore|put me back|back where i was)\b',lower))
        reminder=bool(re.search(r'\bremind me\b',lower))
        if self.pending and (reminder or recall or restore): self.pending=None
        if self.pending:
            state=self.pending;text=state['request']+' '+text;snapshot=state['snapshot'];previous=state.get('previous')
            reminder=state['reminder'];recall=state['recall'];restore=state['restore']
            if re.search(r'\b(second|first|1|2)\b',lower) and len(snapshot.get('items',[]))>=2:
                selected=1 if re.search(r'\b(second|2)\b',lower) else 0
                snapshot={**snapshot,'items':[{**item,'selected':index==selected,'active':index==selected} for index,item in enumerate(snapshot['items'])]}
        if not (reminder or recall or restore):return None
        project=snapshot.get('project') or None
        query=re.sub(r'\b(show|me|what|i|was|debugging|working|on|yesterday|recall|restore|workspace|session|the|remind|about|this|tomorrow)\b',' ',text.lower()).strip()
        memories=self.store.search(query,project=project) if recall else []
        if recall and not memories:memories=self.store.search('',project=project)
        if restore and not reminder:
            workspace=self.store.latest_workspace(project=project)
            if not workspace:return {'reply':'I have no saved workspace for that project yet. Capture one first.','decision':'unavailable'}
            action=self.store.propose_restore(workspace)
            self.pending=None
            return {'reply':'Review the saved windows, then confirm restoration.','decision':'proposed','action':action}
        resolution=resolve_context(text,snapshot,memories=memories,now=now)
        if resolution['decision']!='resolved':
            self.pending={'request':text,'snapshot':snapshot,'previous':previous,'reminder':reminder,'recall':recall,'restore':restore}
            return {'reply':resolution.get('question') or 'Which item do you mean? Select the text or add a context card.','decision':resolution['decision'],'resolution':resolution}
        evidence=resolution['evidence']
        if reminder:
            due,question=parse_due(text,now)
            if question:
                self.pending={'request':text,'snapshot':snapshot,'previous':previous,'reminder':True,'recall':recall,'restore':restore}
                return {'reply':question,'decision':'clarify','resolution':resolution}
            workspace=self.workspace(snapshot)
            if restore:
                if previous:
                    prior=self.workspace(previous)
                    workspace={**workspace,'restore_after':prior['id']}
                else:
                    prior=self.store.latest_workspace(project=project,before=workspace['captured_at'])
                    if prior:workspace={**workspace,'restore_after':prior['id']}
            title=evidence[0]['text'].strip()[:240]
            key=sha256(json.dumps({'evidence':resolution['selected_ids'],'due':due,'workspace':workspace['id']},sort_keys=True).encode()).hexdigest()
            action=self.store.propose_reminder(title,due,evidence,project=project,workspace=workspace,idempotency_key=key)
            self.pending=None
            reply=f'I found: {title[:100]}. Review the reminder for {due}, then confirm.'
            if restore and not workspace.get('restore_after'):reply+=' I have no previous workspace saved, so only the reminder is proposed.'
            return {'reply':reply,'decision':'proposed','resolution':resolution,'action':action}
        self.pending=None
        return {'reply':'Here is the saved context: '+evidence[0]['text'][:1400], 'decision':'resolved','resolution':resolution,'memories':memories}

    def confirm(self,action_id):
        with self.lock:
            previous=self.store.get_action(action_id)
            action=self.store.confirm_action(action_id)
            if action['kind']=='restore' and action['status']=='approved':
                return self.store.record_restore_result(action_id,self.restore(action['workspace']))
            if action['kind']=='reminder' and action['status']=='verified' and previous['status']!='verified':
                for evidence in action['evidence']:
                    record={**evidence,'kind':evidence.get('kind','memory'),'workspace_id':action.get('workspace',{}).get('id')}
                    record['id']=sha256((action_id+str(record.get('id'))).encode()).hexdigest()[:32]
                    self.store.save_memory(record)
            return action
