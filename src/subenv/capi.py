"""Every CPython C API symbol, classified by what it means for an extension loaded in a realm.

A realm is isolated by renaming, so anything an extension reaches *by name* through a
process-wide registry is a way out of it. This table is the boundary, written down: each
exported ``Py*`` symbol of CPython 3.11 to 3.14 matches exactly one rule below (the tests
check every symbol of every version). Sync reads which symbols a realm's extensions import
and applies the verdicts; a symbol no rule covers blocks the realm, so a gap shows up as a
refusal at sync, not as a failure at run time.

Verdicts:

- ``hooked``: reaches a name-keyed registry; the C import hooks route it through the
  caller's realm. Without the hooks, an extension using it cannot run in-process.
- ``isolated``: works on objects or handles the caller already holds, or keyed by something
  each copy has its own of (a module definition, a thread-local key). Nothing to do.
- ``shared``: process-wide, and the same for both sides by design (the interpreter, threads,
  the standard library's codecs, ``sys`` reads). Nothing to do.
- ``warn``: changes process-wide state that main sees too (signal handlers, exit callbacks,
  codec and audit registries). Allowed, and reported, as when Python code does the same.
- ``block``: process-wide state that renaming cannot separate and no hook covers. A realm
  extension using it cannot run in-process.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

HOOKED, ISOLATED, SHARED, WARN, BLOCK = "hooked", "isolated", "shared", "warn", "block"
UNKNOWN = "unknown"

_HOOK = "resolved through the calling extension's realm by the C import hooks"
_OBJECT = "operates on objects the caller already holds"
_EMBED = "embedding API: starts, stops or configures the interpreter"

# Families whose functions only operate on the objects passed in (PyLong_FromLong,
# PyDict_SetItem, ...). A family is listed only when none of its members reaches a
# process-wide registry by name, so a member added in a later CPython is safe too.
_OBJECT_FAMILIES = (
    "Object", "Unicode", "UnicodeDecodeError", "UnicodeEncodeError", "UnicodeTranslateError",
    "UnicodeWriter", "UnicodeIter", "Long", "LongWriter", "LongRangeIter", "Float", "Complex", "Bool",
    "Bytes", "BytesIter", "BytesWriter", "BytesIOBuffer", "ByteArray", "ByteArrayIter", "Tuple",
    "TupleIter", "List", "ListIter", "ListRevIter", "Dict", "DictKeys", "DictValues", "DictItems",
    "DictIterKey", "DictIterValue", "DictIterItem", "DictRevIterKey", "DictRevIterValue",
    "DictRevIterItem", "DictProxy", "DictView", "ODict", "ODictKeys", "ODictValues", "ODictItems",
    "ODictIter", "Set", "SetIter", "FrozenSet", "Number", "Sequence", "Mapping", "Iter", "AIter",
    "SeqIter", "CallIter", "Callable", "Slice", "Buffer", "BufferWrapper", "ManagedBuffer",
    "MemoryView", "PickleBuffer", "Cell", "Method", "MethodWrapper", "InstanceMethod", "Function",
    "CFunction", "CMethod", "Descr", "MethodDescr", "MemberDescr", "GetSetDescr", "ClassMethodDescr",
    "WrapperDescr", "Wrapper", "Member", "Type", "StaticType", "Arg", "Exc", "Exception",
    "ExceptionClass", "TraceBack", "Traceback", "Gen", "Coro", "CoroWrapper", "AsyncGen",
    "AsyncGenASend", "AsyncGenAThrow", "AsyncGenWrappedValue", "Weakref", "Capsule", "Context",
    "ContextVar", "ContextToken", "StructSequence", "Vectorcall", "Index", "Hash", "Property",
    "ClassMethod", "StaticMethod", "Super", "Range", "RangeIter", "Zip", "Map", "Filter", "Enum",
    "Reversed", "Ellipsis", "NotImplemented", "None", "BaseObject", "Module", "ModuleDef", "ModuleSpec",
    "Marshal", "File", "StdPrinter", "Accu", "Arena", "Stack", "Trash", "Namespace", "ObjectArray",
    "Union", "Template", "Interpolation", "Pickle", "FrameLocalsProxy", "Frame", "Code", "WindowsConsoleIO",
)
_OBJECT_PRIVATE = (
    "Dealloc", "IncRef", "DecRef", "NewReference", "NewReferenceNoTotal", "ForgetReference",
    "ResurrectReference", "NegativeRefcount", "RefTotal", "SetImmortal", "SetImmortalUntracked", "SetRefcnt", "NoneStruct",
    "TrueStruct", "FalseStruct", "EllipsisObject", "NotImplementedStruct", "HashDouble", "HashBytes",
    "HashPointer", "HashPointerRaw", "BuildValue_SizeT", "VaBuildValue_SizeT", "VaBuildStack",
    "VaBuildStack_SizeT", "CheckFunctionResult", "Check_ArgsIterable", "FunctionAttributeOffsets",
    "MakeCoro", "LoadAttr_StackRefSteal", "SpecialMethods", "SwappedOp", "union_type_or",
    "ascii_whitespace", "ctype_table", "ctype_tolower", "ctype_toupper", "UTF8_Edit_Cost",
    r"c_\w+", r"cr_\w+", r"rc_\w+", r"dg_\w+", r"hashtable_\w+", r"strhex\w*", "parse_inf_or_nan",
    "str_to_int", "string_to_number_with_underscores", r"add_one_to_index_\w", "convert_optional_to_ssize_t",
)

# (pattern matched against the whole symbol, verdict, reason). First match wins.
RULES: list[tuple[str, str, str]] = [
    # --- the import system: names in sys.modules ------------------------------------
    (r"PyImport_(ImportModule|ImportModuleLevel|ImportModuleLevelObject|Import|ImportModuleNoBlock"
     r"|GetModule|ImportModuleAttr|ImportModuleAttrString|AddModule|AddModuleObject|AddModuleRef"
     r"|ExecCodeModule|ExecCodeModuleEx|ExecCodeModuleObject|ExecCodeModuleWithPathnames)", HOOKED, _HOOK),
    (r"_PyImport_(GetModuleAttr|GetModuleAttrString|SetModule|SetModuleString|GetModuleId)", HOOKED, _HOOK),
    (r"PyCapsule_Import", HOOKED, _HOOK),
    (r"PyImport_GetModuleDict", SHARED,
     "sys.modules itself; names looked up in it directly bypass realms, which the smoke test checks"),
    (r"PyImport_(ImportFrozenModule|ImportFrozenModuleObject|FrozenModules)", SHARED,
     "frozen modules are the standard library's"),
    (r"PyImport_(GetImporter|GetMagicNumber|GetMagicTag|ReloadModule)", SHARED,
     "keyed by path or module object, not by package name"),
    (r"PyImport_(AppendInittab|ExtendInittab|Inittab)", BLOCK,
     "the built-in module table is process-wide and read at startup"),
    (r"_PyImport_(AcquireLock|ReleaseLock)", SHARED, "the import lock: it orders imports, it names nothing"),
    (r"_PyImport_(IsInitialized|CheckSubinterpIncompatibleExtensionAllowed)", SHARED, "reads the import system's state"),
    (r"_PyImport_Frozen(Bootstrap|Stdlib|Test)", SHARED, "frozen modules are the standard library's"),
    (r"_PyImport_\w+", BLOCK, "CPython's internal import machinery: registers or finds modules by name"),
    (r"_PyEval_(ImportName|ImportFrom|LoadName|LoadGlobalStackRef)", BLOCK,
     "the interpreter's own name lookup, outside the C import hooks"),
    # --- per-thread and per-interpreter dicts: keys chosen by each extension ----------
    (r"_?PyThreadState_GetDict", HOOKED, "each realm gets its own dict, nested in the thread's"),
    (r"PyInterpreterState_GetDict", HOOKED, "each realm gets its own dict, nested in the interpreter's"),
    # --- process-wide registries and hooks: allowed, reported ------------------------
    (r"_?Py_AtExit|PyUnstable_AtExit", WARN, "exit callbacks run for the whole process"),
    (r"PyOS_setsig|PySignal_SetWakeupFd|_Py_RestoreSignals", WARN, "signal handlers are process-wide"),
    (r"PyCodec_(Register|Unregister|RegisterError)", WARN,
     "the codec registry is process-wide: a codec registered here is visible to main"),
    (r"_?PySys_(SetObject|SetAttr|AddAuditHook|SetArgv|SetArgvEx|SetPath|AddWarnOption|AddWarnOptionUnicode"
     r"|ResetWarnOptions|AddXOption)", WARN, "changes interpreter-wide sys state, as Python code setting it would"),
    (r"PyOS_(InputHook|ReadlineFunctionPointer)|PyFile_SetOpenCodeHook|PyRefTracer_SetTracer"
     r"|PyType_AddWatcher|PyDict_AddWatcher|PyFunction_AddWatcher|PyCode_AddWatcher|PyContext_AddWatcher"
     r"|PyMem_SetAllocator|PyMem_SetupDebugHooks|PyObject_SetArenaAllocator|_PyMem_SetDefaultAllocator"
     r"|_PyMem_SetupAllocators", WARN, "installs a process-wide hook"),
    (r"_?PyEval_(SetProfile|SetProfileAllThreads|SetTrace|SetTraceAllThreads|SetSwitchInterval)"
     r"|Py_SetRecursionLimit|PyConfig_Set|_Py_SetLocaleFromEnv|_Py_SetTier2Optimizer",
     WARN, "changes an interpreter-wide setting"),
    # --- embedding ---------------------------------------------------------------------
    (r"Py_(SetPath|SetProgramName|SetPythonHome|SetStandardStreamEncoding)", WARN,
     "configures a later Py_Initialize; after startup it only changes what Py_GetPath and the like report, "
     "for main too"),
    (r"Py_(Initialize|InitializeEx|InitializeFromConfig|InitializeFromInitConfig|Finalize|FinalizeEx"
     r"|Main|BytesMain|RunMain|FrozenMain|NewInterpreter|NewInterpreterFromConfig|EndInterpreter|PreInitialize"
     r"|PreInitializeFromArgs|PreInitializeFromBytesArgs)", BLOCK, _EMBED),
    (r"PyConfig_(Get|GetInt|Names)", SHARED, "reads the interpreter's configuration"),
    (r"(PyConfig|PyPreConfig)_(InitPythonConfig|InitIsolatedConfig|Clear|SetString|SetBytesString|SetArgv"
     r"|SetBytesArgv|SetWideStringList|Read)|PyStatus_\w+|PyWideStringList_(Append|Insert)|PyInitConfig_\w+",
     ISOLATED, "fills or frees a configuration struct the caller owns; only Py_InitializeFromConfig applies one, "
     "and that is blocked"),
    (r"_?(PyConfig|PyPreConfig|PyStatus|PyWideStringList|PyInitConfig|PyInterpreterConfig|PyPathConfig"
     r"|PyArgv|PyRuntime|PyRuntimeState)(_\w+)?", BLOCK, _EMBED),
    (r"_Py_(InitializeMain|PreInitializeFromConfig|PreInitializeFromPyArgv|NewInterpreter|InitCleanup"
     r"|SetProgramFullPath|ClearStandardStreamEncoding|ClearArgcArgv|CoerceLegacyLocale"
     r"|IsCoreInitialized|ResetForceASCII|Get_Getpath_CodeObject)", BLOCK, _EMBED),
    # --- the interpreter, threads, process ---------------------------------------------
    (r"_?(PyInterpreterState|PyThreadState|PyGILState|PyThread|PyMutex|PyRWMutex|PyRecursiveMutex"
     r"|PyCriticalSection\d?|PyEvent|PyParkingLot|PySemaphore|PySeqLock|PyOnceFlag|PyDeadline"
     r"|PyTime|PyCrossInterpreterData|PyXI|PyXIData|PyInterpreterID|PyMonitoring|PyOptimizer"
     r"|PyUnstable_PerfMapState|PyUnstable_PerfTrampoline)(_\w+)?", SHARED,
     "interpreters, threads, locks and clocks: handles, not package names"),
    (r"_?PyEval_\w+|_?PyFrame_\w+|_?PyCode_\w+|_?PyCompile_\w+|_?PyAST_\w+|PySymtable_\w+|_?PyParser_\w+"
     r"|_?PyToken_\w+|_?PyInstructionSequence_\w+|_?PyIntrinsics_\w+|PyRun_\w+|_PyRun_\w+|Py_CompileString\w*"
     r"|_PyDumpExecutors|_PyEvalFramePushAndInit", SHARED,
     "runs or compiles code against the globals and builtins it is given"),
    (r"_?PySys_(GetObject|GetAttr|GetOptionalAttr|GetOptionalAttrString|GetRequiredAttr"
     r"|GetRequiredAttrString|GetSizeOf|GetXOptions|HasWarnOptions|WriteStdout|WriteStderr|FormatStdout"
     r"|FormatStderr|Audit|AuditTuple)", SHARED, "reads or writes through sys, the same for both sides"),
    (r"PyRefTracer_GetTracer|_PyDebugAllocatorStats", SHARED, "reads process-wide debugging state"),
    (r"_?PyCodec_\w+|_?PyCodecInfo_\w+", SHARED, "looks up codecs by encoding name: the standard library's"),
    (r"_?PyOS_\w+|_?PyErr_\w+|PyErr_\w+|_?PyGC_\w+|_?PyTraceMalloc_\w+|_PyWarnings_\w+|PySignal_\w+"
     r"|_?PyMem_\w+|_?PyObject_(Malloc|Calloc|Realloc|Free|GetArenaAllocator)", SHARED,
     "errors, signals, memory and the OS: process-wide by design"),
    (r"Py_(Exit|FatalError|IsInitialized|IsFinalizing|GetVersion|GetPlatform|GetCompiler|GetCopyright"
     r"|GetBuildInfo|GetPath|GetPrefix|GetExecPrefix|GetProgramName|GetProgramFullPath|GetPythonHome"
     r"|GetArgcArgv|GetRecursionLimit|AddPendingCall|MakePendingCalls|EnterRecursiveCall"
     r"|LeaveRecursiveCall|ReprEnter|ReprLeave|FdIsInteractive|DecodeLocale|EncodeLocale"
     r"|UniversalNewlineFgets|GETENV|ExitStatusException|fopen|fclose)", SHARED, "the interpreter and process"),
    (r"Py_\w+Flag|Py_(UTF8Mode|Version|FileSystemDefaultEncoding|FileSystemDefaultEncodeErrors"
     r"|HasFileSystemDefaultEncoding|NoUserSiteDirectory|hexdigits)", SHARED, "interpreter-wide constants and flags"),
    (r"_Py_(FatalErrorFunc|FatalErrorFormat|FatalError_TstateNULL|FatalRefcountErrorFunc|IsFinalizing"
     r"|IsInterpreterFinalizing|GetConfig|GetConfigsAsDict|GetEnv|get_env_flag|get_xoption|GetAllocatedBlocks"
     r"|HandlePending|HandleSystemExit|UnhandledKeyboardInterrupt|DumpTraceback|DumpTracebackThreads"
     r"|DumpStack|InitDumpStack|DumpExtensionModules|DumpASCII|DumpDecimal|DumpHexadecimal|DisplaySourceLine"
     r"|WriteIndent|WriteIndentedMargin|BreakPoint|InitializeRecursionLimits|ReachedRecursionLimitWithMargin"
     r"|CheckRecursiveCall|GetForceASCII|GetLocaleEncoding|GetLocaleEncodingObject|GetLocaleconvNumeric"
     r"|LegacyLocaleDetected|IsLocaleCoercionTarget|DecodeLocaleEx|EncodeLocaleEx|EncodeLocaleRaw"
     r"|DecodeUTF8Ex|DecodeUTF8_surrogateescape|EncodeUTF8Ex|HasFileSystemDefaultEncodeErrors|GetErrorHandler"
     r"|device_encoding|PackageContext|HashSecret|tracemalloc_config|gitidentifier|gitversion"
     r"|GetExecutor|GetOptimizer|Executor_DependsOn|Executors_InvalidateAll|Executors_InvalidateCold"
     r"|Executors_InvalidateDependency|trampoline_func_start|trampoline_func_end|uop_symbols_test"
     r"|Sigset_Converter|Uid_Converter|Gid_Converter|closerange|dup|fopen_obj|wfopen|open|open_noraise"
     r"|read|write|write_noraise|fstat|fstat_noraise|stat|wgetcwd|wreadlink|wrealpath|normpath"
     r"|get_blocking|set_blocking|get_inheritable|set_inheritable|set_inheritable_async_safe|IsValidFD"
     r"|FdIsInteractive|UniversalNewlineFgetsWithSize|SourceAsString|FreeCharPArray|GetBuiltWithAssert|strerror|get_osfhandle"
     r"|open_osfhandle|get_osfhandle_noraise|open_osfhandle_noraise)", SHARED,
     "the interpreter and process"),
    # --- objects -------------------------------------------------------------------------
    (r"PyState_(AddModule|FindModule|RemoveModule)|_PyState_AddModule", ISOLATED,
     "keyed by the module definition, which each copy has its own of"),
    (r"PyUnstable_Eval_RequestCodeExtraIndex|PyUnstable_Code_\w+|PyUnstable_InterpreterFrame_\w+"
     r"|PyUnstable_InterpreterState_GetMainModule|PyUnstable_ThreadState_\w+|PyUnstable_ExecutableKinds"
     r"|PyUnstable_CopyPerfMapFile|PyUnstable_WritePerfMapEntry|PyUnstable_GC_VisitObjects", SHARED,
     "the interpreter and process"),
    (r"PyUnstable_(Object|Type|Long|Exc|TryIncRef|EnableTryIncRef|IsImmortal)\w*", ISOLATED, _OBJECT),
    (r"PyInit_\w+", ISOLATED, "a built-in module's init function"),
    (r"_?Py(" + "|".join(_OBJECT_FAMILIES) + r")_\w+", ISOLATED, _OBJECT),
    (r"_Py_(" + "|".join(_OBJECT_PRIVATE) + r")", ISOLATED, _OBJECT),
    (r"Py_(IncRef|DecRef|NewRef|XNewRef|Is|IsNone|IsTrue|IsFalse|REFCNT|TYPE|GenericAlias|GenericAliasType"
     r"|BuildValue|VaBuildValue|GetConstant|GetConstantBorrowed|HashBuffer|HashPointer|PACK_FULL_VERSION"
     r"|PACK_VERSION)", ISOLATED, _OBJECT),
    (r"_?Py(" + "|".join(_OBJECT_FAMILIES) + r")", ISOLATED, "a type or singleton object"),
]

_COMPILED = [(re.compile(p), v, r) for p, v, r in RULES]


@dataclass(frozen=True)
class Verdict:
    symbol: str
    kind: str
    reason: str


def classify(symbol: str) -> Verdict:
    for pattern, kind, reason in _COMPILED:
        if pattern.fullmatch(symbol):
            return Verdict(symbol, kind, reason)
    return Verdict(symbol, UNKNOWN, "not a CPython 3.11-3.14 symbol subenv knows; upgrade subenv")


def is_python_symbol(symbol: str) -> bool:
    return symbol.startswith(("Py", "_Py"))
