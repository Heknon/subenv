/* The run-time guard's entry points, defined in _guard.c. */
#ifndef SUBENV_GUARD_H
#define SUBENV_GUARD_H
#if defined(__linux__) || defined(__APPLE__) || defined(_WIN32)
#define SUBENV_GUARD_AVAILABLE 1
PyObject *guard_wrappers(PyObject *self, PyObject *noargs);
PyObject *guard_configure(PyObject *self, PyObject *args);
PyObject *guard_register(PyObject *self, PyObject *args);
PyObject *guard_events(PyObject *self, PyObject *noargs);
#endif
#endif
