"""Read-only local foreground/selection context. Never execute captured text."""
from collections import deque
from datetime import datetime, timezone
import hashlib
import os
import re
import threading
import time


def timestamp(): return datetime.now(timezone.utc).isoformat()


def foreground_metadata():
    if os.name != 'nt': return None
    import ctypes
    from ctypes import wintypes
    api = ctypes.windll.user32
    api.GetForegroundWindow.restype = wintypes.HWND
    hwnd = api.GetForegroundWindow()
    if not hwnd: return None
    length = api.GetWindowTextLengthW(hwnd)
    title = ctypes.create_unicode_buffer(length + 1)
    api.GetWindowTextW(hwnd, title, length + 1)
    pid = wintypes.DWORD()
    api.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return {'hwnd':int(hwnd),'title':title.value,'pid':pid.value,'captured_by':'buddy-local'}


def classify_window(title):
    if re.search(r'chrome|edge|firefox|brave|browser',title,re.I): return 'browser'
    if re.search(r'terminal|powershell|cmd.exe|command prompt|visual studio code|vscode',title,re.I): return 'terminal'
    return 'selection'


def collect_snapshot():
    meta = foreground_metadata()
    if not meta: return {'items':[], 'captured_at':timestamp(), 'availability':'no-foreground'}
    # Buddy's own window is never useful evidence about the user's project.
    if re.search(r'buddy ai|codex|chatgpt|password|sign in|sign-in|1password|bitwarden',meta['title'],re.I):
        return {'items':[], 'captured_at':timestamp(),'availability':'excluded-window'}
    at = timestamp(); kind=classify_window(meta['title']); pieces=[]; selected=''; url=None
    try:
        import uiautomation as auto
        with auto.UIAutomationInitializerInThread():
            control = auto.ControlFromHandle(meta['hwnd'])
            for index,(node,depth) in enumerate(auto.WalkControl(control,includeTop=True,maxDepth=5)):
                if index > 100: break
                if node.IsPassword: continue
                try:
                    pattern=node.GetPattern(auto.PatternId.TextPattern)
                    if pattern:
                        ranges=pattern.GetSelection()
                        selection=' '.join(r.GetText(3000) for r in ranges).strip()
                        if selection: selected=selection
                        document=pattern.DocumentRange.GetText(6000).strip()
                        if document and document not in pieces: pieces.append(document)
                except Exception: pass
                if kind=='browser' and node.ControlTypeName=='EditControl':
                    try:
                        value=node.GetValuePattern().Value
                        if re.match(r'^https?://',value): url=value[:2000]
                    except Exception: pass
    except ImportError:
        pass
    except Exception:
        pass
    meta['url']=url
    text=selected or '\n'.join(pieces)[:8000]
    items=[]
    if text:
        # Separate independent error lines so two visible failures cause clarification.
        errors=[line.strip() for line in text.splitlines() if re.search(r'\b(?:error|exception|failed|traceback)\b',line,re.I)]
        snippets=errors[:6] if not selected and len(errors)>1 else [text]
        for snippet in snippets:
            ident=hashlib.sha256((str(meta['hwnd'])+snippet).encode()).hexdigest()[:20]
            items.append({'id':ident,'kind':'selection' if selected else kind,'text':snippet[:3000],
                'source':meta['title'],'captured_at':at,'revision':1,'active':True,'selected':bool(selected),
                'window':meta})
    elif kind=='browser' and url:
        items=[{'id':hashlib.sha256(url.encode()).hexdigest()[:20],'kind':'browser',
                'text':meta['title']+' '+url,'source':url,'captured_at':at,'revision':1,'active':True}]
    return {'items':items,'window':meta,'captured_at':at,
            'availability':'text' if items else 'metadata-only','workspace':{'windows':[meta],'captured_at':at,'captured_by':'buddy-local'}}


class DesktopCollector:
    def __init__(self):
        self.lock=threading.Lock();self.snapshot={'items':[]};self.history=deque(maxlen=20)
        self.enabled=True;self.stopped=threading.Event()

    def start(self):
        threading.Thread(target=self._loop,daemon=True,name='local-context').start()

    def _loop(self):
        while not self.stopped.is_set():
            if self.enabled:
                try:
                    current=collect_snapshot()
                    if current['availability']!='excluded-window':
                        with self.lock:
                            previous=self.snapshot
                            if previous.get('window',{}).get('hwnd')!=current.get('window',{}).get('hwnd') and previous.get('items'):
                                self.history.append(previous)
                            self.snapshot=current
                except Exception: pass
            self.stopped.wait(2)

    def current(self):
        import copy
        with self.lock:
            if not self.enabled:return {'items':[],'availability':'disabled'}
            current=copy.deepcopy(self.snapshot)
            windows=[];seen=set()
            for capture in [current,*reversed(self.history)]:
                window=capture.get('window',{})
                if window.get('hwnd') and window['hwnd'] not in seen:
                    windows.append(copy.deepcopy(window));seen.add(window['hwnd'])
                if len(windows)>=4:break
            if windows:current['workspace']={'windows':windows,'captured_by':'buddy-local','captured_at':current.get('captured_at',timestamp())}
            return current

    def previous(self):
        import copy
        with self.lock: return copy.deepcopy(self.history[-1]) if self.history else None


def restore_workspace(workspace):
    """Activate captured windows and verify their identity; never run terminal text."""
    if os.name!='nt': return [{'verified':False,'reason':'Windows restoration unavailable'}]
    import ctypes
    from ctypes import wintypes
    api=ctypes.windll.user32;api.GetForegroundWindow.restype=wintypes.HWND
    results=[]
    for window in workspace.get('windows',[]):
        handle=window.get('hwnd'); pid=wintypes.DWORD()
        if workspace.get('captured_by')!='buddy-local' or window.get('captured_by')!='buddy-local' or not handle:
            results.append({'verified':False,'reason':'No trusted captured window handle'});continue
        api.GetWindowThreadProcessId(wintypes.HWND(handle),ctypes.byref(pid))
        if pid.value!=window.get('pid'):
            results.append({'verified':False,'reason':'Window closed or handle was reused','title':window.get('title')});continue
        api.ShowWindow(wintypes.HWND(handle),9)
        api.SetForegroundWindow(wintypes.HWND(handle))
        actual=foreground_metadata() or {}
        expected=window.get('title','')
        if actual.get('title')!=expected and classify_window(expected)=='browser':
            try:
                import uiautomation as auto
                with auto.UIAutomationInitializerInThread():
                    target=re.sub(r'\s*[-–—]\s*(?:Google Chrome|Microsoft Edge|Mozilla Firefox|Brave).*$', '',expected,flags=re.I)
                    tabs=[]
                    for index,(node,depth) in enumerate(auto.WalkControl(auto.ControlFromHandle(handle),maxDepth=6)):
                        if index>150:break
                        if node.ControlTypeName=='TabItemControl' and node.Name.strip()==target.strip():tabs.append(node)
                    if len(tabs)==1:tabs[0].GetSelectionItemPattern().Select()
                actual=foreground_metadata() or {}
            except Exception:pass
        verified=actual.get('hwnd')==handle and actual.get('title')==expected
        results.append({'verified':verified,'title':window.get('title'),'hwnd':handle,
                        'reason':'Foreground process and title verified' if verified else 'Window/tab state changed or Windows refused focus'})
    return results or [{'verified':False,'reason':'No captured windows; URL dispatch alone is not verified restoration'}]
