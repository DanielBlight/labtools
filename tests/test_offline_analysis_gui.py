"""Qt acceptance contracts; skip explicitly when PyQt6 is unavailable."""
import importlib
import os
import time

import numpy as np
import pytest

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
pytest.importorskip('PyQt6')
QApplication = importlib.import_module('PyQt6.QtWidgets').QApplication
AnalysisPanel = importlib.import_module('labtools.analysis.gui').AnalysisPanel


@pytest.fixture
def panel():
    app = QApplication.instance() or QApplication([])
    widget = AnalysisPanel()
    widget.resize(1100, 760)
    widget.show()
    yield app, widget
    while widget.future is not None:
        app.processEvents()
        widget.poll()
        time.sleep(.005)
    widget.close()
    app.processEvents()


def spin(app, widget):
    deadline = time.monotonic() + 10
    while widget.future is not None:
        app.processEvents()
        widget.poll()
        assert time.monotonic() < deadline
        time.sleep(.005)
    app.processEvents()


def test_load_switch_narrow_and_invalid_controls(panel, tmp_path):
    app, widget = panel
    path = tmp_path / 'spectrum.npz'
    np.savez(path, wavelength_nm=np.arange(10.), intensity=np.arange(10.))
    widget.load_path(path)
    spin(app, widget)
    assert widget.node.kind == 'spectrum' and widget._display_valid
    widget.controls['dpi'].setText('not a number')
    widget.redraw()
    assert not widget._display_valid
    widget.reset_state()
    assert widget._display_valid
    widget.resize(480, 700)
    app.processEvents()
    assert widget.width() <= 600
    widget.close_dataset()
    assert widget.root is None


def test_failed_load_preserves_existing_dataset(panel, tmp_path):
    app, widget = panel
    path = tmp_path / 'spectrum.npz'
    np.savez(path, wavelength_nm=np.arange(10.), intensity=np.arange(10.))
    widget.load_path(path)
    spin(app, widget)
    original = widget.root
    widget.load_path(tmp_path / 'missing.npz')
    spin(app, widget)
    assert widget.root is original


def test_cube_arrow_navigation_preserves_map_and_respects_focus(panel, tmp_path):
    from types import SimpleNamespace

    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest

    app, widget = panel
    path = tmp_path / 'cube.npz'
    cube = np.arange(16., dtype=float).reshape(2, 2, 4)
    mask = np.array([[True, True], [True, False]])
    cube[~mask] = np.nan
    np.savez(path, x_v=[0., 1.], y_v=[1., 0.], wavelength_nm=np.arange(4.),
             intensity=cube, completed_mask=mask)
    widget.load_path(path)
    spin(app, widget)
    assert widget.node.kind == 'cube' and widget._display_valid
    axes = widget.figure.axes[0]
    axes.set_xlim(-.2, 1.2)
    axes.set_ylim(-.2, 1.2)  # Invert the rendered descending Y axis.
    widget.pick_pixel(SimpleNamespace(inaxes=axes, xdata=0., ydata=1., button=1))
    app.processEvents()
    QTest.keyClick(widget.canvas, Qt.Key.Key_Right)
    assert (widget.state.pixel_y, widget.state.pixel_x) == (0, 1)
    np.testing.assert_array_equal(widget._display_arrays['pixel_intensity'], cube[0, 1])
    QTest.keyClick(widget.canvas, Qt.Key.Key_Right)  # Edge.
    QTest.keyClick(widget.canvas, Qt.Key.Key_Down)  # Unacquired neighbour.
    assert (widget.state.pixel_y, widget.state.pixel_x) == (0, 1)
    QTest.keyClick(widget.canvas, Qt.Key.Key_Left)
    QTest.keyClick(widget.canvas, Qt.Key.Key_Down)
    assert (widget.state.pixel_y, widget.state.pixel_x) == (1, 0)
    assert widget.figure.axes[0] is axes
    assert axes.get_xlim() == (-.2, 1.2) and axes.get_ylim() == (-.2, 1.2)
    widget.sidebar.setCurrentIndex(1)
    field = widget.controls['pixel_x']
    field.setFocus()
    QTest.keyClick(field, Qt.Key.Key_Up)
    assert (widget.state.pixel_y, widget.state.pixel_x) == (1, 0)
