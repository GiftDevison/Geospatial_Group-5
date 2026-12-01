"""Priority classification and ranked view over completed accessibility outputs."""
from qgis.PyQt.QtCore import QAbstractTableModel, QModelIndex, Qt
from qgis.PyQt.QtWidgets import (QDialog, QVBoxLayout, QHBoxLayout, QLabel,
    QComboBox, QDoubleSpinBox, QPushButton, QTableView, QTableWidget,
    QTableWidgetItem, QMessageBox, QHeaderView)
from qgis.core import QgsField, QgsVectorLayer
from qgis.PyQt.QtCore import QVariant


PRIORITY_CLASSES = ("Within threshold", "Moderate priority", "High priority", "Very high priority")
PRIORITY_COLORS = {"Within threshold": "#218c52", "Moderate priority": "#e1c542",
                   "High priority": "#ed8a26", "Very high priority": "#c83b3b"}
TABLE_COLUMNS = ("Rank", "Settlement source ID", "Settlement name", "Nearest school",
                 "Nearest school source ID", "Distance (km)",
                 "Priority classification", "District", "Traditional Authority",
                 "Selected scope")


def classify_distance(distance_km, thresholds):
    """Apply the user-configured inclusive class boundaries."""
    first, second, third = thresholds
    if distance_km <= first:
        return PRIORITY_CLASSES[0]
    if distance_km <= second:
        return PRIORITY_CLASSES[1]
    if distance_km <= third:
        return PRIORITY_CLASSES[2]
    return PRIORITY_CLASSES[3]


class PriorityTableModel(QAbstractTableModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.records = []

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.records)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(TABLE_COLUMNS)

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid() or index.row() >= len(self.records):
            return None
        record = self.records[index.row()]
        if role == Qt.DisplayRole:
            if index.column() == 0:
                return str(index.row() + 1)
            value = record[index.column()]
            return "{:.3f}".format(value) if index.column() == 5 else str(value or "Unavailable")
        if role == Qt.UserRole:
            return record[0]
        return None

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if role != Qt.DisplayRole:
            return None
        if orientation == Qt.Horizontal and 0 <= section < len(TABLE_COLUMNS):
            return TABLE_COLUMNS[section]
        if orientation == Qt.Vertical:
            return str(section + 1)
        return None

    def set_records(self, records):
        self.beginResetModel()
        # The source list is already ordered from the greatest distance down.
        self.records = records
        self.endResetModel()


class PriorityAreasDialog(QDialog):
    """Rank and classify one completed accessibility result without rerunning it."""
    def __init__(self, results, focus_callback=None, parent=None, selected_index=None):
        super().__init__(parent)
        self.setWindowTitle("EduSpatial | Priority areas")
        self.resize(1120, 720)
        self.results = [(index, result) for index, result in results
                        if self._is_accessibility_result(result)]
        self.focus_callback = focus_callback
        self._all_records = []
        self._visible_records = []
        self._build_ui()
        for result_index, result in self.results:
            self.result_combo.addItem(result.get("name", "Accessibility result"), result_index)
            if result_index == selected_index:
                self.result_combo.setCurrentIndex(self.result_combo.count() - 1)
        self.result_combo.currentIndexChanged.connect(self._result_changed)
        self.category_combo.currentIndexChanged.connect(self._filter_records)
        self.apply_button.clicked.connect(self._apply_thresholds)
        self.zoom_button.clicked.connect(self._zoom_selected)
        self._result_changed()

    @staticmethod
    def _is_accessibility_result(result):
        layer = result.get("layer")
        if not isinstance(layer, QgsVectorLayer) or not layer.isValid():
            return False
        fields = set(layer.fields().names())
        return {"dist_km", "village_name", "nearest_school"}.issubset(fields)

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(
            "Priority categories are configurable screening groups, not official Ministry of Education standards. "
            "A long straight-line distance indicates a settlement for further investigation; it does not by itself "
            "mean the settlement is underserved or needs a new school."))
        select_row = QHBoxLayout()
        self.result_combo = QComboBox()
        select_row.addWidget(QLabel("Completed accessibility result:")); select_row.addWidget(self.result_combo, 1)
        layout.addLayout(select_row)
        threshold_row = QHBoxLayout()
        self.threshold_spins = []
        for caption, value in (("Within threshold up to (km):", 5.0),
                               ("Moderate priority up to (km):", 10.0),
                               ("High priority up to (km):", 15.0)):
            spin = QDoubleSpinBox(); spin.setRange(0.1, 1000.0); spin.setDecimals(1); spin.setSingleStep(0.5)
            spin.setValue(value)
            threshold_row.addWidget(QLabel(caption)); threshold_row.addWidget(spin)
            self.threshold_spins.append(spin)
        self.apply_button = QPushButton("Apply thresholds")
        threshold_row.addWidget(self.apply_button)
        layout.addLayout(threshold_row)
        filter_row = QHBoxLayout()
        self.category_combo = QComboBox(); self.category_combo.addItems(("All categories",) + PRIORITY_CLASSES)
        filter_row.addWidget(QLabel("Filter by category:")); filter_row.addWidget(self.category_combo)
        self.scope_label = QLabel("Scope: unavailable")
        filter_row.addWidget(self.scope_label, 1)
        self.zoom_button = QPushButton("Zoom to selected settlement")
        self.zoom_button.setEnabled(False)
        filter_row.addWidget(self.zoom_button)
        layout.addLayout(filter_row)
        self.candidate_label = QLabel("Schools considered: unavailable")
        layout.addWidget(self.candidate_label)
        self.stats_table = QTableWidget(0, 5)
        self.stats_table.setHorizontalHeaderLabels(["Priority category", "Settlements", "Percent",
                                                    "Average distance (km)", "Maximum distance (km)"])
        self.stats_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.stats_table.setMaximumHeight(175)
        layout.addWidget(self.stats_table)
        self.model = PriorityTableModel(self)
        self.table = QTableView(); self.table.setModel(self.model)
        self.table.setSelectionBehavior(QTableView.SelectRows)
        self.table.setSelectionMode(QTableView.SingleSelection)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.selectionModel().currentRowChanged.connect(self._row_selected)
        layout.addWidget(self.table, 1)

    def current_result(self):
        result_index = self.result_combo.currentData()
        return next(((index, result) for index, result in self.results if index == result_index), None)

    def _result_changed(self, *_args):
        selected = self.current_result()
        saved_thresholds = (selected[1].get("summary", {}).get("priority_thresholds")
                            if selected else None)
        if saved_thresholds and len(saved_thresholds) == 3:
            for spin, value in zip(self.threshold_spins, saved_thresholds):
                spin.setValue(float(value))
        self._apply_thresholds(show_warning=False)

    def _thresholds(self):
        return tuple(spin.value() for spin in self.threshold_spins)

    def _apply_thresholds(self, *_args, show_warning=True):
        selected = self.current_result()
        if not selected:
            self._all_records = []
            self._filter_records()
            return
        thresholds = self._thresholds()
        if not thresholds[0] < thresholds[1] < thresholds[2]:
            if show_warning:
                QMessageBox.warning(self, "Invalid thresholds", "Enter increasing distance limits.")
            return
        result_index, result = selected
        layer = result["layer"]
        priority_field = layer.fields().indexFromName("priority")
        if priority_field < 0:
            if not layer.dataProvider().addAttributes([QgsField("priority", QVariant.String, len=32)]):
                QMessageBox.critical(self, "Priority analysis failed", "Could not add the derived priority classification field.")
                return
            layer.updateFields()
            priority_field = layer.fields().indexFromName("priority")
        fields = layer.fields()
        distance_idx = fields.indexFromName("dist_km")
        source_idx = fields.indexFromName("source_fid")
        name_idx = fields.indexFromName("village_name")
        school_idx = fields.indexFromName("nearest_school")
        nearest_fid_idx = fields.indexFromName("nearest_school_fid")
        district_idx = fields.indexFromName("district")
        ta_idx = fields.indexFromName("traditional_authority")
        scope_idx = fields.indexFromName("scope")
        area_idx = fields.indexFromName("selected_area")
        features = layer.getFeatures()
        self._all_records = []
        changes = {}
        totals = {name: {"count": 0, "sum": 0.0, "max": 0.0} for name in PRIORITY_CLASSES}
        for feature in features:
            try:
                distance = float(feature[distance_idx])
            except (TypeError, ValueError):
                continue
            category = classify_distance(distance, thresholds)
            totals[category]["count"] += 1
            totals[category]["sum"] += distance
            totals[category]["max"] = max(totals[category]["max"], distance)
            changes[feature.id()] = {priority_field: category}
            source_fid = feature[source_idx] if source_idx >= 0 else feature.id()
            nearest_fid = feature[nearest_fid_idx] if nearest_fid_idx >= 0 else ""
            district = feature[district_idx] if district_idx >= 0 else ""
            ta_name = feature[ta_idx] if ta_idx >= 0 else ""
            scope = feature[scope_idx] if scope_idx >= 0 else result.get("summary", {}).get("scope", "")
            area = feature[area_idx] if area_idx >= 0 else result.get("summary", {}).get("selected_area", "")
            scope_text = "{}: {}".format(scope or "Scope unavailable", area or "")
            self._all_records.append((feature.id(), source_fid, feature[name_idx],
                feature[school_idx], nearest_fid, distance, category, district, ta_name, scope_text))
        if changes:
            if not layer.dataProvider().changeAttributeValues(changes):
                QMessageBox.critical(self, "Priority analysis failed", "Could not update priority classifications.")
                return
            layer.triggerRepaint()
        self._all_records.sort(key=lambda record: record[5], reverse=True)
        grand_total = len(self._all_records)
        percentages = {}
        for category in PRIORITY_CLASSES:
            percentages[category] = 100.0 * totals[category]["count"] / grand_total if grand_total else 0.0
        summary = result.setdefault("summary", {})
        summary["priority_thresholds"] = list(thresholds)
        summary["priority_statistics"] = {
            category: {"count": totals[category]["count"], "percent": percentages[category],
                       "average_dist_km": (totals[category]["sum"] / totals[category]["count"]
                                           if totals[category]["count"] else 0.0),
                       "max_dist_km": totals[category]["max"]}
            for category in PRIORITY_CLASSES}
        summary["potential_priority_total"] = sum(totals[key]["count"] for key in PRIORITY_CLASSES[1:])
        summary["schools_considered"] = summary.get("schools_considered", summary.get("schools", 0))
        self.scope_label.setText("Scope: {} — {}".format(summary.get("scope", "National"),
            summary.get("selected_area", "All available data")))
        self.candidate_label.setText("Schools considered in the selected accessibility result: {}".format(
            summary["schools_considered"]))
        self._update_stats_table(summary["priority_statistics"])
        self._filter_records()
        result["priority_thresholds"] = list(thresholds)
        result["priority_statistics"] = summary["priority_statistics"]
        result["layer"].triggerRepaint()

    def _update_stats_table(self, statistics):
        self.stats_table.setRowCount(0)
        for category in PRIORITY_CLASSES:
            values = statistics[category]
            row = self.stats_table.rowCount(); self.stats_table.insertRow(row)
            cells = (category, str(values["count"]), "{:.1f}%".format(values["percent"]),
                     "{:.3f}".format(values["average_dist_km"]), "{:.3f}".format(values["max_dist_km"]))
            for column, value in enumerate(cells):
                self.stats_table.setItem(row, column, QTableWidgetItem(value))

    def _filter_records(self, *_args):
        category = self.category_combo.currentText()
        if category == "All categories":
            visible = self._all_records
        else:
            visible = [record for record in self._all_records if record[5] == category]
        self._visible_records = visible
        self.model.set_records(visible)
        self.zoom_button.setEnabled(bool(visible))
        if self.focus_callback:
            categories = set(PRIORITY_CLASSES if category == "All categories" else (category,))
            selected = self.current_result()
            if selected:
                self.focus_callback("filter", selected[0], categories)

    def _row_selected(self, current, _previous):
        self.zoom_button.setEnabled(current.isValid())

    def _zoom_selected(self):
        row = self.table.currentIndex().row()
        if not (0 <= row < len(self._visible_records)):
            return
        selected = self.current_result()
        if selected and self.focus_callback:
            result_index, _result = selected
            self.focus_callback("feature", result_index, self._visible_records[row][0])
