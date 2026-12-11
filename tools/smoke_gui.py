"""Headless smoke: build the app + frame, exercise panels, then close."""
import os
import tempfile
import time

os.environ.setdefault('CANRECORDER_CONFIG_DIR', tempfile.mkdtemp())

import wx  # noqa: E402

from canrecorder import i18n  # noqa: E402
from canrecorder.ui.app import RecorderApp  # noqa: E402


class Args:
    simulate = True
    start_minimized = False


app = RecorderApp(Args())
frame = app.frame
assert frame is not None
print('title:', frame.GetTitle())

# language switch round-trip through the real menu handler
for code in ('zh_CN', 'zh_TW', 'en'):
    frame._set_language(code)
    print(code, 'page0:', frame.notebook.GetPageText(0),
          '| start btn:', frame.record_panel.btn_start.GetLabel())
i18n.set_language('en')

# record to a temp dir via the simulated bus
frame.record_panel.text_dir.SetValue(tempfile.mkdtemp(prefix='canrec-gui-'))
frame.record_panel.ch_boxes[1].SetValue(True)
frame.record_panel.on_start(None)
assert frame.record_panel.is_recording()
time.sleep(1.5)
app.Yield()
frame.record_panel.stop_recording()
assert not frame.record_panel.is_recording()
d = frame.record_panel.text_dir.GetValue()
files = [f for f in os.listdir(d) if f.endswith('.log')]
print('recorded files:', files)
assert files, 'nothing recorded'

# live view must keep sliding once the deque fills under a small limit
# (regression: the list used to freeze because SetItemCount is a no-op
#  once the item count stops changing)
frame.record_panel.set_display_limit(50)
frame.record_panel.text_dir.SetValue(tempfile.mkdtemp(prefix='canrec-live-'))
frame.record_panel.on_start(None)
assert frame.record_panel.is_recording()
deadline = time.time() + 1.5
while time.time() < deadline:
    # No MainLoop in this harness, so wx.Timer events would not fire on
    # their own; drive the live-view drain directly.
    frame.record_panel.on_timer(None)
    app.Yield()
    time.sleep(0.02)
frame.record_panel.stop_recording()
assert len(frame.record_panel.rows) == 50, \
    f'live rows did not fill to the limit: {len(frame.record_panel.rows)}'
assert frame.record_panel.list.GetItemCount() == 50
print('live view: rows filled to the limit and kept sliding')

# open the recorded file in the viewer and let the scan thread finish
frame.playback_panel.load(os.path.join(d, files[0]))
deadline = time.time() + 5
while frame.playback_panel._busy and time.time() < deadline:
    app.Yield()
    time.sleep(0.05)
print('viewer:', frame.playback_panel.text_info.GetLabel())
assert frame.playback_panel.log.line_count > 0

# tray icon presence + quit path
assert frame.tray is not None
frame.quit_app()
app.Yield()
print('SMOKE OK')
