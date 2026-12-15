import time


class FakeSpeaker:
    busy = False

    def __init__(self):
        self.said = []
        self.t0 = 0.0
        self.first = None

    def begin_turn(self):
        self.said.clear()
        self.first = None
        return 1

    def say(self, text, turn):
        if self.first is None:
            self.first = time.perf_counter() - self.t0
        self.said.append(text)

    def end_turn(self, turn): ...
    def stop(self): ...
