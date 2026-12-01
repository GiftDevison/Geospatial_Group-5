"""Live QGIS map canvas, analysis context, and output-derived dashboard metrics."""
from qgis.PyQt.QtCore import pyqtSignal, Qt
from qgis.PyQt.QtGui import QColor
from collections import OrderedDict
from qgis.PyQt.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QGridLayout,
    QLabel, QTextEdit, QComboBox, QPushButton, QFrame, QCheckBox)
from qgis.core import (QgsProject, QgsVectorLayer, QgsFeature, QgsGeometry,
    QgsWkbTypes, QgsCoordinateTransform, QgsMapLayerStyle, QgsFeatureRequest,
    QgsCategorizedSymbolRenderer, QgsRendererCategory, QgsMarkerSymbol,
    QgsFillSymbol, QgsSingleSymbolRenderer, QgsRectangle)
from qgis.gui import QgsMapCanvas, QgsMapToolPan, QgsMapToolZoom, QgsHighlight


class DashboardPage(QWidget):
    """A private canvas that renders source layers and the latest real output."""
    result_selected = pyqtSignal(int)
    priority_requested = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._result = None
        self._scope_layer = None
        self._school_layer = None
        self._selected_school_layer = None
        self._school_overlay_cache = OrderedDict()
        self._released = False
        self._highlight = None
        self._available_counts = (0, 0)
        self._build_ui()

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("EduSpatial results from the current QGIS session"))

        header = QHBoxLayout()
        self.result_selector = QComboBox()
        self.result_selector.setMinimumWidth(240)
        self.result_selector.currentIndexChanged.connect(self._selection_changed)
        header.addWidget(QLabel("Analysis:")); header.addWidget(self.result_selector, 1)
        self.context = QLabel("No completed analysis")
        self.context.setWordWrap(True)
        header.addWidget(self.context, 2)
        layout.addLayout(header)

        self.national_metric_values = {}
        self.selected_metric_values = {}
        layout.addWidget(QLabel("National overview"))
        self._add_metric_cards(layout, ["Schools in national dataset",
                                       "Settlements in national dataset"],
                               self.national_metric_values)
        layout.addWidget(QLabel("Selected-area overview"))
        self._add_metric_cards(layout, ["Schools within selected area",
            "Settlements analysed in selected area", "Within threshold",
            "Beyond threshold", "Beyond threshold (%)",
            "Average nearest-school distance (km)",
            "Maximum nearest-school distance (km)"], self.selected_metric_values)
        layout.addWidget(QLabel("Priority overview · configurable screening categories"))
        self.priority_metric_values = {}
        self._add_metric_cards(layout, ["Potentially priority settlements",
            "Moderate priority", "High priority", "Very high priority"], self.priority_metric_values)

        map_controls = QHBoxLayout()
        self.empty_state = QLabel("Run an analysis to see its map and summary here.")
        map_controls.addWidget(self.empty_state, 1)
        self.pan_button = QPushButton("Pan"); self.pan_button.setCheckable(True); self.pan_button.setChecked(True)
        self.zoom_in_button = QPushButton("Zoom in"); self.zoom_in_button.setCheckable(True)
        self.zoom_out_button = QPushButton("Zoom out"); self.zoom_out_button.setCheckable(True)
        self.refresh_button = QPushButton("Refresh map")
        self.zoom_area_button = QPushButton("Zoom to selected area")
        self.priority_button = QPushButton("Open full Priority Areas results")
        for button in (self.pan_button, self.zoom_in_button, self.zoom_out_button,
                       self.refresh_button, self.zoom_area_button, self.priority_button): map_controls.addWidget(button)
        layout.addLayout(map_controls)

        visibility = QHBoxLayout()
        self.layer_visibility = {}
        for key, label, color in (
                ("national_schools", "National schools", "#2878c7"),
                ("selected_schools", "Selected-area schools", "#218c52"),
                ("within", "Settlements within threshold", "#70bd87"),
                ("beyond", "Settlements beyond threshold", "#c83b3b"),
                ("moderate_priority", "Moderate priority", "#e1c542"),
                ("high_priority", "High priority", "#ed8a26"),
                ("very_high_priority", "Very high priority", "#c83b3b"),
                ("boundary", "Selected boundary", "#24527a")):
            swatch, checkbox = self._add_layer_toggle(visibility, color, label)
            self.layer_visibility[key] = (swatch, checkbox)
            checkbox.toggled.connect(lambda _checked: self.refresh_map(focus=False))
        visibility.addStretch(1); layout.addLayout(visibility)
        self.candidate_note = QLabel("")
        self.candidate_note.setWordWrap(True)
        layout.addWidget(self.candidate_note)

        self.canvas = QgsMapCanvas(self)
        self.canvas.setCanvasColor(QColor("#fbfcfd"))
        project_crs = QgsProject.instance().crs()
        if project_crs.isValid(): self.canvas.setDestinationCrs(project_crs)
        self.pan_tool = QgsMapToolPan(self.canvas)
        self.zoom_in_tool = QgsMapToolZoom(self.canvas, False)
        self.zoom_out_tool = QgsMapToolZoom(self.canvas, True)
        self.canvas.setMapTool(self.pan_tool)
        self.pan_button.clicked.connect(lambda: self._set_map_tool(self.pan_tool, self.pan_button))
        self.zoom_in_button.clicked.connect(lambda: self._set_map_tool(self.zoom_in_tool, self.zoom_in_button))
        self.zoom_out_button.clicked.connect(lambda: self._set_map_tool(self.zoom_out_tool, self.zoom_out_button))
        self.refresh_button.clicked.connect(self._refresh_sources)
        self.zoom_area_button.clicked.connect(self.zoom_to_selected_area)
        self.priority_button.clicked.connect(self.priority_requested.emit)
        layout.addWidget(self.canvas, 1)

        self.recent = QTextEdit(); self.recent.setReadOnly(True); self.recent.setMaximumHeight(75)
        self.recent.setPlaceholderText("Completed analyses will appear here.")
        layout.addWidget(self.recent)

    @staticmethod
    def _add_metric_cards(layout, metric_names, values):
        metric_grid = QGridLayout()
        for index, name in enumerate(metric_names):
            card = QFrame(); card.setFrameShape(QFrame.StyledPanel)
            card_layout = QVBoxLayout(card); card_layout.setContentsMargins(8, 5, 8, 5)
            value = QLabel("—"); value.setStyleSheet("font-size:17px;font-weight:600;color:#174b3a")
            label = QLabel(name); label.setWordWrap(True)
            card_layout.addWidget(value); card_layout.addWidget(label)
            metric_grid.addWidget(card, index // 4, index % 4)
            values[name] = value
        layout.addLayout(metric_grid)

    @staticmethod
    def _add_layer_toggle(layout, color, text):
        swatch = QLabel("  "); swatch.setStyleSheet("background:{};border:1px solid #555".format(color))
        swatch.setFixedWidth(18); swatch.setFixedHeight(14)
        checkbox = QCheckBox(text); checkbox.setChecked(True)
        layout.addWidget(swatch); layout.addWidget(checkbox)
        return swatch, checkbox

    def _set_map_tool(self, tool, button):
        for item in (self.pan_button, self.zoom_in_button, self.zoom_out_button):
            item.setChecked(item is button)
        self.canvas.setMapTool(tool)

    def _selection_changed(self, index):
        if index >= 0:
            result_index = self.result_selector.itemData(index)
            if result_index is not None: self.result_selected.emit(int(result_index))

    def set_results(self, results, selected_index=None):
        self.result_selector.blockSignals(True)
        self.result_selector.clear()
        selected_row = -1
        for result_index, result in results:
            self.result_selector.addItem(result.get("name", "Analysis result"), result_index)
            if result_index == selected_index: selected_row = self.result_selector.count() - 1
        if selected_row >= 0: self.result_selector.setCurrentIndex(selected_row)
        self.result_selector.blockSignals(False)

    def selected_result_index(self):
        return self.result_selector.currentData()

    def show_empty(self, available_schools=0, available_settlements=0):
        self._available_counts = (available_schools, available_settlements)
        self._result = None
        self._school_layer = None
        self._selected_school_layer = None
        self._school_overlay_cache.clear()
        self.clear_highlight()
        school_text = str(available_schools) if available_schools is not None else "Unavailable"
        settlement_text = str(available_settlements) if available_settlements is not None else "Unavailable"
        self.context.setText("No analysis has been run. Available data: {} schools, {} settlements.".format(
            school_text, settlement_text))
        self.national_metric_values["Schools in national dataset"].setText(school_text)
        self.national_metric_values["Settlements in national dataset"].setText(settlement_text)
        for value in self.selected_metric_values.values(): value.setText("—")
        for value in self.priority_metric_values.values(): value.setText("—")
        self.candidate_note.setText("")
        self.empty_state.setVisible(True)
        self._clear_canvas_layers()
        self.canvas.refresh()

    def display_result(self, result, school_layer=None, focus=False):
        self._result = result
        self._school_layer = school_layer
        summary = result.get("summary", {})
        scope = summary.get("scope", "National")
        area = summary.get("selected_area", "All available Malawi data")
        threshold = summary.get("threshold_km")
        context_parts = [result.get("analysis_type", summary.get("method", "Analysis")),
                         "Scope: {}".format(scope), "Area: {}".format(area)]
        if threshold is not None: context_parts.append("Threshold: {} km".format(threshold))
        context_parts.append("Analysed: {}".format(result.get("date", "")))
        self.context.setText("  |  ".join(context_parts))

        national_schools, national_settlements = self._available_counts
        self.national_metric_values["Schools in national dataset"].setText(
            str(national_schools) if national_schools is not None else "Unavailable")
        self.national_metric_values["Settlements in national dataset"].setText(
            str(national_settlements) if national_settlements is not None else "Unavailable")
        self._selected_school_layer = self._make_selected_school_layer(school_layer)
        schools_in_area = (self._selected_school_layer.featureCount()
                           if self._selected_school_layer else
                           (school_layer.featureCount() if school_layer and scope == "National" else
                            summary.get("schools_in_area")))
        summary["national_schools"] = national_schools
        summary["national_settlements"] = national_settlements
        summary["schools_in_area"] = schools_in_area
        settlements = summary.get("settlements")
        beyond = summary.get("beyond")
        beyond_percent = (100.0 * beyond / settlements
                          if settlements and beyond is not None else None)
        values = {
            "Schools within selected area": schools_in_area,
            "Settlements analysed in selected area": settlements,
            "Within threshold": summary.get("within"),
            "Beyond threshold": beyond,
            "Beyond threshold (%)": "{:.1f}%".format(beyond_percent) if beyond_percent is not None else None,
            "Average nearest-school distance (km)": "{:.2f}".format(summary["average_dist_km"]) if "average_dist_km" in summary else None,
            "Maximum nearest-school distance (km)": "{:.2f}".format(summary["max_dist_km"]) if "max_dist_km" in summary else None,
        }
        for name, value in values.items():
            self.selected_metric_values[name].setText("Unavailable" if value is None else str(value))
        priority_stats = summary.get("priority_statistics") or {}
        priority_total = summary.get("potential_priority_total")
        self.priority_metric_values["Potentially priority settlements"].setText(
            str(priority_total) if priority_total is not None else "Not calculated")
        for category, label in (("Moderate priority", "Moderate priority"),
                                ("High priority", "High priority"),
                                ("Very high priority", "Very high priority")):
            category_stats = priority_stats.get(category)
            self.priority_metric_values[label].setText(
                str(category_stats["count"]) if category_stats is not None else "Not calculated")
        is_accessibility = (isinstance(result["layer"], QgsVectorLayer) and
                            "access" in [field.name() for field in result["layer"].fields()])
        if is_accessibility:
            candidate_count = summary.get("schools_considered", summary.get("schools"))
            candidate_label = ("School candidates considered: {}. ".format(candidate_count)
                               if candidate_count is not None else "")
            if scope == "National":
                self.candidate_note.setText(
                    candidate_label + "Nearest-school candidates and settlements use all records in the national datasets. "
                    "Distance is geodesic straight-line distance, not road travel distance.")
            elif summary.get("include_outside_schools"):
                self.candidate_note.setText(
                    candidate_label + "Nearest-school candidates include schools outside the selected boundary. "
                    "Settlements remain restricted to the selected area. Distance is geodesic straight-line distance, not road travel distance.")
            else:
                self.candidate_note.setText(
                    candidate_label + "Nearest-school candidates are restricted to the selected area. Settlements remain restricted to that area. "
                    "Distance is geodesic straight-line distance, not road travel distance.")
        else:
            self.candidate_note.setText("")
        self.empty_state.setVisible(False)
        self.clear_highlight()
        self.refresh_map(focus=focus, school_layer=school_layer)

    def _clear_canvas_layers(self):
        if self.canvas is None: return
        self.canvas.setLayers([])
        self.canvas.setLayerStyleOverrides({})
        self._scope_layer = None

    def _make_scope_layer(self):
        if not self._result: return None
        geometry = self._result.get("scope_geometry")
        crs = self._result.get("scope_crs")
        if geometry is None or crs is None or not crs.isValid(): return None
        wkb_name = QgsWkbTypes.displayString(geometry.wkbType())
        layer = QgsVectorLayer(wkb_name, "Dashboard selected area", "memory")
        if not layer.isValid(): return None
        layer.setCrs(crs)
        feature = QgsFeature(layer.fields()); feature.setGeometry(QgsGeometry(geometry))
        layer.dataProvider().addFeatures([feature]); layer.updateExtents()
        symbol = QgsFillSymbol.createSimple({"color": "189,215,239,35", "outline_color": "#24527a",
                                             "outline_width": "0.8", "outline_width_unit": "MM"})
        layer.setRenderer(QgsSingleSymbolRenderer(symbol))
        return layer

    def _make_selected_school_layer(self, school_layer, force_refresh=False):
        """Copy only schools spatially contained by the result's selected area."""
        if not school_layer or not school_layer.isValid() or not self._result:
            return None
        geometry = self._result.get("scope_geometry")
        scope_crs = self._result.get("scope_crs")
        if geometry is None or scope_crs is None or not scope_crs.isValid():
            return None
        cache_key = (school_layer.id(), scope_crs.authid(), bytes(geometry.asWkb()))
        if not force_refresh and cache_key in self._school_overlay_cache:
            self._school_overlay_cache.move_to_end(cache_key)
            return self._school_overlay_cache[cache_key]
        selected_area = QgsGeometry(geometry)
        if scope_crs != school_layer.crs():
            selected_area.transform(QgsCoordinateTransform(scope_crs, school_layer.crs(), QgsProject.instance()))
        geometry_type = QgsWkbTypes.displayString(school_layer.wkbType())
        layer = QgsVectorLayer(geometry_type, "Dashboard selected-area schools", "memory")
        layer.setCrs(school_layer.crs())
        provider = layer.dataProvider()
        provider.addAttributes(list(school_layer.fields())); layer.updateFields()
        request = QgsFeatureRequest().setFilterRect(selected_area.boundingBox())
        additions = []
        for source in school_layer.getFeatures(request):
            source_geometry = source.geometry()
            if source_geometry.isNull() or source_geometry.isEmpty():
                continue
            if not selected_area.intersects(source_geometry):
                continue
            feature = QgsFeature(layer.fields())
            feature.setGeometry(source_geometry)
            feature.setAttributes(source.attributes())
            additions.append(feature)
            if len(additions) >= 1000:
                provider.addFeatures(additions); additions = []
        if additions:
            provider.addFeatures(additions)
        layer.updateExtents()
        self._school_overlay_cache[cache_key] = layer
        self._school_overlay_cache.move_to_end(cache_key)
        while len(self._school_overlay_cache) > 3:
            self._school_overlay_cache.popitem(last=False)
        return layer

    @staticmethod
    def _school_style_xml(color, outline, size):
        style_layer = QgsVectorLayer("Point", "EduSpatial dashboard point style", "memory")
        symbol = QgsMarkerSymbol.createSimple({"name": "circle", "color": color,
            "outline_color": outline, "outline_width": "0.25", "size": size})
        style_layer.setRenderer(QgsSingleSymbolRenderer(symbol))
        style = QgsMapLayerStyle(); style.readFromLayer(style_layer)
        return style.xmlData()

    def _accessibility_style_xml(self):
        style_layer = QgsVectorLayer("Point?field=access:string", "EduSpatial dashboard accessibility style", "memory")
        categories = []
        for status, color, outline, visible in (
                ("Within threshold", "#70bd87", "#28653b", self.layer_visibility["within"][1].isChecked()),
                ("Beyond threshold", "#c83b3b", "#842222", self.layer_visibility["beyond"][1].isChecked())):
            symbol = QgsMarkerSymbol.createSimple({"name": "diamond", "color": color,
                "outline_color": outline, "outline_width": "0.25", "size": "2.2"})
            categories.append(QgsRendererCategory(status, symbol, status, visible))
        style_layer.setRenderer(QgsCategorizedSymbolRenderer("access", categories))
        style = QgsMapLayerStyle(); style.readFromLayer(style_layer)
        return style.xmlData()

    def _priority_style_xml(self):
        style_layer = QgsVectorLayer("Point?field=priority:string", "EduSpatial dashboard priority style", "memory")
        symbols = (("Within threshold", "#218c52", "#155d36", "within"),
                   ("Moderate priority", "#e1c542", "#826f12", "moderate_priority"),
                   ("High priority", "#ed8a26", "#995010", "high_priority"),
                   ("Very high priority", "#c83b3b", "#842222", "very_high_priority"))
        categories = []
        for label, color, outline, key in symbols:
            symbol = QgsMarkerSymbol.createSimple({"name": "diamond", "color": color,
                "outline_color": outline, "outline_width": "0.25", "size": "2.4"})
            categories.append(QgsRendererCategory(label, symbol, label,
                self.layer_visibility[key][1].isChecked()))
        style_layer.setRenderer(QgsCategorizedSymbolRenderer("priority", categories))
        style = QgsMapLayerStyle(); style.readFromLayer(style_layer)
        return style.xmlData()

    def refresh_map(self, focus=False, school_layer=None):
        if self._released or self.canvas is None: return
        result_layer = self._result.get("layer") if self._result else None
        if not result_layer or not result_layer.isValid():
            self.show_empty(*self._available_counts); return
        old_extent = self.canvas.extent()
        if school_layer is None: school_layer = self._school_layer
        self._clear_canvas_layers()
        self._scope_layer = self._make_scope_layer()
        national_visible = (self.layer_visibility["national_schools"][1].isChecked()
                            and school_layer and school_layer.isValid())
        selected_visible = (self.layer_visibility["selected_schools"][1].isChecked()
                            and self._selected_school_layer and self._selected_school_layer.isValid())
        boundary_visible = (self.layer_visibility["boundary"][1].isChecked() and self._scope_layer)
        # Draw the national context first, then the selected school overlay, the
        # settlement result, and the boundary outline on top.
        layers = []
        if national_visible: layers.append(school_layer)
        if selected_visible: layers.append(self._selected_school_layer)
        layers.append(result_layer)
        if boundary_visible: layers.append(self._scope_layer)
        self.canvas.setLayers(layers)
        overrides = {}
        if national_visible:
            overrides[school_layer.id()] = self._school_style_xml("#2878c7", "#174675", "1.7")
        if selected_visible:
            overrides[self._selected_school_layer.id()] = self._school_style_xml("#218c52", "#155d36", "2.8")
        fields = set(result_layer.fields().names()) if isinstance(result_layer, QgsVectorLayer) else set()
        is_priority = "priority" in fields and bool(self._result.get("summary", {}).get("priority_thresholds"))
        is_accessibility = "access" in fields
        if is_priority:
            overrides[result_layer.id()] = self._priority_style_xml()
        elif is_accessibility:
            overrides[result_layer.id()] = self._accessibility_style_xml()
        self.canvas.setLayerStyleOverrides(overrides)
        self.layer_visibility["national_schools"][1].setEnabled(bool(school_layer and school_layer.isValid()))
        self.layer_visibility["selected_schools"][1].setEnabled(bool(self._selected_school_layer))
        self.layer_visibility["within"][1].setEnabled(is_priority or is_accessibility)
        self.layer_visibility["beyond"][1].setEnabled(is_accessibility and not is_priority)
        for key in ("moderate_priority", "high_priority", "very_high_priority"):
            self.layer_visibility[key][1].setEnabled(is_priority)
        self.layer_visibility["boundary"][1].setEnabled(self._scope_layer is not None)
        if focus:
            self.zoom_to_selected_area()
        elif old_extent and not old_extent.isEmpty():
            self.canvas.setExtent(old_extent)
        self.canvas.refresh()

    def set_priority_filter(self, visible_categories):
        category_keys = {"Within threshold": "within", "Moderate priority": "moderate_priority",
                         "High priority": "high_priority", "Very high priority": "very_high_priority"}
        for category, key in category_keys.items():
            checkbox = self.layer_visibility[key][1]
            checkbox.blockSignals(True)
            checkbox.setChecked(category in visible_categories)
            checkbox.blockSignals(False)
        self.refresh_map(focus=False)

    def focus_feature(self, layer, feature_id):
        if self._released or self.canvas is None or not layer or not layer.isValid():
            return
        feature = layer.getFeature(feature_id)
        if not feature.isValid() or feature.geometry().isNull() or feature.geometry().isEmpty():
            return
        self.clear_highlight()
        self._highlight = QgsHighlight(self.canvas, feature.geometry(), layer)
        self._highlight.setColor(QColor("#ffe14a"))
        self._highlight.setWidth(3)
        self._highlight.show()
        rect = feature.geometry().boundingBox()
        source_crs = layer.crs()
        target_crs = self.canvas.mapSettings().destinationCrs()
        if source_crs.isValid() and target_crs.isValid() and source_crs != target_crs:
            rect = QgsCoordinateTransform(source_crs, target_crs, QgsProject.instance()).transformBoundingBox(rect)
        padding = max(rect.width(), rect.height()) * 0.2
        if padding <= 0:
            padding = 0.05 if target_crs.isGeographic() else 5000.0
        rect.grow(padding)
        self.canvas.setExtent(rect)
        self.canvas.refresh()

    def clear_highlight(self):
        if self._highlight is not None:
            self._highlight.hide()
            self._highlight = None

    def zoom_to_selected_area(self):
        if self._released or self.canvas is None: return
        rect, source_crs = None, None
        if self._scope_layer:
            rect, source_crs = self._scope_layer.extent(), self._scope_layer.crs()
        elif self._result and self._result.get("layer"):
            layer = self._result["layer"]
            rect, source_crs = layer.extent(), layer.crs()
        if rect is None or rect.isEmpty(): return
        target_crs = self.canvas.mapSettings().destinationCrs()
        if source_crs.isValid() and target_crs.isValid() and source_crs != target_crs:
            rect = QgsCoordinateTransform(source_crs, target_crs, QgsProject.instance()).transformBoundingBox(rect)
        padding = max(rect.width(), rect.height()) * 0.08
        if padding <= 0: padding = 0.01 if target_crs.isGeographic() else 100.0
        rect.grow(padding)
        self.canvas.setExtent(rect)
        self.canvas.refresh()

    def add_recent(self, message): self.recent.append(message)

    def clear_recent(self): self.recent.clear()

    def set_available_counts(self, schools, settlements):
        self._available_counts = (schools, settlements)
        if self._result is None:
            self.show_empty(schools, settlements)

    def _refresh_sources(self):
        self._school_overlay_cache.clear()
        if self._result is not None:
            self.display_result(self._result, self._school_layer, focus=False)
        else:
            self.refresh_map(focus=False)

    def release_canvas(self):
        if self._released: return
        self._released = True
        if self.canvas is not None:
            self.canvas.setLayers([])
            self.canvas.setLayerStyleOverrides({})
            self.canvas.setMapTool(None)
            self.canvas.deleteLater()
            self.canvas = None
        self._scope_layer = None
        self.clear_highlight()
        self._selected_school_layer = None
        self._school_overlay_cache.clear()
        self._school_layer = None
        self._result = None
