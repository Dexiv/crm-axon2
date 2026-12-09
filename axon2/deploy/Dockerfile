# Образ приложения AXON-2 (ADR-0004).
# Один образ на все роли процесса: веб, воркер очереди ассистента, воркер
# обслуживающих задач. Различается только команда запуска — так проще держать
# версии одинаковыми, а это требование ТЗ 6.1 о фиксации версий перед испытаниями.

FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUTF8=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Зависимости ставятся отдельным слоем: при правке кода слой переиспользуется.
COPY backend/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY backend /app

# Приложение работает не от суперпользователя (требование R8 к образу).
RUN useradd --create-home --uid 10001 axon && chown -R axon:axon /app
USER axon

EXPOSE 8000
CMD ["python", "manage.py", "runserver", "0.0.0.0:8000"]
