"""LLDB's self-contained game connection bootstrap command."""

import json
import os
import select
import shlex
import time

PREFIX = "BONGO_RPC "
# Darwin's dlfcn.h flags.
RTLD_LAZY = 0x1
RTLD_LOCAL = 0x4
RTLD_NOLOAD = 0x10
RTLD_FIRST = 0x100


def worker(debugger, command, result, _internal):
    import lldb

    pid_text, app, helper, endpoint, owner, *trace = shlex.split(command)
    process, library = None, 0
    reused = False
    connector_invoked = False
    attached = False
    main_id = None
    debugger.SetAsync(True)

    def emit(**data):
        os.write(1, (PREFIX + json.dumps(data, ensure_ascii=False) + "\n").encode())

    target = debugger.CreateTarget("")

    def stopped():
        if process.GetState() == lldb.eStateRunning:
            error = process.Stop()
            if error.Fail():
                raise RuntimeError("Cannot pause game: " + str(error))
        deadline = time.monotonic() + 5
        while process.GetState() != lldb.eStateStopped:
            if process.GetState() in (lldb.eStateExited, lldb.eStateDetached, lldb.eStateInvalid):
                raise RuntimeError("Game exited or debugger detached")
            if time.monotonic() > deadline:
                raise RuntimeError("Game pause timed out")
            time.sleep(0.01)

    def main_thread():
        nonlocal main_id
        threads = list(process)
        if main_id is not None:
            main = next((t for t in threads if t.GetThreadID() == main_id), None)
            if main is None:
                raise RuntimeError("Verified Unity main thread disappeared")
        else:
            named = [t for t in threads if t.GetName() == "UnityMain"]
            main = (
                named[0]
                if len(named) == 1
                else next((t for t in threads if t.GetIndexID() == 1), None)
            )
            unity_loaded = any(
                "UnityPlayer" in (module.GetFileSpec().GetFilename() or "")
                for module in target.modules
            )
            if main is None or not unity_loaded:
                raise RuntimeError("Cannot establish Unity main thread")
            in_unity = any(
                "UnityPlayer" in (f.GetModule().GetFileSpec().GetFilename() or "") for f in main
            )
            if (
                not in_unity
                and main.GetName() != "UnityMain"
                and main.GetQueueName() != "com.apple.main-thread"
            ):
                raise RuntimeError("Unity main-thread identity is ambiguous")
            main_id = main.GetThreadID()
        process.SetSelectedThread(main)
        return main

    options = lldb.SBExpressionOptions()
    options.SetLanguage(lldb.eLanguageTypeC)
    options.SetIgnoreBreakpoints(True)
    options.SetTimeoutInMicroSeconds(10_000_000)
    options.SetTryAllThreads(False)
    options.SetStopOthers(False)

    def evaluate(expression):
        value = main_thread().GetFrameAtIndex(0).EvaluateExpression(expression, options)
        if value.GetError().Fail():
            raise RuntimeError(str(value.GetError()))
        return value.GetValueAsUnsigned()

    def read_string(pointer):
        if not pointer:
            raise RuntimeError("Native result pointer is null")
        error = lldb.SBError()
        text = process.ReadCStringFromMemory(pointer, 2_000_000, error)
        if error.Fail():
            raise RuntimeError("Cannot read native result: " + str(error))
        return text

    try:
        error = lldb.SBError()
        tracing = False
        if trace:
            log_result = lldb.SBCommandReturnObject()
            debugger.GetCommandInterpreter().HandleCommand(
                f"log enable -T -f {json.dumps(trace[0])} gdb-remote packets", log_result
            )
            tracing = log_result.Succeeded()
            emit(
                event="diagnostic",
                step="attach-trace",
                path=trace[0],
                enabled=tracing,
                error=None if tracing else log_result.GetError(),
            )
        emit(event="progress", stage="Connecting debugger to game")
        began = time.monotonic()
        try:
            process = target.AttachToProcessWithID(lldb.SBListener(), int(pid_text), error)
        finally:
            emit(
                event="diagnostic",
                step="attach",
                elapsed=time.monotonic() - began,
                success=process is not None and process.IsValid() and not error.Fail(),
            )
            if tracing:
                debugger.HandleCommand("log disable gdb-remote")
        if error.Fail() or not process.IsValid():
            raise RuntimeError("Attach failed: " + str(error))
        attached = True
        if target.GetExecutable().GetFilename() != "BongoCat":
            raise RuntimeError("Unexpected target executable")
        # Until ready, the only input the controller can send is shutdown.
        if select.select([0], [], [], 0)[0]:
            return
        emit(event="progress", stage="Preparing game adapter")
        began = time.monotonic()
        stopped()
        flags = RTLD_LAZY | RTLD_LOCAL | RTLD_FIRST
        load = f"((void *(*)(const char *,int))dlopen)({json.dumps(helper)},"
        library = evaluate(f"{load}{flags | RTLD_NOLOAD})")
        reused = bool(library)
        if not reused:
            library = evaluate(f"{load}{flags})")
        if not library:
            raise RuntimeError(
                "Helper load failed: " + read_string(evaluate("((char *(*)(void))dlerror)()"))
            )
        function = evaluate(
            '((void *(*)(void *,const char *))dlsym)((void *)%d,"bongo_runtime_connect")' % library
        )
        if not function:
            raise RuntimeError("Native adapter export missing")
        # From this point an in-process dispatch source may still own the image.
        connector_invoked = True
        connected = evaluate(
            "((int (*)(const char *,const char *,int))%d)(%s,%s,%d)"
            % (function, json.dumps(app), json.dumps(endpoint), int(owner))
        )
        if connected == 2:
            raise RuntimeError("The game adapter already has an active watcher connection")
        if connected != 1:
            raise RuntimeError("Game adapter could not connect to the watcher")
        emit(
            event="diagnostic",
            step="adapter-reused" if reused else "adapter-loaded",
            elapsed=time.monotonic() - began,
        )
        emit(
            event="ready",
            architecture=target.GetTriple(),
            adapter="reused" if reused else "loaded",
        )
    except (Exception, KeyboardInterrupt) as error:
        emit(event="fatal", error=str(error))
    finally:
        if (
            process is not None
            and process.IsValid()
            and process.GetState()
            not in (lldb.eStateExited, lldb.eStateDetached, lldb.eStateInvalid)
        ):
            try:
                stopped()
                if library and (reused or not connector_invoked):
                    code = evaluate("((int (*)(void *))dlclose)((void *)%d)" % library)
                    emit(event="helper-reference-released", success=code == 0)
                elif library:
                    # shortcut: retain the image so queued blocks never reference unmapped code.
                    emit(
                        event="helper-image-retained",
                        reason="The game connection or a queued callback may still use the image",
                    )
            except Exception as error:
                emit(event="cleanup-warning", error=str(error))
            began = time.monotonic()
            error = process.Detach()
            emit(
                event="diagnostic",
                step="detach",
                elapsed=time.monotonic() - began,
                success=not error.Fail(),
            )
            emit(
                event="detached",
                success=not error.Fail(),
                error=str(error) if error.Fail() else None,
            )
        elif attached:
            emit(event="session-ended")
        else:
            emit(event="not-attached")
        debugger.DeleteTarget(target)


def __lldb_init_module(debugger, _internal):
    debugger.HandleCommand(f"command script add -f {__name__}.worker bongo-runtime-session")
