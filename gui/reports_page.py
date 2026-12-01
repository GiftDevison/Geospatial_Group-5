"""Configurable report selection, scope, and export controls."""
from datetime import datetime
import os

from qgis.PyQt.QtCore import pyqtSignal, QDir
from qgis.PyQt.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QFormLayout,
    QLabel, QComboBox, QPushButton, QLineEdit, QFileDialog)
from qgis.core import QgsVectorLayer


REPORT_TYPES = ("School Distribution Report", "School Accessibility Report",
                "Priority Areas Report", "Combined Report")
SCOPE_OPTIONS = ("National", "District", "Traditional Authority")


def _field_alias(fields, role):
    normalized = {"".join(ch for ch in field.name().casefold() if ch.isalnum()): index
                  for index, field in enumerate(fields)}
    aliases = {
        "District": ("districtname", "district", "districtnm", "districtn", "distname", "distnm", "distn", "dist"),
        "Traditional Authority": ("traditionalauthorityname", "traditionalauthority", "tradauthorityname",
                                  "tradauthority", "taname", "tanm", "ta"),
    }
    return next((normalized[name] for name in aliases[role] if name in normalized), -1)


class ReportsPage(QWidget):
    result_selected = pyqtSignal(int)
    export_requested = pyqtSignal(object)

    def __init__(self, csv_callback=None, pdf_callback=None, gpkg_callback=None, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Build a report from completed EduSpatial analysis outputs."))
        form = QFormLayout()
        self.report_type = QComboBox(); self.report_type.addItems(REPORT_TYPES)
        self._report_type_touched = False
        self.report_type.currentTextChanged.connect(self._report_type_changed)
        self.results = QComboBox(); self.results.currentIndexChanged.connect(self._selection_changed)
        self.scope = QComboBox(); self.scope.addItems(SCOPE_OPTIONS)
        self.scope.currentTextChanged.connect(self._populate_areas)
        self.area = QComboBox()
        form.addRow("Report type:", self.report_type)
        form.addRow("Completed analysis result:", self.results)
        form.addRow("Geographical scope:", self.scope)
        form.addRow("District or Traditional Authority:", self.area)
        layout.addLayout(form)

        format_row = QHBoxLayout()
        self.output_format = QComboBox(); self.output_format.addItems(["PDF", "CSV"])
        self.excel_available = False
        try:
            import openpyxl  # Optional dependency supplied by some QGIS Python environments.
            self.excel_available = openpyxl is not None
        except ImportError:
            pass
        if self.excel_available:
            self.output_format.addItem("Excel (.xlsx)")
        format_row.addWidget(QLabel("Output format:")); format_row.addWidget(self.output_format)
        layout.addLayout(format_row)

        folder_row = QHBoxLayout()
        self.output_folder = QLineEdit(QDir.homePath())
        browse = QPushButton("Browse…"); browse.clicked.connect(self._browse_folder)
        folder_row.addWidget(QLabel("Output folder:")); folder_row.addWidget(self.output_folder, 1); folder_row.addWidget(browse)
        layout.addLayout(folder_row)
        self.filename = QLineEdit("eduspatial_report_{}".format(datetime.now().strftime("%Y%m%d_%H%M")))
        layout.addWidget(QLabel("Output filename (without extension):")); layout.addWidget(self.filename)

        self.export_button = QPushButton("Generate selected report")
        self.export_button.clicked.connect(self._emit_export)
        layout.addWidget(self.export_button)
        if gpkg_callback:
            self.gpkg_button = QPushButton("Save selected vector result to GeoPackage…")
            self.gpkg_button.clicked.connect(gpkg_callback)
            layout.addWidget(self.gpkg_button)
        layout.addWidget(QLabel(
            "PDF and CSV are supported. Excel is available only when openpyxl is installed in the active QGIS Python environment. "
            "Combined reports require completed distribution and accessibility outputs for the same scope."))
        layout.addStretch()

    def _browse_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "Select report output folder", self.output_folder.text())
        if folder:
            self.output_folder.setText(folder)

    def _selection_changed(self, row):
        result_index = self.results.itemData(row) if row >= 0 else None
        if result_index is not None:
            self.result_selected.emit(int(result_index))
        if not self._report_type_touched:
            self._sync_report_type(self._current_result())
        self._populate_scope_choices()

    def _report_type_changed(self, *_args):
        self._report_type_touched = True

    def _sync_report_type(self, result):
        if not result:
            return
        layer = result.get("layer")
        fields = set(layer.fields().names()) if isinstance(layer, QgsVectorLayer) and layer.isValid() else set()
        if "priority" in fields and result.get("summary", {}).get("priority_thresholds"):
            suggested = "Priority Areas Report"
        elif {"dist_km", "access"}.issubset(fields):
            suggested = "School Accessibility Report"
        elif "school_n" in fields:
            suggested = "School Distribution Report"
        else:
            return
        index = self.report_type.findText(suggested)
        self.report_type.blockSignals(True)
        self.report_type.setCurrentIndex(index)
        self.report_type.blockSignals(False)

    def add_result(self, name, index):
        self.results.addItem(name, index)

    def set_results(self, results, selected_index=None):
        self._available_results = list(results)
        self.results.blockSignals(True)
        self.results.clear()
        selected_row = -1
        for result_index, result in results:
            self.results.addItem(result.get("name", "Analysis result"), result_index)
            if result_index == selected_index:
                selected_row = self.results.count() - 1
        if selected_row >= 0:
            self.results.setCurrentIndex(selected_row)
        self.results.blockSignals(False)
        if not self._report_type_touched:
            self._sync_report_type(self._current_result())
        self._populate_scope_choices()

    def _current_result(self):
        result_index = self.results.currentData()
        return next((result for index, result in getattr(self, "_available_results", [])
                     if index == result_index), None)

    def _populate_scope_choices(self):
        result = self._current_result()
        summary = result.get("summary", {}) if result else {}
        wanted_scope = summary.get("scope", "National")
        index = self.scope.findText(wanted_scope)
        if index >= 0:
            self.scope.blockSignals(True); self.scope.setCurrentIndex(index); self.scope.blockSignals(False)
        self._populate_areas()

    def _populate_areas(self, *_args):
        result = self._current_result()
        selected_scope = self.scope.currentText()
        self.area.blockSignals(True); self.area.clear()
        if selected_scope == "National":
            self.area.addItem("All available data", "All available Malawi data")
        else:
            field_idx = -1
            layer = result.get("layer") if result else None
            if isinstance(layer, QgsVectorLayer):
                field_idx = _field_alias(layer.fields(), selected_scope)
            values = []
            if field_idx >= 0:
                values = sorted({str(value) for value in layer.uniqueValues(field_idx)
                                 if value is not None and str(value).strip()})
            summary = result.get("summary", {}) if result else {}
            if not values and summary.get("scope") == selected_scope and summary.get("selected_area"):
                values = [str(summary["selected_area"])]
            for value in values:
                self.area.addItem(value, value)
            if not values:
                self.area.addItem("Unavailable in this result", None)
        summary = result.get("summary", {}) if result else {}
        saved_area = summary.get("selected_area")
        for row in range(self.area.count()):
            if self.area.itemData(row) == saved_area or self.area.itemText(row) == saved_area:
                self.area.setCurrentIndex(row); break
        self.area.blockSignals(False)

    def _emit_export(self):
        config = {"report_type": self.report_type.currentText(),
                  "result_index": self.results.currentData(),
                  "scope": self.scope.currentText(), "area": self.area.currentData(),
                  "format": self.output_format.currentText(),
                  "folder": self.output_folder.text().strip(),
                  "filename": self.filename.text().strip()}
        self.export_requested.emit(config)

    def select_result(self, result_index):
        for row in range(self.results.count()):
            if self.results.itemData(row) == result_index:
                self.results.blockSignals(True); self.results.setCurrentIndex(row); self.results.blockSignals(False)
                if not self._report_type_touched:
                    self._sync_report_type(self._current_result())
                self._populate_scope_choices()
                return

    def clear_results(self):
        self.results.clear()
        self._available_results = []

    def selected_index(self):
        return self.results.currentData()
