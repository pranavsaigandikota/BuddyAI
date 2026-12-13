"""Loopback-only context workflow API; previews never execute actions."""
from datetime import datetime, timezone
import hashlib
import time
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from buddy_context_workflow import context_budget


class Preview(BaseModel):
    request: str = Field(min_length=1,max_length=4000)
    snapshot: dict | None = None


class ContextCard(BaseModel):
    text: str = Field(min_length=1,max_length=6000)
    kind: str = 'selection'
    source: str = Field(min_length=1,max_length=500)
    project: str | None = None


def build_context_router(runtime,collector,emit=lambda message:None):
    router=APIRouter(prefix='/api/context')
    manual={'snapshot':None}

    def snapshot():
        value=manual['snapshot']
        if value and time.time()-value['_set_at']<300:return value
        return collector.current()

    @router.get('/status')
    def status():
        value=snapshot();evidence,budget=context_budget(value.get('items',[]))
        return {'enabled':collector.enabled,'availability':value.get('availability'),'project':value.get('project'),'evidence':evidence,'budget':budget,'reminders':runtime.store.list_reminders()}

    @router.post('/capture')
    def card(body:ContextCard):
        if body.kind not in ('selection','terminal','browser','camera'):raise HTTPException(400,'Unknown context kind')
        at=datetime.now(timezone.utc).isoformat()
        manual['snapshot']={'project':body.project,'_set_at':time.time(),'availability':'manual',
            'items':[{'id':hashlib.sha256((body.source+body.text).encode()).hexdigest()[:20],'text':body.text,'source':body.source,'project':body.project,
                      'kind':body.kind,'captured_at':at,'revision':1,'active':True,'selected':True}]}
        return status()

    @router.delete('/capture')
    def clear():manual['snapshot']=None;return {'cleared':True}

    @router.post('/preview')
    def preview(body:Preview):
        value=runtime.handle(body.request,body.snapshot or snapshot(),collector.previous())
        return value or {'decision':'not_context_workflow','reply':'Use a contextual reminder or recall request.'}

    @router.post('/workspace')
    def workspace():return runtime.workspace(snapshot())

    @router.post('/actions/{action_id}/confirm')
    def confirm(action_id:str):
        try:
            action=runtime.confirm(action_id)
            next_action=None
            prior=action.get('workspace',{}).get('restore_after') if action.get('workspace') else None
            if action['kind']=='reminder' and prior:
                next_action=runtime.store.propose_restore(runtime.store.get_workspace(prior),idempotency_key='restore-after:'+action['id'])
            result={'action':action,'next_action':next_action}
            emit({'type':'context_receipt',**result})
            return result
        except KeyError:raise HTTPException(404,'Unknown action')
        except (ValueError,TypeError) as exc:raise HTTPException(409,str(exc))

    @router.post('/actions/{action_id}/reject')
    def reject(action_id:str):
        try:return runtime.store.reject_action(action_id)
        except KeyError:raise HTTPException(404,'Unknown action')
        except ValueError as exc:raise HTTPException(409,str(exc))

    @router.delete('/memories/{memory_id}')
    def delete(memory_id:str):return {'deleted':runtime.store.delete_memory(memory_id)}

    return router,snapshot
