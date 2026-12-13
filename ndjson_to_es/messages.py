"""Тексты, которые видит пользователь."""

KIBANA_HINT = (
    "Документы загружаются в Elasticsearch. Kibana их только показывает. "
    "После импорта откройте Discover и выберите Data View с шаблоном имени индекса, "
    "например traffic-data*. Временное поле — @timestamp: оно строится из fetchedTime, "
    "само поле fetchedTime не удаляется."
)

MANUAL_DATA_VIEW = (
    "Создайте Data View вручную: Kibana → Stack Management → Data Views "
    "(в Kibana 7 этот раздел называется Index Patterns) → Create data view. "
    "Index pattern — шаблон имени индекса, например traffic-data*. "
    "Timestamp field — @timestamp. Затем откройте Discover и выберите этот Data View."
)
