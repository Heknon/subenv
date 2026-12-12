/* Wrappers for CPython's C import functions, installed into realm extensions' import
 * tables by subenv_runtime._native. Each wrapper finds which shared object called it
 * and passes that path to a Python resolver, so a name resolves through the caller's
 * realm, as Node resolves require() through the requesting file.
 *
 * Built against the stable ABI (Py_LIMITED_API 3.11): one binary for every CPython >= 3.11.
 */
#ifndef Py_LIMITED_API
#define Py_LIMITED_API 0x030B0000
#endif
#define PY_SSIZE_T_CLEAN
#ifndef _WIN32
#define _GNU_SOURCE
#endif
#include <Python.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include "_guard.h"

#ifdef _WIN32
#ifndef PSAPI_VERSION
#define PSAPI_VERSION 2  /* EnumProcessModules from kernel32 */
#endif
#include <windows.h>
#include <psapi.h>
#else
#include <dlfcn.h>
#endif
#ifdef _MSC_VER
#include <intrin.h>
#define RETURN_ADDRESS() _ReturnAddress()
#else
#define RETURN_ADDRESS() __builtin_return_address(0)
#endif
#ifdef __APPLE__
#include <mach-o/dyld.h>
#include <mach-o/loader.h>
#include <mach-o/nlist.h>
#include <mach/mach.h>
#endif

/* resolve_level(name, globals, locals, fromlist, level, caller) -> module
 * resolve_leaf(name, caller) -> module
 * resolve_get(name, caller) -> module or None
 * resolve_attr(dotted path, caller) -> object, importing modules along the path as needed
 * resolve_realm(caller) -> a key naming the caller's realm, or None for the main environment
 * resolve_name(name, caller) -> the name as the caller's realm registers it */
static PyObject *resolve_level = NULL, *resolve_leaf = NULL, *resolve_get = NULL, *resolve_attr = NULL,
                *resolve_realm = NULL, *resolve_name = NULL;

static PyObject *caller_path(void *address) {
#ifdef _WIN32
    HMODULE module;
    wchar_t buffer[32768];
    if (address && GetModuleHandleExW(GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS | GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT,
                                      (LPCWSTR)address, &module)) {
        DWORD n = GetModuleFileNameW(module, buffer, 32768);
        if (n > 0) return PyUnicode_FromWideChar(buffer, (Py_ssize_t)n);
    }
#else
    Dl_info info;
    if (address && dladdr(address, &info) && info.dli_fname) return PyUnicode_DecodeFSDefault(info.dli_fname);
#endif
    return PyUnicode_FromString("");
}

static PyObject *not_configured(void) {
    PyErr_SetString(PyExc_ImportError, "subenv C import hooks are installed but not configured");
    return NULL;
}

static PyObject *call_level(PyObject *name, PyObject *g, PyObject *l, PyObject *fromlist, int level, void *address) {
    if (!resolve_level) return not_configured();
    PyObject *caller = caller_path(address);
    if (!caller) return NULL;
    PyObject *r = PyObject_CallFunction(resolve_level, "OOOOiO", name, g ? g : Py_None, l ? l : Py_None,
                                        fromlist ? fromlist : Py_None, level, caller);
    Py_DECREF(caller);
    return r;
}

static PyObject *call_leaf(PyObject *name, void *address) {
    if (!resolve_leaf) return not_configured();
    PyObject *caller = caller_path(address);
    if (!caller) return NULL;
    PyObject *r = PyObject_CallFunction(resolve_leaf, "OO", name, caller);
    Py_DECREF(caller);
    return r;
}

static PyObject *w_import_module_level_object(PyObject *name, PyObject *g, PyObject *l, PyObject *fromlist, int level) {
    return call_level(name, g, l, fromlist, level, RETURN_ADDRESS());
}

static PyObject *w_import_module_level(const char *name, PyObject *g, PyObject *l, PyObject *fromlist, int level) {
    void *address = RETURN_ADDRESS();
    PyObject *n = PyUnicode_FromString(name);
    if (!n) return NULL;
    PyObject *r = call_level(n, g, l, fromlist, level, address);
    Py_DECREF(n);
    return r;
}

static PyObject *w_import(PyObject *name) {
    return call_leaf(name, RETURN_ADDRESS());
}

static PyObject *w_import_module(const char *name) {
    void *address = RETURN_ADDRESS();
    PyObject *n = PyUnicode_FromString(name);
    if (!n) return NULL;
    PyObject *r = call_leaf(n, address);
    Py_DECREF(n);
    return r;
}

static PyObject *w_import_module_no_block(const char *name) {
    void *address = RETURN_ADDRESS();
    PyObject *n = PyUnicode_FromString(name);
    if (!n) return NULL;
    PyObject *r = call_leaf(n, address);
    Py_DECREF(n);
    return r;
}

static PyObject *w_get_module(PyObject *name) {
    void *address = RETURN_ADDRESS();
    if (!resolve_get) return not_configured();
    PyObject *caller = caller_path(address);
    if (!caller) return NULL;
    PyObject *r = PyObject_CallFunction(resolve_get, "OO", name, caller);
    Py_DECREF(caller);
    if (r == Py_None) {  /* not imported: NULL without an exception, as CPython does */
        Py_DECREF(r);
        return NULL;
    }
    return r;
}

/* _PyImport_GetModuleId(_Py_Identifier *): the identifier's first field is its C string in
 * every supported version. A new reference, or NULL without an exception when not imported. */
static PyObject *w_get_module_id(void *identifier) {
    void *address = RETURN_ADDRESS();
    if (!resolve_get) return not_configured();
    const char *string = identifier ? *(const char *const *)identifier : NULL;
    if (!string) return NULL;
    PyObject *name = PyUnicode_FromString(string);
    if (!name) return NULL;
    PyObject *caller = caller_path(address);
    if (!caller) {
        Py_DECREF(name);
        return NULL;
    }
    PyObject *r = PyObject_CallFunction(resolve_get, "OO", name, caller);
    Py_DECREF(caller);
    Py_DECREF(name);
    if (r == Py_None) {
        Py_DECREF(r);
        return NULL;
    }
    return r;
}

static PyObject *call_attr(PyObject *path, void *address) {
    if (!resolve_attr) return not_configured();
    PyObject *caller = caller_path(address);
    if (!caller) return NULL;
    PyObject *r = PyObject_CallFunction(resolve_attr, "OO", path, caller);
    Py_DECREF(caller);
    return r;
}

/* PyCapsule_Import imports inside libpython, out of reach of the patched slots, so it is
 * wrapped whole: find the object through the caller's realm, then check the capsule's own
 * (unqualified) name exactly as CPython does. */
static void *w_capsule_import(const char *name, int no_block) {
    void *address = RETURN_ADDRESS();
    PyObject *path = PyUnicode_FromString(name);
    if (!path) return NULL;
    PyObject *object = call_attr(path, address);
    Py_DECREF(path);
    if (!object) {
        if (PyErr_ExceptionMatches(PyExc_ImportError) || PyErr_ExceptionMatches(PyExc_AttributeError)) {
            PyErr_Clear();
            PyErr_Format(PyExc_ImportError, "PyCapsule_Import could not import \"%s\"", name);
        }
        return NULL;
    }
    void *pointer = PyCapsule_IsValid(object, name) ? PyCapsule_GetPointer(object, name) : NULL;
    if (!pointer && !PyErr_Occurred())
        PyErr_Format(PyExc_AttributeError, "PyCapsule_Import \"%s\" is not valid", name);
    Py_DECREF(object);  /* the module keeps the capsule alive */
    return pointer;
}

/* 3.14's PyImport_ImportModuleAttr(String): import a module, return one of its attributes. */
static PyObject *w_import_module_attr(PyObject *modname, PyObject *attrname) {
    void *address = RETURN_ADDRESS();
    PyObject *path = PyUnicode_FromFormat("%U.%U", modname, attrname);
    if (!path) return NULL;
    PyObject *r = call_attr(path, address);
    Py_DECREF(path);
    return r;
}

static PyObject *w_import_module_attr_string(const char *modname, const char *attrname) {
    void *address = RETURN_ADDRESS();
    PyObject *path = PyUnicode_FromFormat("%s.%s", modname, attrname);
    if (!path) return NULL;
    PyObject *r = call_attr(path, address);
    Py_DECREF(path);
    return r;
}

/* Realm key per calling shared object, cached by load address: PyThreadState_GetDict is
 * called on hot paths (lxml, per parse). Entries live as long as the process. */
#define REALM_CACHE 256
static struct { void *base; PyObject *key; } realm_cache[REALM_CACHE];
static int realm_cache_used = 0;

static PyObject *realm_key(void *address) {  /* borrowed; Py_None for main; NULL on error */
    void *base = NULL;
#ifdef _WIN32
    HMODULE module;
    if (GetModuleHandleExW(GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS | GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT,
                           (LPCWSTR)address, &module)) base = (void *)module;
#else
    Dl_info info;
    if (dladdr(address, &info)) base = info.dli_fbase;
#endif
    for (int i = 0; i < realm_cache_used; i++)
        if (realm_cache[i].base == base) return realm_cache[i].key;
    if (!resolve_realm) return Py_None;
    PyObject *caller = caller_path(address);
    if (!caller) return NULL;
    PyObject *key = PyObject_CallFunction(resolve_realm, "O", caller);
    Py_DECREF(caller);
    if (!key) return NULL;
    if (base && realm_cache_used < REALM_CACHE) {
        realm_cache[realm_cache_used].base = base;
        realm_cache[realm_cache_used].key = key;  /* keeps the reference */
        realm_cache_used++;
        return key;
    }
    Py_DECREF(key);  /* the resolver keeps one key object per realm alive */
    return key;
}

/* Real CPython functions the wrappers below call on: looked up at run time, because some
 * exist only in some versions (PyImport_AddModuleRef is 3.13+) and some are private. A
 * wrapper whose function this interpreter lacks is never installed: an extension built for
 * this interpreter cannot import a symbol it does not export. */
static void *real(const char *name) {
#ifdef _WIN32
    /* The DLL that holds CPython's functions (python3X.dll): python3.dll only forwards. */
    static HMODULE python = NULL;
    if (!python && !GetModuleHandleExW(GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS | GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT,
                                       (LPCWSTR)(void *)&PyUnicode_FromString, &python))
        return NULL;
    return (void *)GetProcAddress(python, name);
#else
    return dlsym(RTLD_DEFAULT, name);
#endif
}

typedef PyObject *(*fn_dict_of)(void *);
typedef PyObject *(*fn_dict0)(void);
typedef PyObject *(*fn_str)(const char *);
typedef PyObject *(*fn_obj)(PyObject *);
typedef PyObject *(*fn_exec_str)(const char *, PyObject *, const char *, const char *);
typedef PyObject *(*fn_exec_obj)(PyObject *, PyObject *, PyObject *, PyObject *);
typedef int (*fn_set_obj)(PyObject *, PyObject *);
typedef int (*fn_set_str)(const char *, PyObject *);

static struct {
    fn_dict_of thread_dict_of, interp_dict;
    fn_str add_module, add_module_ref;
    fn_obj add_module_object;
    fn_exec_str exec_code;  /* PyImport_ExecCodeModuleWithPathnames: the others are special cases */
    fn_exec_obj exec_code_object;
    fn_set_obj set_module;
    fn_set_str set_module_string;
} r;

static void load_real(void) {
    r.thread_dict_of = (fn_dict_of)real("_PyThreadState_GetDict");
    r.interp_dict = (fn_dict_of)real("PyInterpreterState_GetDict");
    r.add_module = (fn_str)real("PyImport_AddModule");
    r.add_module_ref = (fn_str)real("PyImport_AddModuleRef");
    r.add_module_object = (fn_obj)real("PyImport_AddModuleObject");
    r.exec_code = (fn_exec_str)real("PyImport_ExecCodeModuleWithPathnames");
    r.exec_code_object = (fn_exec_obj)real("PyImport_ExecCodeModuleObject");
    r.set_module = (fn_set_obj)real("_PyImport_SetModule");
    r.set_module_string = (fn_set_str)real("_PyImport_SetModuleString");
}

/* Extensions keep caches in the thread state dict and the interpreter dict under fixed keys
 * (lxml's "_ParserDictionaryContext"); two versions of one package would read each other's
 * objects. Each realm gets its own dict, nested in the real one. Never raises, like CPython. */
static PyObject *realm_dict(PyObject *d, void *address) {
    if (!d) return NULL;
    PyObject *key = realm_key(address);
    if (!key || key == Py_None) {
        PyErr_Clear();
        return d;
    }
    PyObject *own = PyDict_GetItemWithError(d, key);
    if (!own) {
        if (PyErr_Occurred()) {
            PyErr_Clear();
            return d;
        }
        own = PyDict_New();
        if (!own || PyDict_SetItem(d, key, own) < 0) {
            Py_XDECREF(own);
            PyErr_Clear();
            return d;
        }
        Py_DECREF(own);  /* the outer dict holds it */
    }
    return own;
}

static PyObject *w_thread_state_get_dict(void) {
    return realm_dict(PyThreadState_GetDict(), RETURN_ADDRESS());
}

static PyObject *w_thread_state_get_dict_of(void *tstate) {
    return realm_dict(r.thread_dict_of(tstate), RETURN_ADDRESS());
}

static PyObject *w_interpreter_state_get_dict(void *interp) {
    return realm_dict(r.interp_dict(interp), RETURN_ADDRESS());
}

/* Functions that create or register a module under a name: the name is mapped through the
 * caller's realm ("numpy.x" -> "_subenv.<realm>.numpy.x"), then CPython does the rest. */
static PyObject *map_name(PyObject *name, void *address) {  /* new reference */
    if (!resolve_name) return not_configured();
    PyObject *caller = caller_path(address);
    if (!caller) return NULL;
    PyObject *mapped = PyObject_CallFunction(resolve_name, "OO", name, caller);
    Py_DECREF(caller);
    return mapped;
}

static PyObject *map_cname(const char *name, void *address) {
    PyObject *n = PyUnicode_FromString(name);
    if (!n) return NULL;
    PyObject *mapped = map_name(n, address);
    Py_DECREF(n);
    return mapped;
}

static PyObject *w_add_module_object(PyObject *name) {  /* borrowed, like CPython's */
    PyObject *mapped = map_name(name, RETURN_ADDRESS());
    if (!mapped) return NULL;
    PyObject *m = r.add_module_object(mapped);  /* sys.modules keeps it alive */
    Py_DECREF(mapped);
    return m;
}

static PyObject *w_add_module(const char *name) {  /* borrowed */
    PyObject *mapped = map_cname(name, RETURN_ADDRESS());
    if (!mapped) return NULL;
    PyObject *m = r.add_module_object(mapped);
    Py_DECREF(mapped);
    return m;
}

static PyObject *w_add_module_ref(const char *name) {  /* new reference */
    PyObject *mapped = map_cname(name, RETURN_ADDRESS());
    if (!mapped) return NULL;
    PyObject *m = r.add_module_object(mapped);
    Py_DECREF(mapped);
    Py_XINCREF(m);
    return m;
}

static PyObject *exec_code(const char *name, PyObject *co, const char *pathname, const char *cpathname,
                           void *address) {
    PyObject *mapped = map_cname(name, address);
    if (!mapped) return NULL;
    const char *utf8 = PyUnicode_AsUTF8AndSize(mapped, NULL);
    PyObject *m = utf8 ? r.exec_code(utf8, co, pathname, cpathname) : NULL;
    Py_DECREF(mapped);
    return m;
}

static PyObject *w_exec_code_module(const char *name, PyObject *co) {
    return exec_code(name, co, NULL, NULL, RETURN_ADDRESS());
}

static PyObject *w_exec_code_module_ex(const char *name, PyObject *co, const char *pathname) {
    return exec_code(name, co, pathname, NULL, RETURN_ADDRESS());
}

static PyObject *w_exec_code_module_with_pathnames(const char *name, PyObject *co, const char *pathname,
                                                   const char *cpathname) {
    return exec_code(name, co, pathname, cpathname, RETURN_ADDRESS());
}

static PyObject *w_exec_code_module_object(PyObject *name, PyObject *co, PyObject *pathname, PyObject *cpathname) {
    PyObject *mapped = map_name(name, RETURN_ADDRESS());
    if (!mapped) return NULL;
    PyObject *m = r.exec_code_object(mapped, co, pathname, cpathname);
    Py_DECREF(mapped);
    return m;
}

static int w_set_module(PyObject *name, PyObject *module) {
    PyObject *mapped = map_name(name, RETURN_ADDRESS());
    if (!mapped) return -1;
    int rc = r.set_module(mapped, module);
    Py_DECREF(mapped);
    return rc;
}

static int w_set_module_string(const char *name, PyObject *module) {
    PyObject *mapped = map_cname(name, RETURN_ADDRESS());
    if (!mapped) return -1;
    int rc = r.set_module(mapped, module);
    Py_DECREF(mapped);
    return rc;
}

/* Private spellings of PyImport_ImportModuleAttr(String) (3.12, 3.13). */
static PyObject *w_private_get_module_attr(PyObject *modname, PyObject *attrname) {
    void *address = RETURN_ADDRESS();
    PyObject *path = PyUnicode_FromFormat("%U.%U", modname, attrname);
    if (!path) return NULL;
    PyObject *res = call_attr(path, address);
    Py_DECREF(path);
    return res;
}

static PyObject *w_private_get_module_attr_string(const char *modname, const char *attrname) {
    void *address = RETURN_ADDRESS();
    PyObject *path = PyUnicode_FromFormat("%s.%s", modname, attrname);
    if (!path) return NULL;
    PyObject *res = call_attr(path, address);
    Py_DECREF(path);
    return res;
}

/* --- Import tables on macOS and Windows -----------------------------------------------
 * On Linux, _native.py reads GOT slots from the file (_elf.py). Here the loader's own
 * mapping is read instead: Mach-O symbol pointer sections through the indirect symbol
 * table, and a PE's import address tables. images() lists what is loaded; patch() points
 * the slots bound to the given symbols at their wrappers and returns [(slot, symbol)]. */
#if defined(__APPLE__) || defined(_WIN32)

static PyObject *patched_slot(PyObject *out, void **slot, const char *name) {
    PyObject *item = Py_BuildValue("(Ks)", (unsigned long long)(uintptr_t)slot, name);
    if (!item || PyList_Append(out, item) < 0) {
        Py_XDECREF(item);
        return NULL;
    }
    Py_DECREF(item);
    return out;
}

static int slot_target(PyObject *targets, const char *name, void **value) {  /* 1 found, 0 not, -1 error */
    PyObject *address = PyDict_GetItemString(targets, name);  /* borrowed */
    if (!address) return 0;
    *value = PyLong_AsVoidPtr(address);
    return PyErr_Occurred() ? -1 : 1;
}

static PyObject *write_failed(const char *name) {
    PyErr_Format(PyExc_ImportError,
                 "subenv could not make the import slot for %s writable; set SUBENV_NO_C_HOOKS=1 to load realms "
                 "without C import hooks", name);
    return NULL;
}
#endif

#ifdef __APPLE__
static int write_slot(void **slot, void *value) {
    mach_port_t task = mach_task_self();
    vm_address_t region = (vm_address_t)slot;
    vm_size_t size = 0;
    vm_region_basic_info_data_64_t info;
    mach_msg_type_number_t count = VM_REGION_BASIC_INFO_COUNT_64;
    mach_port_t object = MACH_PORT_NULL;
    vm_prot_t prot = VM_PROT_READ;
    if (vm_region_64(task, &region, &size, VM_REGION_BASIC_INFO_64, (vm_region_info_t)&info, &count, &object) == KERN_SUCCESS
        && region <= (vm_address_t)slot)
        prot = info.protection;
    if (object != MACH_PORT_NULL) mach_port_deallocate(task, object);
    if (prot & VM_PROT_WRITE) {
        *slot = value;
        return 0;
    }
    /* __DATA_CONST is read-only once dyld has bound it; COPY gives this process its own page. */
    if (vm_protect(task, (vm_address_t)slot, sizeof(void *), 0, VM_PROT_READ | VM_PROT_WRITE | VM_PROT_COPY) != KERN_SUCCESS)
        return -1;
    *slot = value;
    vm_protect(task, (vm_address_t)slot, sizeof(void *), 0, prot);
    return 0;
}

static PyObject *images(PyObject *self, PyObject *noargs) {
    PyObject *out = PyList_New(0);
    if (!out) return NULL;
    uint32_t n = _dyld_image_count();
    for (uint32_t i = 0; i < n; i++) {
        const struct mach_header *header = _dyld_get_image_header(i);
        const char *name = _dyld_get_image_name(i);
        if (!header || !name) continue;
        PyObject *item = Py_BuildValue("(KN)", (unsigned long long)(uintptr_t)header, PyUnicode_DecodeFSDefault(name));
        if (!item || PyList_Append(out, item) < 0) {
            Py_XDECREF(item);
            Py_DECREF(out);
            return NULL;
        }
        Py_DECREF(item);
    }
    return out;
}

static PyObject *patch(PyObject *self, PyObject *args) {
    unsigned long long base;
    PyObject *targets;
    if (!PyArg_ParseTuple(args, "KO!", &base, &PyDict_Type, &targets)) return NULL;
    PyObject *out = PyList_New(0);
    if (!out) return NULL;
    const struct mach_header_64 *header = (const struct mach_header_64 *)(uintptr_t)base;
    if (header->magic != MH_MAGIC_64) return out;
    const struct segment_command_64 *text = NULL, *linkedit = NULL;
    const struct symtab_command *symtab = NULL;
    const struct dysymtab_command *dysymtab = NULL;
    const struct load_command *cmd = (const struct load_command *)(header + 1);
    for (uint32_t i = 0; i < header->ncmds; i++, cmd = (const struct load_command *)((const char *)cmd + cmd->cmdsize)) {
        if (cmd->cmd == LC_SEGMENT_64) {
            const struct segment_command_64 *seg = (const struct segment_command_64 *)cmd;
            if (strcmp(seg->segname, SEG_TEXT) == 0) text = seg;
            else if (strcmp(seg->segname, SEG_LINKEDIT) == 0) linkedit = seg;
        } else if (cmd->cmd == LC_SYMTAB) {
            symtab = (const struct symtab_command *)cmd;
        } else if (cmd->cmd == LC_DYSYMTAB) {
            dysymtab = (const struct dysymtab_command *)cmd;
        }
    }
    if (!text || !linkedit || !symtab || !dysymtab || !dysymtab->nindirectsyms) return out;
    intptr_t slide = (intptr_t)base - (intptr_t)text->vmaddr;
    uintptr_t linkedit_base = (uintptr_t)(slide + (intptr_t)linkedit->vmaddr - (intptr_t)linkedit->fileoff);
    const struct nlist_64 *symbols = (const struct nlist_64 *)(linkedit_base + symtab->symoff);
    const char *strings = (const char *)(linkedit_base + symtab->stroff);
    const uint32_t *indirect = (const uint32_t *)(linkedit_base + dysymtab->indirectsymoff);
    cmd = (const struct load_command *)(header + 1);
    for (uint32_t i = 0; i < header->ncmds; i++, cmd = (const struct load_command *)((const char *)cmd + cmd->cmdsize)) {
        if (cmd->cmd != LC_SEGMENT_64) continue;
        const struct segment_command_64 *seg = (const struct segment_command_64 *)cmd;
        const struct section_64 *sect = (const struct section_64 *)(seg + 1);
        for (uint32_t j = 0; j < seg->nsects; j++, sect++) {
            uint32_t type = sect->flags & SECTION_TYPE;
            if (type != S_LAZY_SYMBOL_POINTERS && type != S_NON_LAZY_SYMBOL_POINTERS) continue;
            void **slots = (void **)(uintptr_t)(slide + (intptr_t)sect->addr);
            for (uint64_t k = 0; k < sect->size / sizeof(void *); k++) {
                if (sect->reserved1 + k >= dysymtab->nindirectsyms) break;
                uint32_t index = indirect[sect->reserved1 + k];
                if (index & (INDIRECT_SYMBOL_ABS | INDIRECT_SYMBOL_LOCAL) || index >= symtab->nsyms) continue;
                uint32_t strx = symbols[index].n_un.n_strx;
                if (!strx || strx >= symtab->strsize) continue;
                const char *name = strings + strx;
                if (name[0] == '_') name++;  /* C names carry a leading underscore in Mach-O */
                void *value;
                int found = slot_target(targets, name, &value);
                const char *variant = strchr(name, '$');  /* putenv$UNIX2003 is putenv */
                if (!found && variant && variant - name < 128) {
                    char plain[128];
                    memcpy(plain, name, (size_t)(variant - name));
                    plain[variant - name] = '\0';
                    found = slot_target(targets, plain, &value);
                }
                if (found < 0) goto fail;
                if (!found || slots[k] == value) continue;
                if (write_slot(&slots[k], value) < 0) {
                    write_failed(name);
                    goto fail;
                }
                if (!patched_slot(out, &slots[k], name)) goto fail;
            }
        }
    }
    return out;
fail:
    Py_DECREF(out);
    return NULL;
}
#endif /* __APPLE__ */

#ifdef _WIN32
static int write_slot(void **slot, void *value) {
    MEMORY_BASIC_INFORMATION info;
    DWORD want = PAGE_READWRITE, old;
    if (VirtualQuery(slot, &info, sizeof info) && (info.Protect & (PAGE_EXECUTE | PAGE_EXECUTE_READ | PAGE_EXECUTE_READWRITE
                                                                   | PAGE_EXECUTE_WRITECOPY)))
        want = PAGE_EXECUTE_READWRITE;  /* an import table that shares a page with code */
    if (!VirtualProtect(slot, sizeof(void *), want, &old)) return -1;
    *slot = value;
    VirtualProtect(slot, sizeof(void *), old, &old);
    return 0;
}

static PyObject *images(PyObject *self, PyObject *noargs) {
    HANDLE process = GetCurrentProcess();
    DWORD bytes = 0, capacity = 1024 * sizeof(HMODULE);
    HMODULE *modules = NULL;
    for (;;) {
        HMODULE *grown = (HMODULE *)PyMem_Realloc(modules, capacity);
        if (!grown) {
            PyMem_Free(modules);
            return PyErr_NoMemory();
        }
        modules = grown;
        if (!EnumProcessModules(process, modules, capacity, &bytes)) {
            PyMem_Free(modules);
            return PyErr_SetFromWindowsErr(0);
        }
        if (bytes <= capacity) break;
        capacity = bytes;
    }
    PyObject *out = PyList_New(0);
    wchar_t *path = (wchar_t *)PyMem_Malloc(32768 * sizeof(wchar_t));
    if (!out || !path) {
        Py_XDECREF(out);
        PyMem_Free(path);
        PyMem_Free(modules);
        return PyErr_NoMemory();
    }
    for (DWORD i = 0; i < bytes / sizeof(HMODULE); i++) {
        DWORD n = GetModuleFileNameW(modules[i], path, 32768);
        if (!n) continue;
        PyObject *item = Py_BuildValue("(KN)", (unsigned long long)(uintptr_t)modules[i], PyUnicode_FromWideChar(path, n));
        if (!item || PyList_Append(out, item) < 0) {
            Py_XDECREF(item);
            Py_CLEAR(out);
            break;
        }
        Py_DECREF(item);
    }
    PyMem_Free(path);
    PyMem_Free(modules);
    return out;
}

/* One import name table and the address table it fills; 0 on success, -1 with an exception. */
static int patch_thunks(BYTE *base, IMAGE_THUNK_DATA *names, IMAGE_THUNK_DATA *slots, PyObject *targets, PyObject *out) {
    for (; names->u1.AddressOfData; names++, slots++) {
        if (IMAGE_SNAP_BY_ORDINAL(names->u1.Ordinal)) continue;
        const char *name = (const char *)((IMAGE_IMPORT_BY_NAME *)(base + names->u1.AddressOfData))->Name;
        void *value;
        int found = slot_target(targets, name, &value);
        if (found < 0) return -1;
        void **slot = (void **)&slots->u1.Function;
        if (!found || *slot == value) continue;
        if (write_slot(slot, value) < 0) {
            write_failed(name);
            return -1;
        }
        if (!patched_slot(out, slot, name)) return -1;
    }
    return 0;
}

static PyObject *patch(PyObject *self, PyObject *args) {
    unsigned long long address;
    PyObject *targets;
    if (!PyArg_ParseTuple(args, "KO!", &address, &PyDict_Type, &targets)) return NULL;
    PyObject *out = PyList_New(0);
    if (!out) return NULL;
    BYTE *base = (BYTE *)(uintptr_t)address;
    IMAGE_DOS_HEADER *dos = (IMAGE_DOS_HEADER *)base;
    if (dos->e_magic != IMAGE_DOS_SIGNATURE) return out;
    IMAGE_NT_HEADERS *nt = (IMAGE_NT_HEADERS *)(base + dos->e_lfanew);
    if (nt->Signature != IMAGE_NT_SIGNATURE || nt->OptionalHeader.Magic != IMAGE_NT_OPTIONAL_HDR_MAGIC) return out;
    IMAGE_DATA_DIRECTORY *dirs = nt->OptionalHeader.DataDirectory;
    DWORD ndirs = nt->OptionalHeader.NumberOfRvaAndSizes;
    if (ndirs > IMAGE_DIRECTORY_ENTRY_IMPORT && dirs[IMAGE_DIRECTORY_ENTRY_IMPORT].VirtualAddress) {
        IMAGE_IMPORT_DESCRIPTOR *d = (IMAGE_IMPORT_DESCRIPTOR *)(base + dirs[IMAGE_DIRECTORY_ENTRY_IMPORT].VirtualAddress);
        for (; d->Name; d++) {
            if (!d->OriginalFirstThunk) continue;  /* names already overwritten by addresses: nothing to match */
            if (patch_thunks(base, (IMAGE_THUNK_DATA *)(base + d->OriginalFirstThunk),
                             (IMAGE_THUNK_DATA *)(base + d->FirstThunk), targets, out) < 0) goto fail;
        }
    }
    if (ndirs > IMAGE_DIRECTORY_ENTRY_DELAY_IMPORT && dirs[IMAGE_DIRECTORY_ENTRY_DELAY_IMPORT].VirtualAddress) {
        IMAGE_DELAYLOAD_DESCRIPTOR *d =
            (IMAGE_DELAYLOAD_DESCRIPTOR *)(base + dirs[IMAGE_DIRECTORY_ENTRY_DELAY_IMPORT].VirtualAddress);
        for (; d->DllNameRVA; d++) {
            if (!(d->Attributes.AllAttributes & 1) || !d->ImportNameTableRVA) continue;  /* RVA-based only */
            if (patch_thunks(base, (IMAGE_THUNK_DATA *)(base + d->ImportNameTableRVA),
                             (IMAGE_THUNK_DATA *)(base + d->ImportAddressTableRVA), targets, out) < 0) goto fail;
        }
    }
    return out;
fail:
    Py_DECREF(out);
    return NULL;
}
#endif /* _WIN32 */

/* --- Run-time lookups ---------------------------------------------------------------
 * A realm object can skip its import table and ask for a function by name: dlsym (and
 * glibc's dlvsym) or GetProcAddress. Those are patched in realm objects too, and when the
 * answer is the real function behind one of the wrappers above (or a guard wrapper while the
 * guard is on), the wrapper is handed out instead. The table is plain C, set from
 * set_lookups(): lookups run without the GIL, in any thread. */
#define MAX_LOOKUPS 256
static struct { char name[64]; void *wrapper; void *real[3]; } lookups[MAX_LOOKUPS];
static int lookup_count = 0;

#ifdef _WIN32
static void canonical(const char *name, void *out[3]) {
    /* Where each name really lives: CPython's DLL, the C runtime, kernel32 and kernelbase. */
    static const wchar_t *modules[] = {L"ucrtbase.dll", L"kernel32.dll", L"kernelbase.dll"};
    int n = 0;
    void *p = real(name);
    if (p) out[n++] = p;
    for (int i = 0; i < 3 && n < 3; i++) {
        HMODULE m = GetModuleHandleW(modules[i]);
        p = m ? (void *)GetProcAddress(m, name) : NULL;
        if (p && (n == 0 || out[n - 1] != p)) out[n++] = p;
    }
}
#else
static void canonical(const char *name, void *out[3]) { out[0] = dlsym(RTLD_DEFAULT, name); }
#endif

static void *swap(const char *name, void *found) {
    if (!found || !name) return found;
    for (int i = 0; i < lookup_count; i++) {
        if (strcmp(lookups[i].name, name) != 0) continue;
        for (int j = 0; j < 3; j++)
            if (lookups[i].real[j] == found) return lookups[i].wrapper;
        return found;  /* another library's function of the same name */
    }
    return found;
}

#ifdef _WIN32
static FARPROC WINAPI w_get_proc_address(HMODULE module, LPCSTR name) {
    FARPROC found = GetProcAddress(module, name);
    if ((uintptr_t)name >> 16 == 0) return found;  /* by ordinal: no name to match */
    return (FARPROC)swap(name, (void *)found);
}
#else
static void *w_dlsym(void *handle, const char *name) {
    /* Not caller-sensitive here except for RTLD_NEXT, which then counts from this helper:
     * the same answer for anything defined once in the global scope. */
    return swap(name, dlsym(handle, name));
}
#ifdef __linux__
static void *w_dlvsym(void *handle, const char *name, const char *version) {
    return swap(name, dlvsym(handle, name, version));
}
#endif
#endif

/* set_lookups({symbol: wrapper address}): the wrappers dlsym and GetProcAddress hand out. */
static PyObject *set_lookups(PyObject *self, PyObject *args) {
    PyObject *table, *key, *value;
    Py_ssize_t pos = 0;
    if (!PyArg_ParseTuple(args, "O!", &PyDict_Type, &table)) return NULL;
    int n = 0;
    lookup_count = 0;  /* called before any realm object is patched; never while lookups run */
    while (PyDict_Next(table, &pos, &key, &value)) {
        const char *name = PyUnicode_AsUTF8AndSize(key, NULL);
        if (!name) return NULL;
        void *wrapper = PyLong_AsVoidPtr(value);
        if (PyErr_Occurred()) return NULL;
        if (strlen(name) >= sizeof lookups[0].name || n >= MAX_LOOKUPS) continue;
        snprintf(lookups[n].name, sizeof lookups[n].name, "%s", name);
        lookups[n].wrapper = wrapper;
        lookups[n].real[0] = lookups[n].real[1] = lookups[n].real[2] = NULL;
        canonical(name, lookups[n].real);
        n++;
    }
    lookup_count = n;
    Py_RETURN_NONE;
}

/* lookup_wrappers() -> {"dlsym"/"dlvsym"/"GetProcAddress": address of its wrapper} */
static PyObject *lookup_wrappers(PyObject *self, PyObject *noargs) {
    PyObject *out = PyDict_New();
    if (!out) return NULL;
    struct { const char *symbol; void *wrapper; } table[] = {
#ifdef _WIN32
        {"GetProcAddress", (void *)w_get_proc_address},
#else
        {"dlsym", (void *)w_dlsym},
#ifdef __linux__
        {"dlvsym", (void *)w_dlvsym},
#endif
#endif
    };
    for (size_t i = 0; i < sizeof(table) / sizeof(table[0]); i++) {
        PyObject *address = PyLong_FromUnsignedLongLong((unsigned long long)(uintptr_t)table[i].wrapper);
        if (!address || PyDict_SetItemString(out, table[i].symbol, address) < 0) {
            Py_XDECREF(address);
            Py_DECREF(out);
            return NULL;
        }
        Py_DECREF(address);
    }
    return out;
}

static PyObject *configure(PyObject *self, PyObject *args) {
    PyObject *fns[6];
    if (!PyArg_ParseTuple(args, "OOOOOO", &fns[0], &fns[1], &fns[2], &fns[3], &fns[4], &fns[5])) return NULL;
    PyObject **slots[6] = {&resolve_level, &resolve_leaf, &resolve_get, &resolve_attr, &resolve_realm, &resolve_name};
    for (int i = 0; i < 6; i++) {
        PyObject *previous = *slots[i];
        Py_INCREF(fns[i]);
        *slots[i] = fns[i];
        Py_XDECREF(previous);
    }
    Py_RETURN_NONE;
}

static PyObject *wrappers(PyObject *self, PyObject *noargs) {
    struct { const char *symbol; void *wrapper; int needs; } table[] = {
        {"PyImport_ImportModuleLevelObject", (void *)w_import_module_level_object, 1},
        {"PyImport_ImportModuleLevel", (void *)w_import_module_level, 1},
        {"PyImport_Import", (void *)w_import, 1},
        {"PyImport_ImportModule", (void *)w_import_module, 1},
        {"PyImport_ImportModuleNoBlock", (void *)w_import_module_no_block, 1},
        {"PyImport_GetModule", (void *)w_get_module, 1},
        {"_PyImport_GetModuleId", (void *)w_get_module_id, 1},
        {"PyCapsule_Import", (void *)w_capsule_import, 1},
        {"PyImport_ImportModuleAttr", (void *)w_import_module_attr, 1},
        {"PyImport_ImportModuleAttrString", (void *)w_import_module_attr_string, 1},
        {"_PyImport_GetModuleAttr", (void *)w_private_get_module_attr, 1},
        {"_PyImport_GetModuleAttrString", (void *)w_private_get_module_attr_string, 1},
        {"PyThreadState_GetDict", (void *)w_thread_state_get_dict, 1},
        {"_PyThreadState_GetDict", (void *)w_thread_state_get_dict_of, r.thread_dict_of != NULL},
        {"PyInterpreterState_GetDict", (void *)w_interpreter_state_get_dict, r.interp_dict != NULL},
        {"PyImport_AddModuleObject", (void *)w_add_module_object, r.add_module_object != NULL},
        {"PyImport_AddModule", (void *)w_add_module, r.add_module_object != NULL},
        {"PyImport_AddModuleRef", (void *)w_add_module_ref, r.add_module_object != NULL},
        {"PyImport_ExecCodeModule", (void *)w_exec_code_module, r.exec_code != NULL},
        {"PyImport_ExecCodeModuleEx", (void *)w_exec_code_module_ex, r.exec_code != NULL},
        {"PyImport_ExecCodeModuleWithPathnames", (void *)w_exec_code_module_with_pathnames, r.exec_code != NULL},
        {"PyImport_ExecCodeModuleObject", (void *)w_exec_code_module_object, r.exec_code_object != NULL},
        {"_PyImport_SetModule", (void *)w_set_module, r.set_module != NULL},
        {"_PyImport_SetModuleString", (void *)w_set_module_string, r.set_module != NULL},
    };
    PyObject *out = PyDict_New();
    if (!out) return NULL;
    for (size_t i = 0; i < sizeof(table) / sizeof(table[0]); i++) {
        if (!table[i].needs) continue;
        PyObject *address = PyLong_FromUnsignedLongLong((unsigned long long)(uintptr_t)table[i].wrapper);
        if (!address || PyDict_SetItemString(out, table[i].symbol, address) < 0) {
            Py_XDECREF(address);
            Py_DECREF(out);
            return NULL;
        }
        Py_DECREF(address);
    }
    return out;
}

static PyMethodDef methods[] = {
    {"configure", configure, METH_VARARGS, "configure(level, leaf, get, attr, realm, name): set the Python resolvers"},
    {"wrappers", wrappers, METH_NOARGS, "{symbol: address of its wrapper} for the symbols this interpreter has"},
    {"lookup_wrappers", lookup_wrappers, METH_NOARGS, "{dlsym/dlvsym/GetProcAddress: address of its wrapper}"},
    {"set_lookups", set_lookups, METH_VARARGS, "set_lookups({symbol: wrapper}): what run-time lookups hand out"},
#if defined(__APPLE__) || defined(_WIN32)
    {"images", images, METH_NOARGS, "[(load address, path)] of the loaded images"},
    {"patch", patch, METH_VARARGS, "patch(load address, {symbol: address}) -> [(slot, symbol)] rewritten"},
#endif
#ifdef SUBENV_GUARD_AVAILABLE
    {"guard_wrappers", guard_wrappers, METH_NOARGS, "{C library symbol: address of its guard wrapper}"},
    {"guard_configure", guard_configure, METH_VARARGS, "guard_configure(mode, realm names): 0 off, 1 log, 2 warn, 3 deny"},
    {"guard_register", guard_register, METH_VARARGS, "guard_register(address in object, realm index)"},
    {"guard_events", guard_events, METH_NOARGS, "[(realm, function, category, calls)] seen by the guard"},
#endif
    {NULL, NULL, 0, NULL},
};

static struct PyModuleDef module_def = {PyModuleDef_HEAD_INIT, "_chook", NULL, -1, methods};

PyMODINIT_FUNC PyInit__chook(void) {
    load_real();
    return PyModule_Create(&module_def);
}
