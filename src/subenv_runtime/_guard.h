/* The run-time guard's entry points, defined in _guard.c (not on Windows). */
#ifndef SUBENV_GUARD_H
#define SUBENV_GUARD_H
#ifndef _WIN32
PyObject *guard_wrappers(PyObject *self, PyObject *noargs);
PyObject *guard_configure(PyObject *self, PyObject *args);
PyObject *guard_register(PyObject *self, PyObject *args);
PyObject *guard_events(PyObject *self, PyObject *noargs);
#endif
#endif
