# -*- coding: utf-8 -*-
"""Minimal X11 window helper (Python 2.6/3, ctypes + libX11) for reverse-camera check and emulator sink."""
import ctypes
import ctypes.util
import os

Window = ctypes.c_ulong
IS_VIEWABLE = 2


class XWindowAttributes(ctypes.Structure):
    _fields_ = [('x', ctypes.c_int), ('y', ctypes.c_int), ('width', ctypes.c_int),
                ('height', ctypes.c_int), ('border_width', ctypes.c_int), ('depth', ctypes.c_int),
                ('visual', ctypes.c_void_p), ('root', Window), ('class_', ctypes.c_int),
                ('bit_gravity', ctypes.c_int), ('win_gravity', ctypes.c_int),
                ('backing_store', ctypes.c_int), ('backing_planes', ctypes.c_ulong),
                ('backing_pixel', ctypes.c_ulong), ('save_under', ctypes.c_int),
                ('colormap', ctypes.c_ulong), ('map_installed', ctypes.c_int),
                ('map_state', ctypes.c_int), ('all_event_masks', ctypes.c_long),
                ('your_event_mask', ctypes.c_long), ('do_not_propagate_mask', ctypes.c_long),
                ('override_redirect', ctypes.c_int), ('screen', ctypes.c_void_p)]


_ERR = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)


def _ignore(_d, _e):
    return 0


_handler = _ERR(_ignore)


class X(object):
    def __init__(self):
        self.x = ctypes.CDLL(ctypes.util.find_library('X11') or 'libX11.so.6')
        self.x.XOpenDisplay.restype = ctypes.c_void_p
        self.x.XDefaultRootWindow.restype = Window
        self.x.XFree.argtypes = [ctypes.c_void_p]
        self.x.XSetErrorHandler(_handler)
        self.d = self.x.XOpenDisplay(None)
        if not self.d:
            raise RuntimeError('cannot open display %r' % os.environ.get('DISPLAY'))
        self.d = ctypes.c_void_p(self.d)
        self.root = self.x.XDefaultRootWindow(self.d)
        self._xext = None
        try:
            xext = ctypes.CDLL(ctypes.util.find_library('Xext') or 'libXext.so.6')
            if hasattr(xext, 'XShapeCombineRectangles'):
                xext.XShapeCombineRectangles.argtypes = [
                    ctypes.c_void_p, Window, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                    ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                ]
                self._xext = xext
        except Exception:
            self._xext = None

    def children(self, parent=None):
        r, p = Window(), Window()
        kids = ctypes.POINTER(Window)()
        n = ctypes.c_uint()
        target = self.root if parent is None else parent
        if not self.x.XQueryTree(self.d, Window(target), ctypes.byref(r), ctypes.byref(p),
                                 ctypes.byref(kids), ctypes.byref(n)):
            return []
        out = [kids[i] for i in range(n.value)]
        if kids:
            self.x.XFree(kids)
        return out

    def attrs(self, w):
        a = XWindowAttributes()
        if not self.x.XGetWindowAttributes(self.d, Window(w), ctypes.byref(a)):
            return None
        return a

    def name(self, w):
        p = ctypes.c_char_p()
        if self.x.XFetchName(self.d, Window(w), ctypes.byref(p)) and p.value is not None:
            v = p.value
            self.x.XFree(p)
            return v.decode('latin-1') if not isinstance(v, str) else v
        return ''

    def click_through(self, w):
        """Make window transparent to pointer input (XShape ShapeInput=2 empty region)."""
        if self._xext is None:
            return False
        # ShapeInput=2, ShapeSet=0, YXBanded=3
        self._xext.XShapeCombineRectangles(self.d, Window(w), 2, 0, 0, None, 0, 0, 3)
        return True

    def reparent(self, w, parent, x=0, y=0):
        self.x.XReparentWindow(self.d, Window(w), Window(parent), int(x), int(y))

    def move_resize(self, w, x, y, width, height):
        self.x.XMoveResizeWindow(self.d, Window(w), int(x), int(y), int(width), int(height))

    def raise_(self, w):
        self.x.XRaiseWindow(self.d, Window(w))

    def unmap(self, w):
        self.x.XUnmapWindow(self.d, Window(w))

    def flush(self):
        self.x.XFlush(self.d)
