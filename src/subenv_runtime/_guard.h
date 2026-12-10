/* The run-time guard's entry points, defined in _guard.c (Linux only). */
#ifndef SUBENV_GUARD_H
#define SUBENV_GUARD_H
#ifdef __linux__
PyObject *guard_wrappers(PyObject *self, PyObject *noargs);
PyObject *guard_configure(PyObject *self, PyObject *args);
PyObject *guard_register(PyObject *self, PyObject *args);
PyObject *guard_events(PyObject *self, PyObject *noargs);
#endif
#endif
