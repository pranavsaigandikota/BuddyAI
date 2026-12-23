"""Synthetic audio state-machine checks; no microphone or model inference."""
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import queue
import numpy as np
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import audio_io as a
from config import AUDIO

class Finished(Exception): pass
class Frames:
    def __init__(self, frames): self.frames=iter(frames)
    def get(self, timeout=None):
        try: return next(self.frames)
        except StopIteration: raise Finished()
class VAD:
    def __call__(self,frame,rate): return SimpleNamespace(item=lambda: .9 if np.max(frame)>0 else .05)
    def reset_states(self): pass

def capture(count, amplitude=.006):
    speaker=SimpleNamespace(busy=False,playing=False,last_audio_end=0)
    listener=a.Listener(speaker,lambda text:None)
    listener.ready.set(); listener._open_stream=lambda:None
    listener.wake=None; listener.vad=VAD(); listener.torch=SimpleNamespace(from_numpy=lambda x:x)
    listener._frames=Frames([np.full(AUDIO.frame_samples,amplitude,dtype=np.float32) for _ in range(count)]+[np.zeros(AUDIO.frame_samples,np.float32) for _ in range(45)])
    statuses=[]
    state=SimpleNamespace(status=a.Status.IDLE,set_status=lambda *v:statuses.append(v))
    settings=SimpleNamespace(mic_enabled=True,wake_word_required=True)
    with patch.object(a,'state',state),patch.object(a,'settings',settings):
        try: listener.run()
        except Finished: pass
        listener._open_follow_up()
    assert not statuses, statuses
    return listener
assert capture(1)._stt_q.empty(), 'brief noise triggered a candidate'
assert capture(20,.001)._stt_q.empty(), 'below-floor noise triggered a candidate'
assert not capture(20)._stt_q.empty(), 'soft sustained speech was missed'
assert not a.WAKE_PREFIX.match('Billy check the weather')
assert not a.WAKE_PREFIX.match('Buddy check the weather')
assert not a.WAKE_PREFIX.match('Hey Buddyon check the weather')
assert a.WAKE_PREFIX.match('Hey, Buddy, check the weather')
assert a.WAKE_PREFIX.match('Hey Buddy, check the weather')

# Check that rejected candidates have no wake/light events and accepted text stays intact.
import voiceprint
class WorkQueue:
    def __init__(self): self.n=0
    def get(self):
        self.n+=1
        if self.n>1: raise Finished()
        return np.ones(32000,np.float32),True
    def task_done(self): pass

def transcribe(raw, accepted=True):
    events=[]; output=[]
    speaker=SimpleNamespace(busy=False,recent_spoken=[])
    listener=a.Listener(speaker,output.append); listener._stt_q=WorkQueue()
    seg=SimpleNamespace(text=raw,no_speech_prob=.01,avg_logprob=-.2)
    listener.stt=SimpleNamespace(transcribe=lambda *args,**kw:([seg],None))
    state=SimpleNamespace(status=a.Status.IDLE,set_status=lambda *v:events.append(('status',v)))
    gate=SimpleNamespace(ready=False,evaluate=lambda *args,**kw:(accepted,'test'))
    with patch.object(a,'state',state),patch.object(a.bus,'emit',lambda *v:events.append(v)),patch.object(voiceprint,'gate',gate):
        try: listener._stt_loop()
        except Finished: pass
    return events,output
assert transcribe('background conversation')==([],[])
assert transcribe('Hey Buddy check my calendar',False)==([],[])
events,output=transcribe('Hey Buddy compare the prices and include delivery costs')
assert output==['compare the prices and include delivery costs']
assert ('wake',None) in events
print('PASS: silent ambient capture, impulse rejection, minimum volume, soft speech capture, no automatic follow-up, wake boundary, speaker rejection, complete accepted request')
