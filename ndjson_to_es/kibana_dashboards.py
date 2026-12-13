from __future__ import annotations

import hashlib
import json
from urllib.parse import quote

from ndjson_to_es.client import EsRequestError, ElasticsearchClient, HttpResponse
from ndjson_to_es.validation import validate_http_url, validate_index_name


def dashboard_definitions(tile_index: str, roads_index: str) -> list[dict]:
	tile_index = validate_index_name(tile_index)
	roads_index = validate_index_name(roads_index)
	return [
		{
			"title": "Traffic Data — обзор сбора",
			"description": "Объём импортированных тайлов, динамика сбора и распределение по уровню zoom.",
			"id": _dashboard_id(tile_index, "overview"),
			"panels": [
				_metric_panel(
					"tiles-total",
					"Всего тайлов",
					tile_index,
					"FROM {index} | STATS total = COUNT()",
					"total",
					0,
					0,
					24,
					10,
				),
				_xy_panel(
					"tiles-over-time",
					"Сбор тайлов во времени",
					tile_index,
					"FROM {index} | STATS total = COUNT() BY time = BUCKET(@timestamp, 75, ?_tstart, ?_tend)",
					"line",
					"time",
					"total",
					"date",
					0,
					10,
					30,
					15,
				),
				_xy_panel(
					"tiles-by-zoom",
					"Тайлы по уровню zoom",
					tile_index,
					"FROM {index} | STATS total = COUNT() BY zoom | SORT zoom",
					"bar",
					"zoom",
					"total",
					"number",
					30,
					10,
					18,
					15,
				),
			],
		},
		{
			"title": "Traffic Data — скорость движения",
			"description": (
				"Скорости и дорожные категории из Traffic flow. Значения скоростей показаны без "
				"автоматического определения пробок: порог зависит от источника данных."
			),
			"id": _dashboard_id(tile_index, "road-speeds"),
			"panels": [
				_metric_panel(
					"average-absolute-speed",
					"Средняя absolute_speed",
					roads_index,
					"FROM {index} | STATS avg_speed = AVG(absolute_speed)",
					"avg_speed",
					0,
					0,
					24,
					10,
				),
				_metric_panel(
					"average-relative-speed",
					"Средняя relative_speed",
					roads_index,
					"FROM {index} | STATS avg_speed = AVG(relative_speed)",
					"avg_speed",
					24,
					0,
					24,
					10,
				),
				_xy_panel(
					"absolute-speed-over-time",
					"absolute_speed во времени",
					roads_index,
					"FROM {index} | STATS avg_speed = AVG(absolute_speed) BY time = BUCKET(@timestamp, 75, ?_tstart, ?_tend)",
					"line",
					"time",
					"avg_speed",
					"date",
					0,
					10,
					30,
					15,
				),
				_xy_panel(
					"speed-by-road-category",
					"Средняя скорость по категории дороги",
					roads_index,
					"FROM {index} | STATS avg_speed = AVG(absolute_speed) BY road_category | SORT avg_speed",
					"bar",
					"road_category",
					"avg_speed",
					"ordinal",
					30,
					10,
					18,
					15,
				),
			],
		},
	]


def _dashboard_id(index: str, suffix: str) -> str:
	digest = hashlib.sha256(index.encode("utf-8")).hexdigest()[:12]
	return f"ndjson-traffic-{digest}-{suffix}"


def _index_pattern(index: str) -> str:
	return f"`{index}`" if "-" in index or "." in index else index


def _metric_panel(
	panel_id: str,
	title: str,
	index: str,
	query: str,
	column: str,
	x: int,
	y: int,
	width: int,
	height: int,
) -> dict:
	return {
		"id": panel_id,
		"type": "vis",
		"grid": {"x": x, "y": y, "w": width, "h": height},
		"config": {
			"type": "metric",
			"title": title,
			"data_source": {"type": "esql", "query": query.format(index=_index_pattern(index))},
			"metrics": [{"type": "primary", "column": column}],
		},
	}


def _xy_panel(
	panel_id: str,
	title: str,
	index: str,
	query: str,
	chart_type: str,
	x_column: str,
	y_column: str,
	x_type: str,
	x: int,
	y: int,
	width: int,
	height: int,
) -> dict:
	return {
		"id": panel_id,
		"type": "vis",
		"grid": {"x": x, "y": y, "w": width, "h": height},
		"config": {
			"type": "xy",
			"title": title,
			"layers": [
				{
					"type": chart_type,
					"data_source": {"type": "esql", "query": query.format(index=_index_pattern(index))},
					"x": {"column": x_column, "type": x_type},
					"y": [{"column": y_column}],
				}
			],
		},
	}


def create_dashboards(
	client: ElasticsearchClient,
	kibana_url: str,
	tile_index: str,
	roads_index: str,
) -> list[dict]:
	base = validate_http_url(kibana_url)
	definitions = dashboard_definitions(tile_index, roads_index)
	created: list[dict] = []
	for definition in definitions:
		body = {
			"title": definition["title"],
			"description": definition["description"],
			"panels": definition["panels"],
			"options": {
				"auto_apply_filters": True,
				"hide_panel_borders": False,
				"hide_panel_titles": False,
				"sync_colors": True,
				"sync_cursor": True,
				"sync_tooltips": True,
				"use_margins": True,
			},
			"time_range": {"from": "now-10y", "to": "now+10y", "mode": "relative"},
		}
		response = client._request(
			"PUT",
			f"{base}/api/dashboards/{quote(definition['id'], safe='')}",
			body=json.dumps(body, ensure_ascii=False).encode("utf-8"),
			content_type="application/json",
			extra_headers={"kbn-xsrf": "true"},
			timeout=45,
		)
		if response.status not in {200, 201}:
			if response.status in {404, 405}:
				return _create_legacy_dashboards(client, base, tile_index, roads_index)
			raise EsRequestError(
				f"Kibana не создала дашборд «{definition['title']}» "
				f"(HTTP {response.status}). {_response_message(response)}".strip(),
				response.status,
			)
		result = _decode_response(response)
		dashboard_id = result.get("id", definition["id"])
		created.append(
			{
				"id": str(dashboard_id),
				"title": definition["title"],
				"url": f"{base}/app/dashboards#/view/{quote(str(dashboard_id), safe='')}",
			}
		)
	return created


def _create_legacy_dashboards(
	client: ElasticsearchClient,
	base: str,
	tile_index: str,
	roads_index: str,
) -> list[dict]:
	definitions = dashboard_definitions(tile_index, roads_index)
	for index in (tile_index, roads_index):
		client.create_data_view(base, index)

	visualization_specs = [
		{"dashboard": 0, "index": tile_index, "title": "Количество тайлов по времени", "kind": "line", "metric": "count", "metric_label": "Количество тайлов", "group_field": "@timestamp", "group_kind": "date_histogram", "x": 0, "y": 0, "w": 48, "h": 16},
		{"dashboard": 0, "index": tile_index, "title": "Количество тайлов по zoom", "kind": "horizontal_bar", "metric": "count", "metric_label": "Количество тайлов", "group_field": "zoom", "group_kind": "terms", "x": 0, "y": 16, "w": 48, "h": 16},
		{"dashboard": 1, "index": roads_index, "title": "Распределение дорожных сегментов по absolute_speed", "kind": "histogram", "metric": "count", "group_field": "absolute_speed", "group_kind": "histogram", "interval": 10, "x": 0, "y": 0, "w": 48, "h": 16},
		{"dashboard": 1, "index": roads_index, "title": "Средняя absolute_speed по категории дороги", "kind": "horizontal_bar", "metric": "avg", "metric_field": "absolute_speed", "group_field": "road_category", "group_kind": "terms", "x": 0, "y": 16, "w": 24, "h": 16},
		{"dashboard": 1, "index": roads_index, "title": "Средняя relative_speed по категории дороги", "kind": "horizontal_bar", "metric": "avg", "metric_field": "relative_speed", "group_field": "road_category", "group_kind": "terms", "x": 24, "y": 16, "w": 24, "h": 16},
		{"dashboard": 1, "index": roads_index, "title": "Количество сегментов по категории дороги", "kind": "horizontal_bar", "metric": "count", "group_field": "road_category", "group_kind": "terms", "x": 0, "y": 32, "w": 24, "h": 16},
		{"dashboard": 1, "index": roads_index, "title": "Распределение дорожных сегментов по relative_speed", "kind": "histogram", "metric": "count", "group_field": "relative_speed", "group_kind": "histogram", "interval": 0.1, "x": 24, "y": 32, "w": 24, "h": 16},
		{"dashboard": 1, "index": roads_index, "title": "Медианная absolute_speed по категории дороги", "kind": "horizontal_bar", "metric": "percentiles", "metric_field": "absolute_speed", "percentile": 50, "group_field": "road_category", "group_kind": "terms", "x": 0, "y": 48, "w": 24, "h": 16},
		{"dashboard": 1, "index": roads_index, "title": "90-й перцентиль absolute_speed по категории дороги", "kind": "horizontal_bar", "metric": "percentiles", "metric_field": "absolute_speed", "percentile": 90, "group_field": "road_category", "group_kind": "terms", "x": 24, "y": 48, "w": 24, "h": 16},
	]
	objects: list[dict] = []
	dashboard_panels: list[list[dict]] = [[], []]
	dashboard_references: list[list[dict]] = [[], []]
	for number, spec in enumerate(visualization_specs, start=1):
		data_view_id = client._find_data_view(base, spec["index"])
		if not data_view_id:
			raise EsRequestError(f"Не удалось найти Data View для индекса {spec['index']}.")
		visualization_id = f"{definitions[spec['dashboard']]['id']}-vis-{number}"
		objects.append(_legacy_visualization(visualization_id, spec, data_view_id))
		panel_id = str(number)
		panel_ref = f"panel_{panel_id}"
		dashboard_panels[spec["dashboard"]].append(
			{
				"panelIndex": panel_id,
				"gridData": {"x": spec["x"], "y": spec["y"], "w": spec["w"], "h": spec["h"], "i": panel_id},
				"version": "7.3.0",
				"embeddableConfig": {},
				"panelRefName": panel_ref,
			}
		)
		dashboard_references[spec["dashboard"]].append(
			{"type": "visualization", "id": visualization_id, "name": panel_ref}
		)

	for dashboard_number, definition in enumerate(definitions):
		objects.append(
			{
				"type": "dashboard",
				"id": definition["id"],
				"attributes": {
					"title": definition["title"],
					"description": definition["description"],
					"hits": 0,
					"optionsJSON": json.dumps({"useMargins": True, "hidePanelTitles": False}),
					"panelsJSON": json.dumps(dashboard_panels[dashboard_number]),
					"timeRestore": True,
					"timeFrom": "now-10y",
					"timeTo": "now+10y",
					"refreshInterval": {"pause": True, "value": 0},
					"kibanaSavedObjectMeta": {
						"searchSourceJSON": json.dumps({"query": {"language": "kuery", "query": ""}, "filter": []})
					},
				},
				"references": dashboard_references[dashboard_number],
			}
		)

	response = client._request(
		"POST",
		f"{base}/api/saved_objects/_bulk_create?overwrite=true",
		body=json.dumps(objects, ensure_ascii=False).encode("utf-8"),
		content_type="application/json",
		extra_headers={"kbn-xsrf": "true"},
		timeout=45,
	)
	if response.status not in {200, 201}:
		raise EsRequestError(
			f"Kibana не создала дашборды (HTTP {response.status}). {_response_message(response)}".strip(),
			response.status,
		)
	result = _decode_response(response)
	created_objects = result.get("saved_objects")
	if not isinstance(created_objects, list):
		raise EsRequestError(
			"Kibana вернула ответ без списка saved_objects. "
			f"Ответ: {json.dumps(result, ensure_ascii=False)[:1000]}"
		)
	failures = []
	for requested, saved in zip(objects, created_objects):
		if not isinstance(saved, dict):
			failures.append(f"{requested['type']}/{requested['id']}: неожиданный формат ответа")
			continue
		error = saved.get("error")
		if error:
			if isinstance(error, dict):
				detail = error.get("message") or error.get("error") or json.dumps(error, ensure_ascii=False)
				status = error.get("statusCode")
				status_text = f"HTTP {status}: " if status else ""
			else:
				status_text = ""
				detail = str(error)
			failures.append(f"{requested['type']}/{requested['id']}: {status_text}{detail}")
	if len(created_objects) != len(objects):
		failures.append(f"Ожидалось объектов: {len(objects)}, получено: {len(created_objects)}")
	if result.get("errors") and not failures:
		failures.append(str(result["errors"]))
	if failures:
		details = "; ".join(failures[:8])
		raise EsRequestError(f"Kibana не создала сохранённые объекты: {details}")
	return [
		{
			"id": definition["id"],
			"title": definition["title"],
			"url": f"{base}/app/dashboards#/view/{quote(definition['id'], safe='')}",
		}
		for definition in definitions
	]


def _legacy_visualization(visualization_id: str, spec: dict, data_view_id: str) -> dict:
	if spec["metric"] == "count":
		metric_label = spec.get("metric_label", "Количество документов")
	elif spec["metric"] == "percentiles":
		percentile = spec["percentile"]
		metric_label = f"{percentile}-й перцентиль {spec['metric_field']}"
	else:
		metric_label = f"Среднее {spec['metric_field']}"
	metric_agg = {
		"id": "1",
		"enabled": True,
		"type": spec["metric"],
		"schema": "metric",
		"params": {"customLabel": metric_label},
	}
	if spec["metric"] != "count":
		metric_agg["params"]["field"] = spec["metric_field"]
	if spec["metric"] == "percentiles":
		metric_agg["params"]["percents"] = [spec["percentile"]]
	if spec["group_kind"] == "date_histogram":
		group_agg = {
			"id": "2",
			"enabled": True,
			"type": "date_histogram",
			"schema": "segment",
			"params": {
				"field": spec["group_field"],
				"interval": "auto",
				"customInterval": "1h",
				"min_doc_count": 1,
				"extended_bounds": {},
			},
		}
		params = {
			"type": "line",
			"grid": {"categoryLines": False, "style": {"color": "#eee"}},
			"categoryAxes": [{
				"id": "CategoryAxis-1", "type": "category", "position": "bottom", "show": True,
				"style": {}, "scale": {"type": "linear"},
				"labels": {"show": True, "filter": True, "truncate": 100},
				"title": {"text": "Время"},
			}],
			"valueAxes": [{
				"id": "ValueAxis-1", "name": "LeftAxis-1", "type": "value", "position": "left",
				"show": True, "style": {}, "scale": {"type": "linear", "mode": "normal"},
				"labels": {"show": True, "rotate": 0, "filter": True, "truncate": 100},
				"title": {"text": metric_label},
			}],
			"seriesParams": [{
				"show": True, "type": "line", "mode": "normal",
				"data": {"label": metric_label, "id": "1"}, "valueAxis": "ValueAxis-1",
				"drawLinesBetweenPoints": True, "showCircles": True, "interpolate": "linear",
			}],
			"addTooltip": True, "addLegend": False, "legendPosition": "right",
			"times": [], "addTimeMarker": False,
		}
	elif spec["group_kind"] == "histogram":
		group_agg = {
			"id": "2",
			"enabled": True,
			"type": "histogram",
			"schema": "segment",
			"params": {"field": spec["group_field"], "interval": spec["interval"]},
		}
		params = {
			"type": "histogram",
			"grid": {"categoryLines": False},
			"categoryAxes": [{
				"id": "CategoryAxis-1", "type": "category", "position": "bottom", "show": True,
				"style": {}, "scale": {"type": "linear"},
				"labels": {"show": True, "filter": True, "truncate": 100},
				"title": {"text": f"{spec['group_field']} (шаг {spec['interval']})"},
			}],
			"valueAxes": [{
				"id": "ValueAxis-1", "name": "LeftAxis-1", "type": "value", "position": "left",
				"show": True, "style": {}, "scale": {"type": "linear", "mode": "normal"},
				"labels": {"show": True, "rotate": 0, "filter": True, "truncate": 100},
				"title": {"text": metric_label},
			}],
			"seriesParams": [{
				"show": True, "type": "histogram", "mode": "normal",
				"data": {"label": metric_label, "id": "1"}, "valueAxis": "ValueAxis-1",
				"drawLinesBetweenPoints": False, "lineWidth": 1, "showCircles": False,
			}],
			"addTooltip": True, "addLegend": False, "legendPosition": "right",
			"times": [], "addTimeMarker": False, "row": False,
			"labels": {"show": False}, "isVislibVis": True,
		}
	else:
		group_agg = {
			"id": "2",
			"enabled": True,
			"type": "terms",
			"schema": "segment",
			"params": {
				"field": spec["group_field"],
				"orderBy": "1",
				"order": "desc",
				"size": 10,
				"otherBucket": False,
				"otherBucketLabel": "Другое",
				"missingBucket": False,
				"missingBucketLabel": "Не указано",
			},
		}
		params = {
			"type": "histogram",
			"grid": {"categoryLines": False},
			"categoryAxes": [{
				"id": "CategoryAxis-1", "type": "category", "position": "left", "show": True,
				"style": {}, "scale": {"type": "linear"},
				"labels": {"show": True, "filter": True, "truncate": 100},
				"title": {"text": spec["group_field"]},
			}],
			"valueAxes": [{
				"id": "ValueAxis-1", "name": "LeftAxis-1", "type": "value", "position": "bottom",
				"show": True, "style": {}, "scale": {"type": "linear", "mode": "normal"},
				"labels": {"show": True, "rotate": 0, "filter": True, "truncate": 100},
				"title": {"text": metric_label},
			}],
			"seriesParams": [{
				"show": True, "type": "histogram", "mode": "stacked",
				"data": {"label": metric_label, "id": "1"}, "valueAxis": "ValueAxis-1",
				"drawLinesBetweenPoints": True, "lineWidth": 2, "showCircles": True,
			}],
			"addTooltip": True, "addLegend": False, "legendPosition": "right",
			"times": [], "addTimeMarker": False, "row": True,
			"labels": {"show": False}, "isVislibVis": True,
		}
	vis_state = {
		"title": spec["title"],
		"type": spec["kind"],
		"params": params,
		"aggs": [metric_agg, group_agg],
		"listeners": {},
	}
	search_source = {
		"query": {"language": "kuery", "query": ""},
		"filter": [],
		"index": data_view_id,
	}
	return {
		"type": "visualization",
		"id": visualization_id,
		"attributes": {
			"title": spec["title"],
			"visState": json.dumps(vis_state, ensure_ascii=False),
			"uiStateJSON": "{}",
			"description": "",
			"version": 1,
			"kibanaSavedObjectMeta": {"searchSourceJSON": json.dumps(search_source)},
		},
		"references": [{
			"type": "index-pattern",
			"id": data_view_id,
			"name": "kibanaSavedObjectMeta.searchSourceJSON.index",
		}],
	}


def _decode_response(response: HttpResponse) -> dict:
	try:
		payload = json.loads(response.body.decode("utf-8")) if response.body else {}
	except (UnicodeDecodeError, json.JSONDecodeError) as exc:
		raise EsRequestError("Kibana вернула некорректный JSON при создании дашборда.") from exc
	if not isinstance(payload, dict):
		raise EsRequestError("Kibana вернула неожиданный ответ при создании дашборда.")
	return payload


def _response_message(response: HttpResponse) -> str:
	payload = _decode_response(response)
	error = payload.get("message") or payload.get("error")
	if isinstance(error, dict):
		return str(error.get("message") or error.get("reason") or error)
	return str(error or response.body.decode("utf-8", errors="replace")[:500])
