import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time

import Xlib
import Xlib.display
import Xlib.threaded  # noqa: F401
import Xlib.protocol.event
from Xlib import X, Xatom

from webx11.capture import FramebufferFile, XGetImageSource, dirty_rects, cursor_to_png
from webx11.settings import SettingsManager
from webx11.window import WindowScreenCapture, WindowInputHandler

MIN_WIDTH, MIN_HEIGHT = 200, 150


def _fbdir_root(needed_bytes, configured=None):
    """Pick a directory for Xvfb framebuffers: tmpfs (/dev/shm) when it has room."""
    candidates = [configured] if configured else []
    candidates += ['/dev/shm', tempfile.gettempdir()]
    for c in candidates:
        try:
            if c and os.path.isdir(c) and os.access(c, os.W_OK):
                if shutil.disk_usage(c).free > needed_bytes * 1.5:
                    return c
        except OSError:
            continue
    return tempfile.gettempdir()


class SingleWindowDisplay:
    def __init__(self, display_num, display_id, width=1920, height=1080, depth=24):
        self.settings = SettingsManager()
        width = max(MIN_WIDTH, min(int(width), self.settings.max_width))
        height = max(MIN_HEIGHT, min(int(height), self.settings.max_height))
        self.display_num = display_num
        self.display_name = f":{display_num}"
        self.display_id = display_id
        # screen_* is the Xvfb framebuffer size, width/height the visible area.
        # The framebuffer is sized to the configured max, not the window's start
        # size, for two reasons:
        #   1. the screen is a hard ceiling an X window can never grow past, so a
        #      screen fixed at the create size makes font zoom (Ctrl+Shift++) clip
        #      instead of enlarging the window;
        #   2. the area to the right of the visible window is off-screen scratch
        #      space where extra top-level windows (dialogs, Firefox "Save as")
        #      are parked so each can be streamed as its own WebOS window.
        # The viewport can grow up to this ceiling (resize / font zoom).
        self.view_ceiling_w = max(width, self.settings.max_width)
        self.view_ceiling_h = max(height, self.settings.max_height)
        # The framebuffer adds an off-screen park strip to the RIGHT of the
        # viewport, a full ceiling-width wide, so an extra window parked there can
        # never collide with the main view even when the main view is resized to
        # the full ceiling. (~2x the framebuffer RAM; the park strip is scratch.)
        self.screen_width = self.view_ceiling_w * 2
        self.screen_height = self.view_ceiling_h
        self.width = width
        self.height = height
        self.x = 0
        self.y = 0
        self.depth = depth
        self.xvfb_process = None
        self.x11_display = None
        self.monitor_display = None
        self.screen_capture = None
        self.input_handler = None
        self.frame_source = None
        self.fbdir = None
        self.is_running = False
        self.has_updated = False
        self.last_frame = None
        self.maxwidth = width
        self.maxheight = height
        self.still_frames = 0
        self.executable = None
        self.process = None
        # multi-window: the current primary (main) top-level window and where
        # extra windows have been parked. Placement runs on the capture thread.
        self.primary_window = None
        self._primary_wid = None   # sticky id of the window shown in THIS display
        self._primary_real = False # has the primary ever been past the size gate?
        self._stretched = {}       # wid -> own (w, h) of a small window WE stretched
        self._suppressed = {}      # wid -> until: surfaces the user just closed
        self._surf_lock = threading.Lock()
        self._hidden_since = {}    # wid -> time a confirmed surface went hidden
        self._surfaces = []        # confirmed extra-window wids (capture-thread owned)
        self._surface_seen = {}    # wid -> consecutive sightings (promotion debounce)
        self._surface_sig = None   # signature of the current extra-window set
        # incremental capture state (owned by the capture thread)
        self._prev_sums = None
        self._prev_image = None
        self.current_image = None
        self.frame_serial = 0
        self._capture_lock = threading.Lock()
        # monitoring
        self._cursor_serial = None
        self._seen_alive = False
        self._dead_checks = 0
        self.has_xfixes = False
        # layout enforcement: keep app windows matching the target size as they
        # appear or resize themselves (slow-starting apps map their window long
        # after launch, so a one-shot resize is not enough)
        self._layout_dirty = False
        self._target_dirty = False
        self._enforce_until = 0.0
        self._last_enforce = 0.0

    # ------------------------------------------------------------ lifecycle
    def start(self):
        try:
            fb_bytes = self.screen_width * self.screen_height * 4
            self.fbdir = tempfile.mkdtemp(prefix=f'webx11-{self.display_num}-',
                                          dir=_fbdir_root(fb_bytes, self.settings.fbdir))
            cmd = [
                'Xvfb', self.display_name,
                '-screen', '0', f'{self.screen_width}x{self.screen_height}x{self.depth}',
                '-fbdir', self.fbdir,
                '-ac', '-nolisten', 'tcp', '-dpi', str(self.settings.x_dpi),
            ]
            print('Starting', " ".join(cmd))
            self.xvfb_process = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

            deadline = time.time() + 10
            while True:
                if self.xvfb_process.poll() is not None:
                    raise Exception(f"Xvfb exited (is {self.display_name} already in use?)")
                if os.path.exists(os.path.join(self.fbdir, 'Xvfb_screen0')) or time.time() > deadline - 8:
                    try:
                        Xlib.display.Display(self.display_name).close()
                        break
                    except Exception:
                        pass
                if time.time() > deadline:
                    raise Exception("Xvfb failed to start")
                time.sleep(0.05)
            if self.xvfb_process.poll() is not None:
                raise Exception(f"Xvfb exited (is {self.display_name} already in use?)")

            self.x11_display = Xlib.display.Display(self.display_name)
            self.input_handler = WindowInputHandler(self)
            self.input_handler.focus_at = self.focus_window_at   # click-to-focus
            self.input_handler.focus_guard = lambda kt: self.key_focus_fix(
                self.x11_display, self._primary_wid, kt)
            self.screen_capture = WindowScreenCapture(self)
            self._open_frame_source()
            self._open_monitor()

            self.is_running = True
            print(f"Window display started on {self.display_name} (ID: {self.display_id})")
            return True

        except Exception as e:
            print(f"Failed to start window display: {e}")
            self.stop()
            return False

    def _open_frame_source(self):
        path = os.path.join(self.fbdir, 'Xvfb_screen0')
        for _ in range(40):
            if os.path.exists(path):
                try:
                    self.frame_source = FramebufferFile(path)
                    print(f"Display {self.display_id}: capturing from mmap'ed framebuffer {path}")
                    return
                except Exception as e:
                    print(f"Display {self.display_id}: framebuffer file unusable ({e})")
                    break
            time.sleep(0.05)
        print(f"Display {self.display_id}: falling back to XGetImage capture (slower)")
        self.frame_source = XGetImageSource(self.display_name)

    def _open_monitor(self):
        """Separate connection for cursor, clipboard and liveness checks.
        It also hides the X cursor so it is not baked into the framebuffer:
        the browser draws the real cursor shape instead."""
        self.monitor_display = Xlib.display.Display(self.display_name)
        root = self.monitor_display.screen().root
        # Watch for windows being created / mapped / resized so we can size late
        # or self-resizing app windows to the viewport (SubstructureNotify can be
        # selected by several clients, unlike SubstructureRedirect).
        try:
            root.change_attributes(event_mask=X.SubstructureNotifyMask)
            self.monitor_display.sync()
        except Exception as e:
            print(f"SubstructureNotify unavailable on {self.display_name}: {e}")
        try:
            if self.monitor_display.has_extension('XFIXES'):
                self.monitor_display.xfixes_query_version()
                root.xfixes_hide_cursor()
                clipboard = self.monitor_display.intern_atom('CLIPBOARD')
                self.monitor_display.xfixes_select_selection_input(root, clipboard, 1)  # SetSelectionOwnerNotifyMask
                self.monitor_display.sync()
                self.has_xfixes = True
        except Exception as e:
            print(f"XFIXES unavailable on {self.display_name}: {e}")

    def stop(self):
        """Stop the virtual display"""
        self.is_running = False
        # Kill the application AND everything it spawned. start_executable runs it
        # in its own session (os.setsid), so killing the process group takes the
        # whole tree. Then wait() to reap it: without this the app is orphaned and
        # becomes a zombie (nobody wait()s it), leaking the PID and the X / mss
        # file descriptors it held. Over a day of open/close that exhausts fds and
        # the WS server can no longer accept new display connections.
        if self.process:
            self._kill_process(self.process)
            self.process = None
        if self.screen_capture:
            try:
                self.screen_capture.close()
            except Exception:
                pass
        if self.xvfb_process:
            self._kill_process(self.xvfb_process, group=False)
            self.xvfb_process = None
        if self.x11_display:
            try:
                self.x11_display.close()
            except Xlib.error.ConnectionClosedError:
                print("Display closed.")
        print(f"Window display stopped (ID: {self.display_id})")


    @staticmethod
    def _kill_process(proc, group=True):
        """Terminate a process (its whole group when group=True) and reap it so it
        never lingers as a zombie."""
        if proc.poll() is not None:
            try:
                proc.wait(timeout=1)
            except Exception:
                pass
            return
        targets = []
        if group:
            try:
                targets.append(('group', os.getpgid(proc.pid)))
            except Exception:
                pass
        for sig in (signal.SIGTERM, signal.SIGKILL):
            if group and targets:
                try:
                    os.killpg(targets[0][1], sig)
                except Exception:
                    pass
            else:
                try:
                    proc.send_signal(sig)
                except Exception:
                    pass
            try:
                proc.wait(timeout=3)
                return
            except Exception as e:
                print(e)
                continue

    def get_display(self):
        return self.x11_display

    # -------------------------------------------------------------- capture
    def grab_image(self):
        if not self.frame_source:
            return None
        _, make = self.frame_source.grab(self.width, self.height)
        return make()

    def poll_frame(self):
        """Check the screen for changes and grab it when something changed.

        Runs in a worker thread. Per-band checksums are computed directly on
        the framebuffer, so an idle screen costs no copy and no image work.
        Returns (image, rects, keyframe); rects is [] when nothing changed.
        """
        with self._capture_lock:
            width, height = self.width, self.height
            fw = min(width, self.frame_source.width)
            fh = min(height, self.frame_source.height)
            prev = self._prev_image
            size_changed = prev is None or prev.size != (fw, fh)

            # Capture only the visible viewport rectangle (top-left of the
            # framebuffer). The framebuffer is wider than the viewport (it holds
            # the off-screen scratch strip where extra windows are parked), so a
            # region read keeps the primary stream showing just the main window
            # and ignores anything happening in the scratch area.
            probe = self.frame_source.band_sums_region(0, 0, width, height)
            if not size_changed and probe == self._prev_sums:
                return prev, [], False

            # Something changed: take ONE consistent snapshot and derive both the
            # per-band checksums and the image from it, so the dirty regions and
            # the pixels we store as 'previous' always agree.
            snap = self.frame_source.snapshot_region(0, 0, width, height)
            sums = snap.band_sums()
            image = snap.image()
            if size_changed or not self._prev_sums or len(sums) != len(self._prev_sums):
                bands = None
            else:
                bands = [i for i, (a, b) in enumerate(zip(sums, self._prev_sums)) if a != b]
            self._prev_sums = sums
            self._prev_image = image
            self.current_image = image
            self.frame_serial += 1
            if size_changed:
                return image, [(0, 0, image.width, image.height)], True
            return image, dirty_rects(prev, image, bands), False

    def capture_window(self, compressed=False, force=False):
        """Legacy full-frame API (WebTransport)."""
        if self.screen_capture:
            return self.screen_capture.capture_window(force=force)
        return None

    # ----------------------------------------------------------- monitoring
    def poll_cursor(self):
        """Return (png_bytes, xhot, yhot) when the cursor shape changed, else None."""
        if not self.has_xfixes:
            return None
        try:
            reply = self.monitor_display.xfixes_get_cursor_image(self.monitor_display.screen().root)
        except Exception:
            return None
        if reply.cursor_serial == self._cursor_serial:
            return None
        self._cursor_serial = reply.cursor_serial
        try:
            png = cursor_to_png(reply)
        except Exception as e:
            print(f"Cursor conversion failed: {e}")
            return None
        return png, reply.xhot, reply.yhot

    _STRUCTURE_EVENTS = {
        'MapNotify', 'MapNotifyEvent', 'ConfigureNotify', 'ConfigureNotifyEvent',
        'CreateNotify', 'CreateNotifyEvent', 'UnmapNotify', 'UnmapNotifyEvent',
    }

    def poll_monitor_events(self):
        """Drain the monitor connection's event queue once.

        Returns True when the X clipboard owner changed. Also flags a layout
        pass when any window is created, mapped, unmapped or resized, so the
        capture loop can re-apply the target size to new app windows.
        """
        clipboard_changed = False
        try:
            while self.monitor_display.pending_events():
                name = self.monitor_display.next_event().__class__.__name__
                if name == 'SetSelectionOwnerNotify':
                    clipboard_changed = True
                elif name in self._STRUCTURE_EVENTS:
                    self._layout_dirty = True
        except Exception:
            pass
        return clipboard_changed

    # kept for API compatibility
    def poll_clipboard_changed(self):
        return self.poll_monitor_events()

    def poll_surface_change(self):
        """True when the confirmed set of extra windows changed since the last
        call, so the primary stream can tell the frontend to re-fetch /surfaces.
        Reads the set the capture thread already maintains in apply_target_size,
        so the frontend only ever sees the stable, debounced list (no churn)."""
        sig = tuple(self._surfaces)
        if sig != self._surface_sig:
            self._surface_sig = sig
            return True
        return False

    GAP = 8  # px between parked windows
    MIN_SURFACE_W = 240  # below this a window is a helper top-level, not a surface
    MIN_SURFACE_H = 160
    UNMAP_GRACE = 4.0    # s a confirmed surface may stay hidden before it is dropped
    SUPPRESS_SECS = 4.0  # s a user-closed surface is kept off the list

    def _window_exists(self, wid):
        """True while the X window still exists (mapped or not)."""
        try:
            self.monitor_display.create_resource_object('window', wid).get_attributes()
            return True
        except Exception:
            return False

    def _top_levels(self, conn):
        """Real top-level app windows in stacking order (bottom first).

        Excludes override-redirect menus/tooltips/combo popups and unmapped or
        1px windows, exactly like the old sizing pass, so open menus are never
        disturbed."""
        out = []
        try:
            for win in conn.screen().root.query_tree().children:
                try:
                    attrs = win.get_attributes()
                    if attrs.override_redirect or attrs.map_state != X.IsViewable:
                        continue
                    geo = win.get_geometry()
                    if geo.width <= 1 or geo.height <= 1:
                        continue
                    out.append((win, geo))
                except Exception:
                    continue
        except Exception:
            pass
        return out

    @staticmethod
    def _is_dialog(win):
        """True for a transient / modal / dialog-type window (a file chooser,
        "Save As", an alert). These belong on top of the window they came from,
        so they are left stacked there; only independent top-level windows (a new
        browser window) are promoted to their own WebOS window. Uses the window's
        own X connection, so it is safe from any thread."""
        d = win.display
        try:
            tr = win.get_full_property(Xatom.WM_TRANSIENT_FOR, Xatom.WINDOW)
            if tr is not None and tr.value is not None and len(tr.value):
                return True
        except Exception:
            pass
        try:
            prop = win.get_full_property(d.get_atom('_NET_WM_STATE'), Xatom.ATOM)
            if prop and d.get_atom('_NET_WM_STATE_MODAL') in list(prop.value):
                return True
        except Exception:
            pass
        try:
            prop = win.get_full_property(d.get_atom('_NET_WM_WINDOW_TYPE'), Xatom.ATOM)
            if prop and d.get_atom('_NET_WM_WINDOW_TYPE_DIALOG') in list(prop.value):
                return True
        except Exception:
            pass
        return False

    def apply_target_size(self):
        """Fit the main window to the viewport; park each INDEPENDENT extra
        top-level window off-screen so it can be streamed as its own WebOS window;
        leave transient/modal dialogs stacked where the toolkit put them.

        Runs on the capture thread via the monitor connection. A new browser
        window (no WM_TRANSIENT_FOR, not modal) is an independent window and gets
        parked in the off-screen scratch strip. A file chooser / "Save As" is
        transient+modal, so it is left on top of its parent and reached by
        click-to-focus. Override-redirect menus/popups are never touched.
        """
        w, h = self.width, self.height
        now = time.time()
        try:
            tops = self._top_levels(self.monitor_display)
            live_ids = {int(win.id) for win, _ in tops}
            # A surface the user just closed is kept off the list for a few
            # seconds while the app processes the close request. It EXPIRES: if
            # the app refused to close (e.g. a "close tabs?" prompt), the window
            # comes back instead of sitting invisible in the park strip forever.
            with self._surf_lock:
                for wid in [k for k, until in self._suppressed.items() if until <= now]:
                    del self._suppressed[wid]
                suppressed = set(self._suppressed)

            # independent (promotable) windows vs stacked dialogs
            indep = [(win, geo) for win, geo in tops
                     if not self._is_dialog(win) and int(win.id) not in suppressed]

            # Only REAL windows (past the size gate) can be the primary or a
            # surface. Firefox spawns several tiny helper top-levels ("Firefox",
            # 200x200 / 98x33 / 10x10); without this gate one of those can get
            # locked in as the sticky primary, pushing the real browser windows
            # out as surfaces and leaving the main view showing a dead helper.
            gated = [(win, geo) for win, geo in indep
                     if geo.width >= self.MIN_SURFACE_W and geo.height >= self.MIN_SURFACE_H]

            # Pick the primary (the window shown in THIS display). Keep it sticky
            # while its window still EXISTS and is viewable -- checked directly, not
            # via the size-filtered list, because Firefox momentarily shrinks a
            # window to 1x1 while juggling windows and _top_levels drops those.
            # Flipping the primary there would reclassify the real surface and
            # prune it out from under its open connection (the "no longer running"
            # bug). The primary is re-sized to the viewport below regardless.
            # Stickiness only applies once the primary has been a REAL window
            # (past the size gate): a real window that is momentarily shrunk keeps
            # its place, but a helper picked before the real window existed (apps
            # map their tiny helper top-levels first) gives way as soon as a real
            # window appears -- otherwise the app's main window would be pushed
            # out as a surface while the main view shows a 200x200 helper.
            # A window WE stretched to the viewport is not "real" just because it
            # is now big: only its own size counts (see self._stretched).
            gated_ids = {int(win.id) for win, _ in gated} - set(self._stretched)
            primary = None
            if self._primary_wid is not None:
                try:
                    pw = self.monitor_display.create_resource_object('window', self._primary_wid)
                    if pw.get_attributes().map_state == X.IsViewable:
                        if self._primary_wid in gated_ids:
                            self._primary_real = True
                        if self._primary_real or not gated_ids:
                            primary = pw
                except Exception:
                    primary = None
            if primary is None and gated_ids:
                primary = max((t for t in gated if int(t[0].id) in gated_ids),
                              key=lambda t: t[1].width * t[1].height)[0]
            if primary is None and indep:   # nothing real yet: show the biggest
                primary = max(indep, key=lambda t: t[1].width * t[1].height)[0]
            new_wid = int(primary.id) if primary is not None else None
            if new_wid != self._primary_wid:
                self._primary_real = new_wid in gated_ids
                # the old primary was only stretched by us: give it its own size
                # back, or it would now look like a real window (and a surface)
                old = self._primary_wid
                if old in self._stretched:
                    ow, oh = self._stretched.pop(old)
                    try:
                        self.monitor_display.create_resource_object('window', old).configure(
                            width=ow, height=oh, border_width=0)
                    except Exception:
                        pass
            self.primary_window = primary
            self._primary_wid = new_wid

            # Fit the primary to the viewport -- if it is a real window, or the
            # app's only window (single-window apps always filled the view). A
            # helper picked while the app's real window does not exist yet is
            # left at its own size, so it can never pass for a real window.
            if primary is not None:
                try:
                    pg = primary.get_geometry()
                    if new_wid in gated_ids or new_wid in self._stretched or len(indep) == 1:
                        if new_wid not in gated_ids and new_wid not in self._stretched:
                            self._stretched[new_wid] = (pg.width, pg.height)
                        if not (pg.x == 0 and pg.y == 0 and pg.width == w and pg.height == h):
                            primary.configure(x=0, y=0, width=w, height=h, border_width=0)
                except Exception:
                    pass
            # forget stretch records of windows that are gone
            for wid in [k for k in self._stretched if k not in live_ids and not self._window_exists(k)]:
                del self._stretched[wid]

            # --- decide which extra windows are "surfaces" (own WebOS window) ---
            # A surface must be independent (not a dialog), not the primary, not a
            # window the user closed, and a real size (not a tiny Firefox helper
            # top-level). It must also be seen for TWO passes before promotion, so
            # a window that only flickers into existence while Firefox builds a new
            # window is never promoted. Once confirmed, a surface stays confirmed
            # (keeps its id, its WebOS window) until its X window actually closes --
            # this stickiness is what stops the "second ghost window" churn.
            win_by_wid = {int(win.id): win for win, geo in indep}
            geo_by_wid = {int(win.id): geo for win, geo in indep}
            # surface candidates: the real (gated) windows other than the primary
            candidates = {wid for wid in gated_ids if wid != self._primary_wid}
            for wid in candidates:
                self._surface_seen[wid] = self._surface_seen.get(wid, 0) + 1
            for wid in list(self._surface_seen):
                if wid not in candidates:
                    del self._surface_seen[wid]
            # A confirmed surface that is momentarily hidden (unmapped, or shrunk
            # to nothing) is KEPT for a grace period while its window still exists:
            # GTK/Firefox unmap and remap a window while building it, and dropping
            # the surface there made the frontend close it -- which used to close
            # the real Firefox window too.
            confirmed = []
            for wid in self._surfaces:
                if wid in suppressed or wid == self._primary_wid:
                    self._hidden_since.pop(wid, None)
                    continue
                if wid in live_ids:
                    self._hidden_since.pop(wid, None)
                    confirmed.append(wid)
                    continue
                if self._window_exists(wid):
                    since = self._hidden_since.setdefault(wid, now)
                    if now - since < self.UNMAP_GRACE:
                        confirmed.append(wid)
                        continue
                self._hidden_since.pop(wid, None)
            for wid in sorted(candidates):
                if wid not in confirmed and self._surface_seen.get(wid, 0) >= 2:
                    confirmed.append(wid)
            self._surfaces = confirmed

            # A small independent window left in the park strip (an ex-surface the
            # app shrank below the size gate) would be invisible there: bring it
            # back over the viewport so it shows in the main window.
            for win, geo in indep:
                wid = int(win.id)
                if wid == self._primary_wid or wid in confirmed or wid in candidates:
                    continue
                if geo.x >= self.view_ceiling_w:
                    try:
                        win.configure(x=max(0, (w - geo.width) // 2),
                                      y=max(0, (h - geo.height) // 2), border_width=0)
                    except Exception:
                        pass

            # park confirmed surfaces in the fixed off-screen strip (x >= ceiling),
            # so they never overlap the viewport whatever its current size
            park_base = self.view_ceiling_w + self.GAP
            next_x, next_y, col_w = park_base, 0, 0
            for wid in self._surfaces:
                geo = geo_by_wid.get(wid)
                win = win_by_wid.get(wid)
                if geo is None or win is None:
                    continue
                gw, gh = geo.width, geo.height
                if next_y + gh > self.screen_height and next_y > 0:
                    next_x += col_w + self.GAP
                    next_y, col_w = 0, 0
                sx = min(next_x, max(park_base, self.screen_width - gw))
                sy = min(next_y, max(0, self.screen_height - gh))
                if geo.x != sx or geo.y != sy:
                    try:
                        win.configure(x=sx, y=sy, border_width=0)
                    except Exception:
                        pass
                next_y, col_w = sy + gh + self.GAP, max(col_w, gw)

            self.monitor_display.sync()

            # A candidate needs two passes to be promoted (debounce). Layout
            # passes are event-driven, so keep the enforce loop alive briefly
            # while any candidate is still mid-debounce -- otherwise a window that
            # maps once with no follow-up X event would stall at "seen once".
            # Likewise while a surface sits in its hidden grace period or a user
            # close is pending, so their expiry is evaluated without waiting for
            # an unrelated X event.
            if any(c < 2 for c in self._surface_seen.values()) or self._hidden_since \
                    or suppressed:
                self._enforce_until = max(self._enforce_until, time.time() + 0.8)
        except Exception as e:
            print(f"apply_target_size error: {e}")
        self.ensure_app_focus()

    def focus_window_at(self, rx, ry):
        """Give the X input focus to the top-most normal window under (rx, ry).

        Called on every mouse-press (click-to-focus). With no window manager, X
        would otherwise keep the keyboard on whichever window was focused first,
        so a second window never receives typing even after you click it. Only
        mouse-press calls this, so focus never follows the pointer and open menus
        stay open. Override-redirect popups are ignored (the app's own pointer
        grab delivers the click), so clicking a menu item is unaffected.
        """
        try:
            root = self.x11_display.screen().root
            target = None
            preferred = None
            for win in root.query_tree().children:  # bottom -> top stacking order
                try:
                    a = win.get_attributes()
                    if a.override_redirect or a.map_state != X.IsViewable:
                        continue
                    g = win.get_geometry()
                    if g.width <= 1 or g.height <= 1:
                        continue
                    if g.x <= rx < g.x + g.width and g.y <= ry < g.y + g.height:
                        target = win  # keep the last match = the top-most window
                        # ...but a small helper top-level (Firefox maps several
                        # 200x200 ones at 0,0) must not take the keyboard from
                        # the real window under it: prefer real windows/dialogs
                        if (g.width >= self.MIN_SURFACE_W and g.height >= self.MIN_SURFACE_H) \
                                or self._is_dialog(win):
                            preferred = win
                except Exception:
                    continue
            if preferred is not None:
                target = preferred
            if target is not None:
                target.set_input_focus(X.RevertToParent, X.CurrentTime)
                self.x11_display.sync()
                return int(target.id)
        except Exception as e:
            print(f"focus_window_at error: {e}")
        return None

    @staticmethod
    def _toplevel_of(conn, wid):
        """The child-of-root ancestor of an X window (its top-level)."""
        root = conn.screen().root.id
        cur = wid
        for _ in range(16):
            parent = conn.create_resource_object('window', cur).query_tree().parent
            pid = getattr(parent, 'id', parent) or 0
            if pid in (0, root):
                return cur
            cur = pid
        return cur

    def key_focus_fix(self, conn, own_wid, key_target):
        """Before keys from the WebOS window that shows `own_wid` are injected:
        if X keyboard focus currently sits in ANOTHER WebOS window's X window
        (the main window or another surface of this display), move it back to
        this one -- to the window last clicked here, else to its own window.
        Dialogs, popups and menus are never touched, and with no extra windows
        (a single-window app) this does nothing."""
        if own_wid is None:
            return
        others = set(self._surfaces)
        if self._primary_wid is not None:
            others.add(self._primary_wid)
        others.discard(own_wid)
        if not others:
            return
        cur = conn.get_input_focus().focus
        cur_id = getattr(cur, 'id', cur)
        if not isinstance(cur_id, int) or cur_id in (X.NONE, X.PointerRoot):
            return
        if self._toplevel_of(conn, cur_id) not in others:
            return
        target = own_wid
        if key_target:
            try:
                if self._toplevel_of(conn, key_target) == own_wid or key_target not in others:
                    target = key_target
            except Exception:
                pass
        conn.create_resource_object('window', target).set_input_focus(X.RevertToParent, X.CurrentTime)
        conn.sync()

    def ensure_app_focus(self):
        """Pin the X input focus to the app's top-level window.

        No window manager runs on this display, so X stays in PointerRoot mode
        and the input focus follows the pointer. When the pointer moves onto an
        app's own menu / popup (an override-redirect window), the app's main
        window gets a FocusOut, and toolkits roll the popup back up on focus
        loss -- most visibly Firefox, whose hamburger / address-bar menus close
        the instant the mouse moves over them. Giving the focus to the window
        (what a WM would do) takes the server out of PointerRoot mode, so motion
        no longer changes focus and popups stay open. Runs on the capture thread.

        Idempotent: it acts only while the focus is unset / follows the pointer
        (or is the bare root). Once the focus is pinned to a real window it stays
        there, so this becomes a no-op, and it never focuses an override-redirect
        popup, so an open menu is never disturbed.
        """
        try:
            root = self.monitor_display.screen().root
            focus = self.monitor_display.get_input_focus().focus
            focus_id = getattr(focus, 'id', focus)  # Window -> id, else the int constant
            if focus_id not in (X.NONE, X.PointerRoot, root.id):
                return
            for win in root.query_tree().children:
                try:
                    attrs = win.get_attributes()
                    if attrs.override_redirect or attrs.map_state != X.IsViewable:
                        continue
                    geo = win.get_geometry()
                    if geo.width > 1 and geo.height > 1:
                        win.set_input_focus(X.RevertToParent, X.CurrentTime)
                        self.monitor_display.sync()
                        return
                except Exception:
                    continue
        except Exception as e:
            print(f"ensure_app_focus error: {e}")

    def enforce_layout(self):
        """Re-apply the target size when a window changed or just after a
        resize/launch (apps often assert their own size right after mapping).

        A window change applies immediately; the time-based launch window is
        throttled so it never adds X round-trips to every captured frame."""
        now = time.time()
        due = self._target_dirty or self._layout_dirty
        if not due and now < self._enforce_until and now - self._last_enforce >= 0.25:
            due = True
        if due:
            self._target_dirty = False
            self._layout_dirty = False
            self._last_enforce = now
            self.apply_target_size()

    def _has_visible_windows(self):
        try:
            root = self.monitor_display.screen().root
            for w in root.query_tree().children:
                try:
                    if w.get_attributes().map_state == X.IsViewable:
                        geo = w.get_geometry()
                        if geo.width > 1 and geo.height > 1:
                            return True
                except Exception:
                    continue
        except Exception:
            return True  # be conservative
        return False

    def check_app_exited(self):
        """True once the launched app is gone (process ended and no window left)."""
        if self.executable is None:
            return False
        process_alive = self.process is not None and self.process.poll() is None
        alive = process_alive or self._has_visible_windows()
        if alive:
            self._seen_alive = True
            self._dead_checks = 0
            return False
        if not self._seen_alive:
            return False
        self._dead_checks += 1
        return self._dead_checks >= 2

    def read_clipboard(self, selection='clipboard'):
        env = dict(os.environ, DISPLAY=self.display_name)
        try:
            out = subprocess.run(['xclip', '-o', '-selection', selection], env=env,
                                 capture_output=True, timeout=1.5)
            if out.returncode == 0:
                return out.stdout.decode('utf-8', errors='replace')
        except Exception as e:
            print(f"Clipboard read failed: {e}")
        return None

    def write_clipboard(self, text):
        env = dict(os.environ, DISPLAY=self.display_name)
        data = text.encode('utf-8')
        ok = False
        for selection in ('clipboard', 'primary'):
            try:
                proc = subprocess.Popen(['xclip', '-selection', selection, '-i'], env=env,
                                        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL, start_new_session=True)
                proc.stdin.write(data)
                proc.stdin.close()
                ok = True
            except Exception as e:
                print(f"Clipboard write failed: {e}")
        # wait until xclip actually owns the selection, so a paste right after works
        deadline = time.time() + 0.5
        while ok and time.time() < deadline:
            if self.read_clipboard() == text:
                break
            time.sleep(0.02)
        return ok

    # --------------------------------------------------------------- resize
    def force_resize(self, height, width):
        """Set the target size. The actual window configure happens on the
        capture thread (apply_target_size), so only one thread ever drives this
        display's X connection for resizing. Enforced for a short window after,
        to catch apps that re-assert their own size just after being resized."""
        # clamp to the viewport ceiling, NOT the framebuffer: the area past the
        # ceiling is the off-screen park strip and must never become visible
        width = max(MIN_WIDTH, min(int(width), self.view_ceiling_w))
        height = max(MIN_HEIGHT, min(int(height), self.view_ceiling_h))
        with self._capture_lock:
            self.height = height
            self.width = width
            self.x = 0
            self.y = 0
        self._target_dirty = True
        self._enforce_until = time.time() + 1.5

    def smart_resize(self):
        """Automatically resize based on the inner windows sizes"""
        max_width, max_height = 0, 0
        for w in self.x11_display.screen().root.query_tree().children:
            try:
                geometry = w.get_geometry()
            except Exception:
                continue
            max_width = max(max_width, geometry.x + geometry.width)
            max_height = max(max_height, geometry.y + geometry.height)
        if max_width and max_height:
            with self._capture_lock:
                self.width = max(MIN_WIDTH, min(max_width, self.screen_width))
                self.height = max(MIN_HEIGHT, min(max_height, self.screen_height))
                self.x = 0
                self.y = 0

    def get_window_info(self):
        return {
            'id': self.display_id,
            'display': self.display_name,
            'width': self.width,
            'height': self.height,
            'executable': self.executable,
            'name': f"Window {self.display_id}"
        }


class SurfaceView:
    """One extra top-level X window of a SingleWindowDisplay, streamed as its own
    'display' so the frontend can show it in a separate WebOS window.

    It quacks like SingleWindowDisplay for the subset of the interface the
    WebSocket transport and input dispatch use. Capture reads only this window's
    rectangle from the parent's shared framebuffer (so one window changing never
    dirties another); input is translated to the window's parked origin and the X
    focus is pinned to this window on every click/keystroke. Display-global
    concerns (cursor, clipboard, window placement) stay with the parent.
    """

    def __init__(self, parent, display_id, window_id):
        self.parent = parent
        self.display_id = display_id
        self.window_id = int(window_id)
        self.settings = parent.settings
        self.x = 0
        self.y = 0
        self.width = 1
        self.height = 1
        self.current_image = None
        self.executable = 'surface'   # makes check_app_exited meaningful
        self.is_running = True
        self.has_updated = False
        self.last_frame = None
        self.frame_serial = 0
        self._prev_sums = None
        self._prev_image = None
        self._capture_lock = threading.Lock()
        self._missing = 0
        # own X connection for geometry/liveness reads off the capture thread
        self._conn = Xlib.display.Display(parent.display_name)
        self._win = self._conn.create_resource_object('window', self.window_id)
        # own X connection for input as well, so this surface never shares the
        # parent's connection across threads (it is created from an HTTP thread
        # while the parent's connection is in use on the event loop)
        self._input_conn = Xlib.display.Display(parent.display_name)
        self._input_win = self._input_conn.create_resource_object('window', self.window_id)
        self.input_handler = WindowInputHandler(self)
        # click-to-focus within this surface (reuses the parent's resolver, which
        # takes root coords -- _to_root already offsets by this surface's origin)
        self.input_handler.focus_at = parent.focus_window_at
        self.input_handler.focus_guard = lambda kt: parent.key_focus_fix(
            self._input_conn, self.window_id, kt)
        self._refresh_geometry()

    def get_display(self):
        return self._input_conn

    def _refresh_geometry(self):
        """Read this window's root geometry. Returns False when there is nothing
        to capture right now. Only a window that no longer EXISTS counts toward
        "missing": apps (Firefox/GTK) briefly unmap or shrink a window while
        building it, and treating that as death made the surface report the app
        as exited, which closed its WebOS window."""
        try:
            if self._win.get_attributes().map_state != X.IsViewable:
                return False   # exists but hidden for now: keep the last frame
            geo = self._win.get_geometry()
            if geo.width <= 1 or geo.height <= 1:
                return False
            self.x, self.y = int(geo.x), int(geo.y)
            self.width = max(1, min(int(geo.width), self.parent.screen_width - self.x))
            self.height = max(1, min(int(geo.height), self.parent.screen_height - self.y))
            self._missing = 0
            return True
        except Exception:
            self._mark_missing()   # BadWindow: the window is really gone
            return False

    def _mark_missing(self):
        self._missing += 1
        if self._missing >= 2:
            self.is_running = False

    # -------------------------------------------------------------- capture
    def poll_frame(self):
        with self._capture_lock:
            src = self.parent.frame_source
            if src is None or not self._refresh_geometry():
                return self._prev_image, [], False
            x, y, width, height = self.x, self.y, self.width, self.height
            prev = self._prev_image
            size_changed = prev is None or prev.size != (width, height)
            probe = src.band_sums_region(x, y, width, height)
            if not size_changed and probe == self._prev_sums:
                return prev, [], False
            snap = src.snapshot_region(x, y, width, height)
            sums = snap.band_sums()
            image = snap.image()
            if size_changed or not self._prev_sums or len(sums) != len(self._prev_sums):
                bands = None
            else:
                bands = [i for i, (a, b) in enumerate(zip(sums, self._prev_sums)) if a != b]
            self._prev_sums = sums
            self._prev_image = image
            self.current_image = image
            self.frame_serial += 1
            if size_changed:
                return image, [(0, 0, image.width, image.height)], True
            return image, dirty_rects(prev, image, bands), False

    # --- interface the transport expects; most are parent-global no-ops -----
    def poll_cursor(self):
        return None

    def poll_monitor_events(self):
        return False

    def poll_clipboard_changed(self):
        return False

    def enforce_layout(self):
        return None

    def check_app_exited(self):
        return not self.is_running

    def read_clipboard(self, selection='clipboard'):
        return self.parent.read_clipboard(selection)

    def write_clipboard(self, text):
        return self.parent.write_clipboard(text)

    def force_resize(self, height, width):
        width = max(MIN_WIDTH, min(int(width), self.parent.screen_width))
        height = max(MIN_HEIGHT, min(int(height), self.parent.screen_height))
        try:
            self._input_win.configure(width=width, height=height, border_width=0)
            self.parent.x11_display.sync()
        except Exception:
            pass

    def get_window_info(self):
        return {
            'id': self.display_id,
            'display': self.parent.display_name,
            'width': self.width,
            'height': self.height,
            'executable': self.executable,
            'name': f"Surface {self.display_id}",
        }

    def close_window(self):
        """Close the underlying X window when the user closes this WebOS window.

        Politely asks the app via WM_DELETE_WINDOW (what pressing a window's close
        button does), falling back to destroying the window. Without this the X
        window stays mapped, the primary keeps seeing it, and it is immediately
        reopened -- the "it keeps coming back" loop."""
        try:
            d = self._input_conn
            win = self._input_win
            wm_protocols = d.get_atom('WM_PROTOCOLS')
            wm_delete = d.get_atom('WM_DELETE_WINDOW')
            supports = False
            try:
                prot = win.get_full_property(wm_protocols, Xatom.ATOM)
                supports = bool(prot) and wm_delete in list(prot.value)
            except Exception:
                supports = False
            if supports:
                ev = Xlib.protocol.event.ClientMessage(
                    window=win, client_type=wm_protocols,
                    data=(32, [wm_delete, X.CurrentTime, 0, 0, 0]))
                win.send_event(ev, event_mask=X.NoEventMask)
            else:
                win.destroy()
            d.sync()
        except Exception as e:
            print(f"SurfaceView.close_window error: {e}")

    def stop(self):
        self.is_running = False
        try:
            if self.input_handler:
                self.input_handler.release_all()
        except Exception:
            pass
        for c in (self._conn, self._input_conn):
            try:
                c.close()
            except Exception:
                pass


class DisplayManager:
    def __init__(self):
        self.displays = {}
        self.surface_views = {}          # surface display_id -> SurfaceView
        self.surface_by_win = {}         # (parent_id, window_id) -> surface display_id
        self.next_display_num = 2
        self.next_display_id = 1
        self.threadlock = threading.Lock()

    def create_display(self, width=1920, height=1080):
        print('create_display:: width, height', width, height)
        with self.threadlock:
            display_num = self.next_display_num
            # skip display numbers owned by another X server (stale or foreign)
            while os.path.exists(f'/tmp/.X{display_num}-lock') or \
                    os.path.exists(f'/tmp/.X11-unix/X{display_num}'):
                display_num += 1
            self.next_display_num = display_num + 1
            display_id = self.next_display_id
            self.next_display_id += 1
        display = SingleWindowDisplay(display_num, display_id, width, height)
        if display.start():
            with self.threadlock:
                self.displays[display_id] = display
            return display
        return None

    def start_executable(self, display_id, executable_path):
        display = self.get_display(display_id)
        if not display:
            raise Exception("Unknown display", display_id)
        env = os.environ.copy()
        env['DISPLAY'] = display.display_name
        process = subprocess.Popen(
            executable_path,
            shell=True,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            preexec_fn=os.setsid
        )
        display.process = process
        display.executable = executable_path
        # wait (up to 3 s) for a first window so the initial size is right
        deadline = time.time() + 3
        while time.time() < deadline:
            time.sleep(0.1)
            try:
                if display._has_visible_windows():
                    break
            except Exception:
                break
        display.smart_resize()
        # Keep enforcing the viewport size for a while: many apps (browsers,
        # Java tools) map their real window seconds after launch, or re-assert
        # their own size once; the capture loop keeps fitting it to the window.
        display._target_dirty = True
        display._enforce_until = time.time() + 8
        return process

    def close_surface(self, sid):
        """Close a surface (an extra window shown in its own WebOS window): shut
        its real X window and mark it so the primary does not reopen it."""
        with self.threadlock:
            sv = self.surface_views.get(sid)
        if sv is None:
            return False
        try:
            with sv.parent._surf_lock:
                sv.parent._suppressed[sv.window_id] = time.time() + sv.parent.SUPPRESS_SECS
                # take it off the confirmed list NOW: until the next layout pass
                # it would still be listed, and /surfaces would rebuild it under
                # a new id (the "closed window comes straight back" bug)
                sv.parent._surfaces = [w for w in sv.parent._surfaces if w != sv.window_id]
            # Layout passes are driven by X events, and a close request the app
            # refuses produces none: keep passes running past the suppression so
            # its expiry is noticed and the still-open window comes back.
            sv.parent._enforce_until = max(sv.parent._enforce_until,
                                           time.time() + sv.parent.SUPPRESS_SECS + 1.5)
            sv.parent._target_dirty = True
        except Exception:
            pass
        try:
            sv.close_window()
        except Exception:
            pass
        with self.threadlock:
            self.surface_views.pop(sid, None)
            for k, v in list(self.surface_by_win.items()):
                if v == sid:
                    del self.surface_by_win[k]
        try:
            sv.stop()
        except Exception:
            pass
        return True

    def remove_display(self, display_id):
        # a surface id closes the underlying X window instead of a whole display
        with self.threadlock:
            is_surface = display_id in self.surface_views
        if is_surface:
            self.close_surface(display_id)
            return
        with self.threadlock:
            win = self.displays.pop(display_id, None)
            doomed = []
            if win:
                for (pid, wid), sid in list(self.surface_by_win.items()):
                    if pid == display_id:
                        doomed.append(self.surface_views.pop(sid, None))
                        del self.surface_by_win[(pid, wid)]
        for sv in doomed if win else []:
            if sv:
                try:
                    sv.stop()
                except Exception:
                    pass
        if win:
            win.stop()

    def list_surfaces(self, display_id):
        """The display's extra windows, each exposed as its own streamable id.

        The authoritative, debounced, sticky list of which windows are surfaces is
        maintained by the capture thread (SingleWindowDisplay._surfaces); this just
        reflects it: a stable id per window, created once and kept until the window
        is gone from that list. That stability is what stops the open/close churn.
        Returns None for an unknown display so the API can answer 404."""
        parent = self.displays.get(display_id)
        if parent is None:
            return None
        with parent._surf_lock:
            now = time.time()
            closing = {w for w, until in parent._suppressed.items() if until > now}
        # wids owned by the capture thread, minus any the user is closing
        confirmed = [w for w in parent._surfaces if w not in closing]

        # geometry + title for each confirmed window, plus the set of windows
        # that still exist at all (one short-lived connection)
        info = {}
        live_ids = set()
        conn = None
        try:
            conn = Xlib.display.Display(parent.display_name)
            for w in conn.screen().root.query_tree().children:
                try:
                    live_ids.add(int(w.id))
                except Exception:
                    pass
            for wid in confirmed:
                try:
                    win = conn.create_resource_object('window', wid)
                    g = win.get_geometry()
                    try:
                        name = win.get_wm_name()
                    except Exception:
                        name = None
                    info[wid] = (int(g.width), int(g.height),
                                 name if isinstance(name, str) else '')
                except Exception:
                    info[wid] = (0, 0, '')
        except Exception as e:
            print(f"list_surfaces error: {e}")
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

        # Drop a SurfaceView only when its X window is actually GONE -- never just
        # because the window temporarily left the confirmed list. Destroying it
        # while its WebOS window is still open is what makes that window show
        # "no longer running" (its WebSocket gets a 4404). If query_tree failed
        # entirely (live_ids empty), prune nothing this round.
        if live_ids:
            with self.threadlock:
                for (pid, wid), sid in list(self.surface_by_win.items()):
                    if pid == display_id and wid not in live_ids:
                        sv = self.surface_views.pop(sid, None)
                        del self.surface_by_win[(pid, wid)]
                        if sv:
                            try:
                                sv.stop()
                            except Exception:
                                pass

        result = []
        for wid in confirmed:
            gw, gh, title = info.get(wid, (0, 0, ''))
            key = (display_id, wid)
            # Reserve the id for this window ATOMICALLY. The frontend hits this
            # endpoint from several threads at once (the 2s poll and the push), so
            # a check-then-allocate that releases the lock in between would hand
            # out a different id per call for the same window -> the frontend opens
            # a window per id (the "three windows, two dead" bug). Reserving the id
            # under the lock in one step guarantees one stable id per window.
            with self.threadlock:
                sid = self.surface_by_win.get(key)
                if sid is None:
                    sid = self.next_display_id
                    self.next_display_id += 1
                    self.surface_by_win[key] = sid
                need_create = sid not in self.surface_views
            if need_create:
                try:
                    sv = SurfaceView(parent, sid, wid)   # X round-trips: not under lock
                except Exception as e:
                    print(f"SurfaceView create failed: {e}")
                    with self.threadlock:
                        if self.surface_by_win.get(key) == sid:
                            del self.surface_by_win[key]   # let a later call retry
                    continue
                with self.threadlock:
                    if sid in self.surface_views:
                        dup, sv = sv, self.surface_views[sid]   # lost the race; drop ours
                    else:
                        self.surface_views[sid] = sv
                        dup = None
                if dup is not None:
                    try:
                        dup.stop()
                    except Exception:
                        pass
            result.append({'surface': sid, 'title': title,
                           'width': gw, 'height': gh, 'primary': False})
        return result

    def resize_display(self, display_id, width, height):
        win = self.get_display(display_id)
        if win:
            win.force_resize(height, width)

    def get_display(self, display_id):
        d = self.displays.get(display_id)
        if d is not None:
            return d
        return self.surface_views.get(display_id)

    def get_all_displays(self):
        return list(self.displays.values())

    def stop_all(self):
        with self.threadlock:
            displays = list(self.displays.values())
            surfaces = list(self.surface_views.values())
            self.displays.clear()
            self.surface_views.clear()
            self.surface_by_win.clear()
        for sv in surfaces:
            try:
                sv.stop()
            except Exception:
                pass
        for display in displays:
            display.stop()
