"""Stand-in for RPi.GPIO so Jake's motor code can run on a laptop (mount mode = mock).

Limit switches always read HIGH (not pressed) and step pulses are counted, not sent.
"""
BOARD = BCM = 10
OUT, IN = 0, 1
HIGH, LOW = 1, 0
PUD_UP = PUD_DOWN = PUD_OFF = 0

_state = {}
pulses = {}


def setwarnings(flag):
    pass


def setmode(mode):
    pass


def setup(pin, mode, **kw):
    _state.setdefault(pin, LOW if mode == OUT else HIGH)


def output(pin, value):
    if value == HIGH and _state.get(pin) == LOW:
        pulses[pin] = pulses.get(pin, 0) + 1
    _state[pin] = value


def input(pin):  # noqa: A001 - mirrors RPi.GPIO API
    return _state.get(pin, HIGH)


def cleanup(*a):
    _state.clear()


class PWM:
    def __init__(self, pin, freq):
        self.pin = pin

    def start(self, duty):
        pass

    def ChangeFrequency(self, f):  # noqa: N802
        pass

    def ChangeDutyCycle(self, d):  # noqa: N802
        pass

    def stop(self):
        pass
