"""Regression checks for team sizing, resource limits, and non-overlapping tiling."""
import asyncio
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import swarm
from config import AGENT

async def main():
    tasks = [dict(id=f't{i}', kind='web', goal=f'Research item {i}') for i in range(6)]
    tasks += [dict(id='draft', kind='draft', goal='Combine findings', depends_on=[t['id'] for t in tasks]), dict(id='review', kind='review', goal='Check report', depends_on=['draft'])]
    class Client:
        async def chat(self, messages, **kw):
            assert 'up to 6 independent workers' in messages[0]['content']
            return {'content': json.dumps({'tasks': tasks})}
    team = swarm.Swarm.__new__(swarm.Swarm)
    team.client = Client()
    with patch.object(swarm.skills, 'plan_lines', return_value=''), patch.object(swarm.apps, 'plan_lines', return_value=''):
        plan = await team._plan('Compare six options and produce a checked report')
    assert len(plan) == 8 and len(plan[6].depends_on) == 6 and plan[7].depends_on == ['draft']
    for request, mode in [
        ("Take control of my screen and look up the weather", "auto"),
        ("Use my current browser to check the weather", "auto"),
        ("Open Notepad and type my notes", "desktop"),
    ]:
        routed = await team._plan(request, mode)
        assert len(routed) == 1 and routed[0].kind == "desktop" and routed[0].goal == request
    from actions_mcp import ActionEngine
    calls=[]
    engine=ActionEngine.__new__(ActionEngine)
    engine.agent=SimpleNamespace(start=lambda goal, **kw: calls.append((goal,kw)) or "started")
    assert await engine.computer_task({"goal":"Look up weather in my window", "mode":"desktop"}) == "started"
    assert calls[-1][1] == {"mode":"desktop"}
    gov = swarm.Governor()
    gov._t = time.monotonic(); gov._ram_gb = 16; gov._cpu = 10; gov._on_battery = False
    assert gov.limit('windows') == 6
    gov._cpu = 95
    assert gov.limit('windows') == 2
    gov._ram_gb = 1
    assert gov.limit('windows') == 1
    bounds=[]
    class CDP:
        async def send(self, cmd, args=None):
            if cmd == 'Browser.getWindowForTarget': return {'windowId': 1}
            if args and 'left' in args.get('bounds', {}): bounds.append(args['bounds'])
        async def detach(self): pass
    async def session(_): return CDP()
    page=SimpleNamespace(context=SimpleNamespace(new_cdp_session=session))
    import win32api
    with patch.object(win32api,'EnumDisplayMonitors',return_value=[(1,None,None)]), patch.object(win32api,'MonitorFromPoint',return_value=1), patch.object(win32api,'GetMonitorInfo',return_value={'Work':(0,0,1920,1080),'Flags':1}):
        for i in range(6): await swarm.BrowserHub._place(page,i,6)
    assert len(bounds)==6
    for i,a in enumerate(bounds):
        assert a['left']>=864 and a['top']+a['height']<=1080
        for b in bounds[i+1:]:
            assert a['left']+a['width']<=b['left'] or b['left']+b['width']<=a['left'] or a['top']+a['height']<=b['top'] or b['top']+b['height']<=a['top']
    print('PASS: explicit desktop routing and tool forwarding; six-worker plan with dependent writer/reviewer; load throttling; six distinct tiles preserving user workspace')

if __name__=='__main__': asyncio.run(main())
