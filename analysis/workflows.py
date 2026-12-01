"""Real, local PyQGIS analysis workflows used by the plugin."""
import math
from qgis.core import (QgsFeature, QgsField, QgsGeometry, QgsProject, QgsVectorLayer,
                       QgsWkbTypes, QgsCoordinateTransform, QgsDistanceArea,
                       QgsCoordinateReferenceSystem, QgsPointXY, QgsSpatialIndex)
from qgis.PyQt.QtCore import QVariant
from collections import Counter


def _memory_layer(name, source, geometry=None):
    crs = source.crs().authid() or source.crs().toWkt()
    geom = geometry or QgsWkbTypes.displayString(source.wkbType())
    layer = QgsVectorLayer("{}?crs={}".format(geom, crs), name, "memory")
    if not layer.isValid():
        raise ValueError("Could not create an output layer for {}.".format(name))
    return layer


def distribution(points, polygons, level="Area", scope_geometry=None, scope_crs=None,
                 scope_label="National", selected_area="All available Malawi data"):
    """Count points in polygons after transforming to polygon CRS."""
    if points.geometryType() != QgsWkbTypes.PointGeometry:
        raise ValueError("The school layer must contain points.")
    if polygons.geometryType() != QgsWkbTypes.PolygonGeometry:
        raise ValueError("The selected boundary layer must contain polygons.")
    if points.featureCount() == 0 or polygons.featureCount() == 0:
        raise ValueError("School and boundary layers must not be empty.")
    if not points.crs().isValid() or not polygons.crs().isValid():
        raise ValueError("School and boundary layers must both have a valid CRS.")
    output_geometry = (QgsWkbTypes.displayString(QgsWkbTypes.multiType(polygons.wkbType()))
                       if scope_geometry is not None else None)
    output = _memory_layer("EduSpatial · {} distribution".format(level), polygons, output_geometry)
    provider = output.dataProvider()
    provider.addAttributes(list(polygons.fields()) + [
        QgsField("school_n", QVariant.Int), QgsField("school_pct", QVariant.Double),
        QgsField("scope", QVariant.String), QgsField("selected_area", QVariant.String)])
    output.updateFields()
    transform = QgsCoordinateTransform(points.crs(), polygons.crs(), QgsProject.instance())
    scoped_area = QgsGeometry(scope_geometry) if scope_geometry is not None else None
    if scoped_area is not None:
        if scope_crs is None or not scope_crs.isValid():
            raise ValueError("The selected analysis scope has no valid CRS.")
        scoped_area.transform(QgsCoordinateTransform(scope_crs, polygons.crs(), QgsProject.instance()))
    school_geometries = {}
    school_source_ids = {}
    school_index = QgsSpatialIndex()
    for feature in points.getFeatures():
        geom = QgsGeometry(feature.geometry())
        if geom.isNull() or geom.isEmpty():
            raise ValueError("School feature {} has an empty geometry.".format(feature.id()))
        if not geom.isGeosValid():
            raise ValueError("School feature {} has invalid geometry.".format(feature.id()))
        geom.transform(transform)
        if scoped_area is not None and not scoped_area.intersects(geom):
            continue
        index_id = len(school_geometries) + 1
        index_feature = QgsFeature()
        index_feature.setId(index_id)
        index_feature.setGeometry(geom)
        if not school_index.addFeature(index_feature):
            raise RuntimeError("Could not index school feature {} for distribution analysis.".format(feature.id()))
        school_geometries[index_id] = geom
        school_source_ids[index_id] = int(feature.id())
    total = len(school_geometries)
    rows = []
    matched_school_ids = set()
    for area in polygons.getFeatures():
        poly = QgsGeometry(area.geometry())
        if poly.isNull() or poly.isEmpty():
            raise ValueError("Boundary feature {} has an empty geometry.".format(area.id()))
        if not poly.isGeosValid():
            raise ValueError("Boundary feature {} has invalid geometry. Repair it before analysis.".format(area.id()))
        # contains() counts interior points only. A school exactly on a shared
        # polygon edge is not counted twice in adjacent administrative areas.
        output_poly = poly
        if scoped_area is not None:
            if not poly.intersects(scoped_area):
                continue
            output_poly = poly.intersection(scoped_area)
            if output_poly.isNull() or output_poly.isEmpty():
                continue
            if output_poly.type() != QgsWkbTypes.PolygonGeometry:
                continue
            if not output_poly.convertToMultiType():
                raise ValueError("Could not prepare clipped geometry for boundary feature {}.".format(area.id()))
            if not output_poly.isGeosValid():
                raise ValueError("The selected scope creates invalid output geometry for boundary feature {}.".format(area.id()))
        count = 0
        for school_index_id in school_index.intersects(output_poly.boundingBox()):
            point = school_geometries[school_index_id]
            if output_poly.contains(point):
                count += 1
            if output_poly.intersects(point):
                matched_school_ids.add(school_index_id)
        f = QgsFeature(output.fields())
        f.setGeometry(output_poly)
        f.setAttributes(area.attributes() + [count, (100.0 * count / total) if total else 0.0,
                                             scope_label, selected_area])
        rows.append(f)
    if not rows:
        raise ValueError("No administrative areas intersect the selected analysis scope.")
    provider.addFeatures(rows)
    output.updateExtents()
    unmatched_ids = [school_source_ids[index_id] for index_id in school_geometries
                     if index_id not in matched_school_ids]
    return output, {"schools": total, "schools_matched": len(matched_school_ids),
                    "schools_unmatched": len(unmatched_ids),
                    "unmatched_school_fids": unmatched_ids,
                    "areas": len(rows),
                    "covered": sum(1 for f in rows if f["school_n"] > 0),
                    "uncovered": sum(1 for f in rows if f["school_n"] == 0),
                    "scope": scope_label, "selected_area": selected_area}


def audit_school_boundary_matches(schools, boundaries):
    """Audit school point coverage against polygon boundaries without editing inputs."""
    if not isinstance(schools, QgsVectorLayer) or not isinstance(boundaries, QgsVectorLayer):
        raise ValueError("Select school and administrative boundary vector layers.")
    if schools.geometryType() != QgsWkbTypes.PointGeometry:
        raise ValueError("The school layer must contain point geometry.")
    if boundaries.geometryType() != QgsWkbTypes.PolygonGeometry:
        raise ValueError("The administrative boundary layer must contain polygons.")
    if not schools.crs().isValid() or not boundaries.crs().isValid():
        raise ValueError("Both layers must have a valid coordinate reference system.")
    if schools.featureCount() == 0 or boundaries.featureCount() == 0:
        raise ValueError("Both layers must contain features.")
    transform = QgsCoordinateTransform(schools.crs(), boundaries.crs(), QgsProject.instance())
    boundary_geometries = {}
    boundary_index = QgsSpatialIndex()
    invalid_boundary_ids = []
    for feature in boundaries.getFeatures():
        geometry = QgsGeometry(feature.geometry())
        if geometry.isNull() or geometry.isEmpty() or not geometry.isGeosValid():
            invalid_boundary_ids.append(int(feature.id()))
            continue
        index_feature = QgsFeature()
        index_feature.setId(int(feature.id()))
        index_feature.setGeometry(geometry)
        if boundary_index.addFeature(index_feature):
            boundary_geometries[int(feature.id())] = geometry
    if not boundary_geometries:
        raise ValueError("The boundary layer has no valid polygon geometries to compare.")
    reasons = Counter()
    details = []
    matched = 0
    for feature in schools.getFeatures():
        geometry = QgsGeometry(feature.geometry())
        reason = None
        if geometry.isNull() or geometry.isEmpty():
            reason = "empty geometry"
        elif not geometry.isGeosValid():
            reason = "invalid school geometry"
        else:
            try:
                point = geometry.asPoint()
                if not math.isfinite(point.x()) or not math.isfinite(point.y()):
                    reason = "missing or non-finite coordinates"
                else:
                    geometry.transform(transform)
                    candidates = boundary_index.intersects(geometry.boundingBox())
                    if any(boundary_geometries[boundary_id].intersects(geometry)
                           for boundary_id in candidates):
                        matched += 1
                    else:
                        reason = "outside valid boundary coverage"
            except Exception:
                reason = "coordinate transformation failed"
        if reason:
            reasons[reason] += 1
            details.append({"source_fid": int(feature.id()), "reason": reason})
    return {"school_total": schools.featureCount(), "matched": matched,
            "unmatched": sum(reasons.values()), "unmatched_reasons": dict(reasons),
            "unmatched_records": details, "invalid_boundary_fids": invalid_boundary_ids,
            "school_crs": schools.crs().authid(), "boundary_crs": boundaries.crs().authid()}


def accessibility(schools, settlements, threshold_km=5.0):
    """Kept as a synchronous compatibility wrapper; plugin uses prepare + task."""
    from .accessibility_task import prepare_accessibility, NearestAccessibilityTask
    school_points = prepare_accessibility(schools, "school")
    settlement_points = prepare_accessibility(settlements, "settlement")
    task = NearestAccessibilityTask(school_points, settlement_points, threshold_km, lambda *_: None)
    if not task.run():
        raise ValueError(task.error_message or "Accessibility analysis was cancelled.")
    return build_accessibility_output(settlements.crs(), settlement_points, task.accessibility_rows,
                                     threshold_km, school_count=len(school_points))


def build_accessibility_output(settlements_crs, settlement_points, result_rows, threshold_km,
                               scope_label="National", selected_area="All available Malawi data",
                               school_count=0):
    """Build the final output layer on the calling (QGIS main) thread."""
    if len(settlement_points) != len(result_rows):
        raise ValueError("Accessibility results do not match the settlement inputs.")
    output = QgsVectorLayer("Point", "EduSpatial · settlement accessibility", "memory")
    if not output.isValid():
        raise ValueError("Could not create the settlement accessibility output layer.")
    output.setCrs(settlements_crs)
    provider = output.dataProvider()
    provider.addAttributes([QgsField("village_name", QVariant.String),
                            QgsField("nearest_school", QVariant.String),
                            QgsField("nearest_school_fid", QVariant.LongLong),
                            QgsField("dist_km", QVariant.Double),
                            QgsField("access", QVariant.String, len=24),
                            QgsField("scope", QVariant.String),
                            QgsField("selected_area", QVariant.String),
                            QgsField("source_fid", QVariant.LongLong),
                            QgsField("village_code", QVariant.String),
                            QgsField("district", QVariant.String),
                            QgsField("traditional_authority", QVariant.String)])
    output.updateFields()
    features = []
    within = 0
    distance_sum = 0.0
    max_distance = 0.0
    for village, result in zip(settlement_points, result_rows):
        source_x, source_y, village_name = village[2], village[3], village[4]
        nearest_school, distance_km = result[0], result[1]
        nearest_school_fid = result[2] if len(result) > 2 else None
        source_fid = village[5] if len(village) > 5 else None
        district = village[6] if len(village) > 6 else ""
        ta_name = village[7] if len(village) > 7 else ""
        village_code = village[8] if len(village) > 8 else ""
        status = "Within threshold" if distance_km <= threshold_km else "Beyond threshold"
        within += distance_km <= threshold_km
        distance_sum += distance_km
        max_distance = max(max_distance, distance_km)
        feature = QgsFeature(output.fields())
        feature.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(source_x, source_y)))
        feature.setAttributes([village_name, nearest_school, nearest_school_fid, distance_km, status,
                               scope_label, selected_area, source_fid, village_code, district, ta_name])
        features.append(feature)
        if len(features) >= 1000:
            provider.addFeatures(features); features = []
    if features:
        provider.addFeatures(features)
    output.updateExtents()
    return output, {"settlements": len(result_rows), "within": int(within),
                    "beyond": len(result_rows) - int(within), "threshold_km": threshold_km,
                    "schools": int(school_count),
                    "average_dist_km": distance_sum / len(result_rows) if result_rows else 0.0,
                    "max_dist_km": max_distance,
                    "method": "geodesic straight-line distance",
                    "scope": scope_label, "selected_area": selected_area}


def filter_points_to_scope(points, scope_geometry, scope_crs):
    """Copy only points intersecting a selected area into a temporary layer."""
    if scope_geometry is None:
        return points
    if points.geometryType() != QgsWkbTypes.PointGeometry:
        raise ValueError("Scope filtering requires a point layer.")
    if not scope_crs or not scope_crs.isValid():
        raise ValueError("The selected analysis scope has no valid CRS.")
    area = QgsGeometry(scope_geometry)
    area.transform(QgsCoordinateTransform(scope_crs, points.crs(), QgsProject.instance()))
    filtered = QgsVectorLayer("Point", "EduSpatial scoped points", "memory")
    filtered.setCrs(points.crs())
    filtered.dataProvider().addAttributes(list(points.fields())); filtered.updateFields()
    additions = []
    for source in points.getFeatures():
        geometry = source.geometry()
        if geometry.isNull() or geometry.isEmpty() or not geometry.isGeosValid():
            raise ValueError("School feature {} has invalid geometry.".format(source.id()))
        if area.intersects(geometry):
            feature = QgsFeature(filtered.fields())
            feature.setGeometry(geometry); feature.setAttributes(source.attributes()); additions.append(feature)
            if len(additions) >= 1000:
                filtered.dataProvider().addFeatures(additions); additions = []
    if additions:
        filtered.dataProvider().addFeatures(additions)
    filtered.updateExtents()
    if filtered.featureCount() == 0:
        raise ValueError("No school points fall inside the selected analysis area.")
    return filtered


def buffers(schools, distance_km):
    """Create Euclidean buffers, using a metre-based local CRS for geographic data."""
    if schools.geometryType() != QgsWkbTypes.PointGeometry or schools.featureCount() == 0:
        raise ValueError("Select a non-empty school point layer.")
    if distance_km <= 0:
        raise ValueError("Buffer distance must be greater than zero.")
    # Malawi spans UTM zone 36S; perform the distance operation in metres there.
    import processing
    metric_crs = QgsCoordinateReferenceSystem("EPSG:32736")
    source = QgsVectorLayer("Point?crs={}".format(metric_crs.authid()), "EduSpatial metric schools", "memory")
    source.dataProvider().addAttributes(list(schools.fields())); source.updateFields()
    transform = QgsCoordinateTransform(schools.crs(), metric_crs, QgsProject.instance())
    features = []
    for original in schools.getFeatures():
        if original.geometry().isNull() or original.geometry().isEmpty(): continue
        feature = QgsFeature(source.fields()); geometry = original.geometry(); geometry.transform(transform)
        feature.setGeometry(geometry); feature.setAttributes(original.attributes()); features.append(feature)
    source.dataProvider().addFeatures(features); source.updateExtents()
    result = processing.run("native:buffer", {"INPUT": source, "DISTANCE": distance_km * 1000,
        "SEGMENTS": 24, "END_CAP_STYLE": 0, "JOIN_STYLE": 0, "MITER_LIMIT": 2,
        "DISSOLVE": False, "OUTPUT": "memory:"})["OUTPUT"]
    result.setName("EduSpatial · {:.1f} km Euclidean buffers".format(distance_km))
    return result


def density(schools, radius_m=5000.0, pixel_m=250.0):
    """Generate QGIS kernel density raster; processing must be initialized in QGIS."""
    if schools.geometryType() != QgsWkbTypes.PointGeometry or schools.featureCount() == 0:
        raise ValueError("Select a non-empty school point layer.")
    if radius_m <= 0 or pixel_m <= 0:
        raise ValueError("Radius and pixel size must be greater than zero.")
    import processing
    metric_crs = QgsCoordinateReferenceSystem("EPSG:32736")
    projected = processing.run("native:reprojectlayer", {"INPUT": schools, "TARGET_CRS": metric_crs,
        "OUTPUT": "memory:"})["OUTPUT"]
    result = processing.run("qgis:heatmapkerneldensityestimation", {
        "INPUT": projected, "RADIUS": radius_m, "PIXEL_SIZE": pixel_m,
        "WEIGHT_FIELD": "", "KERNEL": 0, "OUTPUT_VALUE": 0,
        "OUTPUT": "TEMPORARY_OUTPUT"})["OUTPUT"]
    return result
