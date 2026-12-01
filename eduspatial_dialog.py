"""Small coordinator joining the EduSpatial pages and GIS workflows."""
import csv
import html
import math
import os
from datetime import datetime

from qgis.PyQt.QtCore import Qt, QUrl, QVariant
from qgis.PyQt.QtWidgets import (QDialog, QVBoxLayout, QLabel, QTabWidget,
                                 QMessageBox, QFileDialog, QApplication)
from qgis.PyQt.QtGui import QTextDocument
from qgis.PyQt.QtPrintSupport import QPrinter
from qgis.core import (QgsApplication, QgsProject, QgsVectorLayer, QgsRasterLayer, QgsWkbTypes,
                       QgsVectorFileWriter, QgsGeometry, QgsMapRendererParallelJob, QgsField)

from .analysis.workflows import (distribution, buffers, density, build_accessibility_output,
                                 filter_points_to_scope, audit_school_boundary_matches)
from .analysis.accessibility_task import prepare_accessibility, NearestAccessibilityTask
from .gui.dashboard_page import DashboardPage
from .gui.priority_page import PriorityAreasDialog, classify_distance
from .gui.data_management_page import DataManagementPage
from .gui.analysis_page import AnalysisPage
from .gui.reports_page import ReportsPage, _field_alias


class EduSpatialDialog(QDialog):
    """Coordinate page events, QGIS layers, processing, and exports."""
    def __init__(self, iface, parent=None):
        super().__init__(parent or iface.mainWindow())
        self.iface = iface
        self.setWindowTitle("EduSpatial | School Accessibility and Distribution")
        self.resize(980, 700)
        self.datasets = {}  # layer id -> role
        self.ignored_layers = set()
        self.results = []
        self.active_task = None
        self.priority_dialog = None
        self.accessibility_snapshot = None
        self.accessibility_scope_summary = None
        self._closing = False
        self._build_ui()
        self._sync_project_layers()
        QgsProject.instance().layersAdded.connect(self._project_changed)
        QgsProject.instance().layersRemoved.connect(self._project_changed)

    def _build_ui(self):
        root = QVBoxLayout(self)
        title = QLabel("EduSpatial"); title.setStyleSheet("font-size:22px;font-weight:600;color:#174b3a")
        root.addWidget(title)
        root.addWidget(QLabel("School distribution and community accessibility analysis"))
        self.tabs = QTabWidget(); root.addWidget(self.tabs)
        self.dashboard = DashboardPage(); self.tabs.addTab(self.dashboard, "Dashboard")
        self.dashboard.result_selected.connect(self._dashboard_result_selected)
        self.dashboard.priority_requested.connect(self._open_priority_areas)
        self.data_page = DataManagementPage(); self.tabs.addTab(self.data_page, "Data management")
        self.analysis_page = AnalysisPage(self._run_analysis, self._clear_results,
                                          self._cancel_accessibility)
        self.analysis_page.priority_requested.connect(self._open_priority_areas)
        self.tabs.addTab(self.analysis_page, "Spatial analysis")
        self.reports_page = ReportsPage(gpkg_callback=self._save_gpkg)
        self.tabs.addTab(self.reports_page, "Reports")
        self.reports_page.result_selected.connect(self._report_result_selected)
        self.reports_page.export_requested.connect(self._export_report)
        self.data_page.add_files_requested.connect(self._add_files)
        self.data_page.add_project_requested.connect(self._sync_project_layers)
        self.data_page.remove_requested.connect(self._remove_selected)
        self.data_page.replace_requested.connect(self._replace_selected)
        self.data_page.validate_requested.connect(self._validate_selected)
        self.data_page.audit_boundary_matches_requested.connect(self._audit_school_boundary_matches)
        self.data_page.role_changed.connect(self._set_role)

    def _project_changed(self, *_): self._sync_project_layers()

    def _sync_project_layers(self):
        project = QgsProject.instance()
        project_ids = set(project.mapLayers().keys())
        self.datasets = {key: role for key, role in self.datasets.items() if key in project_ids}
        for layer in project.mapLayers().values():
            if layer.isValid() and layer.id() not in self.datasets and layer.id() not in self.ignored_layers:
                self.datasets[layer.id()] = "Unassigned"
        self._refresh_pages()

    def _refresh_pages(self):
        layers = [(QgsProject.instance().mapLayer(layer_id), role)
                  for layer_id, role in self.datasets.items()
                  if QgsProject.instance().mapLayer(layer_id)]
        self.data_page.set_layers(layers)
        indexed = {layer.id(): (layer, role) for layer, role in layers}
        self.analysis_page.refresh_inputs(indexed)
        self._update_dashboard()

    def _set_role(self, layer_id, role):
        if layer_id in self.datasets:
            self.datasets[layer_id] = role
            self.analysis_page.refresh_inputs({key: (QgsProject.instance().mapLayer(key), value)
                for key, value in self.datasets.items() if QgsProject.instance().mapLayer(key)})
            self._update_dashboard()

    def _add_files(self):
        paths, _ = QFileDialog.getOpenFileNames(self, "Add GIS datasets", "",
            "GIS vector data (*.shp *.gpkg *.geojson *.json *.gml *.kml);;All files (*)")
        for path in paths:
            layer = QgsVectorLayer(path, os.path.splitext(os.path.basename(path))[0], "ogr")
            if not layer.isValid():
                QMessageBox.warning(self, "Could not load dataset", "QGIS could not open:\n{}".format(path)); continue
            QgsProject.instance().addMapLayer(layer)
            self.datasets[layer.id()] = "Unassigned"
        self._refresh_pages()

    def _remove_selected(self):
        layer_id = self.data_page.selected_layer_id()
        if layer_id and layer_id in self.datasets:
            self.datasets.pop(layer_id, None); self.ignored_layers.add(layer_id)
            self._refresh_pages()

    def _replace_selected(self):
        layer_id = self.data_page.selected_layer_id()
        old_layer = QgsProject.instance().mapLayer(layer_id) if layer_id else None
        if not old_layer: return
        path, _ = QFileDialog.getOpenFileName(self, "Replace GIS dataset", "",
            "GIS data (*.shp *.gpkg *.geojson *.json *.gml *.kml);;All files (*)")
        if not path: return
        replacement = QgsVectorLayer(path, os.path.splitext(os.path.basename(path))[0], "ogr")
        if not replacement.isValid():
            QMessageBox.warning(self, "Could not load dataset", "QGIS could not open:\n{}".format(path)); return
        role = self.datasets.pop(layer_id, "Unassigned")
        self.ignored_layers.add(layer_id)
        QgsProject.instance().removeMapLayer(layer_id)
        QgsProject.instance().addMapLayer(replacement)
        self.ignored_layers.discard(replacement.id())
        self.datasets[replacement.id()] = role
        self._refresh_pages()

    def _validate_selected(self):
        layer_id = self.data_page.selected_layer_id()
        layer = QgsProject.instance().mapLayer(layer_id) if layer_id else None
        if not layer: return
        errors = []
        if not layer.isValid(): errors.append("Layer is invalid")
        if isinstance(layer, QgsVectorLayer):
            if layer.featureCount() == 0: errors.append("Layer contains no features")
            role, geometry = self.datasets.get(layer.id(), "Unassigned"), layer.geometryType()
            if role in ("Schools", "Settlements") and geometry != QgsWkbTypes.PointGeometry:
                errors.append("{} role requires point geometry".format(role))
            if "boundaries" in role and geometry != QgsWkbTypes.PolygonGeometry:
                errors.append("Boundary role requires polygon geometry")
            if not layer.crs().isValid(): errors.append("CRS is undefined")
            invalid_ids, empty_ids, nonfinite_ids = [], [], []
            name_candidates = {"Schools": ("schoolname", "name", "facilityname", "institutionname"),
                "Settlements": ("villagename", "settlementname", "communityname", "name", "place")}
            normalized = {"".join(ch for ch in field.name().casefold() if ch.isalnum()): index
                          for index, field in enumerate(layer.fields())}
            name_index = next((normalized[name] for name in name_candidates.get(role, ())
                               if name in normalized), -1)
            district_index = next((normalized[name] for name in
                ("districtname", "district", "districtnm", "districtn", "distname", "distnm", "distn", "dist")
                if name in normalized), -1)
            ta_index = next((normalized[name] for name in
                ("traditionalauthorityname", "traditionalauthority", "tradauthorityname", "tradauthority", "taname", "tanm", "ta")
                if name in normalized), -1)
            identifier_index = next((normalized[name] for name in
                ("villagecode", "vilcode", "settlementcode", "settlementid", "villageid", "placecode")
                if name in normalized), -1) if role == "Settlements" else -1
            missing_names = 0
            duplicate_names = 0
            seen_names = set()
            missing_identifiers = 0
            duplicate_identifiers = 0
            seen_identifiers = set()
            missing_admin_values = {"district": 0, "TA": 0}
            for feature in layer.getFeatures():
                geom = feature.geometry()
                if geom.isNull() or geom.isEmpty():
                    empty_ids.append(int(feature.id()))
                elif not geom.isGeosValid():
                    invalid_ids.append(int(feature.id()))
                elif geometry == QgsWkbTypes.PointGeometry:
                    point = geom.asPoint()
                    if not math.isfinite(point.x()) or not math.isfinite(point.y()):
                        nonfinite_ids.append(int(feature.id()))
                if name_index >= 0:
                    name = str(feature[name_index] or "").strip()
                    if not name:
                        missing_names += 1
                    else:
                        key = name.casefold()
                        if role == "Settlements":
                            district = str(feature[district_index] or "").strip().casefold() if district_index >= 0 else ""
                            ta_name = str(feature[ta_index] or "").strip().casefold() if ta_index >= 0 else ""
                            key = (key, district, ta_name)
                        if key in seen_names: duplicate_names += 1
                        seen_names.add(key)
                if identifier_index >= 0:
                    identifier = str(feature[identifier_index] or "").strip()
                    if not identifier:
                        missing_identifiers += 1
                    elif identifier.casefold() in seen_identifiers:
                        duplicate_identifiers += 1
                    else:
                        seen_identifiers.add(identifier.casefold())
                if district_index >= 0 and not str(feature[district_index] or "").strip():
                    missing_admin_values["district"] += 1
                if ta_index >= 0 and not str(feature[ta_index] or "").strip():
                    missing_admin_values["TA"] += 1
            if empty_ids: errors.append("{} features have empty geometries (source IDs: {}).".format(
                len(empty_ids), ", ".join(str(fid) for fid in empty_ids[:20])))
            if invalid_ids: errors.append("{} features have invalid geometries (source IDs: {}).".format(
                len(invalid_ids), ", ".join(str(fid) for fid in invalid_ids[:20])))
            if nonfinite_ids: errors.append("{} point features have missing/non-finite coordinates.".format(len(nonfinite_ids)))
            if role in name_candidates:
                if name_index < 0:
                    display_expression = layer.displayExpression().strip()
                    if display_expression:
                        errors.append("No common name field was found; the configured display expression is available for result names.")
                    else:
                        errors.append("No common name field or display expression was found; results will use source feature IDs for traceability.")
                else:
                    if missing_names: errors.append("{} features have missing {} values.".format(missing_names, role.lower()))
                    if duplicate_names:
                        detail = ("within matching district/TA" if role == "Settlements" else "in the layer")
                        errors.append("{} repeated {} names found {}; records remain distinct by source feature ID.".format(
                            duplicate_names, role.lower(), detail))
            if identifier_index >= 0:
                if missing_identifiers:
                    errors.append("{} settlements have no source settlement code; QGIS source feature IDs are retained.".format(
                        missing_identifiers))
                if duplicate_identifiers:
                    errors.append("{} duplicate settlement codes found; source feature IDs remain unique.".format(
                        duplicate_identifiers))
            if missing_admin_values["district"]:
                errors.append("{} features have missing district values.".format(missing_admin_values["district"]))
            if missing_admin_values["TA"]:
                errors.append("{} features have missing Traditional Authority values.".format(missing_admin_values["TA"]))
        message = "\n".join(errors) if errors else "{} is valid for its assigned role ({}).".format(layer.name(), self.datasets[layer.id()])
        QMessageBox.information(self, "Dataset validation", message)

    def _audit_school_boundary_matches(self):
        school_layers = [QgsProject.instance().mapLayer(layer_id) for layer_id, role in self.datasets.items()
                         if role == "Schools" and QgsProject.instance().mapLayer(layer_id)]
        ta_layers = [QgsProject.instance().mapLayer(layer_id) for layer_id, role in self.datasets.items()
                     if role == "Traditional Authority boundaries" and QgsProject.instance().mapLayer(layer_id)]
        if not ta_layers:
            ta_layers = [QgsProject.instance().mapLayer(layer_id) for layer_id, role in self.datasets.items()
                         if role == "District boundaries" and QgsProject.instance().mapLayer(layer_id)]
        if len(school_layers) != 1 or len(ta_layers) != 1:
            QMessageBox.information(self, "School-boundary audit",
                "Assign exactly one Schools layer and one Traditional Authority boundary layer (or one District boundary layer) in Data Management before running this audit.")
            return
        try:
            audit = audit_school_boundary_matches(school_layers[0], ta_layers[0])
        except Exception as exc:
            QMessageBox.critical(self, "School-boundary audit failed", str(exc))
            return
        lines = ["Schools in source: {}".format(audit["school_total"]),
                 "Matched to valid boundary coverage: {}".format(audit["matched"]),
                 "Unmatched: {}".format(audit["unmatched"]),
                 "School CRS: {}  |  Boundary CRS: {}".format(audit["school_crs"], audit["boundary_crs"])]
        if audit["unmatched_reasons"]:
            lines.append("Unmatched reasons:")
            lines.extend("  {}: {}".format(reason, count)
                         for reason, count in sorted(audit["unmatched_reasons"].items()))
            lines.append("Unmatched source feature IDs:")
            lines.extend("  {} — {}".format(row["source_fid"], row["reason"])
                         for row in audit["unmatched_records"][:250])
            if len(audit["unmatched_records"]) > 250:
                lines.append("  … {} more IDs omitted from this message".format(
                    len(audit["unmatched_records"]) - 250))
        if audit["invalid_boundary_fids"]:
            lines.append("Invalid boundary feature IDs skipped: {}".format(
                ", ".join(str(fid) for fid in audit["invalid_boundary_fids"][:100])))
        QMessageBox.information(self, "School-boundary audit results", "\n".join(lines))

    def _selected_layer(self, role):
        layer_id = self.analysis_page.selected_layer_id(role)
        layer = QgsProject.instance().mapLayer(layer_id) if layer_id else None
        if not layer or not layer.isValid(): raise ValueError("Select a valid layer for {}.".format(role))
        return layer

    def _selected_scope(self):
        scope, layer_id, field_name, value = self.analysis_page.scope_selection()
        if scope == "National":
            return {"scope": "National", "area": "All available Malawi data",
                    "geometry": None, "crs": None}
        layer = QgsProject.instance().mapLayer(layer_id)
        if not layer or not layer.isValid():
            raise ValueError("The selected administrative boundary layer is unavailable.")
        if layer.geometryType() != QgsWkbTypes.PolygonGeometry:
            raise ValueError("The selected {} boundary layer must contain polygons.".format(scope))
        if not layer.crs().isValid():
            raise ValueError("The selected {} boundary layer has no valid CRS.".format(scope))
        if field_name not in layer.fields().names():
            raise ValueError("Field '{}' is not present in the selected boundary layer.".format(field_name))
        geometries = []
        for feature in layer.getFeatures():
            if feature[field_name] != value:
                continue
            geometry = QgsGeometry(feature.geometry())
            if geometry.isNull() or geometry.isEmpty() or not geometry.isGeosValid():
                raise ValueError("Selected {} boundary feature {} has invalid geometry.".format(scope, feature.id()))
            geometries.append(geometry)
        if not geometries:
            raise ValueError("No boundary features match the selected {} value.".format(scope))
        area_geometry = geometries[0] if len(geometries) == 1 else QgsGeometry.unaryUnion(geometries)
        if area_geometry.isNull() or area_geometry.isEmpty() or not area_geometry.isGeosValid():
            raise ValueError("Could not combine the selected administrative boundary geometries.")
        return {"scope": scope, "area": str(value), "geometry": area_geometry, "crs": layer.crs()}

    @staticmethod
    def _add_scope_to_summary(summary, scope):
        summary["scope"] = scope["scope"]
        summary["selected_area"] = scope["area"]

    def _run_analysis(self):
        page = self.analysis_page
        if page.kind.currentIndex() == 1:
            if self.active_task is not None:
                return
            page.set_running(True, "Preparing point coordinates…", cancellable=False)
            QApplication.processEvents()
            try:
                scope = self._selected_scope()
                school_layer = self._selected_layer("Schools")
                settlement_layer = self._selected_layer("Settlements")
                scope["include_outside_schools"] = page.include_outside_schools.isChecked()
                school_area = (scope["geometry"] if scope["geometry"] is not None and
                               not page.include_outside_schools.isChecked() else None)
                school_points = prepare_accessibility(school_layer, "school",
                    self._snapshot_progress(0, 10, "school"),
                    area_geometry=school_area, area_crs=scope["crs"] if school_area is not None else None)
                settlement_points = prepare_accessibility(settlement_layer, "settlement",
                    self._snapshot_progress(10, 20, "settlement"),
                    area_geometry=scope["geometry"], area_crs=scope["crs"])
                self.accessibility_snapshot = (settlement_layer.crs(), settlement_points,
                                               len(school_points), school_layer.id(), settlement_layer.id())
                self.accessibility_scope_summary = scope
                self.active_task = NearestAccessibilityTask(
                    school_points, settlement_points, page.threshold.value(),
                    self._accessibility_finished)
                self.active_task.progressChanged.connect(page.update_progress)
                page.progress.setValue(0)
                page.set_running(True, "Building school spatial index…", cancellable=True)
                task_id = QgsApplication.taskManager().addTask(self.active_task)
                if not task_id:
                    self.active_task = None
                    self.accessibility_snapshot = None
                    page.set_running(False, "Ready")
                    raise RuntimeError("QGIS could not queue the accessibility background task.")
            except Exception as exc:
                self.active_task = None
                self.accessibility_snapshot = None
                self.accessibility_scope_summary = None
                page.set_running(False, "Ready")
                QMessageBox.critical(self, "Accessibility analysis could not start", str(exc))
            return

        page.progress.setRange(0, 0); page.run_button.setEnabled(False)
        try:
            kind = page.kind.currentIndex()
            if kind == 0:
                scope = self._selected_scope()
                level = page.level.currentText()
                role = "District boundaries" if page.level.currentIndex() else "Traditional Authority boundaries"
                school_layer = self._selected_layer("Schools")
                boundary_layer = self._selected_layer(role)
                layer, summary = distribution(school_layer, boundary_layer,
                    level, scope_geometry=scope["geometry"], scope_crs=scope["crs"],
                    scope_label=scope["scope"], selected_area=scope["area"])
                source_layers = [school_layer, boundary_layer]
            elif kind == 2:
                scope = self._selected_scope()
                school_layer = self._selected_layer("Schools")
                schools = filter_points_to_scope(school_layer, scope["geometry"], scope["crs"])
                layer = buffers(schools, page.threshold.value())
                summary = {"method": "Euclidean circular buffers", "distance_km": page.threshold.value()}
                self._add_scope_to_summary(summary, scope)
                source_layers = [school_layer]
            else:
                scope = self._selected_scope()
                school_layer = self._selected_layer("Schools")
                schools = filter_points_to_scope(school_layer, scope["geometry"], scope["crs"])
                output = density(schools, page.radius.value(), page.pixel.value())
                layer = QgsRasterLayer(output, "EduSpatial · school kernel density") if isinstance(output, str) else output
                summary = {"method": "QGIS kernel density estimation", "radius_m": page.radius.value(), "pixel_m": page.pixel.value()}
                self._add_scope_to_summary(summary, scope)
                if not layer.isValid(): raise ValueError("QGIS could not open the generated density raster.")
                source_layers = [school_layer]
            self._register_result(layer, summary, scope, school_layer, source_layers=source_layers,
                                  analysis_type=page.kind.currentText())
        except Exception as exc:
            QMessageBox.critical(self, "Analysis could not run", str(exc))
        finally:
            page.progress.setRange(0, 100); page.progress.setValue(0); page.run_button.setEnabled(True)

    def _snapshot_progress(self, start, end, role):
        def update(position, total):
            percent = start + int((end - start) * position / max(1, total))
            self.analysis_page.progress.setValue(percent)
            self.analysis_page.progress_label.setText("Reading {} points: {}%".format(role, percent))
            QApplication.processEvents()
        return update

    def _register_result(self, layer, summary, scope=None, school_layer=None, analysis_type=None,
                         source_layers=None, settlement_layer=None):
        if summary.get("scope") != "National":
            layer.setName("{} — {}".format(layer.name(), summary.get("selected_area", summary["scope"])))
        QgsProject.instance().addMapLayer(layer)
        result = {"name": layer.name(), "layer_id": layer.id(), "summary": summary,
                  "date": datetime.now().strftime("%Y-%m-%d %H:%M"), "layer": layer,
                  "analysis_type": analysis_type or self.analysis_page.kind.currentText(),
                  "scope_geometry": QgsGeometry(scope["geometry"]) if scope and scope["geometry"] is not None else None,
                  "scope_crs": scope["crs"] if scope else None,
                  "school_layer_id": school_layer.id() if school_layer else None,
                  "settlement_layer_id": settlement_layer.id() if settlement_layer else None,
                  "source_layer_ids": [source.id() for source in (source_layers or [])]}
        self.results.append(result)
        self.dashboard.set_results([(index, item) for index, item in enumerate(self.results)
                                    if QgsProject.instance().mapLayer(item["layer_id"])],
                                   len(self.results) - 1)
        self.reports_page.select_result(len(self.results) - 1)
        self.analysis_page.output.setPlainText("{}\n{}\nAdded to the current QGIS project.".format(
            result["date"], "\n".join("{}: {}".format(k, v) for k, v in summary.items())))
        self.dashboard.add_recent("{} — {} ({})".format(result["date"], result["name"],
            ", ".join("{} {}".format(k, v) for k, v in summary.items())))
        self._update_dashboard()
        self._show_dashboard_result(len(self.results) - 1, focus=True)

    def _dashboard_result_selected(self, result_index):
        self.reports_page.select_result(result_index)
        self._show_dashboard_result(result_index, focus=True)

    def _open_priority_areas(self):
        if self.priority_dialog is not None:
            try:
                if self.priority_dialog.isVisible():
                    self.priority_dialog.raise_()
                    self.priority_dialog.activateWindow()
                    return
                self.priority_dialog.close()
            except RuntimeError:
                self.priority_dialog = None
        valid = [(index, result) for index, result in enumerate(self.results)
                 if QgsProject.instance().mapLayer(result["layer_id"])
                 and QgsProject.instance().mapLayer(result["layer_id"]).isValid()]
        dialog = PriorityAreasDialog(valid, self._priority_dialog_event, self,
                                     self.dashboard.selected_result_index())
        dialog.setAttribute(Qt.WA_DeleteOnClose, True)
        self.priority_dialog = dialog
        dialog.destroyed.connect(lambda *_args, source=dialog: self._priority_dialog_destroyed(source))
        if not dialog.results:
            QMessageBox.information(self, "Priority Areas unavailable",
                "Run a nearest-school accessibility analysis first. Priority Areas reuses the completed distances.")
            dialog.close()
            return
        dialog.show()

    def _priority_dialog_destroyed(self, dialog):
        if self.priority_dialog is dialog:
            self.priority_dialog = None

    def _priority_dialog_event(self, action, result_index, data):
        if result_index < 0 or result_index >= len(self.results):
            return
        result = self.results[result_index]
        layer = QgsProject.instance().mapLayer(result["layer_id"])
        if not layer or not layer.isValid():
            return
        valid = [(index, item) for index, item in enumerate(self.results)
                 if QgsProject.instance().mapLayer(item["layer_id"])
                 and QgsProject.instance().mapLayer(item["layer_id"]).isValid()]
        self.dashboard.set_results(valid, result_index)
        self.reports_page.select_result(result_index)
        self._show_dashboard_result(result_index, focus=False)
        if action == "filter":
            self.dashboard.set_priority_filter(data)
        elif action == "feature":
            self.dashboard.focus_feature(layer, int(data))

    def _report_result_selected(self, result_index):
        valid = [(index, item) for index, item in enumerate(self.results)
                 if QgsProject.instance().mapLayer(item["layer_id"])]
        self.dashboard.set_results(valid, result_index)
        self._show_dashboard_result(result_index, focus=True)

    def _show_dashboard_result(self, result_index, focus=False):
        if result_index < 0 or result_index >= len(self.results): return
        result = self.results[result_index]
        layer = QgsProject.instance().mapLayer(result["layer_id"])
        if not layer or not layer.isValid(): return
        result["layer"] = layer
        school_layer = QgsProject.instance().mapLayer(result.get("school_layer_id")) if result.get("school_layer_id") else None
        self.reports_page.select_result(result_index)
        self.dashboard.display_result(result, school_layer, focus=focus)

    def _accessibility_finished(self, task, success):
        snapshot = self.accessibility_snapshot
        self.active_task = None
        self.accessibility_snapshot = None
        scope = self.accessibility_scope_summary or {"scope": "National", "area": "All available Malawi data"}
        self.accessibility_scope_summary = None
        self.analysis_page.set_running(False, "Ready")
        if self._closing:
            return
        if not success:
            if task.isCanceled():
                self.analysis_page.progress_label.setText("Analysis cancelled")
            else:
                QMessageBox.critical(self, "Accessibility analysis failed",
                                     task.error_message or "The background task did not complete.")
            return
        try:
            source_crs, settlement_points, school_count, school_layer_id, settlement_layer_id = snapshot
            layer, summary = build_accessibility_output(
                source_crs, settlement_points, task.accessibility_rows, task.threshold_km,
                scope_label=scope["scope"], selected_area=scope["area"],
                school_count=school_count)
            summary["include_outside_schools"] = bool(scope.get("include_outside_schools"))
            summary["schools_considered"] = int(school_count)
            summary["school_candidate_scope"] = ("National dataset, including outside area"
                if scope.get("include_outside_schools") and scope.get("geometry") is not None
                else "Selected area" if scope.get("geometry") is not None else "National dataset")
            school_layer = QgsProject.instance().mapLayer(school_layer_id)
            settlement_layer = QgsProject.instance().mapLayer(settlement_layer_id)
            self._register_result(layer, summary, scope, school_layer,
                                  source_layers=[school_layer, settlement_layer],
                                  settlement_layer=settlement_layer)
            self.analysis_page.progress.setValue(100)
            self.analysis_page.progress_label.setText("Accessibility analysis complete")
        except Exception as exc:
            QMessageBox.critical(self, "Could not create accessibility output", str(exc))

    def _cancel_accessibility(self):
        if self.active_task is not None:
            self.analysis_page.cancel_button.setEnabled(False)
            self.analysis_page.progress_label.setText("Cancelling accessibility analysis…")
            self.active_task.cancel()

    def _current_result(self):
        index = self.reports_page.selected_index()
        return self.results[index] if index is not None and 0 <= index < len(self.results) else None

    @staticmethod
    def _result_kind(result):
        layer = result.get("layer")
        if not isinstance(layer, QgsVectorLayer) or not layer.isValid():
            return None
        fields = set(layer.fields().names())
        if {"dist_km", "village_name", "nearest_school"}.issubset(fields):
            return "accessibility"
        if "school_n" in fields:
            return "distribution"
        return None

    @staticmethod
    def _result_supports_report_scope(result, scope, area):
        summary = result.get("summary", {})
        if scope == "National":
            return summary.get("scope", "National") == "National"
        if summary.get("scope") == scope and summary.get("selected_area") == area:
            return True
        layer = result.get("layer")
        return isinstance(layer, QgsVectorLayer) and _field_alias(layer.fields(), scope) >= 0

    def _report_source_results(self, config, valid_results):
        selected_index = config.get("result_index")
        selected = next((result for index, result in valid_results if index == selected_index), None)
        report_type = config.get("report_type")
        distributions = [(index, result) for index, result in valid_results
                         if self._result_kind(result) == "distribution"]
        accessibilities = [(index, result) for index, result in valid_results
                           if self._result_kind(result) == "accessibility"]
        if report_type == "School Distribution Report":
            if selected and self._result_kind(selected) == "distribution":
                return [(selected_index, selected, "distribution")]
            if distributions:
                return [(distributions[-1][0], distributions[-1][1], "distribution")]
        elif report_type in ("School Accessibility Report", "Priority Areas Report"):
            if selected and self._result_kind(selected) == "accessibility":
                result = selected
                index = selected_index
            elif accessibilities:
                index, result = accessibilities[-1]
            else:
                return []
            if report_type == "Priority Areas Report":
                self._apply_report_priority_classification(result)
            return [(index, result, "priority" if report_type == "Priority Areas Report" else "accessibility")]
        elif report_type == "Combined Report":
            scope = config.get("scope")
            area = config.get("area")
            compatible_access = [(index, result) for index, result in accessibilities
                                 if self._result_supports_report_scope(result, scope, area)]
            if selected and self._result_kind(selected) == "accessibility" and self._result_supports_report_scope(selected, scope, area):
                access_index, access_result = selected_index, selected
            elif compatible_access:
                access_index, access_result = compatible_access[-1]
            else:
                return []
            compatible = [(index, result) for index, result in distributions
                          if self._result_supports_report_scope(result, scope, area)]
            if compatible:
                return [(compatible[-1][0], compatible[-1][1], "distribution"),
                        (access_index, access_result, "accessibility")]
        return []

    @staticmethod
    def _apply_report_priority_classification(result):
        layer = result["layer"]
        summary = result.setdefault("summary", {})
        thresholds = summary.get("priority_thresholds", [5.0, 10.0, 15.0])
        if len(thresholds) != 3 or not thresholds[0] < thresholds[1] < thresholds[2]:
            thresholds = [5.0, 10.0, 15.0]
        priority_idx = layer.fields().indexFromName("priority")
        if priority_idx < 0:
            if not layer.dataProvider().addAttributes([QgsField("priority", QVariant.String, len=32)]):
                raise ValueError("Could not add the derived priority classification field.")
            layer.updateFields()
            priority_idx = layer.fields().indexFromName("priority")
        distance_idx = layer.fields().indexFromName("dist_km")
        changes = {}
        for feature in layer.getFeatures():
            distance = float(feature[distance_idx])
            changes[feature.id()] = {priority_idx: classify_distance(distance, thresholds)}
        if changes and not layer.dataProvider().changeAttributeValues(changes):
            raise ValueError("Could not write priority classifications to the completed result layer.")
        summary["priority_thresholds"] = list(thresholds)
        layer.triggerRepaint()

    @staticmethod
    def _features_for_report(result, scope, area):
        layer = result.get("layer")
        if not isinstance(layer, QgsVectorLayer) or not layer.isValid():
            raise ValueError("The selected report result must be a valid vector layer.")
        summary = result.get("summary", {})
        source_scope = summary.get("scope", "National")
        source_area = summary.get("selected_area", "All available Malawi data")
        if scope == "National":
            if source_scope != "National":
                raise ValueError("A scoped result cannot be expanded into a National report. Run the National analysis first.")
            return layer.fields().names(), [feature.attributes() for feature in layer.getFeatures()]
        if source_scope == scope and source_area == area:
            return layer.fields().names(), [feature.attributes() for feature in layer.getFeatures()]
        field_idx = _field_alias(layer.fields(), scope)
        if field_idx < 0:
            raise ValueError("This result does not contain a {} attribute for filtering. Run accessibility with the updated plugin or run an analysis at that scope.".format(scope))
        selected = [feature.attributes() for feature in layer.getFeatures()
                    if str(feature[field_idx]) == str(area)]
        if not selected:
            raise ValueError("No result records match the selected {}: {}.".format(scope, area))
        return layer.fields().names(), selected

    @staticmethod
    def _statistics_for_report(result, kind, field_names, records):
        summary = result.get("summary", {})
        field_indexes = {name: field_names.index(name) for name in field_names}
        stats = {"records": len(records)}
        if kind == "distribution":
            stats["source_school_total_in_analysis_scope"] = summary.get("schools", "Unavailable")
            school_idx = field_indexes.get("school_n")
            if school_idx is not None:
                counts = [int(record[school_idx] or 0) for record in records]
                stats["schools_counted_in_polygons"] = sum(counts)
                stats["areas_with_schools"] = sum(1 for value in counts if value > 0)
                stats["areas_without_schools"] = sum(1 for value in counts if value == 0)
            stats["schools_matched_to_boundaries_in_analysis_scope"] = summary.get("schools_matched", "Unavailable")
            stats["schools_unmatched_to_boundaries_in_analysis_scope"] = summary.get("schools_unmatched", "Unavailable")
            stats["boundary_match_audit_scope"] = "{}: {}".format(
                summary.get("scope", "National"), summary.get("selected_area", "All available data"))
            unmatched_ids = summary.get("unmatched_school_fids")
            stats["unmatched_school_source_feature_ids"] = (
                ", ".join(str(value) for value in unmatched_ids) if unmatched_ids is not None else "Unavailable")
        else:
            distance_idx = field_indexes.get("dist_km")
            access_idx = field_indexes.get("access")
            priority_idx = field_indexes.get("priority")
            distances = [float(record[distance_idx]) for record in records
                         if distance_idx is not None and record[distance_idx] is not None]
            stats["settlements_analysed"] = len(distances)
            threshold = float(summary.get("threshold_km", 5.0))
            stats["access_threshold_km"] = threshold
            stats["within_access_threshold"] = sum(1 for distance in distances if distance <= threshold)
            stats["beyond_access_threshold"] = len(distances) - stats["within_access_threshold"]
            if access_idx is not None and distance_idx is not None:
                mismatches = sum(1 for record in records
                    if (str(record[access_idx]) == "Within threshold") != (float(record[distance_idx]) <= threshold))
                stats["distance_access_classification_mismatches"] = mismatches
                if "within" in summary:
                    stats["stored_summary_within"] = summary["within"]
                    stats["stored_summary_within_matches_output"] = (
                        int(summary["within"]) == stats["within_access_threshold"])
            stats["average_nearest_school_distance_km"] = (sum(distances) / len(distances) if distances else 0.0)
            stats["maximum_nearest_school_distance_km"] = max(distances) if distances else 0.0
            stats["schools_considered"] = summary.get("schools_considered", summary.get("schools", "Unavailable"))
            if kind == "priority":
                thresholds = summary.get("priority_thresholds", [5.0, 10.0, 15.0])
                categories = [str(record[priority_idx]) if priority_idx is not None
                             else classify_distance(float(record[distance_idx]), thresholds)
                             for record in records]
                for category in ("Within threshold", "Moderate priority", "High priority", "Very high priority"):
                    stats["priority_{}".format(category.casefold().replace(" ", "_"))] = sum(
                        1 for value in categories if value == category)
                stats["potential_priority_total"] = sum(
                    stats["priority_{}".format(category.casefold().replace(" ", "_"))]
                    for category in ("Moderate priority", "High priority", "Very high priority"))
                stats["priority_thresholds_km"] = ", ".join(str(value) for value in thresholds)
        return stats

    def _export_report(self, config):
        folder = config.get("folder", "")
        filename = config.get("filename", "")
        if not folder or not os.path.isdir(folder):
            QMessageBox.warning(self, "Report output folder", "Select an existing output folder.")
            return
        if not filename or os.path.basename(filename) != filename or filename in (".", ".."):
            QMessageBox.warning(self, "Report filename", "Enter a filename without a folder path.")
            return
        valid = [(index, item) for index, item in enumerate(self.results)
                 if QgsProject.instance().mapLayer(item["layer_id"])
                 and QgsProject.instance().mapLayer(item["layer_id"]).isValid()]
        try:
            sources = self._report_source_results(config, valid)
            if not sources:
                raise ValueError("No completed result is available for this report type. Run the required analysis first.")
            report_data = []
            for _index, result, kind in sources:
                fields, records = self._features_for_report(result, config["scope"], config["area"])
                if kind == "priority" and "priority" not in fields:
                    thresholds = result.get("summary", {}).get("priority_thresholds", [5.0, 10.0, 15.0])
                    fields = list(fields) + ["priority"]
                    distance_idx = result["layer"].fields().indexFromName("dist_km")
                    records = [list(row) + [classify_distance(float(row[distance_idx]), thresholds)]
                               for row in records]
                stats = self._statistics_for_report(result, kind, fields, records)
                report_data.append({"result": result, "kind": kind, "fields": list(fields),
                                    "records": records, "stats": stats})
            output_format = config["format"]
            extension = ".pdf" if output_format == "PDF" else ".csv" if output_format == "CSV" else ".xlsx"
            output_path = os.path.join(folder, filename + extension)
            metadata = {"report_type": config["report_type"], "scope": config["scope"],
                        "area": config["area"], "generated": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
            if output_format == "PDF":
                self._write_report_pdf(output_path, metadata, report_data)
            elif output_format == "CSV":
                self._write_report_csv(output_path, metadata, report_data)
            else:
                self._write_report_excel(output_path, metadata, report_data)
            QMessageBox.information(self, "Report created", "Report saved to {}".format(output_path))
        except Exception as exc:
            QMessageBox.critical(self, "Report could not be created", str(exc))

    @staticmethod
    def _write_report_csv(path, metadata, report_data):
        with open(path, "w", newline="", encoding="utf-8-sig") as stream:
            writer = csv.writer(stream)
            writer.writerow(["EduSpatial report", metadata["report_type"]])
            writer.writerow(["Generated", metadata["generated"]])
            writer.writerow(["Scope", metadata["scope"]])
            writer.writerow(["Selected area", metadata["area"]])
            for item in report_data:
                writer.writerow([])
                writer.writerow(["Summary", item["result"].get("name", "Analysis result")])
                for key, value in item["stats"].items():
                    writer.writerow([key, value])
                writer.writerow([])
                writer.writerow(item["fields"])
                writer.writerows(item["records"])

    @staticmethod
    def _write_report_excel(path, metadata, report_data):
        try:
            from openpyxl import Workbook
        except ImportError as exc:
            raise ValueError("Excel export requires openpyxl in the active QGIS Python environment.") from exc
        workbook = Workbook()
        summary_sheet = workbook.active
        summary_sheet.title = "Report Summary"
        summary_sheet.append(["EduSpatial report", metadata["report_type"]])
        summary_sheet.append(["Generated", metadata["generated"]])
        summary_sheet.append(["Scope", metadata["scope"]])
        summary_sheet.append(["Selected area", metadata["area"]])
        for item in report_data:
            summary_sheet.append([])
            summary_sheet.append([item["result"].get("name", "Analysis result")])
            for key, value in item["stats"].items():
                summary_sheet.append([key, value])
            sheet_name = ("Distribution" if item["kind"] == "distribution" else
                          "Priority Areas" if item["kind"] == "priority" else "Accessibility")
            sheet = workbook.create_sheet(sheet_name[:31])
            sheet.append(item["fields"])
            for record in item["records"]:
                sheet.append(record)
            sheet.freeze_panes = "A2"
            sheet.auto_filter.ref = sheet.dimensions
        workbook.save(path)

    def _write_report_pdf(self, path, metadata, report_data):
        chunks = ["<h1>EduSpatial {}</h1>".format(html.escape(metadata["report_type"])),
                  "<p><b>Generated:</b> {}<br/><b>Scope:</b> {}<br/><b>Selected area:</b> {}</p>".format(
                      html.escape(metadata["generated"]), html.escape(str(metadata["scope"])),
                      html.escape(str(metadata["area"]))) ]
        for item in report_data:
            result, stats = item["result"], item["stats"]
            chunks.append("<h2>{}</h2>".format(html.escape(result.get("name", "Analysis result"))))
            sources = [QgsProject.instance().mapLayer(layer_id) for layer_id in result.get("source_layer_ids", [])]
            source_names = [source.name() for source in sources if source]
            is_access = item["kind"] in ("accessibility", "priority")
            chunks.append("<p><b>Data sources:</b> {}<br/><b>Method:</b> {}<br/><b>Distance measure:</b> {}<br/><b>Threshold:</b> {} km</p>".format(
                html.escape(", ".join(source_names) if source_names else "Stored analysis output"),
                html.escape(str(result.get("summary", {}).get("method", result.get("analysis_type", "Spatial analysis")))),
                html.escape("Geodesic straight-line distance" if is_access else "Not applicable"),
                html.escape(str(result.get("summary", {}).get("threshold_km", "Not applicable")))))
            chunks.append("<h3>Summary statistics</h3><table border='1'>{}</table>".format("".join(
                "<tr><th>{}</th><td>{}</td></tr>".format(html.escape(str(key)), html.escape(str(value)))
                for key, value in stats.items())))
            if item["records"]:
                shown_records = item["records"][:500]
                chunks.append("<h3>Results table</h3><table border='1' cellspacing='0'><tr>{}</tr>{}</table>".format(
                    "".join("<th>{}</th>".format(html.escape(str(name))) for name in item["fields"]),
                    "".join("<tr>{}</tr>".format("".join("<td>{}</td>".format(html.escape(str(value)))
                        for value in row)) for row in shown_records)))
                if len(item["records"]) > len(shown_records):
                    chunks.append("<p>Showing the first {} ranked records. CSV or Excel export contains all records.</p>".format(
                        len(shown_records)))
        chunks.append("<h2>Interpretation and limitations</h2><p>Priority categories are configurable screening groups, not official Ministry of Education standards. Long straight-line distances identify settlements for further investigation; they do not by themselves establish that a settlement is underserved or requires a new school. Distances are geodesic straight-line measurements, not road distance, walking distance, or travel time. Administrative boundary matches depend on the supplied layer coverage, geometry validity, and coordinate reference systems.</p>")
        document = QTextDocument()
        map_html = ""
        rendered_maps = 0
        for map_index, item in enumerate(report_data):
            selected = item["result"]
            scope_matches = selected.get("summary", {}).get("scope") == metadata["scope"] and (
                metadata["scope"] == "National" or
                selected.get("summary", {}).get("selected_area") == metadata["area"])
            selected_index = next((index for index, result in enumerate(self.results)
                                   if result["layer_id"] == selected.get("layer_id")), None)
            if not scope_matches or selected_index is None:
                continue
            self._show_dashboard_result(selected_index, focus=True)
            if self.dashboard.canvas is None:
                continue
            map_job = QgsMapRendererParallelJob(self.dashboard.canvas.mapSettings())
            map_job.start(); map_job.waitForFinished()
            map_image = map_job.renderedImage()
            if map_image.isNull():
                continue
            rendered_maps += 1
            image_url = QUrl("eduspatial-report-map-{}.png".format(map_index))
            document.addResource(QTextDocument.ImageResource, image_url, map_image)
            map_html += "<h2>{} map</h2><img src='{}' width='720'/><h3>Legend</h3>".format(
                html.escape(item["kind"].title()), image_url.toString())
            if item["kind"] == "priority":
                legend = (("#218c52", "Within threshold"), ("#e1c542", "Moderate priority"),
                          ("#ed8a26", "High priority"), ("#c83b3b", "Very high priority"))
            elif item["kind"] == "accessibility":
                legend = (("#70bd87", "Settlements within threshold"),
                          ("#c83b3b", "Settlements beyond threshold"))
            else:
                legend = (("#2878c7", "National schools"), ("#218c52", "Selected-area schools"),
                          ("#9eb2c4", "School distribution output"), ("#24527a", "Selected boundary"))
            map_html += "<table>{}</table>".format("".join(
                "<tr><td style='background:{};width:22px'></td><td>{}</td></tr>".format(
                    color, html.escape(label)) for color, label in legend))
        if report_data and rendered_maps == 0:
            map_html = "<p>Map omitted because the selected report area is a filtered subset of a broader or different-scope output. Run the analysis directly at this scope for a matching map.</p>"
        document.setHtml("".join(chunks[:2]) + map_html + "".join(chunks[2:]))
        printer = QPrinter(QPrinter.HighResolution); printer.setOutputFormat(QPrinter.PdfFormat)
        printer.setOutputFileName(path)
        document.print_(printer)

    def _save_gpkg(self):
        result = self._current_result()
        if not result: QMessageBox.information(self, "No results", "Run an analysis before saving an output."); return
        layer = result["layer"]
        if not isinstance(layer, QgsVectorLayer):
            QMessageBox.information(self, "Raster output", "This output is a raster. Save it from the QGIS layer context menu to GeoTIFF."); return
        path, _ = QFileDialog.getSaveFileName(self, "Save output GeoPackage", "eduspatial_results.gpkg", "GeoPackage (*.gpkg)")
        if not path: return
        options = QgsVectorFileWriter.SaveVectorOptions(); options.driverName = "GPKG"
        options.layerName = layer.name().replace("·", "-")[:60]
        if os.path.exists(path): options.actionOnExistingFile = QgsVectorFileWriter.CreateOrOverwriteLayer
        outcome = QgsVectorFileWriter.writeAsVectorFormatV3(layer, path, QgsProject.instance().transformContext(), options)
        if outcome[0] != QgsVectorFileWriter.NoError: QMessageBox.critical(self, "Save failed", str(outcome[1]))
        else: QMessageBox.information(self, "Output saved", "GeoPackage saved to {}".format(path))

    def _clear_results(self):
        project = QgsProject.instance()
        for result in self.results:
            if project.mapLayer(result["layer_id"]): project.removeMapLayer(result["layer_id"])
        self.results = []; self.reports_page.clear_results(); self.analysis_page.output.clear()
        self.dashboard.clear_recent(); self._update_dashboard()

    def _update_dashboard(self):
        counts = {role: 0 for role in ("Schools", "Settlements", "Traditional Authority boundaries", "District boundaries")}
        available_roles = set()
        for layer_id, role in self.datasets.items():
            layer = QgsProject.instance().mapLayer(layer_id)
            if layer and role in counts and isinstance(layer, QgsVectorLayer):
                counts[role] += layer.featureCount()
                available_roles.add(role)
        national_schools = counts["Schools"] if "Schools" in available_roles else None
        national_settlements = counts["Settlements"] if "Settlements" in available_roles else None
        self.dashboard.set_available_counts(national_schools, national_settlements)
        project = QgsProject.instance()
        valid = [(index, result) for index, result in enumerate(self.results)
                 if project.mapLayer(result["layer_id"]) and project.mapLayer(result["layer_id"]).isValid()]
        selected = self.dashboard.selected_result_index()
        valid_indexes = {index for index, _result in valid}
        if selected not in valid_indexes:
            selected = valid[-1][0] if valid else None
        self.dashboard.set_results(valid, selected)
        self.reports_page.set_results(valid, selected)
        if selected is None:
            self.dashboard.show_empty(national_schools, national_settlements)
        else:
            self._show_dashboard_result(int(selected), focus=False)

    def closeEvent(self, event):
        self._closing = True
        if self.active_task is not None:
            self.active_task.cancel()
        try:
            QgsProject.instance().layersAdded.disconnect(self._project_changed)
            QgsProject.instance().layersRemoved.disconnect(self._project_changed)
        except (TypeError, RuntimeError): pass
        self.dashboard.release_canvas()
        super().closeEvent(event)
