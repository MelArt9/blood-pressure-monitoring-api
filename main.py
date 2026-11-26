from datetime import datetime, timezone
from itertools import count
from threading import Lock
from typing import Annotated

from fastapi import FastAPI, HTTPException, Path, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field, computed_field, model_validator

# Создаём приложение и описания разделов для страницы Swagger /docs
app = FastAPI(
    title="Мониторинг артериального давления",
    description=(
        "Учебный микросервис для приёма, валидации и анализа показателей АД. "
        "Включает контроль пульса, пульсовое давление, фильтрацию и удаление. "
        "Данные хранятся в памяти одного процесса и исчезают при перезапуске."
    ),
    version="1.0.0",
    openapi_tags=[
        {"name": "Замеры", "description": "Добавление, история и удаление замеров"},
        {"name": "Аналитика", "description": "Средние показатели пациента"},
        {"name": "Уведомления", "description": "Критические замеры всех пациентов"},
    ],
)

# Входная модель данных от пациента / устройства
class MeasurementInput(BaseModel):
    # Запрещаем лишние поля и задаём пример тела запроса для Swagger
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [{"patient_id": 101, "systolic": 120, "diastolic": 80, "pulse": 72}]
        },
    )

    # Принимаем только целые числа в допустимых диапазонах, без преобразования строк
    patient_id: int = Field(gt=0, strict=True, description="ID пациента")
    systolic: int = Field(ge=50, le=300, strict=True, description="Верхнее давление, мм рт. ст.")
    diastolic: int = Field(ge=30, le=200, strict=True, description="Нижнее давление, мм рт. ст.")
    pulse: int = Field(ge=30, le=250, strict=True, description="Пульс, уд/мин")

    # Проверка бизнес-логики: верхнее давление должно быть строго больше нижнего
    @model_validator(mode="after")
    def check_pressure_logic(self) -> "MeasurementInput":
        if self.systolic <= self.diastolic:
            raise ValueError("Систолическое давление должно быть выше диастолического")
        return self

# Модель сохранённого замера: наследует показатели пациента и добавляет поля сервера
class MeasurementRecord(MeasurementInput):
    # ID, время регистрации и результат оценки формируются сервером
    id: int = Field(description="Уникальный ID замера в текущем запуске")
    timestamp: datetime = Field(description="Время регистрации замера сервером, UTC")
    status: str = Field(description="Оценка давления и отклонения пульса")
    is_critical: bool = Field(description="Требует внимания по правилам лабораторной")

    # Разницу давлений вычисляем для ответа; отдельное хранение не требуется
    @computed_field(description="Пульсовое давление, мм рт. ст.")
    @property
    def pulse_pressure(self) -> int:
        return self.systolic - self.diastolic


# Структура ответа со сводными показателями одного пациента
class PatientStats(BaseModel):
    # Указываем пациента и количество его замеров
    patient_id: int
    total_measurements: int
    # Средние значения рассчитываются по всем замерам пациента
    avg_systolic: float
    avg_diastolic: float
    avg_pulse: float
    # Считаем критические записи, а не количество причин тревоги
    critical_alerts_count: int


# Замеры существуют только в памяти: при перезапуске сервера список очищается
measurements_db: list[MeasurementRecord] = []
# Счётчик не переиспользует ID после удаления записи в пределах одного запуска
measurement_ids = count(1)
# Блокировка согласует доступ к хранилищу из разных потоков одного процесса
storage_lock = Lock()
# Общее ограничение для ID в адресах запросов: целое число больше нуля
PositiveId = Annotated[int, Path(gt=0, description="Положительный целочисленный ID")]


def evaluate_blood_pressure(systolic: int, diastolic: int, pulse: int) -> tuple[str, bool]:
    """Порядок правил давления сохранён из методички; пульс проверяется независимо"""
    # Выбираем первое подходящее состояние: более высокие пороги проверяются раньше
    if systolic >= 180 or diastolic >= 120:
        result, critical = "Гипертонический криз (Требуется помощь!)", True
    elif systolic >= 140 or diastolic >= 90:
        result, critical = "Артериальная гипертензия", False
    elif systolic >= 130 or diastolic >= 85:
        result, critical = "Высокое нормальное давление", False
    elif systolic < 90 or diastolic < 60:
        result, critical = "Гипотония (Пониженное давление)", True
    else:
        result, critical = "Норма", False

    # Отклонение пульса добавляет причину тревоги к уже определённому статусу АД
    if pulse > 120:
        result += "; Тахикардия"
        critical = True
    elif pulse < 45:
        result += "; Брадикардия"
        critical = True
    return result, critical


# 1. Добавление нового замера
@app.post(
    "/measurements", response_model=MeasurementRecord, status_code=status.HTTP_201_CREATED,
    tags=["Замеры"], summary="Добавить замер давления и пульса",
)
def add_measurement(data: MeasurementInput) -> MeasurementRecord:
    # FastAPI уже проверил входную модель; теперь определяем состояние и критичность
    assessment, critical = evaluate_blood_pressure(data.systolic, data.diastolic, data.pulse)
    # Выдаём ID и сохраняем запись под одной блокировкой
    with storage_lock:
        # model_dump() переносит входные поля; ID, время и оценку добавляет сервер
        record = MeasurementRecord(
            **data.model_dump(), id=next(measurement_ids), timestamp=datetime.now(timezone.utc),
            status=assessment, is_critical=critical,
        )
        measurements_db.append(record)
    return record


# 2. История замеров конкретного пациента
@app.get(
    "/measurements/{patient_id}", response_model=list[MeasurementRecord],
    tags=["Замеры"], summary="Получить историю пациента",
    responses={404: {"description": "У пациента нет замеров"}},
)
def get_patient_history(
    patient_id: PositiveId,
    only_critical: Annotated[bool, Query(description="Показывать только критические замеры")] = False,
) -> list[MeasurementRecord]:
    # Сначала выбираем всю историю только указанного пациента
    with storage_lock:
        history = [record for record in measurements_db if record.patient_id == patient_id]
    if not history:
        raise HTTPException(status_code=404, detail="Замеры для данного пациента не найдены")
    # Если история есть, но критических замеров нет, фильтр вернёт пустой список
    return [record for record in history if record.is_critical] if only_critical else history


# 3. Статистика по пациенту (средние значения)
@app.get(
    "/measurements/{patient_id}/stats", response_model=PatientStats,
    tags=["Аналитика"], summary="Рассчитать средние показатели пациента",
    responses={404: {"description": "Нет данных для расчёта статистики"}},
)
def get_patient_stats(patient_id: PositiveId) -> PatientStats:
    # Повторно используем получение истории: при отсутствии замеров оно вернёт 404
    history = get_patient_history(patient_id)
    total = len(history)
    # Делим суммы на число записей, округляем средние до одного знака после запятой
    return PatientStats(
        patient_id=patient_id, total_measurements=total,
        avg_systolic=round(sum(record.systolic for record in history) / total, 1),
        avg_diastolic=round(sum(record.diastolic for record in history) / total, 1),
        avg_pulse=round(sum(record.pulse for record in history) / total, 1),
        critical_alerts_count=sum(record.is_critical for record in history),
    )


# 4. Получение всех критических уведомлений (для врача)
@app.get(
    "/alerts", response_model=list[MeasurementRecord], tags=["Уведомления"],
    summary="Получить все критические замеры",
)
def get_critical_alerts() -> list[MeasurementRecord]:
    # Отбираем критические замеры всех пациентов, включая отклонения пульса
    with storage_lock:
        return [record for record in measurements_db if record.is_critical]


# 5. Удаление ошибочного замера
@app.delete(
    "/measurements/{measurement_id}", status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response, tags=["Замеры"], summary="Удалить ошибочный замер",
    responses={404: {"description": "Замер не найден"}},
)
def delete_measurement(measurement_id: PositiveId) -> Response:
    # Ищем по ID конкретного замера; при успехе возвращаем 204 без тела, иначе 404
    with storage_lock:
        for index, record in enumerate(measurements_db):
            if record.id == measurement_id:
                measurements_db.pop(index)
                return Response(status_code=status.HTTP_204_NO_CONTENT)
    raise HTTPException(status_code=404, detail="Замер не найден")
