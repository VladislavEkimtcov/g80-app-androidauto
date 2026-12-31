# -*- coding: utf-8 -*-
"""Android Auto media metadata & audio source relay (mirrors g80-app-carplay/cp_music.py)."""
import time

PLAYBACK_STOPPED = 1
PLAYBACK_PLAYING = 2
PLAYBACK_PAUSED = 3


def format_track_line(title, artist, album=u'', app=u''):
    t = (title or u'').strip()
    a = (artist or u'').strip() or (album or u'').strip()
    if t and a:
        return u'%s \u00b7 %s' % (t, a)
    if t:
        return t
    if a:
        return a
    return (app or u'Android Auto').strip()


class MusicState(object):
    def __init__(self, hold_s=15.0):
        self.hold_s = float(hold_s)
        self.state = PLAYBACK_STOPPED
        self.source_app = u''
        self.title = u''
        self.artist = u''
        self.album = u''
        self.last_audible = 0.0
        self.audible = False
        self.last_line = u''

    def on_status(self, st):
        self.state = st.get('state', self.state)
        if st.get('source_app'):
            self.source_app = st['source_app']

    def on_metadata(self, meta):
        self.title = meta.get('title', u'')
        self.artist = meta.get('artist', u'')
        self.album = meta.get('album', u'')

    def track_line(self):
        return format_track_line(self.title, self.artist, self.album, self.source_app)

    def on_audible(self, now):
        self.audible = True
        self.last_audible = now

    def on_quiet(self, now):
        self.audible = False
        self.last_audible = now

    def should_release(self, now):
        return (not self.audible) and self.last_audible > 0 and (now - self.last_audible >= self.hold_s)
