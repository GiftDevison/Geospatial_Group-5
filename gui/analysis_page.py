"""Analysis inputs, geographic scope, and progress controls."""
from qgis.PyQt.QtCore import pyqtSignal
from qgis.PyQt.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QLabel,
    QComboBox, QGroupBox, QFormLayout, QDoubleSpinBox, QPushButton,
    QProgressBar, QTextEdit, QCheckBox)


class AnalysisPage(QWidget):
    priority_requested = pyqtSignal()

    def __init__(self, run_callback, clear_callback, cancel_callback, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Choose an analysis, select its inputs and geographic scope, then run."))
        self.kind = QComboBox()
        self.kind.addItems(["School distribution by boundary", "Nearest-school accessibility",
                            "Euclidean school buffers", "School density (kernel heatmap)"])
        self.datasets = {}
        self.kind.currentIndexChanged.connect(lambda *_: self.refresh_inputs(self.datasets))
        self.kind.currentIndexChanged.connect(self._update_method_note)
        layout.addWidget(self.kind)
        self.method_note = QLabel(); self.method_note.setWordWrap(True)
        self.method_note.setStyleSheet("padding:7px;background:#f5f3e8"); layout.addWidget(self.method_note)

        self.scope_box = QGroupBox("Analysis scope")
        scope_layout = QVBoxLayout(self.scope_box)
        scope_form = QFormLayout()
        self.scope = QComboBox()
        self.scope.addItems(["National — all available data", "District", "Traditional Authority"])
        self.scope.currentIndexChanged.connect(self._scope_changed)
        scope_form.addRow("Scope:", self.scope)
        scope_layout.addLayout(scope_form)
        (self.district_box, self.district_layer, self.district_field,
         self.district_value) = self._make_area_selector("District")
        (self.ta_box, self.ta_layer, self.ta_field,
         self.ta_value) = self._make_area_selector("Traditional Authority")
        scope_layout.addWidget(self.district_box); scope_layout.addWidget(self.ta_box)
        self.include_outside_schools = QCheckBox(
            "Include schools outside the selected area when finding the nearest school")
        self.include_outside_schools.setChecked(True)
        self.include_outside_schools.setToolTip(
            "When enabled, schools outside the selected district or Traditional Authority can be nearest-school candidates. "
            "Settlement results are still limited to the selected area.")
        scope_layout.addWidget(self.include_outside_schools)
        layout.addWidget(self.scope_box)

        self.district_layer.currentIndexChanged.connect(lambda *_: self._populate_scope_fields("district"))
        self.district_field.currentIndexChanged.connect(lambda *_: self._populate_scope_values("district"))
        self.ta_layer.currentIndexChanged.connect(lambda *_: self._populate_scope_fields("ta"))
        self.ta_field.currentIndexChanged.connect(lambda *_: self._populate_scope_values("ta"))

        self.input_box = QGroupBox("Analysis inputs"); self.form = QFormLayout(self.input_box)
        layout.addWidget(self.input_box)
        controls = QHBoxLayout()
        self.threshold = QDoubleSpinBox(); self.threshold.setRange(0.1, 500); self.threshold.setValue(5); self.threshold.setSuffix(" km threshold / buffer")
        self.radius = QDoubleSpinBox(); self.radius.setRange(100, 100000); self.radius.setValue(5000); self.radius.setSuffix(" m heatmap radius")
        self.pixel = QDoubleSpinBox(); self.pixel.setRange(25, 5000); self.pixel.setValue(250); self.pixel.setSuffix(" m pixel")
        self.run_button = QPushButton("Run analysis"); self.run_button.clicked.connect(run_callback)
        clear = QPushButton("Clear results"); clear.clicked.connect(clear_callback)
        self.cancel_button = QPushButton("Cancel analysis"); self.cancel_button.clicked.connect(cancel_callback)
        self.cancel_button.setEnabled(False)
        for widget in (self.threshold, self.radius, self.pixel, self.run_button, clear, self.cancel_button): controls.addWidget(widget)
        layout.addLayout(controls)
        self.progress_label = QLabel("Ready")
        self.progress = QProgressBar(); self.progress.setRange(0, 100); self.progress.setValue(0)
        layout.addWidget(self.progress_label); layout.addWidget(self.progress)
        self.output = QTextEdit(); self.output.setReadOnly(True)
        self.output.setPlaceholderText("Analysis summary and output layer details appear here."); layout.addWidget(self.output)
        self.priority_button = QPushButton("Open Priority Areas for a completed accessibility result…")
        self.priority_button.clicked.connect(self.priority_requested.emit)
        layout.addWidget(self.priority_button)
        self.inputs = {}; self.level = None
        self.refresh_inputs({})
        self._scope_changed()

    def _make_area_selector(self, title):
        box = QGroupBox(title + " selection")
        form = QFormLayout(box)
        layer = QComboBox(); field = QComboBox(); value = QComboBox()
        form.addRow(title + " boundary layer:", layer)
        form.addRow("Name/ID field:", field)
        form.addRow(title + ":", value)
        return box, layer, field, value

    def set_running(self, running, message="Ready", cancellable=None):
        self.run_button.setEnabled(not running)
        self.cancel_button.setEnabled(running if cancellable is None else cancellable)
        self.progress_label.setText(message)
        if not running: self.progress.setValue(0)

    def update_progress(self, progress):
        value = max(0, min(100, int(progress)))
        self.progress.setValue(value)
        self.progress_label.setText("Accessibility calculation: {}%".format(value))

    def refresh_inputs(self, datasets):
        self.datasets = datasets
        self._refresh_scope_layers()
        while self.form.rowCount(): self.form.removeRow(0)
        self.inputs = {}
        kind = self.kind.currentIndex()
        roles = (["Schools", "Traditional Authority boundaries", "District boundaries"] if kind == 0
                 else ["Schools", "Settlements"] if kind == 1 else ["Schools"])
        for role in roles:
            combo = QComboBox(); combo.addItem("Select a layer…", "")
            for layer_id, (layer, assigned) in datasets.items():
                if assigned == role and layer.isValid(): combo.addItem(layer.name(), layer_id)
            self.inputs[role] = combo; self.form.addRow(role + ":", combo)
        if kind == 0:
            self.level = QComboBox(); self.level.addItems(["Traditional Authority", "District"])
            self.form.addRow("Distribution breakdown:", self.level)
        self._update_method_note()
        self._scope_changed()

    def _refresh_scope_layers(self):
        for prefix, role in (("district", "District boundaries"), ("ta", "Traditional Authority boundaries")):
            layer_combo = getattr(self, prefix + "_layer")
            current = layer_combo.currentData()
            layer_combo.blockSignals(True); layer_combo.clear(); layer_combo.addItem("Select a boundary layer…", "")
            for layer_id, (layer, assigned) in self.datasets.items():
                if assigned == role and layer.isValid(): layer_combo.addItem(layer.name(), layer_id)
            index = layer_combo.findData(current) if current else -1
            layer_combo.setCurrentIndex(index if index >= 0 else (1 if layer_combo.count() == 2 else 0))
            layer_combo.blockSignals(False)
            self._populate_scope_fields(prefix)

    def _populate_scope_fields(self, prefix):
        layer_combo = getattr(self, prefix + "_layer")
        field_combo, value_combo = getattr(self, prefix + "_field"), getattr(self, prefix + "_value")
        current = field_combo.currentData()
        layer_info = self.datasets.get(layer_combo.currentData())
        field_combo.blockSignals(True); field_combo.clear(); field_combo.addItem("Select a field…", "")
        if layer_info:
            for field in layer_info[0].fields(): field_combo.addItem(field.name(), field.name())
        index = field_combo.findData(current) if current else -1
        field_combo.setCurrentIndex(index if index >= 0 else (1 if field_combo.count() > 1 else 0))
        field_combo.blockSignals(False)
        self._populate_scope_values(prefix)

    def _populate_scope_values(self, prefix):
        layer_combo = getattr(self, prefix + "_layer")
        field_combo, value_combo = getattr(self, prefix + "_field"), getattr(self, prefix + "_value")
        old_value = value_combo.currentData()
        layer_info = self.datasets.get(layer_combo.currentData())
        field_name = field_combo.currentData()
        value_combo.blockSignals(True); value_combo.clear(); value_combo.addItem("Select an area…", None)
        if layer_info and field_name:
            layer = layer_info[0]; unique = {}
            for feature in layer.getFeatures():
                value = feature[field_name]
                if value is None or not str(value).strip(): continue
                unique.setdefault(str(value), value)
            for label in sorted(unique, key=lambda item: item.casefold()): value_combo.addItem(label, unique[label])
        index = value_combo.findData(old_value) if old_value is not None else -1
        if index >= 0: value_combo.setCurrentIndex(index)
        value_combo.blockSignals(False)

    def scope_selection(self):
        if self.scope.currentIndex() == 0: return "National", None, None, None
        prefix = "district" if self.scope.currentIndex() == 1 else "ta"
        label = "District" if prefix == "district" else "Traditional Authority"
        layer_id = getattr(self, prefix + "_layer").currentData()
        field_name = getattr(self, prefix + "_field").currentData()
        value = getattr(self, prefix + "_value").currentData()
        if not layer_id or not field_name or value is None:
            raise ValueError("Select a valid {} boundary layer, field, and area.".format(label))
        return label, layer_id, field_name, value

    def _scope_changed(self):
        if hasattr(self, "district_box"):
            self.district_box.setVisible(self.scope.currentIndex() == 1)
            self.ta_box.setVisible(self.scope.currentIndex() == 2)
            self.include_outside_schools.setVisible(self.scope.currentIndex() > 0 and self.kind.currentIndex() == 1)

    def selected_layer_id(self, role):
        combo = self.inputs.get(role)
        return combo.currentData() if combo else None

    def _update_method_note(self):
        notes = ["Counts school points inside the selected boundary polygons.",
                 "Uses geodesic straight-line distance to the nearest school. Road-network routing is unavailable; these results are not travel distances. Beyond-threshold communities are potentially underserved.",
                 "Creates circular Euclidean buffers in a metre-based Malawi projection; these are not road service areas.",
                 "Kernel density estimates the concentration of school points per map area. It does not measure school capacity or accessibility."]
        if hasattr(self, "method_note"):
            self.method_note.setText(notes[self.kind.currentIndex()])
            self._scope_changed()
