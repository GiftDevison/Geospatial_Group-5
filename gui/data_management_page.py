"""Dataset table and role assignment interface."""
from qgis.PyQt.QtCore import pyqtSignal, Qt
from qgis.PyQt.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QPushButton,
    QTableWidget, QTableWidgetItem, QHeaderView, QComboBox, QLabel, QAbstractItemView)
from qgis.core import QgsVectorLayer, QgsWkbTypes


ROLES = ["Unassigned", "Schools", "Settlements", "Traditional Authority boundaries",
         "District boundaries", "Road network"]


class DataManagementPage(QWidget):
    add_files_requested = pyqtSignal()
    add_project_requested = pyqtSignal()
    remove_requested = pyqtSignal()
    replace_requested = pyqtSignal()
    validate_requested = pyqtSignal()
    audit_boundary_matches_requested = pyqtSignal()
    role_changed = pyqtSignal(str, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        bar = QHBoxLayout()
        for caption, signal in (("Add GIS files…", self.add_files_requested),
                                ("Add current project layers", self.add_project_requested),
                                ("Remove selected from EduSpatial", self.remove_requested),
                                ("Replace selected…", self.replace_requested),
                                ("Validate selected", self.validate_requested),
                                ("Audit school–boundary matches…", self.audit_boundary_matches_requested)):
            button = QPushButton(caption)
            button.clicked.connect(lambda _checked=False, target=signal: target.emit())
            bar.addWidget(button)
        layout.addLayout(bar)
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["Layer", "Geometry", "CRS", "Features", "EduSpatial role"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        layout.addWidget(self.table)
        layout.addWidget(QLabel("Adding a file also adds it to the current QGIS project. Original data is never edited."))

    def selected_layer_name(self):
        rows = self.table.selectionModel().selectedRows()
        if not rows: return None
        item = self.table.item(rows[0].row(), 0)
        return item.text() if item else None

    def selected_layer_id(self):
        rows = self.table.selectionModel().selectedRows()
        if not rows: return None
        item = self.table.item(rows[0].row(), 0)
        return item.data(Qt.UserRole) if item else None

    def set_layers(self, records):
        self.table.setRowCount(0)
        for layer, role in records:
            row = self.table.rowCount(); self.table.insertRow(row)
            geometry = QgsWkbTypes.displayString(layer.wkbType()) if isinstance(layer, QgsVectorLayer) else "Raster"
            values = [layer.name(), geometry, layer.crs().authid(),
                      str(layer.featureCount()) if isinstance(layer, QgsVectorLayer) else "—"]
            for column, value in enumerate(values): self.table.setItem(row, column, QTableWidgetItem(value))
            self.table.item(row, 0).setData(Qt.UserRole, layer.id())
            combo = QComboBox(); combo.addItems(ROLES); combo.setCurrentText(role)
            combo.currentTextChanged.connect(lambda value, layer_id=layer.id(): self.role_changed.emit(layer_id, value))
            self.table.setCellWidget(row, 4, combo)
