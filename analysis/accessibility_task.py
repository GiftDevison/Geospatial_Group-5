"""Snapshot preparation and cancellable indexed nearest-school task.

The task receives only immutable numeric/name tuples. It does not retain or
access QgsVectorLayer, QgsProject, interface, or widget objects in its worker.
"""
import math

from qgis.core import (QgsCoordinateReferenceSystem, QgsCoordinateTransform,
                       QgsDistanceArea, QgsExpression, QgsFeature, QgsGeometry,
                       QgsPointXY, QgsProject, QgsRectangle, QgsSpatialIndex,
                       QgsTask, QgsWkbTypes, QgsCoordinateTransformContext,
                       QgsExpressionContext, QgsExpressionContextUtils)


def _display_name(layer, feature, role, expression, expression_context):
    """Resolve a layer's configured display expression, with a stable fallback."""
    if expression and not expression.hasParserError():
        try:
            expression_context.setFeature(feature)
            expression_context.clearCachedValues()
            value = expression.evaluate(expression_context)
            if value is not None and str(value).strip():
                return str(value).strip()
        except Exception:
            pass
    return "{} feature {}".format(layer.name(), feature.id())


def _administrative_field_indexes(layer):
    """Find common district/TA name fields without assuming one dataset schema."""
    normalized = {"".join(ch for ch in field.name().casefold() if ch.isalnum()): index
                  for index, field in enumerate(layer.fields())}
    district_aliases = ("districtname", "district", "districtnm", "districtn",
                        "distname", "distnm", "distn", "dist")
    ta_aliases = ("traditionalauthorityname", "traditionalauthority", "tradauthorityname",
                  "tradauthority", "taname", "tanm", "ta")
    district_index = next((normalized[name] for name in district_aliases if name in normalized), -1)
    ta_index = next((normalized[name] for name in ta_aliases if name in normalized), -1)
    return district_index, ta_index


def _settlement_code_field_index(layer):
    normalized = {"".join(ch for ch in field.name().casefold() if ch.isalnum()): index
                  for index, field in enumerate(layer.fields())}
    aliases = ("villagecode", "vilcode", "settlementcode", "settlementid", "villageid", "placecode")
    return next((normalized[name] for name in aliases if name in normalized), -1)


def prepare_accessibility(layer, role, progress_callback=None,
                          area_geometry=None, area_crs=None):
    """Read a vector layer on the main thread into compact plain-data records.

    School rows are (longitude, latitude, display_name). Settlement rows also
    retain source feature ID and any recognizable district/TA name fields,
    while avoiding duplicate QgsGeometry objects or unnecessary attributes.
    """
    if layer.geometryType() != QgsWkbTypes.PointGeometry:
        raise ValueError("The {} layer must contain point geometry.".format(role))
    if QgsWkbTypes.isMultiType(layer.wkbType()):
        raise ValueError("The {} layer must contain single-point features.".format(role))
    if layer.featureCount() == 0:
        raise ValueError("The {} layer is empty.".format(role))
    if not layer.crs().isValid():
        raise ValueError("The {} layer has no valid CRS.".format(role))

    geographic_crs = QgsCoordinateReferenceSystem("EPSG:4326")
    if not geographic_crs.isValid():
        raise ValueError("Could not initialize WGS 84 for distance measurement.")
    transform = QgsCoordinateTransform(layer.crs(), geographic_crs, QgsProject.instance())
    scope_transform = None
    if area_geometry is not None:
        if area_crs is None or not area_crs.isValid():
            raise ValueError("The selected analysis area has no valid CRS.")
        scope_transform = QgsCoordinateTransform(layer.crs(), area_crs, QgsProject.instance())
    expression_text = layer.displayExpression()
    expression = QgsExpression(expression_text) if expression_text else None
    expression_context = None
    if expression and not expression.hasParserError():
        expression_context = QgsExpressionContext()
        expression_context.appendScopes(QgsExpressionContextUtils.globalProjectLayerScopes(layer))
        expression_context.setFields(layer.fields())
        expression.prepare(expression_context)
    expected = layer.featureCount()
    district_index, ta_index = _administrative_field_indexes(layer) if role == "settlement" else (-1, -1)
    settlement_code_index = _settlement_code_field_index(layer) if role == "settlement" else -1
    records = []
    for position, feature in enumerate(layer.getFeatures(), 1):
        geom = feature.geometry()
        if geom.isNull() or geom.isEmpty():
            raise ValueError("{} feature {} has empty geometry.".format(role.capitalize(), feature.id()))
        if not geom.isGeosValid():
            raise ValueError("{} feature {} has invalid geometry.".format(role.capitalize(), feature.id()))
        point = geom.asPoint()
        source_x, source_y = float(point.x()), float(point.y())
        if not math.isfinite(source_x) or not math.isfinite(source_y):
            raise ValueError("{} feature {} has missing or invalid coordinates.".format(role.capitalize(), feature.id()))
        if area_geometry is not None:
            scope_point = scope_transform.transform(QgsPointXY(source_x, source_y))
            if not area_geometry.intersects(QgsGeometry.fromPointXY(scope_point)):
                if progress_callback and (position % 1000 == 0 or position == expected):
                    progress_callback(position, expected)
                continue
        try:
            geographic = transform.transform(QgsPointXY(source_x, source_y))
        except Exception as exc:
            raise ValueError("Could not transform {} feature {} to WGS 84: {}".format(
                role, feature.id(), exc))
        longitude, latitude = float(geographic.x()), float(geographic.y())
        if not math.isfinite(longitude) or not math.isfinite(latitude) or not -90 <= latitude <= 90:
            raise ValueError("{} feature {} transformed to invalid coordinates.".format(role.capitalize(), feature.id()))
        longitude = (longitude + 180.0) % 360.0 - 180.0
        if role == "school":
            records.append((longitude, latitude,
                            _display_name(layer, feature, role, expression, expression_context),
                            int(feature.id())))
        else:
            records.append((longitude, latitude, source_x, source_y,
                            _display_name(layer, feature, role, expression, expression_context),
                            int(feature.id()),
                            str(feature[district_index]) if district_index >= 0 and feature[district_index] is not None else "",
                            str(feature[ta_index]) if ta_index >= 0 and feature[ta_index] is not None else "",
                            str(feature[settlement_code_index]) if settlement_code_index >= 0 and
                            feature[settlement_code_index] is not None else ""))
        if progress_callback and (position % 1000 == 0 or position == expected):
            progress_callback(position, expected)
    if not records:
        if area_geometry is not None:
            raise ValueError("No {} points fall inside the selected analysis area.".format(role))
        raise ValueError("No usable {} coordinates were found.".format(role))
    return tuple(records)


class NearestAccessibilityTask(QgsTask):
    """Find geodesic nearest schools using a geographic spatial index."""
    # 100 km/degree is deliberately conservative for WGS84. The seed distance
    # creates a geographic search envelope guaranteed to include any closer
    # point; all candidates in that envelope are then ranked geodesically.
    _METRES_PER_DEGREE_LOWER_BOUND = 100000.0

    def __init__(self, schools, settlements, threshold_km, finished_callback):
        super().__init__("EduSpatial: nearest-school accessibility", QgsTask.CanCancel)
        self.school_points = schools
        self.settlement_points = settlements
        self.threshold_km = float(threshold_km)
        self.finished_callback = finished_callback
        self.accessibility_rows = None
        self.error_message = None

    @staticmethod
    def _longitude_queries(index, longitude, lon_span, min_lat, max_lat):
        if lon_span >= 180.0:
            return index.intersects(QgsRectangle(-180.0, min_lat, 180.0, max_lat))
        left, right = longitude - lon_span, longitude + lon_span
        if left < -180.0:
            return (set(index.intersects(QgsRectangle(-180.0, min_lat, right, max_lat))) |
                    set(index.intersects(QgsRectangle(left + 360.0, min_lat, 180.0, max_lat))))
        if right > 180.0:
            return (set(index.intersects(QgsRectangle(left, min_lat, 180.0, max_lat))) |
                    set(index.intersects(QgsRectangle(-180.0, min_lat, right - 360.0, max_lat))))
        return set(index.intersects(QgsRectangle(left, min_lat, right, max_lat)))

    def run(self):
        try:
            if self.threshold_km <= 0:
                raise ValueError("Distance threshold must be greater than zero.")
            if not self.school_points or not self.settlement_points:
                raise ValueError("School and settlement layers must not be empty.")

            # The index and all QGIS core objects below are task-local. No layer,
            # project, map canvas, or widget is read from this worker thread.
            index = QgsSpatialIndex()
            for feature_id, school in enumerate(self.school_points, 1):
                if self.isCanceled():
                    return False
                feature = QgsFeature()
                feature.setId(feature_id)
                feature.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(school[0], school[1])))
                if not index.addFeature(feature):
                    raise RuntimeError("Could not add a school point to the spatial index.")
                if feature_id % 500 == 0 or feature_id == len(self.school_points):
                    self.setProgress(10.0 * feature_id / len(self.school_points))

            crs = QgsCoordinateReferenceSystem("EPSG:4326")
            distance = QgsDistanceArea()
            distance.setSourceCrs(crs, QgsCoordinateTransformContext())
            distance.setEllipsoid("WGS84")
            count = len(self.settlement_points)
            results = []
            for position, village in enumerate(self.settlement_points):
                if self.isCanceled():
                    return False
                longitude, latitude = village[0], village[1]
                query_point = QgsPointXY(longitude, latitude)
                seed_ids = index.nearestNeighbor(query_point, 1)
                if not seed_ids:
                    raise RuntimeError("The school spatial index returned no nearest candidate.")
                seed = self.school_points[seed_ids[0] - 1]
                seed_distance = distance.measureLine(query_point, QgsPointXY(seed[0], seed[1]))

                # Query a conservative geodesic-distance envelope. This makes
                # the spatial index a candidate filter while exact ellipsoidal
                # distances determine the final nearest school.
                lat_span = max(seed_distance / self._METRES_PER_DEGREE_LOWER_BOUND, 1e-10)
                min_lat = max(-90.0, latitude - lat_span)
                max_lat = min(90.0, latitude + lat_span)
                # Allow a conservative extra latitude span for the geodesic
                # segment itself when bounding longitude distortion.
                max_abs_lat = min(90.0, abs(latitude) + 2.0 * lat_span)
                if max_abs_lat >= 89.999999:
                    lon_span = 180.0
                else:
                    lon_scale = self._METRES_PER_DEGREE_LOWER_BOUND * math.cos(math.radians(max_abs_lat))
                    lon_span = min(180.0, seed_distance / lon_scale)
                candidate_ids = set(self._longitude_queries(index, longitude, lon_span, min_lat, max_lat))
                candidate_ids.add(seed_ids[0])

                nearest_school = None
                nearest_school_fid = None
                nearest_distance = float("inf")
                for candidate_position, feature_id in enumerate(candidate_ids):
                    if candidate_position % 128 == 0 and self.isCanceled():
                        return False
                    school = self.school_points[feature_id - 1]
                    metres = distance.measureLine(query_point, QgsPointXY(school[0], school[1]))
                    if metres < nearest_distance:
                        nearest_distance = metres
                        nearest_school = school[2]
                        nearest_school_fid = school[3] if len(school) > 3 else int(feature_id)
                if nearest_school is None or not math.isfinite(nearest_distance):
                    raise RuntimeError("Could not calculate a finite nearest-school distance.")
                results.append((nearest_school, nearest_distance / 1000.0, nearest_school_fid))
                if position % 25 == 0 or position + 1 == count:
                    self.setProgress(10.0 + 90.0 * (position + 1) / count)

            self.accessibility_rows = tuple(results)
            return True
        except Exception as exc:
            self.error_message = str(exc)
            return False

    def finished(self, result):
        # QgsTask.finished() is called by QGIS after the worker has ended.
        callback = self.finished_callback
        try:
            if callback:
                callback(self, bool(result))
        finally:
            self.school_points = ()
            self.settlement_points = ()
            self.accessibility_rows = None
            self.finished_callback = None
