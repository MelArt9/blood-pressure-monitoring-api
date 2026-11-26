from datetime import datetime

import pytest
from fastapi.testclient import TestClient

import main


# pytest передаёт эту фикстуру каждому тесту, у которого есть аргумент client
@pytest.fixture
def client():
    # Очищаем замеры, чтобы результаты предыдущих тестов не влияли на следующий
    main.measurements_db.clear()
    # TestClient вызывает приложение внутри процесса: запускать Uvicorn не нужно
    with TestClient(main.app) as test_client:
        yield test_client  # Здесь выполняется тест, получивший готовый клиент
    main.measurements_db.clear()


# Общий помощник: отправляет нормальный замер, заменяя поля из changes
def add(client, **changes):
    payload = {"patient_id": 101, "systolic": 120, "diastolic": 80, "pulse": 72}
    payload.update(changes)
    return client.post("/measurements", json=payload)


# Проверяем создание нормального замера, серверные поля и сохранение в истории
def test_normal_measurement_has_generated_fields(client):
    response = add(client)
    assert response.status_code == 201
    record = response.json()
    assert record["id"] > 0
    assert record["status"] == "Норма"
    assert record["is_critical"] is False
    assert record["pulse_pressure"] == 40
    # Время должно содержать часовой пояс, а история — созданную запись
    assert datetime.fromisoformat(record["timestamp"]).tzinfo is not None
    assert client.get("/measurements/101").json() == [record]


# Каждая строка таблицы запускает отдельный тест: давления, часть статуса, критичность
# Проверяем точные пороги категорий и приоритет криза при сочетании 180/50
@pytest.mark.parametrize("sys,dia,status,critical", [
    (120, 80, "Норма", False),
    (129, 84, "Норма", False),
    (130, 80, "Высокое нормальное", False),
    (120, 85, "Высокое нормальное", False),
    (139, 89, "Высокое нормальное", False),
    (140, 80, "гипертензия", False),
    (120, 90, "гипертензия", False),
    (179, 119, "гипертензия", False),
    (180, 80, "криз", True),
    (160, 120, "криз", True),
    (185, 115, "криз", True),
    (89, 60, "Гипотония", True),
    (100, 59, "Гипотония", True),
    (90, 60, "Норма", False),
    (180, 50, "криз", True),
])
def test_pressure_thresholds(client, sys, dia, status, critical):
    response = add(client, systolic=sys, diastolic=dia)
    assert response.status_code == 201
    assert status in response.json()["status"]
    assert response.json()["is_critical"] is critical


# При нормальном давлении изолированно проверяем тревоги по пульсу
# Значения 45 и 120 допустимы; 44 и 121 уже должны вызывать тревогу
@pytest.mark.parametrize("pulse,critical,label", [
    (30, True, "Брадикардия"), (44, True, "Брадикардия"),
    (45, False, "Норма"), (120, False, "Норма"),
    (121, True, "Тахикардия"), (250, True, "Тахикардия"),
])
def test_pulse_thresholds(client, pulse, critical, label):
    record = add(client, pulse=pulse).json()
    assert record["is_critical"] is critical
    assert label in record["status"]


# Проверяем, что тахикардия не затирает статус криза, а разница давлений равна 70
def test_pressure_and_pulse_reasons_are_both_kept(client):
    record = add(client, systolic=185, diastolic=115, pulse=121).json()
    assert "криз" in record["status"]
    assert "Тахикардия" in record["status"]
    assert record["pulse_pressure"] == 70


# По очереди передаём неверные диапазоны, соотношения давлений, типы и лишние поля
# Любая такая ошибка должна дать 422, не создавая историю или уведомление
@pytest.mark.parametrize("changes", [
    {"patient_id": 0}, {"patient_id": -1},
    {"systolic": 49}, {"systolic": 301},
    {"diastolic": 29}, {"diastolic": 201},
    {"pulse": 29}, {"pulse": 251},
    {"systolic": 90, "diastolic": 110},
    {"systolic": 80, "diastolic": 80},
    {"pulse": 72.5}, {"pulse": True}, {"id": 999},
    {"status": "Норма"}, {"is_critical": False}, {"pulse_pressure": 100},
])
def test_invalid_input_returns_422_without_saving(client, changes):
    assert add(client, **changes).status_code == 422
    assert client.get("/measurements/101").status_code == 404
    assert client.get("/alerts").json() == []


# Проверяем два вида некорректного тела: недостающие поля и сломанный синтаксис JSON
def test_missing_required_field_and_malformed_json(client):
    assert client.post("/measurements", json={"patient_id": 101}).status_code == 422
    assert client.post("/measurements", content="{", headers={"Content-Type": "application/json"}).status_code == 422


# Проверяем изоляцию истории и статистики пациента и общую выдачу всех тревог
def test_stats_filtering_and_alerts_are_patient_scoped(client):
    # У пациента 101 два замера, у пациента 202 — отдельный критический замер
    normal = add(client).json()
    crisis = add(client, systolic=185, diastolic=115, pulse=105).json()
    other = add(client, patient_id=202, pulse=44).json()
    assert client.get("/measurements/101").json() == [normal, crisis]
    assert client.get("/measurements/101?only_critical=true").json() == [crisis]
    assert client.get("/alerts").json() == [crisis, other]
    # Средние считаются только по двум записям пациента 101, без данных пациента 202
    assert client.get("/measurements/101/stats").json() == {
        "patient_id": 101, "total_measurements": 2,
        "avg_systolic": 152.5, "avg_diastolic": 97.5,
        "avg_pulse": 88.5, "critical_alerts_count": 1,
    }


# Если история есть, отсутствие критических замеров означает [] и 200, а не 404
def test_existing_patient_without_alerts_returns_empty_filtered_history(client):
    add(client)
    response = client.get("/measurements/101?only_critical=true")
    assert response.status_code == 200
    assert response.json() == []


# Для пациента без замеров и история, и статистика должны возвращать 404
@pytest.mark.parametrize("url", ["/measurements/999", "/measurements/999/stats"])
def test_missing_history_returns_404(client, url):
    assert client.get(url).status_code == 404


# Проверяем отклонение неположительных/нечисловых ID и неверного значения фильтра
@pytest.mark.parametrize("url", ["/measurements/0", "/measurements/-1/stats", "/measurements/abc", "/measurements/101?only_critical=wrong"])
def test_invalid_path_or_query_returns_422(client, url):
    assert client.get(url).status_code == 422


# Проверяем весь сценарий удаления: ответы API, обновление выдачи и сохранение уникальных ID
def test_deletion_updates_history_stats_and_alerts_without_reusing_ids(client):
    first = add(client).json()
    second = add(client, pulse=121).json()
    # Успешное удаление обычного замера возвращает 204 с пустым телом
    response = client.delete(f"/measurements/{first['id']}")
    assert response.status_code == 204
    assert response.content == b""
    # Новый замер получает следующий ID, а не номер удалённой записи
    third = add(client).json()
    assert third["id"] > second["id"]
    assert client.get("/measurements/101").json() == [second, third]
    assert client.get("/measurements/101/stats").json()["total_measurements"] == 2
    # После удаления критического замера тревога исчезает из выдачи и статистики
    assert client.delete(f"/measurements/{second['id']}").status_code == 204
    assert client.get("/alerts").json() == []
    assert client.get("/measurements/101/stats").json()["critical_alerts_count"] == 0
    # Повторное удаление даёт 404, а недопустимый ID — 422
    assert client.delete(f"/measurements/{first['id']}").status_code == 404
    assert client.delete("/measurements/0").status_code == 422
    # После удаления последней записи статистику рассчитать невозможно: ожидаем 404
    assert client.delete(f"/measurements/{third['id']}").status_code == 204
    assert client.get("/measurements/101/stats").status_code == 404
