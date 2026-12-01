"""Alignment panel reusing the accepted stream and workspace Spectrum lease."""

from copy import deepcopy
from weakref import ref

from matplotlib.patches import Rectangle
from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from labtools.config.spectrum import DETECTOR_SHAPES
from labtools.gui.alignment_gui_horiba import HoribaAlignmentWindow, NavigationToolbar
from labtools.gui.workspace_studio import (
    StudioSplit,
    add_card,
    new_page,
    scroll_content,
)
from labtools.runtime.session import ResourceBusyError


class WorkspaceAlignmentPanel(HoribaAlignmentWindow):
    def __init__(self, *, workspace, runtime, spectrum):
        self._spectrum_panel = ref(spectrum)
        self._row_overlay = None
        self._preview_artist = None
        self._candidate_rows = None
        self._drag_first = None
        self.workspace = workspace
        self._runtime = runtime
        self._workspace_lease = None
        options = deepcopy(workspace.plan.hardware_settings["detectors"])
        super().__init__(
            worker=runtime.worker, configuration_id=workspace.plan.configuration_id,
            backend=runtime.backend, options_provider=lambda preset: deepcopy(options[preset]),
        )
        self.status = self.status_label
        self.dark_checkbox.setText("Subtract a fresh dark per frame")
        self.toolbar = self.findChild(NavigationToolbar)
        self._install_view()
        self.canvas.mpl_connect("button_press_event", self._begin_row_drag)
        self.canvas.mpl_connect("motion_notify_event", self._move_row_drag)
        self.canvas.mpl_connect("button_release_event", self._end_row_drag)
        spectrum.readout_changed.connect(self._update_row_overlay)
        self.preview_combo.currentIndexChanged.connect(self._invalidate_row_drag)
        self.preset_combo.currentIndexChanged.connect(self._invalidate_row_drag)
        settings = workspace.drafts.values["spectrum"]
        self.preset_combo.setCurrentText(settings.preset)
        self.exposure_box.setValue(settings.exposure_s)
        self.gain_combo.setCurrentIndex(self.gain_combo.findData(settings.gain))
        self.speed_combo.setCurrentIndex(self.speed_combo.findData(settings.speed))
        self.centre_box.setValue((settings.start_nm + settings.end_nm) / 2)
        if workspace.drafts.alignment:
            from labtools.gui.workspace_hub import apply_alignment
            from labtools.runtime.workspace_settings import validate_alignment

            try:
                apply_alignment(self, validate_alignment(workspace, workspace.drafts.alignment))
            except (ValueError, TypeError, KeyError) as error:
                workspace.drafts.store.messages.append("Alignment preferences ignored: " + str(error))

    def _install_view(self):
        layout = new_page(self, "Alignment")
        split = StudioSplit()
        layout.addWidget(split, 1)
        left = QWidget()
        controls = QVBoxLayout(left)
        controls.setContentsMargins(0, 0, 0, 0)
        scroll, content = scroll_content()
        controls.addWidget(scroll, 1)
        self.setup_group = add_card(content, "Continuous acquisition", [
            ("Detector", self.preset_combo), ("Centre wavelength (nm)", self.centre_box),
            ("Exposure", self.exposure_box), ("Gain", self.gain_combo),
            ("Readout", self.speed_combo), ("Entrance slit width", self.slit_box),
            ("Preview", self.preview_combo), (None, self.dark_checkbox),
        ])
        note = QLabel("One connection per Start. Stop before changing acquisition settings.")
        note.setWordWrap(True)
        content.addWidget(note)
        content.addStretch(1)
        buttons = QHBoxLayout()
        self.start_button.setText("Start alignment")
        self.start_button.setObjectName("primaryButton")
        buttons.addWidget(self.start_button)
        buttons.addWidget(self.stop_button)
        controls.addLayout(buttons)
        controls.addWidget(self.status_label)
        right = QFrame()
        right.setObjectName("studioCard")
        plot = QVBoxLayout(right)
        plot.addWidget(self.toolbar)
        plot.addWidget(self.canvas, 1)
        plot.addWidget(self.autoscale)
        plot.addWidget(self.metrics)
        self.roi_note = QLabel("Drag across detector rows to select a strip. The preview stays full height.")
        self.roi_note.setWordWrap(True)
        self.roi_note.hide()
        plot.addWidget(self.roi_note)
        self.copy_roi = QPushButton("Use these rows in Spectrum")
        self.copy_roi.clicked.connect(self._copy_detector_rows)
        self.copy_roi.hide()
        plot.addWidget(self.copy_roi)
        split.addWidget(left)
        split.addWidget(right)

    def _display_frame(self, result):
        super()._display_frame(result)
        if self._image_artist is not self._preview_artist:
            self._preview_artist = self._image_artist
            self._candidate_rows = self._drag_first = self._row_overlay = None
            if self._image_artist is not None and self._backend == "simulation":
                height = DETECTOR_SHAPES[result.settings.preset][0]
                width = result.intensity.shape[1]
                self._image_artist.set_extent((-.5, width - .5, -.5, height - .5))
        self._update_row_overlay()

    def _invalidate_row_drag(self, *_):
        self._candidate_rows = self._drag_first = None
        self._update_row_overlay()

    def _image_matches_controls(self):
        return (self._latest is not None and self._latest.settings.preview_mode == "image"
                and self.preview_combo.currentData() == "image"
                and self._latest.settings.preset == self.preset_combo.currentText())

    def _detector_row(self, event):
        if (not self._image_matches_controls() or self.toolbar.mode
                or event.inaxes is not self.axes or event.ydata is None):
            return None
        height = DETECTOR_SHAPES[self.preset_combo.currentText()][0]
        return min(height - 1, max(0, int(event.ydata + .5)))

    def _begin_row_drag(self, event):
        self._drag_first = self._detector_row(event) if event.button == 1 else None
        if self._drag_first is not None:
            self._move_row_drag(event)

    def _move_row_drag(self, event):
        if self._drag_first is None:
            return
        row = self._detector_row(event)
        if row is not None:
            first, last = sorted((self._drag_first, row))
            self._candidate_rows = (first, last - first + 1)
            self._update_row_overlay()

    def _end_row_drag(self, event):
        self._move_row_drag(event)
        self._drag_first = None

    def _update_row_overlay(self):
        active = self._image_matches_controls()
        spectrum = self._spectrum_panel()
        same = active and spectrum is not None and spectrum.preset_combo.currentText() == self.preset_combo.currentText()
        self.roi_note.setVisible(active)
        self.copy_roi.setVisible(active)
        self.copy_roi.setEnabled(bool(same and self._candidate_rows))
        if not active:
            if self._row_overlay is not None:
                self._row_overlay.set_visible(False)
                self.canvas.draw_idle()
            return
        height = DETECTOR_SHAPES[self.preset_combo.currentText()][0]
        first, count = self._candidate_rows or (spectrum.detector_rows() if same else (0, 0))
        count = count or height
        if self._row_overlay is None:
            self._row_overlay = Rectangle((0, first - .5), 1, count, transform=self.axes.get_yaxis_transform(),
                                          facecolor="cyan", edgecolor="cyan", alpha=.25)
            self.axes.add_artist(self._row_overlay)
        self._row_overlay.set_y(first - .5)
        self._row_overlay.set_height(count)
        self._row_overlay.set_visible(True)
        self.roi_note.setText(f"Rows {first}-{first + count - 1} ({count} rows). " + (
            "Drag on the full frame. Apply to the next Spectrum or Hyperspectral run." if same
            else "Select the matching detector preset in Spectrum to apply this strip."))
        self.canvas.draw_idle()

    def _copy_detector_rows(self):
        spectrum = self._spectrum_panel()
        if (self._image_matches_controls() and spectrum is not None and self._candidate_rows
                and spectrum.preset_combo.currentText() == self.preset_combo.currentText()):
            spectrum.apply_detector_rows(*self._candidate_rows)
            self._candidate_rows = None
            self._update_row_overlay()
            self.roi_note.setText(self.roi_note.text() + " Applied to Spectrum.")

    def _snapshot_settings(self):
        return self._runtime.validate_alignment(super()._snapshot_settings())

    def start_alignment(self):
        if self._running or self._job is not None or self._closed or self._close_pending:
            return
        try:
            self._workspace_lease = self.workspace._ownership.reserve("Spectrum")
        except ResourceBusyError as error:
            self.status_label.setText(f"Workspace busy: {error}")
            return
        try:
            super().start_alignment()
        finally:
            if self._job is None:
                self._release_lease()

    def _release_lease(self):
        if self._workspace_lease is not None:
            self._workspace_lease.release()
            self._workspace_lease = None

    def _finish(self, message):
        # The base method is reached only after job completion, or start refusal.
        self._release_lease()
        super()._finish(message)

    def _report_job_failure(self):
        if getattr(self, "_workspace_closing", False):
            self._finish("Alignment failed; application teardown is required")
        else:
            super()._report_job_failure()

    def request_stop(self):
        self.stop_alignment()

    def closeEvent(self, event):
        if not getattr(self, "_workspace_closing", False):
            if self._job is not None:
                self._close_pending = True
                self.stop_alignment()
                event.ignore()
                return
            self._close_pending = False
            self._closed = False
            self.hide()
            event.accept()
            return
        super().closeEvent(event)
        if event.isAccepted():
            self._release_lease()
