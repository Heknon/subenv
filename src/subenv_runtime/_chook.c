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

#ifdef _WIN32
#include <windows.h>
#include <intrin.h>
#define RETURN_ADDRESS() _ReturnAddress()
#else
#include <dlfcn.h>
#define RETURN_ADDRESS() __builtin_return_address(0)
#endif

/* resolve_level(name, globals, locals, fromlist, level, caller) -> module
 * resolve_leaf(name, caller) -> module
 * resolve_get(name, caller) -> module or None */
static PyObject *resolve_level = NULL, *resolve_leaf = NULL, *resolve_get = NULL;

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

static PyObject *configure(PyObject *self, PyObject *args) {
    PyObject *level, *leaf, *get;
    if (!PyArg_ParseTuple(args, "OOO", &level, &leaf, &get)) return NULL;
    Py_XDECREF(resolve_level);
    Py_XDECREF(resolve_leaf);
    Py_XDECREF(resolve_get);
    Py_INCREF(level);
    Py_INCREF(leaf);
    Py_INCREF(get);
    resolve_level = level;
    resolve_leaf = leaf;
    resolve_get = get;
    Py_RETURN_NONE;
}

static PyObject *wrappers(PyObject *self, PyObject *noargs) {
    return Py_BuildValue(
        "{s:K,s:K,s:K,s:K,s:K,s:K}",
        "PyImport_ImportModuleLevelObject", (unsigned long long)(uintptr_t)w_import_module_level_object,
        "PyImport_ImportModuleLevel", (unsigned long long)(uintptr_t)w_import_module_level,
        "PyImport_Import", (unsigned long long)(uintptr_t)w_import,
        "PyImport_ImportModule", (unsigned long long)(uintptr_t)w_import_module,
        "PyImport_ImportModuleNoBlock", (unsigned long long)(uintptr_t)w_import_module_no_block,
        "PyImport_GetModule", (unsigned long long)(uintptr_t)w_get_module);
}

static PyMethodDef methods[] = {
    {"configure", configure, METH_VARARGS, "configure(level, leaf, get): set the Python resolvers"},
    {"wrappers", wrappers, METH_NOARGS, "{symbol: address of its wrapper}"},
    {NULL, NULL, 0, NULL},
};

static struct PyModuleDef module_def = {PyModuleDef_HEAD_INIT, "_chook", NULL, -1, methods};

PyMODINIT_FUNC PyInit__chook(void) { return PyModule_Create(&module_def); }
