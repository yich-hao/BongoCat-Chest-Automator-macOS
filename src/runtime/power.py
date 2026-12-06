"""IOKit sleep acknowledgement after debugger cleanup; no sleep prevention assertion."""

import ctypes
import threading

from runtime.session import RuntimePausedError

CAN_SLEEP = 0xE0000270
WILL_SLEEP = 0xE0000280
HAS_POWERED_ON = 0xE0000300


class PowerMonitor:
    def __init__(self, log):
        self.log = log
        self.sleeping = threading.Event()
        self.ack = threading.Event()
        self.ready = threading.Event()
        self.closed = False
        self.lifecycle_lock = threading.Lock()
        self.error = None
        self.ack_success = False
        self.generation = 0
        self.loop = None
        self.thread = threading.Thread(target=self._listen, name="system-power", daemon=True)
        self.thread.start()
        if not self.ready.wait(5):
            self.close()
            raise RuntimeError("Power notification registration timed out; no game attachment")
        if self.error:
            error = self.error
            self.close()
            raise RuntimeError(error)

    def check(self):
        if self.error:
            raise RuntimeError(self.error)
        if self.sleeping.is_set():
            raise RuntimePausedError("System is preparing to sleep; detach before acknowledgement")

    def acknowledge(self, success=True):
        if not success:
            self.error = "Debugger cleanup failed; automatic recovery disabled"
        self.ack_success = success and self.error is None
        self.ack.set()

    def close(self):
        with self.lifecycle_lock:
            self.closed = True
            self.ack.set()
            if self.loop:
                self.cf.CFRunLoopStop(self.loop)
                self.cf.CFRunLoopWakeUp(self.loop)
        self.thread.join(timeout=3)

    def _event(self, kind, argument):
        if kind == CAN_SLEEP:
            self.io.IOAllowPowerChange(self.connection, argument or 0)
        elif kind == WILL_SLEEP:
            with self.lifecycle_lock:
                if self.closed:
                    self.io.IOAllowPowerChange(self.connection, argument or 0)
                    return
                self.ack.clear()
                self.ack_success = False
                self.sleeping.set()
                self.generation += 1
            self.log("power", event="will-sleep")
            acknowledged = self.ack.wait(25)
            if not acknowledged or not self.ack_success:
                self.error = "Debugger cleanup did not finish successfully within 25 seconds; automatic recovery disabled"
            self.log(
                "power",
                event="sleep-ack",
                debuggerCleanupAcknowledged=acknowledged and self.ack_success,
            )
            self.io.IOAllowPowerChange(self.connection, argument or 0)
        elif kind == HAS_POWERED_ON:
            self.generation += 1
            self.sleeping.clear()
            self.log("power", event="wake")

    def _listen(self):
        port = ctypes.c_void_p()
        notifier = ctypes.c_uint32()
        self.connection = 0
        try:
            self.io = ctypes.CDLL("/System/Library/Frameworks/IOKit.framework/IOKit")
            self.cf = ctypes.CDLL(
                "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
            )
            callback_type = ctypes.CFUNCTYPE(
                None, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p
            )

            def notify(ref, service, kind, arg):
                try:
                    self._event(kind, arg)
                except BaseException as error:
                    self.error = f"Power callback failed: {error}"
                    if kind in (CAN_SLEEP, WILL_SLEEP):
                        self.io.IOAllowPowerChange(self.connection, arg or 0)

            callback = callback_type(notify)
            self.io.IORegisterForSystemPower.argtypes = [
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_void_p),
                callback_type,
                ctypes.POINTER(ctypes.c_uint32),
            ]
            self.io.IORegisterForSystemPower.restype = ctypes.c_uint32
            self.io.IOAllowPowerChange.argtypes = [ctypes.c_uint32, ctypes.c_ssize_t]
            self.io.IODeregisterForSystemPower.argtypes = [ctypes.POINTER(ctypes.c_uint32)]
            self.io.IOServiceClose.argtypes = [ctypes.c_uint32]
            self.io.IONotificationPortDestroy.argtypes = [ctypes.c_void_p]
            self.io.IONotificationPortGetRunLoopSource.argtypes = [ctypes.c_void_p]
            self.io.IONotificationPortGetRunLoopSource.restype = ctypes.c_void_p
            self.cf.CFRunLoopGetCurrent.restype = ctypes.c_void_p
            self.cf.CFRunLoopAddSource.argtypes = [
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_void_p,
            ]
            self.cf.CFRunLoopRemoveSource.argtypes = [
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_void_p,
            ]
            self.cf.CFRunLoopStop.argtypes = [ctypes.c_void_p]
            self.cf.CFRunLoopWakeUp.argtypes = [ctypes.c_void_p]
            self.connection = self.io.IORegisterForSystemPower(
                None, ctypes.byref(port), callback, ctypes.byref(notifier)
            )
            if not self.connection:
                raise RuntimeError("IORegisterForSystemPower failed; no game attachment")
            source = self.io.IONotificationPortGetRunLoopSource(port)
            if not source:
                raise RuntimeError("Power notification source is unavailable")
            common = ctypes.c_void_p.in_dll(self.cf, "kCFRunLoopCommonModes")
            self.loop = self.cf.CFRunLoopGetCurrent()
            self.cf.CFRunLoopAddSource(self.loop, source, common)
            self.ready.set()
            if not self.closed:
                self.cf.CFRunLoopRun()
            self.cf.CFRunLoopRemoveSource(self.loop, source, common)
        except BaseException as error:
            self.error = f"Power monitor failed: {error}"
        finally:
            with self.lifecycle_lock:
                self.loop = None
            self.ready.set()
            if self.connection:
                self.io.IODeregisterForSystemPower(ctypes.byref(notifier))
                self.io.IOServiceClose(self.connection)
            if port:
                self.io.IONotificationPortDestroy(port)
            if not self.closed and not self.error:
                self.error = "Power monitor stopped unexpectedly; no further game calls"
