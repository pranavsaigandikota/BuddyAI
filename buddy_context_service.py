"""GPU-independent local workflow service for review, testing and development."""
from contextlib import asynccontextmanager
import os
from pathlib import Path
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from buddy_context_api import build_context_router
from buddy_context_store import ContextStore
from buddy_context_workflow import ContextWorkflow
from buddy_desktop_context import DesktopCollector,restore_workspace


def create_app(path=None,capture=True):
    root=Path(__file__).resolve().parent
    collector=DesktopCollector()
    runtime=ContextWorkflow(ContextStore(path or root/'memory/context.db'),restore_workspace)
    @asynccontextmanager
    async def lifespan(app):
        if capture:collector.start()
        yield
        collector.stopped.set()
    app=FastAPI(title='Buddy local context',lifespan=lifespan)
    router,_=build_context_router(runtime,collector)
    app.include_router(router)
    @app.get('/health')
    def health():return {'status':'ok','capture':capture,'model_inference':False}
    return app


if __name__=='__main__':
    import uvicorn
    uvicorn.run(create_app(),host='127.0.0.1',port=8005)
