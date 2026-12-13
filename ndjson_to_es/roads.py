from __future__ import annotations

import math
from collections.abc import Iterator

from ndjson_to_es.transform import timestamp_from_fetched

_WEB_MERCATOR_LIMIT = 85.0511287798066


def road_index_name(index: str) -> str:
	name = f"{index}-roads"
	if len(name) > 255:
		raise ValueError("Имя индекса дорожных сегментов длиннее 255 символов.")
	return name


def road_index_body() -> dict:
	return {
		"mappings": {
			"properties": {
				"@timestamp": {"type": "date"},
				"tile_index": {"type": "keyword"},
				"tile_zoom": {"type": "integer"},
				"tile_x": {"type": "integer"},
				"tile_y": {"type": "integer"},
				"road_category": {"type": "keyword"},
				"relative_speed": {"type": "double"},
				"absolute_speed": {"type": "double"},
				"geometry": {"type": "geo_shape", "orientation": "right"},
			}
		}
	}


def extract_road_segments(record: dict, tile_index: str) -> tuple[list[dict], list[str]]:
	"""Decode line features from a Mapbox Vector Tile geometry command stream."""
	data = record.get("data")
	layers = data.get("layers") if isinstance(data, dict) else None
	if not isinstance(layers, list):
		return [], []

	segments: list[dict] = []
	errors: list[str] = []
	fetched_time = record.get("fetchedTime")
	if isinstance(fetched_time, str):
		try:
			timestamp = timestamp_from_fetched(fetched_time)
		except ValueError as exc:
			return [], [f"Не удалось сформировать время дорожных сегментов: {exc}"]
	else:
		timestamp = record.get("@timestamp")

	try:
		zoom = _integer(record.get("zoom"), "zoom")
		tile_x = _integer(record.get("x"), "x")
		tile_y = _integer(record.get("y"), "y")
		if not 0 <= zoom <= 30:
			raise ValueError("zoom для XYZ-плитки должен быть от 0 до 30.")
		tile_count = 1 << zoom
		if not 0 <= tile_x < tile_count or not 0 <= tile_y < tile_count:
			raise ValueError("x/y выходят за пределы XYZ-сетки для указанного zoom.")
	except ValueError as exc:
		has_line_features = any(
			isinstance(layer, dict)
			and isinstance(layer.get("features"), list)
			and any(isinstance(feature, dict) and feature.get("type") == "LINESTRING" for feature in layer["features"])
			for layer in layers
		)
		return [], [str(exc)] if has_line_features else []

	for layer_number, layer in enumerate(layers):
		if not isinstance(layer, dict) or layer.get("name") != "Traffic flow":
			continue
		keys = layer.get("keys")
		values = layer.get("values")
		features = layer.get("features")
		extent = layer.get("extent", 4096)
		if not isinstance(keys, list) or not isinstance(values, list) or not isinstance(features, list):
			errors.append(f"Слой Traffic flow {layer_number}: отсутствуют keys, values или features.")
			continue
		if isinstance(extent, bool) or not isinstance(extent, int) or extent <= 0:
			errors.append(f"Слой Traffic flow {layer_number}: некорректный extent.")
			continue
		for feature_number, feature in enumerate(features):
			if not isinstance(feature, dict) or feature.get("type") != "LINESTRING":
				continue
			try:
				properties = _decode_tags(feature.get("tags", []), keys, values)
				geometry_type, coordinates = _decode_linestring(
					feature.get("geometry"), extent, tile_x, tile_y, zoom
				)
				geometry = {"type": geometry_type, "coordinates": coordinates}
				segment: dict = {
					"tile_index": tile_index,
					"tile_zoom": zoom,
					"tile_x": tile_x,
					"tile_y": tile_y,
					"geometry": geometry,
				}
				if timestamp is not None:
					segment["@timestamp"] = timestamp
				for key in ("road_category", "relative_speed", "absolute_speed"):
					if key in properties:
						segment[key] = properties[key]
				segments.append(segment)
			except (TypeError, ValueError, IndexError) as exc:
				errors.append(f"Слой Traffic flow {layer_number}, линия {feature_number}: {exc}")
	return segments, errors


def _integer(value: object, name: str) -> int:
	if isinstance(value, bool) or not isinstance(value, int):
		raise ValueError(f"Поле {name} должно быть целым числом для XYZ-плитки.")
	return value


def _decode_tags(tags: object, keys: list, values: list) -> dict:
	if not isinstance(tags, list) or len(tags) % 2:
		raise ValueError("tags должны содержать пары индексов ключ/значение.")
	properties: dict = {}
	for key_offset in range(0, len(tags), 2):
		key_index = _integer(tags[key_offset], "индекс тега")
		value_index = _integer(tags[key_offset + 1], "индекс значения тега")
		if not 0 <= key_index < len(keys) or not 0 <= value_index < len(values):
			raise ValueError("индекс tags выходит за границы keys/values.")
		key = keys[key_index]
		if not isinstance(key, str):
			raise ValueError("имя характеристики в keys должно быть строкой.")
		value_wrapper = values[value_index]
		if not isinstance(value_wrapper, dict) or len(value_wrapper) != 1:
			raise ValueError("элемент values должен содержать одно типизированное значение.")
		value_type, value = next(iter(value_wrapper.items()))
		if value_type in {"doubleValue", "floatValue"}:
			if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
				raise ValueError(f"Значение {key} не является конечным числом.")
			value = float(value)
		elif value_type in {"intValue", "sintValue", "uintValue"}:
			if isinstance(value, bool) or not isinstance(value, int):
				raise ValueError(f"Значение {key} не является целым числом.")
			value = float(value)
		elif value_type == "stringValue":
			if not isinstance(value, str):
				raise ValueError(f"Значение {key} не является строкой.")
		elif value_type == "boolValue":
			if not isinstance(value, bool):
				raise ValueError(f"Значение {key} не является булевым.")
		else:
			continue
		properties[key] = value
	return properties


def _decode_linestring(
	commands: object, extent: int, tile_x: int, tile_y: int, zoom: int
) -> tuple[str, list]:
	if not isinstance(commands, list) or not commands:
		raise ValueError("geometry не содержит команд.")
	x = 0
	y = 0
	cursor = 0
	current: list[list[float]] = []
	parts: list[list[list[float]]] = []
	while cursor < len(commands):
		command_integer = _integer(commands[cursor], "команда geometry")
		cursor += 1
		command = command_integer & 0x7
		count = command_integer >> 3
		if count < 1:
			raise ValueError("команда geometry имеет пустой счётчик.")
		if command in {1, 2}:
			if command == 1 and current:
				if len(current) >= 2:
					parts.append(current)
				current = []
			if command == 2 and not current:
				raise ValueError("LineTo встретился до MoveTo.")
			for _ in range(count):
				if cursor + 1 >= len(commands):
					raise ValueError("geometry оборвана внутри пары координат.")
				dx = _zigzag(_integer(commands[cursor], "дельта X"))
				dy = _zigzag(_integer(commands[cursor + 1], "дельта Y"))
				cursor += 2
				x += dx
				y += dy
				current.append(_to_lon_lat(x, y, extent, tile_x, tile_y, zoom))
		elif command == 7:
			raise ValueError("ClosePath не поддерживается для LINESTRING.")
		else:
			raise ValueError(f"неизвестная команда geometry: {command}.")
	if len(current) >= 2:
		parts.append(current)
	if not parts:
		raise ValueError("LINESTRING должен содержать не менее двух точек.")
	if len(parts) == 1:
		return "LineString", parts[0]
	return "MultiLineString", parts


def _zigzag(value: int) -> int:
	return (value >> 1) ^ -(value & 1)


def _to_lon_lat(x: int, y: int, extent: int, tile_x: int, tile_y: int, zoom: int) -> list[float]:
	count = 1 << zoom
	normalized_x = (tile_x + x / extent) / count
	normalized_y = (tile_y + y / extent) / count
	longitude = normalized_x * 360.0 - 180.0
	latitude = math.degrees(math.atan(math.sinh(math.pi * (1.0 - 2.0 * normalized_y))))
	latitude = min(_WEB_MERCATOR_LIMIT, max(-_WEB_MERCATOR_LIMIT, latitude))
	return [longitude, latitude]
